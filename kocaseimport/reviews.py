"""Bounded, owner-scoped review queue. No remote I/O in Flask handlers."""
import hashlib
import math
import json
import time
from difflib import unified_diff
from pathlib import Path

from itsdangerous import BadData, URLSafeTimedSerializer

from . import audit, auth, database, limits, page_review, store
from .errors import PublicJobError, failure_record
from .mediawiki import MediaWikiClient, MediaWikiError
from .page_review import ReviewError
from .utils import resolve_job_pdf, wiki_page_url

TTL = 1800
MAX_BYTES = 4 << 20


class DraftPending(Exception):
    def __init__(self, title, revid, old, new):
        self.preview = dict(title=title, revid=revid, old=old, new=new, number=0)


def _stamp(job_id, owner, data):
    parts = [job_id, owner, data['title'], data['number'], data['revid']]
    return parts + [hashlib.sha256(data[key].encode()).hexdigest() for key in ('old','new')]


def _signer(cfg):
    return URLSafeTimedSerializer(cfg.secret_key, salt='review-v2')


def _validate(cfg, row, data, signature):
    try:
        signed = _signer(cfg).loads(signature, max_age=TTL)
        if signed == _stamp(row['job_id'], row['owner_id'], data) and signature == data['signature']:
            return
    except (BadData, ValueError, KeyError):
        pass
    raise ReviewError('만료되었거나 변경된 비교 결과입니다. 다시 확인하세요.', 409)


def _preview(cfg, job, data):
    data['signature'] = _signer(cfg).dumps(_stamp(job['id'], job['owner_id'], data))
    before, after = data['old'].splitlines(), data['new'].splitlines()
    if max(len(before), len(after)) <= 600 and len(data['old']) + len(data['new']) < 80000:
        data['diff'] = '\n'.join(unified_diff(before, after, '기존 본문', '변경할 본문', lineterm=''))
    return _encode(data)


def _encode(data):
    value = json.dumps(data, ensure_ascii=False)
    if len(value.encode()) > MAX_BYTES:
        raise ReviewError('안전한 비교 크기를 초과했습니다. 위키문헌에서 직접 비교하세요.', 422)
    return value


def _room(con, cfg, job_id, size):
    length = 'OCTET_LENGTH(payload)' if con.mysql else 'length(CAST(payload AS BLOB))'
    count, total = con.execute(f'SELECT COUNT(*),COALESCE(SUM({length}),0) FROM guard_reviews WHERE job_id<>?',
                               (job_id,)).fetchone()
    if count >= 128 or total + size > min(cfg.max_db_bytes // 8, 32 << 20):
        raise limits.Busy('비교 결과 저장 공간이 가득 찼습니다. 잠시 후 다시 시도하세요.')


def wait_for_draft(cfg, job, exc):
    payload = _preview(cfg, job, exc.preview)
    manifest = _encode(exc.manifest)
    if len(manifest.encode()) > cfg.max_manifest_bytes:
        raise store.ResourceLimit('결과 보관 크기를 초과했습니다.')
    with database.connect(cfg) as con:
        con.begin()
        store._guard(con, job['id'])
        _room(con, cfg, job['id'], len(payload.encode()))
        now = con.now()
        con.execute('INSERT INTO guard_reviews VALUES(?,?,?,?,?,?,?,?,?)',
                    (job['id'], job['owner_id'], job['auth_id'], 'ready', 'draft', now, now+TTL, '', payload))
        con.execute("UPDATE jobs SET status='confirm',step='draft_confirm',payload=?,updated_at=? WHERE id=?",
                    (manifest, now, job['id']))


def display(cfg, job):
    with database.connect(cfg) as con:
        row = con.execute("SELECT kind,state,CASE WHEN state IN ('running','pending') THEN '{}' ELSE payload END AS payload "
                          "FROM guard_reviews WHERE job_id=? AND owner_id=? AND expires>?",
                          (job['id'], job['owner_id'], con.now())).fetchone()
    if not row:
        return None
    out = {'state': row['state'], 'kind': row['kind']}
    if row['state'] in ('ready','error','complete'):
        out.update(json.loads(row['payload']))
        if out.get('title'):
            out['url'] = wiki_page_url(cfg.wikisource_api, out['title'])
    return out


def enqueue(cfg, job_id, identity, kind, number, signature):
    owner = identity['owner_id']
    with database.connect(cfg) as con:
        con.begin()
        now = con.now()
        job = con.execute("SELECT * FROM jobs WHERE id=? AND owner_id=? AND live=1", (job_id, owner)).fetchone()
        if not job or job['status'] != ('confirm' if kind == 'draft' else 'done') or not store.retained(dict(job), now):
            raise ReviewError('작업 또는 원문이 만료되었습니다.', 410)
        prior = con.execute('SELECT * FROM guard_reviews WHERE job_id=?', (job_id,)).fetchone()
        if prior and prior['state'] in ('pending','running'):
            if prior['kind'] == kind and (kind != 'compare' or json.loads(prior['payload'])['number'] == number):
                return
            raise ReviewError('이 작업의 교정 요청을 처리 중입니다.', 409)
        if con.execute("SELECT 1 FROM guard_reviews WHERE owner_id=? AND state IN ('pending','running')", (owner,)).fetchone():
            raise store.ResourceLimit('한 번에 한 건의 교정만 처리할 수 있습니다.')
        if con.execute("SELECT COUNT(*) FROM guard_reviews WHERE state IN ('pending','running')").fetchone()[0] >= cfg.max_pending_reviews:
            raise limits.Busy('교정 대기열이 가득 찼습니다.')
        if kind == 'compare':
            payload = _encode({'number': number})
            expires = now+TTL
        else:
            if (not prior or prior['owner_id'] != owner or prior['state'] != 'ready' or prior['expires'] <= now
                    or (kind == 'draft') != (prior['kind'] == 'draft')):
                raise ReviewError('비교 결과를 다시 확인하세요.', 409)
            data = json.loads(prior['payload'])
            _validate(cfg, prior, data, signature)
            if kind == 'apply' and data['number'] != number:
                raise ReviewError('비교한 쪽 번호와 일치하지 않습니다.', 409)
            payload, expires = prior['payload'], prior['expires']
            audit.record(cfg, 'draft_edit_requested' if kind == 'draft' else 'page_edit_requested',
                         actor_id=owner, actor_name=identity['username'], job=dict(job))
        _room(con, cfg, job_id, len(payload.encode()))
        con.execute('DELETE FROM guard_reviews WHERE job_id=?', (job_id,))
        con.execute('INSERT INTO guard_reviews VALUES(?,?,?,?,?,?,?,?,?)',
                    (job_id, owner, identity['auth_id'], 'pending', kind, now, expires, '', payload))


def recover(con, now):
    for row in con.execute("SELECT job_id FROM guard_reviews WHERE state='running'").fetchall():
        _failed(con, row[0], '작업이 중단되었습니다. 위키문헌의 최신 판을 확인하세요.', now)
    expire(con, now)


def expire(con, now):
    for row in con.execute("SELECT job_id FROM guard_reviews WHERE kind='draft' AND expires<=? AND state IN ('ready','pending')",
                           (now,)).fetchall():
        _failed(con, row[0], '초안 확인 시간이 지났습니다.', now, 'confirmation_expired')


def claim(cfg, holder):
    with database.connect(cfg) as con:
        con.begin()
        now = con.now()
        _lease(con, holder)
        row = con.execute("SELECT * FROM guard_reviews WHERE state='pending' AND expires>? ORDER BY created LIMIT 1",
                          (now,)).fetchone()
        if not row:
            return None
        con.execute("UPDATE guard_reviews SET state='running',holder=? WHERE job_id=?", (holder, row['job_id']))
        return {**dict(row), "holder": holder}


def _lease(con, holder):
    if not con.execute("SELECT 1 FROM runtime_lease WHERE name='worker' AND holder=? AND expires>?",
                       (holder, con.now())).fetchone():
        raise store.LeaseLost()


def _failed(con, job_id, message, now, code='draft_conflict'):
    con.execute("UPDATE guard_reviews SET state='error',payload=?,expires=? WHERE job_id=?",
                (_encode({'message': message}), now+TTL, job_id))
    row = con.execute("SELECT summary FROM jobs WHERE id=? AND status='confirm'", (job_id,)).fetchone()
    if row:
        summary = json.loads(row[0])
        summary['failure'] = failure_record(code, 'main_page')
        con.execute("UPDATE jobs SET status='failed',step='failed',error=?,summary=? WHERE id=?",
                    (code, _encode(summary), job_id))


def fail_running(cfg, row, message):
    with database.connect(cfg) as con:
        con.begin()
        _lease(con, row['holder'])
        if con.execute("SELECT 1 FROM guard_reviews WHERE state='running' AND job_id=? AND holder=?",
                       (row['job_id'], row['holder'])).fetchone():
            _failed(con, row['job_id'], message, con.now())


def _authorized(cfg, task):
    with database.connect(cfg) as con:
        _lease(con, task['holder'])
        now = con.now()
        row = con.execute("""SELECT s.username FROM web_sessions s JOIN guard_reviews r
            ON s.owner_id=r.owner_id AND s.auth_id=r.auth_id JOIN jobs j ON r.job_id=j.id AND j.owner_id=r.owner_id
            WHERE r.job_id=? AND r.state='running' AND r.holder=? AND r.auth_id=? AND r.owner_id=?
            AND j.live=1 AND j.status=? AND s.expires>? AND r.expires>?""",
            (task['job_id'], task['holder'], task['auth_id'], task['owner_id'],
             'confirm' if task['kind']=='draft' else 'done', now, now)).fetchone()
        if not row:
            raise ReviewError('작업 권한 또는 비교 결과가 만료되었습니다.')
        return row[0]


def _execute(cfg, task, job, wiki):
    data = json.loads(task['payload'])
    manifest, kind = job['payload'], task['kind']
    if not store.retained(job):
        raise ReviewError('원문 보관 시간이 지났습니다.')
    if kind != 'compare':
        if not cfg.live_edits:
            raise ReviewError('현재 실제 게시가 비활성화되어 있습니다.')
        _validate(cfg, task, data, data['signature'])
    if kind == 'draft':
        from .wikisource import draft_revision, WikisourceBuilder
        from .courts import canonical_court
        meta = manifest['case']
        title = WikisourceBuilder.work_title(job['case_number'], canonical_court(meta['court']))
        if data['title'] != title or draft_revision(wiki, title) != (data['revid'], data['old']):
            raise ReviewError('초안의 판이 변경되었습니다. 덮어쓰지 않았습니다.')
        _authorized(cfg, task)
        wiki.edit_page(title, data['new'], '기존 초안과 비교 후 교체 (KoCaseImport)',
                       createonly=False, baserevid=data['revid'])
        return 'complete', _encode({'message':'초안 교체를 완료했습니다.'})
    n = data['number']
    if not 1 <= n <= min(manifest['page_count'], cfg.max_pdf_pages):
        raise ReviewError('쪽 번호를 확인하세요.')
    title = f"페이지:{manifest['commons_filename']}/{n}"
    revid, content = page_review.read_revision(wiki, title, cfg)
    path = resolve_job_pdf(cfg.work_dir, job['id'], Path(manifest['pdf_path']).name)
    limits.charge('pages')
    new = page_review.proposed_body(path, manifest, n, cfg)
    result = dict(number=n, title=title, revid=revid, new=new, old=content['body'])
    if kind == 'compare':
        return 'ready', _preview(cfg, job, result)
    if _stamp(job['id'], job['owner_id'], result) != _stamp(job['id'], job['owner_id'], data):
        raise ReviewError('비교 후 문서나 추출문이 바뀌었습니다. 최신 판과 다시 비교하세요.')
    if content['body'] != new:
        content.update(body=new, level={'level': 1, 'user': _authorized(cfg, task)})
        wiki.edit_page(title, json.dumps(content, ensure_ascii=False),
                       '공식 PDF 추출문 대조 후 본문 교체 (KoCaseImport)',
                       contentformat='application/json', createonly=False, baserevid=revid)
    return 'complete', _encode({'message': f'{n}쪽 비교 결과 반영을 완료했습니다.'})


def run(cfg, task):
    started = time.monotonic()
    def provider():
        _authorized(cfg, task)
        token = auth.access_token(task['auth_id'], task['owner_id'])
        _authorized(cfg, task)
        return token
    wiki = MediaWikiClient(cfg.wikisource_api, token_provider=provider)
    try:
        _authorized(cfg, task)
        job = store.get_job(task['job_id'])
        if cfg.db_backend == 'mariadb':
            from .persistence import verify_ready
            verify_ready(cfg)
        with limits.account(cfg, task['owner_id']):
            state, payload = _execute(cfg, task, job, wiki)
        with database.connect(cfg) as con:
            con.begin()
            _lease(con, task['holder'])
            _room(con, cfg, job['id'], len(payload.encode()))
            now = con.now()
            con.execute("UPDATE guard_reviews SET state=?,payload=?,expires=? WHERE job_id=? AND state='running' AND holder=?",
                        (state, payload, now+TTL, job['id'], task['holder']))
            if task['kind'] == 'draft':
                summary = json.loads(job['summary'])
                summary['wikisource_title'] = job['payload']['main_title']
                con.execute("UPDATE jobs SET status='done',step='complete',summary=? WHERE id=? AND status='confirm'",
                            (_encode(summary), job['id']))
            limits.metric(con, 'review_seconds', math.ceil(time.monotonic()-started))
            limits.metric(con, 'review_count')
        if task['kind'] == 'draft':
            audit.try_record(cfg, 'job_finished', actor_id=job['owner_id'], job=job, state='done')
    except ReviewError as exc:
        fail_running(cfg, task, str(exc))
    except (auth.AuthError, MediaWikiError, PublicJobError, store.ResourceLimit):
        fail_running(cfg, task, '권한, 처리 한도 또는 최신 판을 확인하세요. 자동 재시도하지 않습니다.')
    except Exception:
        fail_running(cfg, task, '교정 처리 중단. 위키문헌의 최신 판을 확인하세요.')
    finally:
        wiki.s.close()

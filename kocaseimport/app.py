from __future__ import annotations
import hmac
import json
import ipaddress
import secrets
from pathlib import Path
from flask import Flask, abort, flash, g, redirect, render_template, request, send_file, session, url_for
from .config import settings
from . import auth, audit, history, database, page_review
from . import limits, reviews
from .store import (ResourceLimit, admin_recent_jobs, create_job, get_job, init_db, list_jobs,
                    retained, prepared_source, public_job, queue_choice, queue_publication, quota_status)
from .utils import parse_case, import_case, resolve_job_pdf, resolve_job_text
from .courts import CONSTITUTIONAL, COURT_NAMES, canonical_court, document_url, law_document_id
from .scourt import official_source


def create_app() -> Flask:
    auth.validate_config()
    settings.prepare()
    init_db()
    auth.init_auth()
    app = Flask(__name__)
    app.secret_key = settings.secret_key
    app.config.update(SESSION_COOKIE_SECURE=True, SESSION_COOKIE_HTTPONLY=True,
                      SESSION_COOKIE_SAMESITE='Lax', MAX_CONTENT_LENGTH=16384)

    gate = limits.LocalGate()
    trusted = tuple(ipaddress.ip_network(cidr) for cidr in settings.trusted_proxy_cidrs)
    if any(net.prefixlen == 0 for net in trusted):
        raise RuntimeError('모든 주소를 신뢰 프록시로 지정할 수 없습니다.')
    groups = {'login':'login', 'callback':'callback', 'new_job':'submit', 'choose_case':'continue',
              'publish_job':'continue', 'job_detail':'status', 'job_status':'status',
              'job_text':'download', 'job_pdf':'download', 'confirm_delete':'history',
              'delete_history':'history', 'admin_requests':'admin', 'review_page':'compare'}

    @app.before_request
    def load_session():
        g.group = groups.get(request.endpoint, 'account' if request.endpoint else 'other')
        g.identity = {'owner_id': None, 'csrf': ''}
        if not gate.accept(bool(session.get('sid'))):
            return '서비스가 혼잡합니다. 잠시 후 다시 시도하세요.', 503, {'Retry-After': '3'}
        g.identity = auth.get_session(session.get('sid'))
        if not g.identity:
            if 'sid' in session:
                session.clear()
            g.identity = {'owner_id': None, 'csrf': session.get('csrf', '')}

        if request.endpoint == 'review_page' and request.form.get('action') in ('apply','draft'):
            g.group = 'apply'
        uid = g.identity.get('owner_id')
        if uid and request.endpoint:
            limits.limit(settings, g.group, 'user:' + uid)
        elif g.group in ('login', 'callback') and session.get('csrf'):
            # Never trust a client-supplied forwarding header. Use the signed
            # pre-login nonce and a shared ceiling even behind a common proxy.
            network = limits.network_actor(request.remote_addr, request.headers.get('X-Forwarded-For'), trusted)
            if network:
                limits.limit(settings, 'network', 'pre:' + network)
            limits.limit(settings, g.group, 'pre:' + session['csrf'])

    def csrf():
        value = request.form.get('csrf', '')
        if not g.identity['csrf'] or not value.isascii() or not hmac.compare_digest(value, g.identity['csrf']):
            abort(400)

    def require_user():
        if not g.identity.get('owner_id'):
            abort(401)

    def require_admin():
        require_user()
        if not auth.is_admin(g.identity, settings):
            abort(403)

    @app.context_processor
    def navigation():
        return {'is_admin': auth.is_admin(getattr(g, 'identity', None), settings)}

    def owned_job(job_id):
        require_user()
        job = get_job(job_id, owner_id=g.identity['owner_id'])
        if not job or job.get('owner_id') != g.identity['owner_id']:
            abort(404)
        return job

    def downloaded_pdf(job):
        summary = json.loads(job.get('summary') or '{}')
        if not summary.get('pdf_downloaded') or not retained(job):
            return None
        if settings.db_backend == 'mariadb':
            from .persistence import verify_ready
            verify_ready(settings)
        filename = summary.get('pdf_filename') or Path(job['payload'].get('pdf_path', '')).name
        return resolve_job_pdf(settings.work_dir, job['id'], filename)

    def downloaded_text(job):
        summary = json.loads(job.get('summary') or '{}')
        if summary.get('source') != 'law-text' or not summary.get('text_ready') or not retained(job):
            return None
        if settings.db_backend == 'mariadb':
            from .persistence import verify_ready
            verify_ready(settings)
        return resolve_job_text(settings.work_dir, job['id'])

    def render_job(job, error=None, status=200):
        data = json.loads(job.get('summary') or '{}')
        pdf_available = bool(data.get('pdf_downloaded') and retained(job) and downloaded_pdf(job))
        review = reviews.display(settings, job) if job['status'] in ('done','confirm') else None
        completed_dry_run = job['status'] == 'done' and not job['live']
        text_available = downloaded_text(job) is not None
        manifest_ready = prepared_source(json.loads(job.get('summary') or '{}'), job['payload'])
        case = job['payload'].get('case') or {}
        source_url = official_source(case.get('source_page_url') or '')
        doc_id = str(case.get('doc_id', ''))
        if text_available:
            source_url = document_url(canonical_court(case.get('court')), doc_id)
        choices = []
        if job['status'] == 'choice':
            for row in job['payload'].get('choices', []):
                choices.append(dict(id=row['id'], court=row['court'], date=row['date'], name=row['name'],
                                    url=document_url(row['court'], row['id'])))
        return render_template(
            'job.html', job=public_job(job), choices=choices, review=review,
            status_version=version(job, review), unverified=data.get('pdf_verified') is False, identity=g.identity, error=error,
            pdf_available=pdf_available, text_available=text_available, source_url=source_url,
            live_enabled=settings.live_edits,
            completed_dry_run=completed_dry_run,
            can_publish=data.get("pdf_verified") is not False and completed_dry_run and (pdf_available or text_available) and manifest_ready and settings.live_edits,
            quota=quota_status(g.identity['owner_id']),
        ), status

    def home(error=None):
        owner = g.identity.get('owner_id')
        if not owner and not g.identity['csrf']:
            session['csrf'] = secrets.token_urlsafe(32)
            g.identity['csrf'] = session['csrf']
        jobs = [public_job(j) for j in list_jobs(owner)] if owner else []
        return render_template('index.html', jobs=jobs, identity=g.identity, courts=COURT_NAMES,
                               live_enabled=settings.live_edits, law_enabled=bool(settings.law_oc), error=error,
                               quota=quota_status(owner) if owner else None)

    @app.after_request
    def private_response(response):
        gate.record(settings, getattr(g, 'group', 'other'), response.status_code)
        response.headers['Cache-Control'] = 'no-store'
        response.headers['Referrer-Policy'] = 'no-referrer'
        response.headers['X-Content-Type-Options'] = 'nosniff'
        response.headers['Content-Security-Policy'] = "default-src 'self'; style-src 'self' 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
        return response

    @app.get('/')
    def index():
        return home()

    @app.post('/oauth/login')
    def login():
        csrf()
        url, pending = auth.begin_login()
        session['oauth_pending'] = pending
        return redirect(url)

    @app.get('/oauth/callback')
    def callback():
        try:
            sid = auth.complete_login(session.get('oauth_pending'), request.args.get('state', ''),
                                      request.args.get('code', ''), previous_sid=session.get('sid'))
        except auth.AuthError:
            return home('로그인을 완료하지 못했습니다. 다시 로그인해 주세요.'), 400
        session.clear()
        session['sid'] = sid
        return redirect(url_for('index'))

    @app.post('/logout')
    def logout():
        require_user()
        csrf()
        auth.delete_session(session['sid'], disconnect=True)
        session.clear()
        return redirect(url_for('index'))

    @app.post('/jobs')
    def new_job():
        require_user()
        csrf()
        try:
            if len(request.form.get('case_number', '')) > 40:
                raise ValueError('case number too long')
            requested = request.form.get('source', 'auto')
            case_number, source, court = parse_case(request.form.get('case_number', ''), requested,
                                                    request.form.get('court', ''))
        except ValueError:
            return home('사건번호, 법원명과 원문 선택을 확인해 주세요. 예: 97헌가12, 2021도3451, 서울고등법원 2018나2004862'), 400
        live = request.form.get('live') == '1'
        if live and not settings.live_edits:
            return home('현재는 Dry-run만 사용할 수 있습니다.'), 400
        # The final transaction checks the quota again to avoid admission races.
        from .store import preflight
        preflight(g.identity['owner_id'], live)
        # Check the bound grant before queuing, never trust form owner/token fields.
        try:
            auth.access_token(g.identity['auth_id'], g.identity['owner_id'])
        except auth.AuthError:
            return home('로그인이 만료되었습니다. 다시 로그인해 주세요.'), 401
        pdf_url = request.form.get('pdf_url', '').strip()
        if len(pdf_url) > 4096:
            abort(400)
        if requested == 'auto' and pdf_url and law_document_id(pdf_url, court == CONSTITUTIONAL):
            source = 'law-text'
        if source == 'scourt' and pdf_url:
            pdf_url = official_source(pdf_url)
            if not pdf_url:
                return home('대법원 판례속보 상세 주소 또는 공식 /sjudge/ PDF 주소를 입력해 주세요.'), 400
        if source == 'law-text':
            if not settings.law_oc:
                return home('전문 조회에는 LAW_OC 설정이 필요합니다.'), 400
            if pdf_url:
                doc_id = law_document_id(pdf_url, court == CONSTITUTIONAL)
                if not doc_id:
                    return home('국가법령정보센터에서 판례는 precSeq, 헌재결정례는 detcSeq가 포함된 원문 주소를 입력하세요.'), 400
                pdf_url = document_url(court, doc_id)
        elif source == 'ccourt' and pdf_url:
            from .ccourt import CCourtClient
            if not CCourtClient._official(pdf_url):
                return home('헌법재판소의 공식 HTTPS PDF 주소를 확인하세요.'), 400
        elif requested == 'auto' and not pdf_url:
            # Do not lose the user's automatic fallback preference in the worker queue.
            source = 'auto'
        try:
            job_id = create_job(case_number, live=live, pdf_url_override=pdf_url, source=source, court=court,
                               owner_id=g.identity['owner_id'], auth_id=g.identity['auth_id'],
                               owner_name=g.identity['username'])
        except ResourceLimit as e:
            return throttled(e)
        return redirect(url_for('job_detail', job_id=job_id))

    def version(job, review):
        # Per-page log lines are private and must not cause full-page reloads.
        return f"{job['status']}/{job['step']}/{review['state'] if review else ''}"

    @app.get('/jobs/<job_id>/status')
    def job_status(job_id):
        require_user()
        with database.connect(settings) as con:
            job = con.execute('SELECT status,step FROM jobs WHERE id=? AND owner_id=?',
                              (job_id, g.identity['owner_id'])).fetchone()
            if not job:
                abort(404)
            row = con.execute('SELECT state FROM guard_reviews WHERE job_id=? AND expires>?',
                              (job_id, con.now())).fetchone()
        return {'version': version(job, row)}

    @app.get('/jobs/<job_id>')
    def job_detail(job_id):
        return render_job(owned_job(job_id))

    @app.post('/jobs/<job_id>/choose')
    def choose_case(job_id):
        job = owned_job(job_id)
        csrf()
        if job['status'] != 'choice':
            return redirect(url_for('job_detail', job_id=job_id))
        auth.access_token(g.identity['auth_id'], g.identity['owner_id'])
        try:
            queued = queue_choice(job_id, request.form.get('doc_id', ''), owner_id=g.identity['owner_id'],
                                  auth_id=g.identity['auth_id'], owner_name=g.identity['username'])
        except ResourceLimit as e:
            return throttled(e)
        if not queued:
            return render_job(job, '선택이 유효하지 않거나 만료됐습니다. 판례를 다시 조회하세요.', 409)
        return redirect(url_for('job_detail', job_id=job_id))

    @app.post('/jobs/<job_id>/publish')
    def publish_job(job_id):
        job = owned_job(job_id)
        csrf()
        # Repeat clicks redirect to the one existing publication attempt.
        if job['live'] and job.get('reuse_pdf'):
            return redirect(url_for('job_detail', job_id=job_id))
        if not settings.live_edits:
            return render_job(job, '현재 실제 게시가 비활성화되어 있습니다.', 400)
        if job['live'] or job['status'] != 'done':
            return render_job(job, '완료된 Dry-run 작업만 이어서 게시할 수 있습니다.', 400)
        if json.loads(job.get('summary') or '{}').get('pdf_verified') is False:
            return render_job(job, '사건번호를 확인하지 못한 PDF는 게시할 수 없습니다.', 409)
        if json.loads(job.get('summary') or '{}').get('source') == 'law-text':
            if downloaded_text(job) is None:
                return render_job(job, '확인했던 판례 전문이 만료되었습니다. 새 작업으로 다시 확인해 주세요.', 400)
        elif downloaded_pdf(job) is None:
            return render_job(job, '확인했던 PDF가 남아 있지 않습니다. 새 작업으로 다시 확인해 주세요.', 400)
        auth.access_token(g.identity['auth_id'], g.identity['owner_id'])
        try:
            queued = queue_publication(job_id, owner_id=g.identity['owner_id'], auth_id=g.identity['auth_id'],
                                       owner_name=g.identity['username'])
        except ResourceLimit as e:
            return throttled(e)
        if not queued:
            return render_job(job, '게시 준비 자료가 없습니다. 새 작업으로 다시 확인해 주세요.', 400)
        return redirect(url_for('job_detail', job_id=job_id))

    @app.post('/jobs/<job_id>/page-review')
    def review_page(job_id):
        job = owned_job(job_id)
        csrf()
        action = request.form.get('action', 'compare')
        number = request.form.get('page', type=int)
        if action not in ('compare', 'apply', 'draft'):
            abort(400)
        if action != 'compare' and not settings.live_edits:
            abort(403)
        if action != 'draft':
            manifest = job['payload']
            if job['status'] != 'done' or not job['live'] or not manifest.get('commons_filename'):
                abort(404)
            if not number or not 1 <= number <= min(manifest.get('page_count', 0), settings.max_pdf_pages):
                abort(400)
        try:
            reviews.enqueue(settings, job_id, g.identity, action, number, request.form.get('review', ''))
        except page_review.ReviewError as e:
            return render_job(job, str(e), e.status)
        return redirect(url_for('job_detail', job_id=job_id))

    @app.get('/jobs/<job_id>/text')
    def job_text(job_id):
        job = owned_job(job_id)
        path = downloaded_text(job)
        if path is None:
            abort(404)
        limits.limit(settings, 'transfer', 'user:' + g.identity['owner_id'], path.stat().st_size)
        return send_file(path, mimetype='text/plain', as_attachment=True,
                         download_name=f"{job['case_number']}.txt", conditional=False, etag=False, max_age=0)

    @app.get('/jobs/<job_id>/pdf')
    def job_pdf(job_id):
        path = downloaded_pdf(owned_job(job_id))
        if path is None:
            abort(404)
        limits.limit(settings, 'transfer', 'user:' + g.identity['owner_id'], path.stat().st_size)
        return send_file(path, mimetype='application/pdf', as_attachment=True,
                         download_name=path.name, conditional=False, etag=False, max_age=0)

    @app.post('/jobs/delete/confirm')
    def confirm_delete():
        require_user()
        csrf()
        rows = history.preview(request.form.getlist('job_ids'), g.identity['owner_id'])
        return render_template('delete.html', jobs=rows, identity=g.identity)

    @app.post('/jobs/delete')
    def delete_history():
        require_user()
        csrf()
        if request.form.get('confirmed') != 'yes':
            abort(400)
        count = history.delete_jobs(settings, request.form.getlist('job_ids'),
                                    owner_id=g.identity['owner_id'], username=g.identity['username'])
        flash(f'{count}개 작업의 조회 기록과 서버에 보관한 파일을 삭제했습니다.')
        return redirect(url_for('index'))

    @app.get('/account')
    def account():
        require_user()
        return render_template('account.html', identity=g.identity)

    @app.get('/admin/requests')
    def admin_requests():
        require_admin()
        before = request.args.get('before', '')
        actor_id = request.args.get('user_id', '').strip()
        case_number = request.args.get('case_number', '').strip()
        if before and (not before.isascii() or not before.isdecimal() or len(before) > 20):
            abort(400)
        if actor_id and (not actor_id.isascii() or not actor_id.isdecimal() or len(actor_id) > 20):
            abort(400)
        if case_number:
            if len(case_number) > 40:
                abort(400)
            try:
                case_number, _ = import_case(case_number)
            except ValueError:
                abort(400)
        audit.record(settings, 'admin_view', actor_id=g.identity['owner_id'], actor_name=g.identity['username'])
        rows, older = audit.read_events(settings, before=int(before) if before else None,
                                        actor_id=actor_id, case_number=case_number)
        gate.record(settings, None, 0, force=True)
        return render_template('admin.html', metrics=limits.snapshot(settings), identity=g.identity, events=rows, older=older,
                               actor_id=actor_id, case_number=case_number,
                               current_jobs=admin_recent_jobs() if not before and not actor_id and not case_number else [])

    @app.errorhandler(ResourceLimit)
    def throttled(error):
        return str(error), 503 if isinstance(error, limits.Busy) else 429, {'Retry-After': str(error.retry_after)}

    @app.errorhandler(database.DatabaseUnavailable)
    def database_failure(error):
        return render_template('error.html', message=str(error)), 503

    @app.errorhandler(history.HistoryError)
    def history_failure(error):
        return render_template('error.html', message=str(error), identity=g.identity), error.status

    @app.errorhandler(audit.AuditUnavailable)
    def audit_failure(error):
        return render_template('error.html', message=str(error), identity=g.identity), 503

    @app.errorhandler(auth.AuthError)
    def auth_failure(error):
        return render_template('error.html', message='로그인 상태를 확인하고 다시 시도해 주세요.'), 401

    @app.errorhandler(400)
    @app.errorhandler(401)
    @app.errorhandler(403)
    @app.errorhandler(404)
    @app.errorhandler(413)
    @app.errorhandler(500)
    def safe_error(error):
        return render_template('error.html', message='요청을 처리할 수 없습니다. 메인 화면에서 다시 시작해 주세요.'), error.code

    return app

"""Bounded disk use and worker-only retention maintenance (Toolforge/Linux)."""
from contextlib import contextmanager
from contextvars import ContextVar
from . import database
import fcntl
import json
from pathlib import Path
import re
import shutil

from .store import ResourceLimit


_storage_check = ContextVar('storage_check', default=None)

def check_storage_lock():
    from .store import execution, assert_execution
    if execution.get():
        assert_execution(execution.get()[0])
    check = _storage_check.get()
    if check:
        check()


@contextmanager
def storage_lock(cfg, *, blocking=True):
    if cfg.db_backend == 'mariadb':
        from .persistence import verify_ready
        verify_ready(cfg)
    cfg.work_dir.mkdir(parents=True, exist_ok=True)
    if cfg.db_backend == 'mariadb':
        with database.named_lock(cfg, 'storage', timeout=2 if blocking else 0) as check:
            token = _storage_check.set(check)
            try:
                yield
            finally:
                _storage_check.reset(token)
        return
    with (cfg.work_dir / '.storage.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def _size(folder):
    if not folder.is_dir() or folder.is_symlink():
        return 0
    return sum(p.stat().st_size for p in folder.iterdir() if not p.is_symlink() and p.is_file())


def _reconcile(cfg, heartbeat=None):
    # Only run at worker maintenance/startup. No full scan per file transfer.
    sizes = {}
    other = 0
    for folder in cfg.work_dir.iterdir():
        if heartbeat:
            heartbeat()
        if folder.is_symlink():
            continue
        if folder.is_file():
            other += folder.stat().st_size
        elif re.fullmatch(r'[0-9a-f]{12}', folder.name):
            sizes[folder.name] = _size(folder)
        else:
            other += _size(folder)
    sizes['other'] = other
    with database.connect(cfg) as con:
        con.begin()
        now = con.now()
        owners = dict((r[0], r[1] or '') for r in con.execute('SELECT id,owner_id FROM jobs'))
        prior = {r['job_id']:r for r in con.execute('SELECT * FROM guard_space')}
        for key, size in sizes.items():
            owner = owners.get(key, '')
            if key not in prior:
                con.execute('INSERT INTO guard_space VALUES(?,?,?,?,?)', (key, owner, size, 0, 0))
            elif prior[key]['expires'] <= now and (prior[key]['stored'] != size or prior[key]['reserved']
                                                  or prior[key]['owner_id'] != owner):
                con.execute('UPDATE guard_space SET stored=?,owner_id=?,reserved=0,expires=0 WHERE job_id=?',
                            (size, owner, key))
        for key in prior.keys() - sizes.keys():
            if prior[key]['expires'] <= now:
                con.execute('DELETE FROM guard_space WHERE job_id=?', (key,))


@contextmanager
def download_budget(cfg, folder, requested=None):
    from .limits import _active
    active = _active.get()
    requested = requested if requested is not None else cfg.max_pdf_bytes
    if not active:
        # Standalone local CLI has no service database or parallel web jobs.
        with storage_lock(cfg):
            used = sum(p.stat().st_size for p in cfg.work_dir.rglob('*') if not p.is_symlink() and p.is_file())
            available = min(cfg.max_work_bytes-used, shutil.disk_usage(cfg.work_dir).free - (64 << 20))
            if available <= 0 and requested:
                raise ResourceLimit('PDF 보관 공간 한도에 도달했습니다.', code='work_storage_full')
            yield min(requested, available)
        return
    owner, key = active[1], folder.name
    if not re.fullmatch(r'[0-9a-f]{12}', key) or folder.parent != cfg.work_dir or folder.is_symlink():
        raise ResourceLimit('작업 폴더 확인 실패', code='storage_error')
    with storage_lock(cfg):
        check_storage_lock()
        with database.connect(cfg) as con:
            cold = not con.execute("SELECT 1 FROM guard_space WHERE job_id='other'").fetchone()
        if cold:
            _reconcile(cfg)
        with database.connect(cfg) as con:
            con.begin()
            now = con.now()
            row = con.execute('SELECT owner_id,expires FROM guard_space WHERE job_id=?', (key,)).fetchone()
            if row and (row[0] != owner or row[1] > now):
                raise ResourceLimit('파일을 처리 중입니다.')
            used, mine, held = con.execute("""SELECT COALESCE(SUM(stored+reserved),0),
                COALESCE(SUM(CASE WHEN owner_id=? THEN stored+reserved ELSE 0 END),0),
                COALESCE(SUM(reserved),0) FROM guard_space""", (owner,)).fetchone()
            available = int(min(requested, cfg.max_work_bytes-used, cfg.max_owner_bytes-mine,
                                shutil.disk_usage(cfg.work_dir).free - (64 << 20) - held))
            if available < 0 or (not available and requested):
                raise ResourceLimit('작업 파일 보관 공간 한도에 도달했습니다.', code='work_storage_full')
            expiry = now + cfg.download_seconds + 120
            if not row:
                con.execute('INSERT INTO guard_space VALUES(?,?,?,?,?)', (key, owner, 0, available, expiry))
            else:
                con.execute('UPDATE guard_space SET reserved=?, expires=? WHERE job_id=?', (available, expiry, key))
    try:
        yield available
    finally:
        with storage_lock(cfg):
            with database.connect(cfg) as con:
                con.begin()
                con.execute('UPDATE guard_space SET stored=?,reserved=0,expires=0 WHERE job_id=? AND expires=?',
                            (_size(folder), key, expiry))


def cleanup_files(cfg, heartbeat=None):
    from .store import retained
    with storage_lock(cfg):
        with database.connect(cfg) as con:
            now = con.now()
            rows = {r['id']:dict(r) for r in con.execute(
                'SELECT id,status,updated_at,summary FROM jobs')}
            protected = {r[0] for r in con.execute("SELECT job_id FROM guard_reviews WHERE state IN ('running','pending')")}
        removed = 0
        for directory in cfg.work_dir.iterdir():
            if heartbeat:
                heartbeat()
            key = directory.name
            if not re.fullmatch(r'[0-9a-f]{12}', key) or directory.is_symlink() or not directory.is_dir() or key in protected:
                continue
            row = rows.get(key)
            if row and (row['status'] in ('pending','running') or retained(row, now)):
                continue
            if not row and directory.stat().st_mtime > now-cfg.pdf_retention:
                continue
            # Recheck under the same writer fence as promotion and review admission.
            with database.connect(cfg) as con:
                con.begin()
                item = con.execute('SELECT status,updated_at,summary FROM jobs WHERE id=?', (key,)).fetchone()
                if item and (item['status'] in ('pending','running') or retained(dict(item), now)):
                    continue
                if con.execute("SELECT 1 FROM guard_reviews WHERE state IN ('running','pending') AND job_id=?", (key,)).fetchone():
                    continue
                if item:
                    summary = json.loads(item['summary'] or '{}')
                    summary['pdf_expired'] = True
                    con.execute('UPDATE jobs SET summary=? WHERE id=?', (json.dumps(summary), key))
            shutil.rmtree(directory)
            removed += 1
            if removed >= 100:
                break
        _reconcile(cfg, heartbeat)


def remove_partial_files(cfg, job_id):
    if re.fullmatch(r'[0-9a-f]{12}', job_id):
        directory = cfg.work_dir / job_id
        if not directory.is_symlink():
            for path in directory.glob('*.part'):
                path.unlink(missing_ok=True)


def write_judgment(cfg, job_dir, data):
    """Retain the exact DRF text outside the database for dry-run continuation."""
    if len(data) > cfg.max_law_text_bytes:
        raise ResourceLimit('판례 전문이 허용 크기를 넘었습니다.')
    with download_budget(cfg, job_dir, len(data)) as available:
        if len(data) > available:
            raise ResourceLimit('판례 전문을 보관할 공간이 부족합니다.', code='work_storage_full')
        path = job_dir / 'judgment.txt'
        partial = path.with_suffix('.txt.part')
        try:
            partial.write_bytes(data)
            check_storage_lock()
            partial.replace(path)
        finally:
            partial.unlink(missing_ok=True)


def write_manifest(cfg, job_dir, data):
    encoded = json.dumps(data, ensure_ascii=False, indent=2).encode('utf-8')
    if len(encoded) > cfg.max_manifest_bytes:
        raise ResourceLimit('작업 결과 보관 크기 한도를 초과했습니다.')
    path = job_dir / 'manifest.json'
    old_size = path.stat().st_size if path.is_file() else 0
    required = max(0, len(encoded)-old_size)
    with download_budget(cfg, job_dir, required) as available:
        if available < required:
            raise ResourceLimit('작업 파일 보관 공간 한도를 초과했습니다.', code='work_storage_full')
        check_storage_lock()
        path.write_bytes(encoded)

"""Shared, bounded service counters. Never store addresses, credentials or URLs."""
from contextlib import contextmanager
from contextvars import ContextVar
from collections import Counter
import hashlib
import hmac
import math
import ipaddress
from email.utils import parsedate_to_datetime
import threading
import time

from . import database, store

# Per identity, service total, window in seconds. Service limits also apply to admins.
RULES = {
    'network': (40, 400, 600), 'login': (10, 200, 600), 'callback': (10, 200, 600),
    'continue': (10, 90, 60), 'submit': (5, 60, 60), 'status': (30, 600, 60), 'download': (5, 60, 60),
    'compare': (5, 40, 60), 'apply': (3, 30, 60),
    'history': (10, 100, 60), 'admin': (30, 90, 60), 'account': (60, 600, 60),
    'transfer': (256 << 20, 2 << 30, 600),
    'pages': (1500, 12000, 86400), 'ocr': (2000, 16000, 86400),
    'edits': (2000, 16000, 86400),
}
MAX_KEYS = 18000
TABLES = ('guard_counts', 'guard_reviews', 'guard_space')
SPACE = '''CREATE TABLE IF NOT EXISTS guard_space (
 job_id VARCHAR(64) PRIMARY KEY, owner_id VARCHAR(80) NOT NULL, stored BIGINT NOT NULL,
 reserved BIGINT NOT NULL, expires DOUBLE NOT NULL)'''
COUNTS = """CREATE TABLE IF NOT EXISTS guard_counts (
 id VARCHAR(100) PRIMARY KEY, amount BIGINT NOT NULL, expires DOUBLE NOT NULL)"""
REVIEWS = """CREATE TABLE IF NOT EXISTS guard_reviews (
 job_id VARCHAR(64) PRIMARY KEY, owner_id VARCHAR(80) NOT NULL, auth_id VARCHAR(64) NOT NULL,
 state VARCHAR(16) NOT NULL, kind VARCHAR(16) NOT NULL, created DOUBLE NOT NULL,
 expires DOUBLE NOT NULL, holder VARCHAR(64) NOT NULL, payload MEDIUMTEXT NOT NULL)"""


def install(cfg):
    """Add operational tables only after verifying the existing installation."""
    with database.connect(cfg) as con:
        for table, ddl, indexes in (
            ('guard_space', SPACE, ('owner_id',)),
            ('guard_counts', COUNTS, ('expires',)),
            ('guard_reviews', REVIEWS, ('expires', 'state,created', 'owner_id,state')),
        ):
            if con.mysql:
                if con.execute("SELECT 1 FROM information_schema.TABLES WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=?",
                               (table,)).fetchone():
                    continue
                keys = ''.join(f', INDEX ({cols})' for cols in indexes)
                con.execute(ddl[:-1] + keys + ') ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin')
            else:
                con.execute(ddl)
                for n, cols in enumerate(indexes):
                    con.execute(f'CREATE INDEX IF NOT EXISTS {table}_{n} ON {table}({cols})')


class Busy(store.ResourceLimit):
    pass


def _change(con, key, now, delta, ttl, limit=None, shared=False):
    row = con.execute('SELECT amount,expires FROM guard_counts WHERE id=?', (key,)).fetchone()
    active = row and row[1] > now
    amount = max(0, (row[0] if active else 0) + delta)
    expires = row[1] if active else now + ttl
    if limit is not None and amount > limit:
        error = Busy if shared else store.ResourceLimit
        raise error('서버 처리량 한도에 도달했습니다.' if shared else '사용자 요청 한도에 도달했습니다.',
                    math.ceil(expires-now), code='usage_limit')
    if row:
        con.execute('UPDATE guard_counts SET amount=?,expires=? WHERE id=?', (amount, expires, key))
    else:
        if con.execute('SELECT COUNT(*) FROM guard_counts').fetchone()[0] >= MAX_KEYS:
            raise Busy('요청 집계 공간이 가득 찼습니다.')
        con.execute('INSERT INTO guard_counts VALUES(?,?,?)', (key, amount, expires))
    return expires


def _key(cfg, group, identity):
    return group + '-' + hmac.new(cfg.secret_key.encode(), identity.encode(), hashlib.sha256).hexdigest()


def debit(con, cfg, group, actor, cost=1):
    maximum, total, ttl = RULES[group]
    now = con.now()
    receipt = []
    for key, cap, shared in [(group, total, True), (_key(cfg, group, actor), maximum, False)]:
        receipt.append((key, _change(con, key, now, cost, ttl, cap, shared)))
    return receipt


def limit(cfg, group, actor, cost=1):
    with database.connect(cfg, timeout=2) as con:
        con.begin()
        return debit(con, cfg, group, actor, cost)


def cleanup(con, now):
    con.bounded_delete('guard_counts', 'expires<=?', (now,), 2000)
    con.bounded_delete('guard_reviews', "expires<=? AND state<>'running'", (now,), 100)


def network_actor(peer, forwarded, trusted):
    """Only accept a proxy chain anchored in explicit operator-approved networks."""
    if not trusted or not peer or not forwarded or len(forwarded) > 1024:
        return ''
    try:
        address = ipaddress.ip_address(peer)
        if not any(address in net for net in trusted):
            return ''
        for item in reversed(forwarded.split(',')):
            if not any(address in net for net in trusted):
                break
            address = ipaddress.ip_address(item.strip())
        if address.version == 6:
            return str(ipaddress.ip_network(f'{address}/64', strict=False))
        return str(address)
    except ValueError:
        return ''


class LocalGate:
    """Shed load before database work and batch non-sensitive metrics."""
    def __init__(self):
        self.lock = threading.Lock()
        self.pending = Counter()
        self.second = self.last = 0
        self.hits = Counter()

    def accept(self, signed):
        now = int(time.monotonic())
        with self.lock:
            if self.second != now:
                self.second = now
                self.hits.clear()
            self.hits[signed] += 1
            return self.hits[signed] <= 40

    def record(self, cfg, group, status, force=False):
        now = int(time.monotonic())
        with self.lock:
            if group:
                self.pending[group + '.all'] += 1
                if status in (401,403,404):
                    self.pending[group + '.denied'] += 1
                if status == 429 or status >= 500:
                    self.pending[group + ('.429' if status == 429 else '.5xx')] += 1
            if not force and now - self.last < 15:
                return
            self.last = now
            items, self.pending = self.pending, Counter()
        if not items:
            return
        try:
            with database.connect(cfg, timeout=1) as con:
                con.begin()
                for name, count in items.items():
                    metric(con, name, count)
        except (database.DatabaseUnavailable, store.ResourceLimit):
            pass  # Monitoring must never prevent a response.


def metric(con, label, amount=1):
    now = con.now()
    hour = int(now // 3600)
    _change(con, f'm.{hour}.{label}', now, amount, 25*3600)


def snapshot(cfg):
    with database.connect(cfg) as con:
        now = con.now()
        stats = Counter()
        for row in con.execute("SELECT id,amount FROM guard_counts WHERE id LIKE 'm.%'"):
            _, hour, key = row[0].split('.', 2)
            if int(hour) >= int(now // 3600)-23:
                stats[key] += row[1]
        jobs = con.execute('SELECT COUNT(*) FROM jobs').fetchone()[0]
        queue, oldest = con.execute("SELECT COUNT(*),MIN(created_at) FROM jobs WHERE status IN ('pending','running')").fetchone()
        reviews = con.execute("SELECT COUNT(*) FROM guard_reviews WHERE state IN ('pending','running')").fetchone()[0]
        usage = {r[0]: r[1] for r in con.execute(
            "SELECT id,amount FROM guard_counts WHERE id IN ('pages','ocr','edits','transfer','disk') AND expires>?", (now,))}
        usage['disk'] = int(con.execute('SELECT COALESCE(SUM(stored),0) FROM guard_space').fetchone()[0])
    labels = {'login':'로그인', 'callback':'인증 완료', 'status':'상태 조회', 'submit':'작업 접수', 'continue':'후속 처리',
              'compare':'쪽 비교', 'apply':'편집 적용', 'download':'파일 다운로드', 'history':'이력 관리',
              'admin':'관리자', 'account':'일반 화면', 'other':'기타'}
    return dict(jobs=jobs, capacity=cfg.max_job_records, queue=queue,
                age=max(0, int(now-oldest)) if oldest else 0, reviews=reviews,
                rows=[(label, stats[key+'.all'], stats[key+'.denied'], stats[key+'.429'], stats[key+'.5xx'])
                      for key, label in labels.items()], usage=usage, upstream=stats['upstream'],
                seconds=stats['review_seconds'], completed=stats['review_count'], disk_limit=cfg.max_work_bytes)


# The isolated task owns reservations. Charge before network/CPU work.
_active = ContextVar('resource_account', default=None)


@contextmanager
def account(cfg, owner):
    reservations = {}
    token = _active.set((cfg, owner, reservations))
    try:
        yield
    finally:
        _active.reset(token)
        if any(left for left, _ in reservations.values()):
            with database.connect(cfg) as con:
                con.begin()
                for left, receipt in reservations.values():
                    for key, expiry in receipt:
                        # A new window must never receive credit for an older reservation.
                        con.execute('UPDATE guard_counts SET amount=amount-? WHERE id=? AND expires=? AND amount>=?',
                                    (left, key, expiry, left))


def reserve(**costs):
    active = _active.get()
    if not active:
        return
    cfg, owner, reservations = active
    with database.connect(cfg) as con:
        con.begin()
        receipts = {group: [amount, debit(con, cfg, group, owner, amount)]
                    for group, amount in costs.items() if amount}
    reservations.update(receipts)


def charge(group):
    active = _active.get()
    if not active:
        return
    cfg, owner, reservations = active
    if group in reservations and reservations[group][0]:
        reservations[group][0] -= 1
    else:
        limit(cfg, group, owner)


def cooldown(service, retry=None):
    """Check or extend a shared pause. Never replay an uncertain edit."""
    active = _active.get()
    if not active:
        return
    cfg = active[0]
    with database.connect(cfg) as con:
        key = 'pause-' + service
        if retry is not None:
            con.begin()
            now = con.now()
            try:
                delay = int(retry)
            except (TypeError, ValueError):
                try:
                    delay = math.ceil(parsedate_to_datetime(str(retry)).timestamp()-now)
                except (TypeError, ValueError, OverflowError, OSError):
                    delay = 60
            _change(con, key, now, 1, max(5, min(delay, 3600)))
            until = now + max(5, min(delay, 3600))
            con.execute('UPDATE guard_counts SET expires=? WHERE id=? AND expires<?', (until, key, until))
            metric(con, 'upstream')
        elif con.execute('SELECT 1 FROM guard_counts WHERE id=? AND expires>?', (key, con.now())).fetchone():
            raise Busy('외부 서비스의 요청 제한 대기 중입니다.', code='upstream_limit')

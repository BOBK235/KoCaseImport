"""Operator commands; never exposed as web routes."""
import argparse
import json
import os
import sqlite3
import sys
import tarfile

from cryptography.fernet import InvalidToken

from .config import settings
from . import auth, database, migration, persistence


def check_law(direct=False, case_number=None):
    """Run the same read-only lookup as the web worker. Print only allowlisted diagnostics."""
    from .errors import PHASES, PublicJobError, describe_failure
    from .scourt import PREC_PAGE, SupremeCourtClient
    from .utils import parse_case

    step = 'law_config'

    def progress(name):
        nonlocal step
        step = name
        print(PHASES[name], flush=True)

    def report(exc):
        failure = describe_failure({'stage': step, 'code': exc.code, **exc.context})
        print(f"[{failure['code']}] {failure['stage']} · {failure['title']}", flush=True)
        for detail in failure['details']:
            print(detail)
        print(failure['action'])

    client = SupremeCourtClient(settings, on_step=progress)
    example = PREC_PAGE + '228541'
    try:
        if case_number is not None:
            try:
                number, _, court = parse_case(case_number, 'law-text')
            except ValueError:
                print('[invalid_case] 사건번호와 법원명을 확인하세요.')
                return 1
            meta, _ = client.judgment(number, court=court)
            print(f"[ok] {meta.court.removeprefix('대한민국 ')} {number} 목록·본문 및 사건 일치 확인 완료")
            return 0
        if direct:
            client.judgment('2021도3451', example)
            print('[detail_ok] 대법원 2021도3451 본문 및 사건 일치 확인 완료 · 목록은 점검하지 않았습니다.')
            return 0
        try:
            client.judgment('2021도3451')
        except PublicJobError as exc:
            if not step.startswith('law_list_') or exc.code != 'law_required':
                raise
            report(exc)
            # The official example has a known ID. It is never substituted in a web job.
            print('목록 조회 실패 · 예시 판례 일련번호 228541로 본문을 별도 점검합니다.', flush=True)
            client.judgment('2021도3451', example)
            print('[detail_ok] 본문 직접 조회만 성공했습니다. 국가법령정보센터 판례 주소를 지정하세요.')
            return 1
    except PublicJobError as exc:
        report(exc)
        return 1
    except Exception:
        # Never log raw exception text, request URLs, credentials or court data.
        print(f"[unexpected] {PHASES[step]} 중 진단을 마치지 못했습니다.")
        return 1
    finally:
        client.s.close()
    print('[ok] 대법원 2021도3451 목록·본문 및 사건 일치 확인 완료')
    return 0


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    init = sub.add_parser('init')
    init.add_argument('--for-import', action='store_true')
    init.add_argument('--resume', action='store_true', help='데이터가 없는 초기화 실패 DB만 이어서 초기화')
    sub.add_parser('import').add_argument('archive')
    sub.add_parser('check')
    sub.add_parser('security-setup', help='기존 DB 설정을 확인하고 없는 보안 테이블만 추가')
    sub.add_parser('diagnose')
    law_check = sub.add_parser('law-check', help='법제처 판례 목록과 본문을 읽기 전용으로 확인')
    check_mode = law_check.add_mutually_exclusive_group()
    check_mode.add_argument('--direct', action='store_true', help='예시 판례 일련번호로 본문만 확인')
    check_mode.add_argument('--case', help='예시 대신 지정한 사건을 조회합니다. 예시 입력은 서울고등법원2018나2004862')
    for command in ('revoke-auth', 'rotate-auth-keys'):
        p = sub.add_parser(command)
        p.add_argument('--confirm', action='store_true', required=True)
        p.add_argument('--restored-backup', action='store_true')
    args = parser.parse_args()
    if args.command == 'law-check':
        return check_law(direct=args.direct, case_number=args.case)
    try:
        auth.validate_config()
        if settings.db_backend != 'mariadb':
            raise RuntimeError('이 명령은 영속 MariaDB 구성에서 실행하세요.')
        if args.command == 'init':
            persistence.initialize(settings, ready=not args.for_import, resume=args.resume)
            print('비공개 DB 초기화 완료. '+('이전 파일을 import한 뒤 시작하세요.' if args.for_import else '이전 사용량 보호를 위해 24시간 후 새 요청을 접수합니다.'))
        elif args.command == 'diagnose':
            print(json.dumps(persistence.diagnose(settings), ensure_ascii=False, indent=2))
        elif args.command == 'import':
            migration.import_snapshot(settings, args.archive)
            print('DB·파일 이전 완료. 기존 세션 만료 시각과 사용량을 유지했습니다.')
        elif args.command in {'revoke-auth', 'rotate-auth-keys'}:
            migration.revoke_auth(settings, rotate=args.command == 'rotate-auth-keys', restored=args.restored_backup)
            print('기존 인증을 무효화했습니다. 다시 로그인해야 합니다.')
        else:
            persistence.verify_ready(settings)
            if args.command == 'security-setup':
                from .limits import install
                install(settings)
                print('사용량·공간·교정 테이블 준비 완료')
            with database.connect(settings) as con:
                cipher = con.execute("SHOW SESSION STATUS LIKE 'Ssl_cipher'").fetchone()
                print('DB TLS 연결', '사용' if cipher and cipher[1] else '미사용',
                      '인증서 검증', '활성' if settings.db_ssl_ca else '미설정')
                counts = {t: con.execute(f'SELECT COUNT(*) FROM {t}').fetchone()[0] for t in migration.TABLES}
                used = con.execute('SELECT used_bytes,max_bytes FROM storage_budget WHERE id=1').fetchone()
                print('DB·키·영속 폴더 확인 완료:', counts, 'logical_bytes=', tuple(used))
        return 0
    except (RuntimeError, ValueError, OSError, KeyError, TypeError, InvalidToken,
            tarfile.TarError, sqlite3.Error, database.pymysql.MySQLError) as e:
        # Driver errors may contain SQL and credentials. Never print their text.
        code = getattr(e, 'code', None)
        if isinstance(e, database.pymysql.MySQLError):
            code = e.args[0] if e.args and isinstance(e.args[0], int) else None
        text = str(e) if isinstance(e, RuntimeError) else '저장소 작업에 실패했습니다. 설정과 이전 파일을 확인하세요.'
        print(text + (f' [DB 코드: {code}]' if code else ''), file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())

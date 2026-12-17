from __future__ import annotations

import hashlib
import re
from pathlib import Path
from urllib.parse import quote, urlparse, parse_qs, urlsplit

from .courts import CONSTITUTIONAL, SUPREME, canonical_court

CASE_RE = re.compile(r"^(?P<year>[0-9]{2}|[0-9]{4})\s*(?P<type>헌[가나다라마바사아]|헌마|헌바|헌사|헌아)\s*(?P<num>[0-9]+)(?P<etc>등)?$")


def normalize_case_number(value: str) -> str:
    value = re.sub(r"[\s\-]", "", value.strip())
    m = CASE_RE.match(value)
    if not m:
        raise ValueError("헌법재판소 사건번호 형식이 아닙니다. 예: 97헌가12, 2016헌나1, 2024헌마123등")
    year = m.group("year")
    # Historical eventNo values keep two digits; retain modern-year shorthand.
    if len(year) == 4 and year.startswith('19'):
        year = year[2:]
    elif len(year) == 2 and int(year) < 80:
        year = '20' + year
    return f"{year}{m.group('type')}{m.group('num')}{m.group('etc') or ''}"


# Keep the old constitutional-court parser strict, including its year convention.
SUPREME_TYPE = (
    r'(?:준재|재)?(?:다카|다|도|두|후카|후|므|마|모|그|스|추|수|우|오|무|부|초기|초재|초|아|'
    r'카기|카확|카담|카명|카허|쿠|주|인모|전도|감도|치도|보도|어모|흐|으|누|사|허가|민상|형상|행상|민재|형재)'
)
SUPREME_NUMBER = re.compile(rf'(?P<year>[0-9]{{2}}|(?:19|20)[0-9]{{2}})(?P<kind>{SUPREME_TYPE})(?P<num>[0-9]{{1,10}})')


LOWER_TYPE = (
    r'(?:준재|재)?(?:가합|가단|가소|나|머|차전|차|구합|구단|누|고합|고단|고정|고약|노|'
    r'감고|감노|전고|전노|보호|치고|치노|드합|드단|르|느합|느단|브|즈합|즈단|'
    r'카합|카단|카기|카확|카담|카명|카허|카정|카경|카구|카조|카불|카임|타경|타채|타기|'
    r'라|로|허|초기|초재|초보|초적|초기타|아|회합|회단|간회합|간회단|하합|하단|하면|개회|책)'
)
LOWER_NUMBER = re.compile(rf'(?P<year>[0-9]{{2}}|(?:19|20)[0-9]{{2}})(?P<kind>{LOWER_TYPE})(?P<num>[0-9]{{1,10}})')


def court_scope(case):
    """None means a shared case code. Check the court on each returned row."""
    if CASE_RE.fullmatch(case):
        return CONSTITUTIONAL
    if LOWER_NUMBER.fullmatch(case):
        if not SUPREME_NUMBER.fullmatch(case) or re.match(r'20[0-9]{2}누', case):
            return 'lower'
        return None
    if SUPREME_NUMBER.fullmatch(case):
        return SUPREME
    raise ValueError('지원하지 않는 사건번호입니다.')


def court_matches(case, court):
    scope = court_scope(case)
    if scope in (SUPREME, CONSTITUTIONAL):
        return court == scope
    return bool(court and court != CONSTITUTIONAL and (scope is None or court != SUPREME))


def parse_case(value: str, source: str = 'auto', court: str = '') -> tuple[str, str, str]:
    """Normalize the number and an optional court without dropping a user restriction."""
    if source not in ('auto', 'ccourt', 'scourt', 'law-text') or len(value) > 40:
        raise ValueError('지원하지 않는 조회 방식 또는 사건번호입니다.')
    value = re.sub(r'[\s-]', '', value)
    # A court may also be entered directly before the docket.
    prefix = re.match(r'[^0-9]*', value)[0]
    selected = canonical_court(court)
    entered = canonical_court(prefix)
    if (court.strip() and not selected) or (prefix and not entered) or (selected and entered and selected != entered):
        raise ValueError('법원명이 올바르지 않거나 서로 다릅니다.')
    court = selected or entered
    value = value[len(prefix):]
    if CASE_RE.fullmatch(value):
        if source == 'scourt' or court not in ('', CONSTITUTIONAL):
            raise ValueError('헌법재판소 사건번호입니다.')
        return normalize_case_number(value), 'law-text' if source == 'law-text' else 'ccourt', CONSTITUTIONAL
    match = SUPREME_NUMBER.fullmatch(value) or LOWER_NUMBER.fullmatch(value)
    if not match or source == 'ccourt':
        raise ValueError('사건번호와 원문 선택을 확인해 주세요.')
    year, kind, number = match.groups()
    if year.startswith('19') and len(year) == 4:
        year = year[2:]
    elif len(year) == 2 and int(year) < 48:
        year = '20' + year
    case = year + kind + number
    if court and not court_matches(case, court):
        raise ValueError('법원과 사건번호가 일치하지 않습니다.')
    scope = court_scope(case)
    if source == 'scourt' and (scope == 'lower' or court not in ('', SUPREME)):
        raise ValueError('대법원 PDF 조회에 사용할 수 없는 법원 또는 사건번호입니다.')
    if source == 'auto':
        source = 'law-text' if scope == 'lower' or court not in ('', SUPREME) else 'scourt'
    return case, source, court or (SUPREME if scope == SUPREME else '')


def import_case(value: str, source: str = 'auto') -> tuple[str, str]:
    return parse_case(value, source)[:2]


def sanitize_filename(value: str, max_len: int = 180) -> str:
    value = re.sub(r"[\x00-\x1f\x7f]", "", value)
    value = re.sub(r"[\\/:*?\"<>|#\[\]{}]", " ", value)
    value = re.sub(r"\s+", " ", value).strip(" ._")
    if not value:
        value = "헌법재판소 결정문"
    return value[:max_len].rstrip()


def sha1_file(path: Path) -> str:
    h = hashlib.sha1()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def wiki_page_url(api_url: str, title: str) -> str:
    origin = urlparse(api_url)
    return f"{origin.scheme}://{origin.netloc}/wiki/{quote(title.replace(' ', '_'), safe=':/')}"


def resolve_job_pdf(work_dir: Path, job_id: str, filename: str) -> Path | None:
    """Only accept a regular PDF directly inside this job's own directory."""
    if (not filename or Path(filename).name != filename
            or Path(filename).suffix.lower() != '.pdf'
            or not job_id or Path(job_id).name != job_id or job_id in {'.', '..'}):
        return None
    return _job_file(work_dir, job_id, filename)


def resolve_job_text(work_dir: Path, job_id: str) -> Path | None:
    if not job_id or Path(job_id).name != job_id or job_id in {'.', '..'}:
        return None
    return _job_file(work_dir, job_id, 'judgment.txt')


def _job_file(work_dir, job_id, filename):
    try:
        root = work_dir.resolve()
        directory = root / job_id
        path = directory / filename
        if directory.parent != root or path.resolve() != path or not path.is_file():
            return None
        return path
    except (OSError, ValueError, RuntimeError):
        return None


def is_official_ccourt_url(url: str) -> bool:
    if not isinstance(url, str) or not 0 < len(url) <= 4096 or re.search(r'[\x00-\x20\x7f\\#]', url):
        return False
    try:
        p = urlsplit(url)
        if (p.scheme != 'https' or p.port not in (None, 443) or p.username is not None
                or p.password is not None or p.fragment):
            return False
        if p.hostname == 'isearch.ccourt.go.kr' and p.path in ('/downloadEX.do','/download.do'):
            args = parse_qs(p.query, keep_blank_values=True, strict_parsing=True, max_num_fields=1)
            token = args.get('filePath', [''])[0]
            return bool(token and not re.search(r'[\x00-\x1f\x7f\\]|(?:^|/)\.\.(?:/|$)', token))
        return (p.hostname in {'ccourt.go.kr', 'www.ccourt.go.kr', 'isearch.ccourt.go.kr'}
                and not p.query and bool(re.fullmatch(r'/(?:[\w-]+/)*[\w.-]+\.pdf', p.path, re.I)))
    except (ValueError, UnicodeError):
        return False


def clean_extracted_text(text: str) -> str:
    text = text.replace("\x00", "").replace("\r\n", "\n").replace("\r", "\n")
    lines = [line.rstrip() for line in text.splitlines()]
    return "\n".join(lines).strip()


def text_is_usable(text: str, min_chars: int = 80) -> bool:
    s = re.sub(r"\s+", "", text or "")
    if len(s) < min_chars:
        return False
    printable = sum(ch.isprintable() for ch in s) / max(len(s), 1)
    semantic = sum(
        ("가" <= ch <= "힣") or ch.isascii() and ch.isalnum()
        for ch in s
    ) / max(len(s), 1)
    return printable > 0.95 and semantic > 0.55


def pdf_wikitext(text: str) -> str:
    # Keep literal PDF characters from introducing wiki markup in a new transcription.
    escapes = str.maketrans({c: f'&#{ord(c)};' for c in "&<>[]{}|'~"})
    lines = []
    for line in text.split('\n'):
        value = line.translate(escapes)
        if line.startswith(('*', '#', ':', ';', '=', '----', '__')):
            value = f'&#{ord(line[0])};' + value[1:]
        lines.append(value)
    return '\n'.join(lines)

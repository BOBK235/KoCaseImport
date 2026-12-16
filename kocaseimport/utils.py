from __future__ import annotations

import hashlib
import re
from pathlib import Path
from urllib.parse import quote, urlparse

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


def import_case(value: str, source: str = 'auto') -> tuple[str, str]:
    """Return a canonical docket and the requested publication route."""
    if source not in ('auto', 'ccourt', 'scourt', 'law-text') or len(value) > 40:
        raise ValueError('지원하지 않는 조회 방식 또는 사건번호입니다.')
    value = re.sub(r'[\s-]', '', value)
    if source == 'ccourt' or (source == 'auto' and CASE_RE.fullmatch(value)):
        return normalize_case_number(value), 'ccourt'
    match = SUPREME_NUMBER.fullmatch(value.removeprefix('대법원'))
    if not match:
        raise ValueError('사건번호와 원문 선택을 확인해 주세요. 예: 97헌가12, 2023다240299, 2021도3451')
    year, kind, number = match.groups()
    if year.startswith('19') and len(year) == 4:
        year = year[2:]
    elif len(year) == 2 and int(year) < 48:
        year = '20' + year
    return year + kind + number, 'scourt' if source == 'auto' else source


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
    host = (urlparse(url).hostname or "").lower()
    return host == "ccourt.go.kr" or host.endswith(".ccourt.go.kr")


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

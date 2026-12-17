"""Bind official Constitutional Court sources to a docket before publication."""
import re
from urllib.parse import parse_qs, urlsplit

from .errors import PublicJobError
from .local_ocr import first_page_header
from .utils import is_official_ccourt_url, normalize_case_number

DOC = re.compile(r'[0-9]{1,20}_010[235]00')
BASE = 'https://isearch.ccourt.go.kr/view.do?idx=00&docId='
NUMBER = re.compile(r'(?<![0-9])(?:[0-9]{4}|[0-9]{2})헌[가나다라마바사아][0-9]+(?![0-9])')


def _document(url):
    try:
        p = urlsplit(url)
        if p.scheme == 'https' and p.netloc == 'isearch.ccourt.go.kr' and p.path == '/view.do':
            value, = parse_qs(p.query, max_num_fields=5)['docId']
            if DOC.fullmatch(value):
                return value
    except (ValueError, KeyError, TypeError):
        pass
    return ''


def _token(url):
    if is_official_ccourt_url(url):
        p = urlsplit(url)
        if p.hostname == 'isearch.ccourt.go.kr' and p.path == '/downloadEX.do':
            return parse_qs(p.query)['filePath'][0]
    return ''


def _docket(path, cfg):
    try:
        first = re.sub(r'\s+', '', first_page_header(path, cfg))
    except PublicJobError:
        return set()
    heading = re.match(r'^(?:[-–]?[0-9]+[-–]?)?헌법재판소(?:제[0-9]+지정재판부|전원재판부)?(?:결정|판결)(?:사건)?', first)
    if not heading:
        return set()
    section = re.split(r'청구인|피청구인|신청인|당해사건|주문|이유|결정일|선고일', first[heading.end():][:400], 1)[0]
    if not NUMBER.match(section):
        return set()
    return {normalize_case_number(m[0]) for m in NUMBER.finditer(section)}


def verify(meta, path, cfg, *, manual=False, cached=False):
    """Only the verified iSearch result or the PDF title block can attest a case."""
    requested = normalize_case_number(meta.case_number).removesuffix('등')
    doc = _document(meta.source_page_url)
    direct = is_official_ccourt_url(meta.pdf_url)
    linked = bool(not manual and direct and doc and doc == meta.doc_id and _token(meta.pdf_url)
                  and (not cached or meta.raw.get('verified_link') is True))
    if not linked and _token(meta.pdf_url):
        from .ccourt import CCourtClient, CCourtError
        client = CCourtClient()
        try:
            for candidate in client.pdf_candidates(meta.case_number):
                if (_token(candidate.pdf_url) == _token(meta.pdf_url) and candidate.doc_id
                        and candidate.doc_id == _document(candidate.source_page_url)):
                    doc = meta.doc_id = candidate.doc_id
                    meta.raw['source_edition'] = candidate.raw['source_edition']
                    linked = True
                    break
        except CCourtError:
            pass
        finally:
            client.s.close()
    numbers = _docket(path, cfg)
    if numbers and requested not in numbers:
        raise PublicJobError(code='case_mismatch')
    # A cached manual source must still pass the title-page check.
    verified = direct and (linked or requested in numbers)
    meta.raw['verified_link'] = linked
    if doc:
        meta.source_page_url = BASE + doc
    elif direct and not urlsplit(meta.pdf_url).query:
        meta.source_page_url = meta.pdf_url
    else:
        meta.source_page_url = ''
    return bool(verified and meta.source_page_url)

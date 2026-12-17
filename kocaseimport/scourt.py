"""Supreme Court public judgments and the optional national law text service."""
from __future__ import annotations

from datetime import date
from html import unescape
import re
import time
from urllib.parse import parse_qs, urljoin, urlsplit

from bs4 import BeautifulSoup
import requests

from . import limits
from .ccourt import CCourtClient, OfficialPDFClient
from .courts import (CONSTITUTIONAL, PREC_PAGE, SUPREME, canonical_court, document_url,
                     law_document_id)
from .errors import PublicJobError
from .law_api import decode_response
from .local_ocr import first_page_header
from .models import CaseMetadata
from .utils import (LOWER_NUMBER, SUPREME_NUMBER, clean_extracted_text, court_matches,
                    court_scope, import_case)

COURT = '대한민국 대법원'
NEWS = 'https://www.scourt.go.kr/portal/news/'
DETAIL = NEWS + 'NewsViewAction.work?gubun=4&seqnum='
LAW = 'https://www.law.go.kr/DRF/'
PDF_PATH = re.compile(r'/sjudge/[0-9]+_[0-9]+\.pdf', re.I)
NEWS_PATHS = {'/portal/news/NewsViewAction.work', '/supreme/news/NewsViewAction2.work'}
MAX_LOOKUP = 4 * 1024 * 1024
DOCKET_TOKEN = re.compile(r'(?<![0-9])' + SUPREME_NUMBER.pattern + r'(?![0-9])')


class LawChoices(PublicJobError):
    """Multiple verified list rows. A web job waits for an explicit choice."""

    def __init__(self, choices):
        super().__init__(code='case_ambiguous')
        self.choices = choices


def official_source(url):
    """Reconstruct only supported static file and gubun=4 detail links."""
    try:
        if len(url) > 4096 or re.search(r'[\x00-\x20\\\x7f]', url):
            return ''
        u = urlsplit(url)
        if u.scheme != 'https' or u.netloc.lower() not in {
                'scourt.go.kr', 'www.scourt.go.kr', 'sc.scourt.go.kr'}:
            return ''
        if PDF_PATH.fullmatch(u.path) and not u.query:
            return 'https://www.scourt.go.kr' + u.path
        if u.path in NEWS_PATHS:
            query = parse_qs(u.query, max_num_fields=20)
            ids = query.get('seqnum', [])
            if query.get('gubun') == ['4'] and len(ids) == 1 and re.fullmatch('[0-9]{1,10}', ids[0]):
                return DETAIL + ids[0]
    except ValueError:
        pass
    return ''


def _date(value):
    clean = re.sub(r'\s+', '', str(value))
    match = re.fullmatch(r'(\d{4})[.\-/]?(\d{1,2})[.\-/]?(\d{1,2})\.?', clean)
    if match:
        try:
            return date(*map(int, match.groups())).isoformat()
        except ValueError:
            pass
    return ''


def _members(value):
    """Parse complete docket tokens, including numbers abbreviated after commas."""
    previous = ''
    for part in re.split(r'[,/·ㆍ․‧，、+]', re.sub(r'\s+', '', value)):
        part = re.sub(r'(?:등|\((?:병합|본소|반소|본안|재심)\))+$', '', part)
        if previous and re.fullmatch(r'[0-9]{1,10}', part):
            part = previous + part
        match = SUPREME_NUMBER.fullmatch(part) or LOWER_NUMBER.fullmatch(part)
        if match:
            previous = match['year'] + match['kind']
            yield import_case(part, 'law-text')[0]
        else:
            previous = ''


def verify_judgment(meta, path, cfg):
    try:
        first = first_page_header(path, cfg)
    except PublicJobError as err:
        if err.code not in {'ocr_local_timeout', 'ocr_local_failed'}:
            raise
        raise PublicJobError(code='scourt_unreadable') from None
    compact = re.sub(r'\s+', '', first)
    heading = re.match(r'^(?:[-–]?[0-9]+[-–]?)?대법원(?:제[0-9]+부|전원합의체)?(판결|결정|명령)사건', compact)
    if not heading:
        raise PublicJobError(code='scourt_unreadable')
    docket = compact[heading.end():]
    number = SUPREME_NUMBER.match(docket)
    if not number:
        raise PublicJobError(code='scourt_unreadable')
    # Only the docket field counts. Lower court references and citations never qualify.
    end = re.search(r'원고|피고|원심|신청인|청구인|상고인|항고인|변호인|주문|판결선고', docket)
    field = docket[:end.start()] if end else docket[:160]
    numbers = {import_case(match[0], 'scourt')[0] for match in DOCKET_TOKEN.finditer(field)}
    joined = re.match(r'([0-9가-힣]+(?:[,·ㆍ․‧][0-9]+)+)', field)
    if joined:
        numbers.update(_members(joined[0]))
    if meta.case_number not in numbers:
        raise PublicJobError(code='case_mismatch')
    kind = heading[1]
    meta.raw['source_edition'] = '대법원 ' + kind + '문'
    # The first docket line is public case information. Never copy party lines.
    line = re.search(r'사\s*건\s*' + r'[ \t]*'.join(map(re.escape, number[0])) + r'[ \t]+([^\r\n]+)', first)
    if line and not re.search(r'상고인|피고인|소송대리인|원고[,，]|원심판결', line[1]):
        meta.case_name = ' '.join(line[1].split())[:100]
    when = re.search(r'(?:판결선고|결정일자|결정일)(\d{4}\.\d{1,2}\.\d{1,2}\.)', compact)
    if when:
        meta.decision_date = _date(when[1])


def _attachment(soup, case):
    matches = set()
    for anchor in soup.select('a[href]'):
        url = official_source(urljoin(NEWS, anchor['href']))
        if not url or not PDF_PATH.fullmatch(urlsplit(url).path):
            continue
        label = re.sub(r'\s+', '', anchor.get_text(' ', strip=True))
        if re.search(r'요약|요지|보도자료|공보|설명자료|참고자료', label):
            continue
        tokens = DOCKET_TOKEN.finditer(label)
        if any(import_case(t[0], 'scourt')[0] == case for t in tokens):
            matches.add(url)
    if len(matches) > 1:
        raise PublicJobError(code='scourt_ambiguous')
    return next(iter(matches), '')


class SupremeCourtClient(OfficialPDFClient):
    def __init__(self, cfg, on_step=None):
        self.cfg = cfg
        self.on_step = on_step or (lambda name: None)
        self.s = requests.Session()
        self.s.headers.update({'User-Agent': cfg.user_agent, 'Accept-Language': 'ko-KR,ko;q=0.9'})

    @staticmethod
    def _official(url):
        return url.startswith('https://www.scourt.go.kr/sjudge/') and official_source(url) == url

    def _fetch(self, url, params=None):
        # Redirects must not carry the API credential to a different origin.
        try:
            service = 'law' if url.startswith(LAW) else 'scourt'
            limits.cooldown(service)
            deadline = time.monotonic() + 30
            with self.s.get(url, params=params, timeout=(8, 20), stream=True,
                            allow_redirects=False) as response:
                if response.status_code == 429:
                    limits.cooldown(service, response.headers.get('Retry-After','60'))
                    raise limits.Busy('외부 요청 제한', code='upstream_limit')
                if response.status_code != 200:
                    raise PublicJobError(code='lookup_http', http_status=response.status_code)
                data = bytearray()
                for chunk in response.iter_content(65536):
                    if time.monotonic() > deadline:
                        raise PublicJobError(code='lookup_timeout')
                    if len(data) + len(chunk) > MAX_LOOKUP:
                        raise PublicJobError(code='resource_limit')
                    data.extend(chunk)
                return bytes(data)
        except requests.Timeout:
            raise PublicJobError(code='lookup_timeout') from None
        except requests.exceptions.SSLError:
            raise PublicJobError(code='lookup_tls') from None
        except requests.RequestException:
            raise PublicJobError(code='lookup_connection') from None

    def _news(self, url, params=None):
        data = self._fetch(url, params)
        try:
            html = data.decode('utf-8-sig')
        except UnicodeDecodeError:
            html = data.decode('cp949', errors='replace')
        soup = BeautifulSoup(html, 'html.parser')
        if not soup.select_one('table') or re.search(r'web firewall|비정상적인 접근|접근이 차단', html, re.I):
            raise PublicJobError(code='scourt_board')
        return soup

    def _find_pdf(self, case):
        listing = self._news(NEWS + 'NewsListAction.work',
                             {'gubun': '4', 'type': '5', 'pageIndex': 1,
                              'searchOption': '', 'searchWord': case})
        details = []
        for anchor in listing.select('table a[href]'):
            title = anchor.get_text(' ', strip=True)
            if re.search(r'요약본|중요판결 요지|판례공보', title):
                continue
            url = official_source(urljoin(NEWS, anchor['href']))
            if url.startswith(DETAIL) and url not in details:
                details.append(url)
        if not details and not re.search('없습니다|없음|0건|0 건', listing.get_text(' ', strip=True)):
            raise PublicJobError(code='scourt_board')
        candidates = {}
        for url in details[:5]:
            pdf = _attachment(self._news(url), case)
            if pdf:
                candidates[pdf] = url
        if len(candidates) > 1:
            raise PublicJobError(code='scourt_ambiguous')
        if not candidates:
            raise PublicJobError(code='scourt_missing')
        return next(iter(candidates.items()))

    def pdf_candidates(self, case_number, pdf_url_override=''):
        if pdf_url_override:
            source = official_source(pdf_url_override)
            if not source:
                raise PublicJobError(code='scourt_address')
            pdf = _attachment(self._news(source), case_number) if source.startswith(DETAIL) else source
            if not pdf:
                raise PublicJobError(code='scourt_missing')
        else:
            pdf, source = self._find_pdf(case_number)
        yield CaseMetadata(case_number, court=COURT, source_page_url=source, pdf_url=pdf,
                           raw={'source_edition': '대법원 판례속보'})

    def _law(self, method, root, **params):
        phase = 'law_list' if root.endswith('Search') else 'law_detail'
        target = 'detc' if root.startswith('Detc') else 'prec'
        first_error = None
        for fmt in ('JSON', 'XML'):
            self.on_step(phase + '_' + fmt.lower())
            try:
                data = self._fetch(LAW + method, {'OC': self.cfg.law_oc, 'target': target,
                                                 'type': fmt, **params})
                return decode_response(data, root)
            except PublicJobError as exc:
                # Retry only an unreadable JSON format, never a rejection or identity mismatch.
                if fmt == 'JSON' and exc.code in {'law_malformed', 'law_shape'}:
                    first_error = exc.code
                    continue
                if first_error:
                    exc.context['causes'] = [{'code': first_error}]
                raise

    @staticmethod
    def _exact(item, case, court=''):
        if not isinstance(item, dict):
            return False
        if court_scope(case) == CONSTITUTIONAL:
            return (court in ('', CONSTITUTIONAL)
                    and CCourtClient._same_case(str(item.get('사건번호', '')), case))
        name = canonical_court(item.get('법원명'))
        if not court_matches(case, name) or (court and name != court):
            return False
        # Both PrecSearch and PrecService can omit the court type code.
        code = item.get('법원종류코드')
        expected = '400201' if name == SUPREME else '400202'
        if code is not None and str(code).strip() not in ('', expected):
            return False
        return case in _members(str(item.get('사건번호', '')))

    @staticmethod
    def _document_id(item, constitutional=False):
        keys = ('헌재결정례일련번호',) if constitutional else ('판례정보일련번호', '판례일련번호')
        values = {str(item[key]).strip() for key in keys if key in item}
        if len(values) != 1 or not re.fullmatch(r'[0-9]{1,15}', next(iter(values))):
            raise PublicJobError(code='law_id')
        return values.pop()

    def _find_document(self, case, court):
        scope = court_scope(case)
        constitutional = scope == CONSTITUTIONAL
        params = dict(nb=case.removesuffix('등'), display=100, page=1)
        if not constitutional:
            if court == SUPREME or scope == SUPREME:
                params['org'] = '400201'
            elif court or scope == 'lower':
                params['org'] = '400202'
        root = 'DetcSearch' if constitutional else 'PrecSearch'
        result = self._law('lawSearch.do', root, **params)
        count = str(result.get('totalCnt', '')).strip()
        # Normally match aliases locally. Filter on the server only for oversized lists.
        if (court and court not in (SUPREME, CONSTITUTIONAL)
                and re.fullmatch(r'[0-9]{1,9}', count) and int(count) > 100):
            result = self._law('lawSearch.do', root, curt=court, **params)
        rows = result.get('detc' if constitutional else 'prec')
        if rows is None or rows == '':
            rows = []
        if isinstance(rows, dict):
            rows = [rows]
        if not isinstance(rows, list) or any(not isinstance(r, dict) or not r.get('사건번호')
                                             or (not constitutional and not r.get('법원명')) for r in rows):
            raise PublicJobError(code='law_fields')
        total = str(result.get('totalCnt', len(rows))).strip()
        if not re.fullmatch(r'[0-9]{1,9}', total) or int(total) != len(rows) or len(rows) > 100:
            raise PublicJobError(code='law_count')
        if not rows:
            raise PublicJobError(code='law_missing')
        matches = {}
        for row in rows:
            # An unknown name must not turn two possible courts into one auto-selection.
            if (not court and scope in ('lower', None) and not canonical_court(row.get('법원명'))
                    and case in _members(str(row['사건번호']))):
                raise PublicJobError(code='law_fields')
            if not self._exact(row, case, court):
                continue
            doc_id = self._document_id(row, constitutional)
            match = dict(id=doc_id, court=CONSTITUTIONAL if constitutional else canonical_court(row['법원명']),
                         date=_date(row.get('종국일자' if constitutional else '선고일자')),
                         name=' '.join(str(row.get('사건명') or '').split())[:120])
            if doc_id in matches and matches[doc_id] != match:
                raise PublicJobError(code='law_id')
            matches[doc_id] = match
        if not matches:
            raise PublicJobError(code='law_no_match')
        if len(matches) > 1:
            raise LawChoices(list(matches.values()))
        return next(iter(matches.values()))

    def judgment(self, case, source_url='', *, court='', decision_date=''):
        if not self.cfg.law_oc:
            raise PublicJobError(code='law_config')
        constitutional = court_scope(case) == CONSTITUTIONAL
        if source_url:
            doc_id = law_document_id(source_url, constitutional)
            if not doc_id:
                raise PublicJobError(code='law_address')
        else:
            selected = self._find_document(case, court)
            doc_id, court, decision_date = selected['id'], selected['court'], selected['date']
        root = 'DetcService' if constitutional else 'PrecService'
        item = self._law('lawService.do', root, ID=doc_id)
        date = _date(item.get('종국일자' if constitutional else '선고일자'))
        if (self._document_id(item, constitutional) != doc_id or not self._exact(item, case, court)
                or (decision_date and date != decision_date)):
            raise PublicJobError(code='case_mismatch')
        court = CONSTITUTIONAL if constitutional else canonical_court(item['법원명'])
        raw = item.get('전문' if constitutional else '판례내용')
        if not isinstance(raw, str) or not raw.strip():
            raise PublicJobError(code='law_incomplete')
        # Preserve literal angle brackets in citations. Decode only known line markup.
        text = clean_extracted_text(unescape(re.sub(r'<br\s*/?>|</?p\s*>', '\n', raw, flags=re.I)))
        order = re.search(r'[【〖\[]\s*주\s*문\s*[】〗\]]|(?:^|\n)\s*주\s*문\s*\n', text)
        if not order or not text[order.end():].strip():
            raise PublicJobError(code='law_incomplete')
        if len(text.encode()) > self.cfg.max_law_text_bytes:
            raise PublicJobError(code='resource_limit')
        edition = '국가법령정보센터 헌재결정례 전문' if constitutional else '국가법령정보센터 판례 전문'
        metadata = CaseMetadata(case, case_name=str(item.get('사건명') or '').strip()[:180],
                                decision_date=date, court='대한민국 ' + court,
                                result='결정' if constitutional else str(item.get('판결유형') or '')[:30],
                                source_page_url=document_url(court, doc_id), doc_id=doc_id,
                                raw={'source_edition': edition})
        return metadata, text

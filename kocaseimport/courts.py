"""Canonical court names used for matching, titles and source links."""
import re

SUPREME = '대법원'
CONSTITUTIONAL = '헌법재판소'
PREC_PAGE = 'https://www.law.go.kr/LSW/precInfoP.do?precSeq='
DETC_PAGE = 'https://www.law.go.kr/LSW/detcInfoP.do?detcSeq='

# Do not build a wiki title from unchecked API strings. Preserve distinct branches.
_NAMES = {name: name for name in (SUPREME, CONSTITUTIONAL, '특허법원')}
for _title, _short, _places in (
    ('고등법원', '고법', '서울 수원 대전 대구 부산 광주'),
    ('지방법원', '지법', '서울 서울중앙 서울동부 서울남부 서울북부 서울서부 의정부 인천 수원 춘천 대전 청주 대구 부산 울산 창원 광주 전주 제주'),
    ('가정법원', '가법', '서울 인천 수원 대전 대구 부산 울산 광주'),
    ('행정법원', '행법', '서울'),
    ('회생법원', '회생법원', '서울 수원 부산 대전 대구 광주'),
):
    for _place in _places.split():
        _NAMES[_place + _title] = _NAMES[_place + _short] = _place + _title

COURT_NAMES = sorted(set(_NAMES.values()))
_BRANCH = re.compile(r'(.+?(?:지방법원|지법|가정법원|가법))([가-힣]{1,8}지원)')
_CIRCUIT = re.compile(r'(.+?(?:고등법원|고법))\(([가-힣]{2,5})\)')


def canonical_court(value):
    if not isinstance(value, str) or len(value) > 45:
        return ''
    value = re.sub(r'\s+', '', value).removeprefix('대한민국')
    if value in _NAMES:
        return _NAMES[value]
    branch = _BRANCH.fullmatch(value)
    if branch and branch[1] in _NAMES:
        return f'{_NAMES[branch[1]]} {branch[2]}'
    circuit = _CIRCUIT.fullmatch(value)
    if circuit and circuit[1] in _NAMES:
        return f'{_NAMES[circuit[1]]}({circuit[2]})'
    return ''


def court_category(court):
    for kind in ('고등법원', '지방법원', '가정법원', '행정법원', '회생법원', '특허법원'):
        if kind in court:
            return kind
    return court


def document_url(court, doc_id):
    if not re.fullmatch(r'[0-9]{1,15}', str(doc_id)):
        return ''
    return (DETC_PAGE if court == CONSTITUTIONAL else PREC_PAGE) + str(doc_id)


def law_document_id(url, constitutional=False):
    """Only return a numeric key. Never request the submitted URL."""
    kind = 'detc' if constitutional else 'prec'
    match = re.fullmatch(
        rf'https://(?:www\.)?law\.go\.kr/(?:LSW/)?{kind}InfoP\.do\?{kind}Seq=([0-9]{{1,15}})(?:#[^\s]*)?',
        url,
    )
    return match[1] if match else ''

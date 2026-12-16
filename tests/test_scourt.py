"""Public Supreme Court PDF discovery, identity checks, and law text selection."""
from dataclasses import replace
import json
from unittest.mock import Mock

import pytest

from kocaseimport import scourt
from kocaseimport.config import settings
from kocaseimport.errors import PublicJobError
from kocaseimport.utils import import_case

PDF = 'https://www.scourt.go.kr/sjudge/1753346201891_173641.pdf'
CASE = '2023다240299'


def test_case_and_official_sources():
    assert import_case('대법원 2023 다 240299') == (CASE, 'scourt')
    assert import_case('1995다1234') == ('95다1234', 'scourt')
    assert import_case('2021도3451', 'law-text') == ('2021도3451', 'law-text')
    assert import_case('97헌가12') == ('97헌가12', 'ccourt')
    for case, source in [('2023가단12', 'scourt'), (CASE, 'ccourt'), ('2016헌나1', 'law-text')]:
        with pytest.raises(ValueError):
            import_case(case, source)
    assert scourt.official_source(PDF + '#page=1') == PDF
    for value in [PDF.replace('.kr/', '.kr.invalid/'), PDF.replace('www.', 'x@www.'),
                  PDF + '?download=1', PDF.replace('/sjudge/', '/other/'), 'https://scourt.go.kr:8443/sjudge/1_2.pdf']:
        assert not scourt.official_source(value)


def test_search_rejects_summary_and_checks_first_page(monkeypatch):
    client = scourt.SupremeCourtClient(settings)
    listing = '<table><tr><td><a href="NewsViewAction.work?gubun=4&amp;seqnum=10563">판결</a></td></tr></table>'
    detail = f'''<table><tr><td><a href="/sjudge/1_2.pdf">{CASE} 판례공보 요약본.pdf</a>
        <a href="/sjudge/3_4.pdf">{CASE}0 판결문.pdf</a>
        <a href="{PDF}">{CASE} 판결(전합)(비실명).pdf</a></td></tr></table>'''
    client._fetch = Mock(side_effect=[listing.encode(), detail.encode()])
    meta = next(client.pdf_candidates(CASE))
    assert client._fetch.call_args_list[0].args[1]['searchWord'] == CASE
    assert meta.pdf_url == PDF and meta.source_page_url.endswith('seqnum=10563')
    read = Mock(return_value='- 1 -\n대 법 원\n판 결\n사 건 2023다240299 배당이의 소\n원 심 판 결 2021나64385\n판 결 선 고 2025. 7. 24.')
    monkeypatch.setattr(scourt, 'first_page_header', read)
    scourt.verify_judgment(meta, 'file', settings)
    assert meta.decision_date == '2025-07-24' and meta.case_name == '배당이의 소'
    for header in ['판례공보 요약본 2023다240299', '대법원 판결 사건 2023다2402990 원심판결 2023다240299',
                   '서울지방법원 판결 사건 2023다240299']:
        read.return_value = header
        with pytest.raises(PublicJobError):
            scourt.verify_judgment(meta, 'file', settings)


def test_law_exact_court_docket_and_verified_full_text():
    cfg = replace(settings, law_oc='private-demo')
    client = scourt.SupremeCourtClient(cfg)
    client._fetch = Mock(return_value=json.dumps({'result': '사용자 정보 검증에 실패하였습니다.'}))
    with pytest.raises(PublicJobError) as error:
        client.judgment(CASE)
    assert error.value.code == 'law_auth'
    row = {'법원명': '대법원', '사건번호': '2023다240298, 240299', '판례일련번호': '123'}
    detail = {'법원명': '대법원', '사건번호': CASE, '판례정보일련번호': 123,
              '선고일자': '20250724', '판결요지': '요약', '판례내용': '【주 문】<br/>주문 내용<br/>【이 유】<br/>이유 내용'}
    result = {'PrecSearch': {'prec': [{**row, '법원명': '서울고등법원', '판례일련번호': '555'}, row]}}
    for bad, expected in [({}, ''), ({'법원명': '서울고등법원'}, 'case_mismatch'),
                          ({'판례정보일련번호': 999}, 'case_mismatch'), ({'판례내용': ''}, 'law_incomplete')]:
        client._fetch = Mock(side_effect=[json.dumps(result), json.dumps({'PrecService': {**detail, **bad}})])
        if expected:
            with pytest.raises(PublicJobError) as error:
                client.judgment(CASE)
            assert error.value.code == expected
            continue
        meta, text = client.judgment(CASE)
        assert meta.decision_date == '2025-07-24'
        assert '요약' not in text and '\n주문 내용' in text
        assert 'private-demo' not in repr(meta)
        assert client._fetch.call_args_list[0].args[1]['org'] == '400201'
        assert client._fetch.call_args_list[0].args[1]['nb'] == CASE
        assert client._fetch.call_args.args[1]['ID'] == '123'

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
    assert import_case('2016헌나1', 'law-text') == ('2016헌나1', 'law-text')
    assert import_case('서울고법 2018나2004862') == ('2018나2004862', 'law-text')
    assert import_case('2019가합501367') == ('2019가합501367', 'law-text')
    for case, source in [('2023가단12', 'scourt'), (CASE, 'ccourt'), ('2016헌나1', 'scourt')]:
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
                          ({'법원종류코드': 400202}, 'case_mismatch'),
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


def test_law_list_blank_court_code_and_conflicting_results():
    client = scourt.SupremeCourtClient(replace(settings, law_oc='private-demo'))
    case = '2021도3451'
    row = {'판례일련번호': '228541', '사건번호': case, '법원명': '대법원', '법원종류코드': ''}
    detail = {'판례정보일련번호': 228541, '사건번호': case, '법원명': '대법원',
              '법원종류코드': 400201, '판례내용': '【주 문】<br/>검증용 본문'}
    listing = json.dumps({'PrecSearch': {'totalCnt': '1', 'prec': [row]}})
    client._fetch = Mock(side_effect=[listing, json.dumps({'PrecService': detail})])
    meta, _ = client.judgment(case)
    assert meta.doc_id == '228541' and client._fetch.call_args.args[1]['ID'] == '228541'
    for rows, code in [
        ([], 'law_missing'),
        ([{**row, '법원명': '서울고등법원'}], 'law_no_match'),
        ([{**row, '법원종류코드': '400202'}], 'law_no_match'),
        ([{**row, '사건번호': '2021도34510'}], 'law_no_match'),
        ([row, {**row, '판례일련번호': '123'}], 'case_ambiguous'),
    ]:
        client._fetch = Mock(return_value=json.dumps({'PrecSearch': {'totalCnt': len(rows), 'prec': rows}}))
        with pytest.raises(PublicJobError) as error:
            client.judgment(case)
        assert error.value.code == code and client._fetch.call_count == 1


def test_law_retries_only_unreadable_format_and_validates_xml():
    steps = []
    client = scourt.SupremeCourtClient(replace(settings, law_oc='private-demo'), on_step=steps.append)
    listing = '''<PrecSearch><totalCnt>1</totalCnt><prec id="1"><법원명>대법원</법원명>
        <사건번호>2021도3451</사건번호><판례일련번호>228541</판례일련번호></prec></PrecSearch>'''
    body = '''<PrecService><판례정보일련번호>228541</판례정보일련번호><법원명>대법원</법원명>
        <사건번호>2021도3451</사건번호><판례내용><![CDATA[【주 문】<br/>테스트]]></판례내용></PrecService>'''
    client._fetch = Mock(side_effect=[b'{"PrecSearch":', listing.encode('cp949'), b'{}', body.encode()])
    meta, text = client.judgment('2021도3451')
    assert meta.doc_id == '228541' and text == '【주 문】\n테스트'
    assert steps == ['law_list_json', 'law_list_xml', 'law_detail_json', 'law_detail_xml']
    assert [call.args[1]['type'] for call in client._fetch.call_args_list] == ['JSON', 'XML', 'JSON', 'XML']
    client._fetch = Mock(side_effect=[listing, body.replace('228541', '228542')])
    with pytest.raises(PublicJobError) as error:
        client.judgment('2021도3451')
    assert error.value.code == 'case_mismatch' and client._fetch.call_count == 2


def test_law_check_never_prints_secrets_or_retries_denials(monkeypatch, capsys):
    from kocaseimport import manage
    monkeypatch.setattr(manage, 'settings', replace(settings, law_oc='private-demo'))
    for raw, code in [
        ('<html>private-demo</html>', 'law_html'),
        ('<html>Web Firewall private-demo</html>', 'law_blocked'),
        ('<Response><msg>사용자 정보 검증에 실패하였습니다. private-demo</msg></Response>', 'law_auth'),
        ('<!DOCTYPE test><PrecSearch/>', 'law_unsafe_xml'),
        ('{"Law":"일치하는 판례가 없습니다."}', 'law_missing'),
        ('{"PrecSearch":{"totalCnt":1}}', 'law_count'),
    ]:
        fetch = Mock(return_value=raw.encode())
        monkeypatch.setattr(scourt.SupremeCourtClient, '_fetch', fetch)
        assert manage.check_law() == 1
        result = capsys.readouterr()
        assert '[' + code + ']' in result.out and '판례 목록 조회' in result.out
        assert 'private-demo' not in result.out + result.err and fetch.call_count == 1


def test_law_check_separates_required_input_and_direct_auth(monkeypatch, capsys):
    from kocaseimport import manage
    monkeypatch.setattr(manage, 'settings', replace(settings, law_oc='private-demo'))
    missing = {'result': '필수입력요소 검증에 실패하였습니다.',
               'msg': '필수 입력값이 존재하지 않습니다. 요청 URL을 확인해 주세요.'}
    denied = {'result': '사용자 정보 검증에 실패하였습니다.', 'msg': 'private-demo'}
    fetch = Mock(side_effect=[json.dumps(missing), json.dumps(denied)])
    monkeypatch.setattr(scourt.SupremeCourtClient, '_fetch', fetch)
    assert manage.check_law() == 1
    out = capsys.readouterr().out
    assert '[law_required]' in out and '[law_auth]' in out and 'private-demo' not in out
    assert fetch.call_count == 2
    assert fetch.call_args_list[0].args[1]['nb'] == '2021도3451'
    assert fetch.call_args_list[1].args[1]['ID'] == '228541'


def test_law_direct_lookup_only_accepts_exact_case_and_official_id():
    client = scourt.SupremeCourtClient(replace(settings, law_oc='private-demo'))
    url = scourt.PREC_PAGE + '228541'
    detail = {'법원명': '대법원', '사건번호': '2021도3451', '판례정보일련번호': 228541,
              '판례내용': '【주 문】<br/>시험용 문구'}
    client._fetch = Mock(return_value=json.dumps({'PrecService': detail}))
    for bad in (url.replace('.kr/', '.kr.example.org/'), url + '&precSeq=99',
                url + '&OC=private-demo', url.replace('https:', 'http:'), PDF):
        with pytest.raises(PublicJobError) as err:
            client.judgment('2021도3451', bad)
        assert err.value.code == 'law_address'
    client._fetch.assert_not_called()
    meta, _ = client.judgment('2021도3451', url)
    assert meta.doc_id == '228541' and meta.source_page_url == url
    assert client._fetch.call_args.args[0] == scourt.LAW + 'lawService.do'
    assert client._fetch.call_args.args[1]['ID'] == '228541'
    for case, address in [('2021도3452', url), ('2021도3451', scourt.PREC_PAGE + '228542')]:
        with pytest.raises(PublicJobError) as err:
            client.judgment(case, address)
        assert err.value.code == 'case_mismatch'

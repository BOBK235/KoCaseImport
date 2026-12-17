"""Regression checks for the new service boundaries. No external edits."""
from dataclasses import replace
import json
import re
from unittest.mock import Mock

import pytest

from test_auth_web import env, login, csrf, enqueue, enable_publication, BASE
from test_persistence import mysql_env
from kocaseimport import (app, auth, ccourt, database, limits, pdf_identity, pipeline,
                          resources, reviews, store, worker)
from kocaseimport.errors import PublicJobError
from kocaseimport.models import CaseMetadata


def test_short_limits_are_shared_and_rejections_are_cheap(env, monkeypatch):
    web, _, cfg = env
    a, b = web.test_client(), web.test_client()
    login(a, 'alice')
    login(b, 'alice')
    monkeypatch.setitem(limits.RULES, 'submit', (1, 2, 60))
    enqueue(a)
    with monkeypatch.context() as patch:
        check = Mock(side_effect=AssertionError('throttle before token lookup'))
        patch.setattr(auth, 'access_token', check)
        r = b.post('/jobs', data={'csrf': csrf(b), 'case_number':'2016헌나1'}, base_url=BASE)
        assert r.status_code == 429 and 0 < int(r.headers['Retry-After']) <= 60
    with database.connect(cfg) as con:
        assert con.execute("SELECT amount FROM guard_counts WHERE id='submit'").fetchone()[0] == 1
    limits.limit(cfg, 'submit', 'user:202')
    with pytest.raises(limits.Busy):
        limits.limit(cfg, 'submit', 'user:303')


def test_pdf_manual_identity_and_merged_dockets(env, monkeypatch, tmp_path):
    _, _, cfg = env
    for url in ('http://ccourt.go.kr/example.pdf','https://another.ccourt.go.kr/file.pdf',
                'https://www.ccourt.go.kr:8080/a.pdf', 'https://isearch.ccourt.go.kr/view.do'):
        assert not ccourt.CCourtClient._official(url)
    meta = CaseMetadata('97헌가12', pdf_url='https://www.ccourt.go.kr/test.pdf')
    monkeypatch.setattr(pdf_identity, 'first_page_header', lambda *_:'')
    assert not pdf_identity.verify(meta, tmp_path, cfg, manual=True)
    monkeypatch.setattr(pdf_identity, 'first_page_header', lambda *_:'헌법재판소 결정 사건 97헌가121 청구인 97헌가12')
    with pytest.raises(PublicJobError, match='case_mismatch'):
        pdf_identity.verify(meta, tmp_path, cfg, manual=True, cached=True)
    monkeypatch.setattr(pdf_identity, 'first_page_header', lambda *_:'헌법재판소 결정 사건 97헌가2, 97헌가12(병합) 청구인')
    assert pdf_identity.verify(meta, tmp_path, cfg, manual=True)


def test_reservations_storage_and_upstream_pause(env):
    web, _, cfg = env
    user = web.test_client()
    login(user, 'alice')
    job = enqueue(user)
    folder = cfg.work_dir / job
    folder.mkdir()
    cfg = replace(cfg, max_owner_bytes=12)
    with limits.account(cfg, '101'):
        limits.reserve(pages=5, edits=5)
        limits.charge('pages')
        with resources.download_budget(cfg, folder) as available:
            assert available == 12
            with resources.storage_lock(cfg, blocking=False):
                (folder/'test.pdf').write_bytes(b'x'*12)
        with pytest.raises(store.ResourceLimit):
            with resources.download_budget(cfg, folder):
                pass
        limits.cooldown('wiki','90')
    with database.connect(cfg) as con:
        assert con.execute("SELECT amount FROM guard_counts WHERE id='pages'").fetchone()[0] == 1
        assert con.execute("SELECT amount FROM guard_counts WHERE id='edits'").fetchone()[0] == 0
    with limits.account(cfg,'202'):
        with pytest.raises(limits.Busy):
            limits.cooldown('wiki')


@pytest.mark.parametrize('fixture,changed', [('env',True),('mysql_env',False)])
def test_draft_confirmation_is_owner_and_revision_bound(fixture, changed, request, monkeypatch):
    web, _, cfg = request.getfixturevalue(fixture)
    cfg = replace(cfg, live_edits=True, law_oc='local')
    enable_publication(cfg, monkeypatch)
    monkeypatch.setattr(worker, 'settings', cfg)
    a, b = web.test_client(), web.test_client()
    login(a, 'alice')
    login(b, 'bob')
    source = pipeline.document_url('대법원','228541')
    meta = CaseMetadata('2021도3451', court='대한민국 대법원', doc_id='228541', source_page_url=source,
                        raw={'source_edition':'국가법령정보센터 판례 전문'})
    wiki = Mock()
    revision = {'revid':55,'slots':{'main':{'contentmodel':'wikitext',
                 'content':f'사람이 교정한 판\n<!-- 원문: {source} -->\n'}}}
    wiki.get.return_value = {'query':{'pages':[{'revisions':[revision]}]}}
    monkeypatch.setattr(pipeline.SupremeCourtClient,'judgment',Mock(return_value=(meta,'【주문】새 본문')))
    for module in (pipeline, reviews):
        monkeypatch.setattr(module,'MediaWikiClient',Mock(return_value=wiki))
    job = enqueue(a, case_number='2021도3451',source='law-text',live='1')
    assert store.acquire_worker('test')
    worker.run_job(store.claim_next_job('test'))
    assert store.get_job(job)['status'] == 'confirm'
    wiki.edit_page.assert_not_called()
    url = '/jobs/'+job
    preview = a.get(url,base_url=BASE)
    assert '사람이 교정한 판' in preview.text and '새 본문' in preview.text
    token = re.search(r'name="review" value="([^"]+)"', preview.text)[1]
    form = dict(action='draft', review=token)
    assert b.post(url+'/page-review',data={**form,'csrf':csrf(b)},base_url=BASE).status_code == 404
    assert a.post(url+'/page-review',data={**form,'csrf':csrf(a)},base_url=BASE).status_code == 302
    if changed:
        revision['revid'] += 1
    reviews.run(cfg, reviews.claim(cfg,'test'))
    if changed:
        wiki.edit_page.assert_not_called()
        assert store.get_job(job)['status']=='failed'
    else:
        assert wiki.edit_page.call_args.kwargs['baserevid']==55
        assert store.get_job(job)['status']=='done'
    assert store.quota_status('101')['publish'] == 1

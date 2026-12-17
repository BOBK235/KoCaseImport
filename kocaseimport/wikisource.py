from __future__ import annotations

import json
import re
from html import escape
from typing import Any

from .config import settings
from .courts import CONSTITUTIONAL, SUPREME, canonical_court, court_category, document_url
from .errors import PublicJobError
from .mediawiki import MediaWikiClient, MediaWikiError
from .models import CaseMetadata
from .utils import pdf_wikitext


class WikisourceBuilder:
    def __init__(self, client: MediaWikiClient) -> None:
        self.client = client

    def _index_config(self) -> dict[str, Any]:
        text = self.client.get_page_source("MediaWiki:Proofreadpage index data config.json")
        try:
            return json.loads(text) if text else {}
        except json.JSONDecodeError:
            return {}

    def create_index(self, meta: CaseMetadata, filename: str, page_count: int) -> str:
        title = f"색인:{filename}"
        if self.client.page_exists(title) and not settings.overwrite:
            return title
        config = self._index_config()
        fields: dict[str, str] = {}
        for key, spec in config.items():
            semantic = str(spec.get("data", "")).lower()
            if semantic == "title" or key.lower() == "title":
                fields[key] = meta.case_number
            elif semantic == "author" or key.lower() == "author":
                fields[key] = meta.court
            elif semantic == "year" or key.lower() == "year":
                fields[key] = (meta.decision_date[:4] if meta.decision_date else "")
            elif semantic == "pagelist" or key.lower() in {"pages", "pagelist"}:
                fields[key] = "<pagelist />"
            elif semantic == "progress" or key.lower() == "progress":
                fields[key] = str(spec.get("default", ""))
            elif key.lower() == "source":
                fields[key] = "pdf"
            else:
                fields[key] = str(spec.get("default", ""))
        if not fields:
            fields = {
                "Title": meta.case_number,
                "Author": meta.court,
                "Year": meta.decision_date[:4] if meta.decision_date else "",
                "Source": "pdf",
                "Pages": "<pagelist />",
                "Progress": "",
            }
        payload = json.dumps({"fields": fields, "categories": []}, ensure_ascii=False)
        self.client.edit_page(
            title, payload,
            f"{meta.court} 판례 색인 자동 생성 (KoCaseImport)",
            contentformat="application/json",
            createonly=not settings.overwrite,
        )
        return title

    @staticmethod
    def serialize_page(body: str, username: str) -> str:
        # ProofreadPage's text/x-wiki serialization. Level 1 = Not proofread.
        return (
            f'<noinclude><pagequality level="1" user="{escape(username, quote=True)}" /><div class="pagetext">\n\n\n'
            f'</noinclude>{body}<noinclude>\n\n\n</div></noinclude>'
        )

    def create_pages(self, filename: str, texts: list[tuple[str, str]], logger=lambda s: None) -> list[str]:
        username = self.client.user_name()
        titles = []
        for i, (text, source) in enumerate(texts, start=1):
            title = f"페이지:{filename}/{i}"
            titles.append(title)
            if source == 'existing-page':
                continue
            serialized = self.serialize_page(text, username)
            try:
                self.client.edit_page(
                    title, serialized,
                    f"초기 전사 자동 생성 ({source}; KoCaseImport) — 교정 안 됨",
                    createonly=True,
                )
            except MediaWikiError as error:
                if error.code != 'articleexists':
                    raise
                logger(f"{i}/{len(texts)}: 다른 편집자가 만든 페이지 유지")
                continue
            logger(f"{i}/{len(texts)}: 페이지 생성")
        return titles

    @staticmethod
    def work_title(case_number, court=''):
        if court and court not in (SUPREME, CONSTITUTIONAL):
            return f'초안:{court} {case_number}'
        return f'초안:{case_number}'

    def create_main(self, meta: CaseMetadata, filename: str, page_count: int) -> str:
        body = f'<pages index="{escape(filename, quote=True)}" from="1" to="{page_count}" />'
        return self._publish_draft(meta, body)

    def create_text_draft(self, meta: CaseMetadata, body: str) -> str:
        text = pdf_wikitext(body)
        # Preserve line breaks, including section headings such as 【주 문】.
        text = text.replace('\n', '<br />\n')
        return self._publish_draft(meta, text, show_source=True)

    def _publish_draft(self, meta, body, *, show_source=False):
        court = canonical_court(meta.court)
        if not court:
            raise PublicJobError(code='case_mismatch')
        title = self.work_title(meta.case_number, court)
        lower = court not in (SUPREME, CONSTITUTIONAL)
        if lower and (not show_source or not meta.doc_id or meta.source_page_url != document_url(court, meta.doc_id)):
            raise PublicJobError(code='case_mismatch')
        link = f'[{meta.source_page_url} 국가법령정보센터 원문]' if show_source else ''

        def value(text):
            text = escape(' '.join(str(text).split()), quote=True)
            for char in '|{}[]':
                text = text.replace(char, f'&#{ord(char)};')
            return text

        year = meta.decision_date[:4] if re.match(r'^\d{4}-\d{2}-\d{2}$', meta.decision_date) else ''
        is_order = '결정' in meta.result or '결정문' in meta.raw.get('source_edition', '')
        action = '자 결정' if court != CONSTITUTIONAL and is_order else '선고'
        description = f'{meta.decision_date} {action}. ' if meta.decision_date else ''
        description += '원문 판본: ' + meta.raw.get('source_edition', '결정문') + '.'
        text = (
            '{{머리말\n'
            f'| 제목 = {value(title.removeprefix("초안:"))}\n'
            '| 다른 표기 =\n'
            f'| 부제 = {value(meta.case_name)}\n'
            '| 부제 다른 표기 =\n'
            f'| 저자 = {value(meta.court)}\n'
            '| 역자 =\n| 이전 =\n| 다음 =\n'
            f'| 연도 = {year}\n'
            f'| 설명 = {value(description)}\n'
            '| 분류없음 = true\n'
            '}}\n\n'
            f'{body}\n'
            f'{link}'
            f'\n<!-- 원문: {escape(meta.source_page_url, quote=True)} -->\n'
            '\n== 라이선스 ==\n{{PD-South Korea-exempt}}\n\n'
            f'[[분류:대한민국 {court_category(court)} 판례]]\n'
        )
        existing = draft_revision(self.client, title)
        if existing:
            revid, old = existing
            if old == text:
                return title
            markers = re.findall(r'^<!-- 원문: (.+?) -->$', old, re.M)
            expected = escape(meta.source_page_url, quote=True)
            if not expected or markers != [expected]:
                raise PublicJobError(code='draft_conflict')
            from .reviews import DraftPending
            raise DraftPending(title, revid, old, text)
        try:
            self.client.edit_page(title, text, f"{court} 판례 초안 게시 (KoCaseImport)", createonly=True)
        except MediaWikiError as exc:
            if exc.code in ('editconflict','articleexists'):
                raise PublicJobError(code='draft_conflict') from None
            raise
        return title



def draft_revision(client, title):
    # Do not follow redirects or edit an unknown content model.
    data = client.get({'action': 'query', 'prop': 'revisions', 'titles': title,
                       'rvslots': 'main', 'rvprop': 'ids|content|contentmodel', 'rvlimit': 1})
    try:
        page, = data['query']['pages']
        if page.get('missing') is True:
            return None
        rev = page['revisions'][0]
        slot = rev['slots']['main']
        if (not page.get('redirect') and slot['contentmodel'] == 'wikitext'
                and type(rev['revid']) is int and rev['revid'] > 0 and isinstance(slot['content'], str)
                and not slot['content'].lstrip().startswith('#')):
            return rev['revid'], slot['content']
    except (ValueError, KeyError, TypeError, IndexError, AttributeError):
        pass
    raise PublicJobError(code='draft_conflict')

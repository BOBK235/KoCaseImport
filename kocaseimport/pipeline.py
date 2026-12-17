from __future__ import annotations

import hashlib
from pathlib import Path

from pypdf import PdfReader

from . import limits, reviews, pdf_identity
from .ccourt import CCourtClient, CCourtError
from .config import settings
from .errors import PublicJobError
from .mediawiki import MediaWikiClient
from .models import CaseMetadata, ImportManifest
from .ocr import OCRClient
from .store import append_log, update_job, update_summary
from .courts import CONSTITUTIONAL, SUPREME, canonical_court, document_url, law_document_id
from .scourt import COURT, SupremeCourtClient, verify_judgment
from .utils import (court_matches, import_case, parse_case, pdf_wikitext, resolve_job_pdf,
                    resolve_job_text, sanitize_filename, sha1_file, wiki_page_url)
from .wikisource import WikisourceBuilder


class Pipeline:
    def __init__(self, job_id: str | None = None, token_provider=None) -> None:
        self.job_id = job_id
        self.token_provider = token_provider

    def summary(self, **fields):
        if self.job_id:
            update_summary(self.job_id, **fields)

    def log(self, msg: str) -> None:
        msg = str(msg)[:4000]
        print(msg, flush=True)
        if self.job_id:
            append_log(self.job_id, msg)

    def step(self, name: str) -> None:
        if self.job_id:
            update_job(self.job_id, step=name)

    def run(self, case_number: str, live: bool = False, pdf_url_override: str = "",
            prepared_manifest: dict | None = None, source: str = 'auto',
            court: str = '', decision_date: str = '', law_id: str = '') -> ImportManifest:
        settings.prepare()
        if live and not settings.live_edits:
            raise PublicJobError("실제 게시가 비활성화되어 있습니다.", code='live_disabled')
        effective_live = bool(live and settings.live_edits)
        automatic = source == 'auto'
        case_number, source, court = parse_case(case_number, source, court)
        if automatic and pdf_url_override and law_document_id(pdf_url_override, court == CONSTITUTIONAL):
            source = 'law-text'
        self.summary(dry_run=not effective_live, source=source, court=court)
        if self.job_id and effective_live and self.token_provider is None:
            raise RuntimeError("웹 작업에는 사용자별 OAuth 인증이 필요합니다.")
        if prepared_manifest is not None and not effective_live:
            raise RuntimeError("준비된 원문은 실제 게시 작업에서만 이어서 사용할 수 있습니다.")
        if source == 'law-text':
            return self._law_text(case_number, effective_live, prepared_manifest, pdf_url_override,
                                  court, decision_date, law_id)
        if prepared_manifest is not None:
            self.step("verify_pdf")
            meta, pdf_path, sha1, page_count = self._load_prepared(case_number, prepared_manifest)
            base_name = pdf_path.name
            job_dir = pdf_path.parent
            self.log("Dry-run에서 확인한 사건 정보와 PDF 재사용")
        else:
            try:
                meta, pdf_path, sha1, page_count = self._get_pdf(case_number, source, pdf_url_override)
            except PublicJobError as exc:
                # Never switch after publication starts, a network error, or an identity failure.
                missing = {'scourt_missing', 'pdf_missing', 'pdf_alternatives_disabled',
                           'pdf_http_missing', 'case_not_found'}
                if not automatic or pdf_url_override or exc.code not in missing or not settings.law_oc:
                    raise
                self.summary(source='law-text', fallback=True, edition='전문 확인 전', case_confirmed=False)
                return self._law_text(case_number, effective_live, None, '', court)
            base_name = pdf_path.name
            job_dir = pdf_path.parent

        verified = True
        if source == 'ccourt':
            verified = pdf_identity.verify(meta, pdf_path, settings, manual=bool(pdf_url_override),
                                           cached=prepared_manifest is not None)
        edition = meta.raw.get("source_edition", "결정문")
        self.summary(case_confirmed=True, edition=edition, pdf_verified=verified)
        if effective_live and not verified:
            raise PublicJobError(code='ccourt_unverified')
        self.log(f"원문 판본: {edition}")
        for warning in meta.raw.get("lookup_warnings", []):
            self.log(f"조회 알림: {warning}")
        self.summary(pdf_downloaded=True, page_count=page_count, pdf_filename=base_name)
        self.log(f"PDF 다운로드: {page_count}쪽 / SHA1 {sha1}")

        # The full API response is not needed to resume publishing. Avoid
        # duplicating long decision text in both SQLite and manifest.json.
        meta.raw = {'source_edition': edition, 'verified_link': bool(meta.raw.get('verified_link'))}

        manifest = ImportManifest(
            case=meta,
            pdf_path=str(pdf_path),
            pdf_sha1=sha1,
            page_count=page_count,
            commons_filename=base_name,
            main_title=WikisourceBuilder.work_title(meta.case_number),
        )

        if not effective_live:
            self.log("DRY RUN: Wikimedia 업로드/편집은 수행하지 않았습니다.")
            self._save_manifest(job_dir, manifest)
            return manifest

        limits.reserve(pages=page_count, ocr=2*page_count, edits=page_count+3)
        commons = MediaWikiClient(settings.commons_api, token_provider=self.token_provider)
        wikisource = MediaWikiClient(settings.wikisource_api, token_provider=self.token_provider)
        commons.login()
        wikisource.login()

        self.step("commons_upload")
        existing_name = commons.find_file_by_sha1(sha1)
        if existing_name:
            filename = existing_name
            self.log(f"Commons 동일 파일 재사용: {filename}")
        else:
            filename = base_name
            if commons.page_exists(f"File:{filename}"):
                stem = Path(base_name).stem
                filename = f"{stem} ({sha1[:8]}).pdf"
                self.log(f"Commons 파일명 충돌 감지: 새 이름 {filename} 사용")
                if commons.page_exists(f"File:{filename}"):
                    raise RuntimeError(f"Commons에 대상 파일명이 이미 존재합니다: File:{filename}")
            description = self._commons_description(meta)
            result = commons.upload_file(pdf_path, filename, description, f"{meta.court} 공식 원문 업로드 (KoCaseImport)")
            filename = result['upload'].get('filename') or filename
            self.log(f"Commons 업로드 완료: File:{filename}")
        manifest.commons_filename = filename
        manifest.commons_title = f"File:{filename}"
        manifest.commons_url = wiki_page_url(settings.commons_api, manifest.commons_title)
        self.summary(commons_title=manifest.commons_title, commons_reused=bool(existing_name))

        self.step("wikisource_index")
        builder = WikisourceBuilder(wikisource)
        index_title = builder.create_index(meta, filename, page_count)
        manifest.index_title = index_title
        self.log(f"색인 준비 완료: {index_title}")

        self.step("transcription")
        ocr = OCRClient()
        texts = ocr.transcribe_pages(pdf_path, filename, wikisource, logger=self.log)
        manifest.text_sources = [source for _, source in texts]

        self.step("page_creation")
        page_titles = builder.create_pages(filename, texts, logger=self.log)
        manifest.page_titles = page_titles

        self.step("main_page")
        try:
            main_title = builder.create_main(meta, filename, page_count)
        except reviews.DraftPending as exc:
            exc.manifest = manifest.to_dict()
            raise
        manifest.main_title = main_title
        self.log(f"본문 완료: {main_title}")
        self.summary(wikisource_title=main_title)

        self._save_manifest(job_dir, manifest)
        return manifest

    def _get_pdf(self, case_number, source, pdf_url_override):
        self.step("case_lookup")
        self.log(f"사건 조회: {case_number}")
        last_missing = None
        client = (SupremeCourtClient(settings) if source == 'scourt'
                  else CCourtClient(on_case=lambda: self.summary(case_confirmed=True)))
        for meta in client.pdf_candidates(case_number, pdf_url_override):
            self.log(f"사건 확인: {meta.case_number} / {meta.case_name}")
            edition = meta.raw.get("source_edition", "결정문")
            if source == 'scourt':
                base_name = f"대법원 {case_number}.pdf"
            else:
                self.summary(case_confirmed=True, edition=edition)
                suffix = f" ({edition} 수록본)" if edition in {"판례집", "공보"} else ""
                base_name = sanitize_filename(f"{meta.case_number} {meta.case_name} 결정문{suffix}") + ".pdf"
            job_dir = settings.work_dir / (self.job_id or meta.case_number)
            job_dir.mkdir(parents=True, exist_ok=True)
            pdf_path = job_dir / base_name
            self.step("download_pdf")
            try:
                client.download_pdf(meta, pdf_path)
            except CCourtError as exc:
                if source == 'scourt' or exc.code not in {'pdf_http_missing', 'pdf_empty', 'pdf_not_pdf'} or pdf_url_override:
                    raise
                last_missing = exc
                self.log(f"{edition}: PDF를 받을 수 없어 다음 판본 확인")
                self.step('case_lookup')
                continue
            break
        else:
            self.step('download_pdf')
            raise last_missing or CCourtError(code='pdf_missing')
        self.step('verify_pdf')
        sha1 = sha1_file(pdf_path)
        page_count = len(PdfReader(str(pdf_path)).pages)
        if not 0 < page_count <= settings.max_pdf_pages:
            pdf_path.unlink(missing_ok=True)
            raise PublicJobError('PDF는 1~500쪽만 처리할 수 있습니다.', code='pdf_page_limit')
        if source == 'scourt':
            try:
                verify_judgment(meta, pdf_path, settings)
            except PublicJobError:
                pdf_path.unlink(missing_ok=True)
                raise
        return meta, pdf_path, sha1, page_count

    def _law_text(self, case_number, live, prepared, source_url, court='', decision_date='', law_id=''):
        from .resources import write_judgment

        job_dir = settings.work_dir / (self.job_id or case_number)
        if prepared is None:
            self.step('law_config')
            client = SupremeCourtClient(settings, on_step=self.step)
            try:
                meta, body = client.judgment(case_number, source_url, court=court, decision_date=decision_date)
            finally:
                client.s.close()
            self.step('law_save')
            encoded = body.encode()
            meta.raw['text_sha256'] = hashlib.sha256(encoded).hexdigest()
            job_dir.mkdir(parents=True, exist_ok=True)
            write_judgment(settings, job_dir, encoded)
        else:
            self.step('verify_text')
            meta = CaseMetadata(**prepared['case'])
            actual = canonical_court(meta.court)
            if (meta.case_number != case_number or not court_matches(case_number, actual)
                    or meta.court != '대한민국 ' + actual or (court and court != actual)
                    or (decision_date and decision_date != meta.decision_date)
                    or (law_id and law_id != meta.doc_id)
                    or not meta.source_page_url or meta.source_page_url != document_url(actual, meta.doc_id)
                    or (source_url and source_url != meta.source_page_url)):
                raise PublicJobError(code='case_mismatch')
            path = resolve_job_text(settings.work_dir, self.job_id or '')
            if not path or path.stat().st_size > settings.max_law_text_bytes:
                raise PublicJobError(code='law_cached')
            encoded = path.read_bytes()
            if not encoded or hashlib.sha256(encoded).hexdigest() != meta.raw.get('text_sha256'):
                raise PublicJobError(code='law_cached')
            body = encoded.decode()
        actual = canonical_court(meta.court)
        self.summary(case_confirmed=True, text_ready=True, edition=meta.raw['source_edition'],
                     court=actual, decision_date=meta.decision_date, law_id=meta.doc_id)
        manifest = ImportManifest(case=meta, main_title=WikisourceBuilder.work_title(case_number, actual))
        if live:
            self.step('main_page')
            wiki = MediaWikiClient(settings.wikisource_api, token_provider=self.token_provider)
            wiki.login()
            try:
                manifest.main_title = WikisourceBuilder(wiki).create_text_draft(meta, body)
            except reviews.DraftPending as exc:
                exc.manifest = manifest.to_dict()
                raise
            self.summary(wikisource_title=manifest.main_title)
        self._save_manifest(job_dir, manifest)
        return manifest

    def _load_prepared(self, case_number: str, data: dict):
        """Use only the verified dry-run bytes; never silently fetch a new edition."""
        meta = CaseMetadata(**data['case'])
        saved_number, saved_source = import_case(meta.case_number)
        if (saved_number != case_number or saved_source not in ('ccourt', 'scourt')
                or meta.court != (COURT if saved_source == 'scourt' else '대한민국 헌법재판소')):
            raise PublicJobError("저장된 사건번호가 작업과 일치하지 않습니다.", code='case_mismatch')
        meta.case_number = case_number
        path = resolve_job_pdf(settings.work_dir, self.job_id or '', Path(data.get('pdf_path', '')).name)
        if path is None:
            raise PublicJobError("확인했던 PDF가 없습니다. 새 Dry-run 작업이 필요합니다.", code='cached_pdf_missing')
        if path.stat().st_size > settings.max_pdf_bytes:
            raise PublicJobError('PDF 크기 한도를 초과했습니다.', code='pdf_size_limit')
        sha1 = sha1_file(path)
        if sha1 != data.get('pdf_sha1'):
            raise PublicJobError("확인했던 PDF와 현재 파일이 다릅니다. 새 Dry-run 작업이 필요합니다.", code='cached_pdf_changed')
        page_count = len(PdfReader(str(path)).pages)
        if not 0 < page_count <= settings.max_pdf_pages or page_count != data.get('page_count'):
            raise PublicJobError("확인했던 PDF의 쪽수가 일치하지 않습니다.", code='cached_pdf_changed')
        return meta, path, sha1, page_count

    def _save_manifest(self, job_dir: Path, manifest: ImportManifest) -> None:
        self.step('save_result')
        from .resources import write_manifest
        write_manifest(settings, job_dir, manifest.to_dict())

    @staticmethod
    def _commons_description(meta) -> str:
        category = f"\n[[Category:{settings.commons_category}]]" if settings.commons_category else ""
        date = meta.decision_date or ""
        source = meta.source_page_url
        if meta.court == COURT:
            from .scourt import official_source
            source = official_source(source or meta.pdf_url)
        if not source or any(c in source for c in '|{}[]<>\n\r'):
            raise PublicJobError(code='case_mismatch')
        edition = meta.raw.get("source_edition", "결정문")
        document = edition if meta.court == COURT else '헌법재판소 결정문'
        case_name = pdf_wikitext(' '.join(meta.case_name.split()))
        return f"""{{{{Information
|description={{{{ko|{meta.case_number} {case_name} {document} (사용 판본: {edition})}}}}
|date={date}
|source={source}
|author={meta.court}
|permission=
|other versions=
}}}}

== {{int:license-header}} ==
{{{{PD-KoreaGov}}}}{category}
"""

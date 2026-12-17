from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import requests

from .config import settings
from . import limits
from .http_data import bounded_json


class MediaWikiError(RuntimeError):
    def __init__(self, message, *, code=''):
        super().__init__(message)
        self.code = str(code)[:80]

    @property
    def authentication_failed(self):
        return self.code.startswith('mwoauth-') or self.code in {
            'assertuserfailed', 'assertnameduserfailed', 'notloggedin',
            'readapidenied', 'permissiondenied', 'badtoken',
        }


class MediaWikiClient:
    def __init__(self, api_url: str, token_provider=None) -> None:
        self.api_url = api_url
        self.token_provider = token_provider
        self.s = requests.Session()
        self.s.headers.update({"User-Agent": settings.user_agent})
        if settings.mw_bearer_token and not token_provider:
            self.s.headers.update({"Authorization": f"Bearer {settings.mw_bearer_token}"})
        self._logged_in = bool(settings.mw_bearer_token) and not token_provider
        self._csrf = ""

    def _authorize(self):
        if self.token_provider is not None:
            token = self.token_provider()
            if not token:
                raise MediaWikiError("사용자 OAuth 인증이 필요합니다.", code='notloggedin')
            header = f"Bearer {token}"
            if self.s.headers.get("Authorization") != header:
                self._csrf = ""
            self.s.headers["Authorization"] = header

    def login(self) -> None:
        if self.token_provider is not None:
            self._authorize()
            return
        if self._logged_in:
            return
        if not settings.mw_bot_username or not settings.mw_bot_password:
            raise MediaWikiError("MW_BOT_USERNAME / MW_BOT_PASSWORD 또는 MW_BEARER_TOKEN이 필요합니다.")
        token = self.get({"action": "query", "meta": "tokens", "type": "login"})["query"]["tokens"]["logintoken"]
        data = self.post({
            "action": "login",
            "lgname": settings.mw_bot_username,
            "lgpassword": settings.mw_bot_password,
            "lgtoken": token,
        }, raw=True)
        if data.get("login", {}).get("result") not in {"Success", "PASS"}:
            raise MediaWikiError(f"MediaWiki 로그인 실패: {data}")
        self._logged_in = True

    def _response(self, response):
        try:
            retry = response.headers.get('Retry-After', '60')
            if response.status_code == 429 or (response.status_code == 503 and 'Retry-After' in response.headers):
                limits.cooldown('wiki', retry)
                raise limits.Busy('위키미디어 요청 제한', code='upstream_limit')
            response.raise_for_status()
            if response.status_code != 200:
                raise MediaWikiError('예상하지 못한 위키 응답입니다.')
            try:
                result = bounded_json(response, 8 << 20)
            except (ValueError, RecursionError):
                raise MediaWikiError('위키 응답 형식 또는 크기를 확인하세요.') from None
            if not isinstance(result, dict):
                raise MediaWikiError('위키 응답이 올바르지 않습니다.')
            error = result.get('error')
            if isinstance(error, dict) and error.get('code') in ('maxlag','ratelimited'):
                limits.cooldown('wiki', retry)
                raise limits.Busy('위키미디어 요청 제한', code='upstream_limit')
            return result
        finally:
            response.close()

    def get(self, params: dict[str, Any]) -> dict[str, Any]:
        self._authorize()
        if self.token_provider is not None:
            params = {**params, "assert": "user"}
        params = {**params, "format": "json", "formatversion": 2}
        limits.cooldown('wiki')
        data = self._response(self.s.get(self.api_url, params=params, timeout=(8, 25),
                                         allow_redirects=False, stream=True))
        if not isinstance(data, dict):
            raise MediaWikiError('MediaWiki API 응답 형식이 올바르지 않습니다.')
        if "error" in data:
            error = data['error']
            raise MediaWikiError(str(error), code=error.get('code', '') if isinstance(error, dict) else '')
        return data

    def post(self, data: dict[str, Any], files=None, raw: bool = False) -> dict[str, Any]:
        self._authorize()
        if self.token_provider is not None:
            data = {**data, "assert": "user"}
        payload = {**data, "format": "json", "formatversion": 2}
        limits.cooldown('wiki')
        if data.get('action') in ('edit','upload'):
            payload['maxlag'] = 5
            limits.charge('edits')
        result = self._response(self.s.post(self.api_url, data=payload, files=files, timeout=(8, 90),
                                             allow_redirects=False, stream=True))
        if "error" in result and not raw:
            error = result["error"]
            raise MediaWikiError(str(error), code=error.get("code", "") if isinstance(error, dict) else "")
        return result

    def csrf_token(self) -> str:
        self.login()
        if not self._csrf:
            self._csrf = self.get({"action": "query", "meta": "tokens"})["query"]["tokens"]["csrftoken"]
        return self._csrf

    def page_exists(self, title: str) -> bool:
        page = self.get({"action": "query", "titles": title})["query"]["pages"][0]
        return not page.get("missing", False)

    def get_page_source(self, title: str) -> str:
        data = self.get({"action": "query", "prop": "revisions", "rvprop": "content", "rvslots": "main", "titles": title})
        page = data["query"]["pages"][0]
        if page.get("missing"):
            return ""
        return page["revisions"][0]["slots"]["main"].get("content", "")

    def edit_page(self, title: str, text: str, summary: str, contentformat: str | None = None,
                  createonly: bool = True, *, baserevid: int | None = None) -> dict[str, Any]:
        data: dict[str, Any] = {
            "action": "edit",
            "title": title,
            "text": text,
            "summary": summary,
            "token": self.csrf_token(),
        }
        if self.token_provider is None:
            data["bot"] = 1
        if baserevid is not None:
            data.update(nocreate=1, baserevid=baserevid)
        elif createonly:
            data["createonly"] = 1
        if contentformat:
            data["contentformat"] = contentformat
        result = self.post(data)
        if result.get('edit', {}).get('result') != 'Success':
            raise MediaWikiError("MediaWiki 문서 편집이 완료되지 않았습니다.")
        time.sleep(settings.edit_delay)
        return result

    def find_file_by_sha1(self, sha1_hex: str) -> str:
        try:
            data = self.get({"action": "query", "list": "allimages", "aisha1": sha1_hex, "ailimit": 10})
            images = data.get("query", {}).get("allimages", [])
            if images:
                return images[0]["name"]
        except MediaWikiError:
            if self.token_provider is not None:
                raise
            return ""
        return ""

    def upload_file(self, path: Path, filename: str, description: str, comment: str) -> dict[str, Any]:
        with path.open("rb") as f:
            files = {"file": (filename, f, "application/pdf")}
            data = {
                "action": "upload",
                "filename": filename,
                "text": description,
                "comment": comment,
                "token": self.csrf_token(),
            }
            result = self.post(data, files=files)
            upload = result.get("upload", {})
            if upload.get("result") == "Warning":
                raise MediaWikiError(f"Commons 업로드 경고로 중단: {upload.get('warnings', {})}")
            if upload.get('result') != 'Success':
                raise MediaWikiError("Commons 업로드가 완료되지 않았습니다.")
            return result

    def image_for_page(self, page_title: str) -> str:
        data = self.get({"action": "query", "prop": "imageforpage", "titles": page_title})
        query = data.get('query')
        pages = query.get('pages', []) if isinstance(query, dict) else []
        if not isinstance(pages, list) or not pages or not isinstance(pages[0], dict):
            return ''
        info = pages[0].get("imagesforpage") or {}
        if not isinstance(info, dict):
            return ''
        url = info.get("fullsize") or info.get("thumbnail") or ""
        if not isinstance(url, str):
            return ''
        if url.startswith("//"):
            url = "https:" + url
        return url

    def user_name(self) -> str:
        try:
            data = self.get({"action": "query", "meta": "userinfo"})
            name = data.get("query", {}).get("userinfo", {}).get("name")
            if self.token_provider is not None and not name:
                raise MediaWikiError("OAuth 사용자 이름을 확인하지 못했습니다.")
            return name or settings.mw_bot_username.split("@", 1)[0]
        except Exception:
            if self.token_provider is not None:
                raise
            return settings.mw_bot_username.split("@", 1)[0]

"""Lightweight async HTTP client for MangaPilot REST API."""
from __future__ import annotations

import asyncio
import json
import re
from urllib.parse import urlsplit, urlunsplit

import aiohttp

MAX_IMAGE_BYTES = 20 * 1024 * 1024
_DEFAULT_TIMEOUT = 20


class MangaPilotError(RuntimeError):
    """User-safe MangaPilot API failure; never contains credentials or tokens."""


def normalize_base_url(raw: object) -> str:
    """Normalize base URL to scheme://host[:port][/path] without trailing slash."""
    text = str(raw or "").strip()
    if not text:
        return ""
    if not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", text):
        text = f"http://{text}"
    try:
        parts = urlsplit(text)
    except ValueError:
        return ""
    if parts.scheme.lower() not in {"http", "https"} or not parts.netloc:
        return ""
    if parts.username is not None or parts.password is not None or parts.query or parts.fragment:
        return ""
    return urlunsplit((parts.scheme.lower(), parts.netloc, parts.path.rstrip("/"), "", ""))


def _as_bool(value: object, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "on", "是", "开"}:
        return True
    if text in {"0", "false", "no", "off", "否", "关"}:
        return False
    return default


def _as_int(value: object, default: int = _DEFAULT_TIMEOUT, minimum: int = 2, maximum: int = 120) -> int:
    try:
        num = int(float(value))
    except (TypeError, ValueError):
        num = default
    return max(minimum, min(maximum, num))


class MangaPilotClient:
    """Shared async client bound to murasame's ``mangapilot`` config section."""

    def __init__(self, config: dict | None = None, *, session_factory=None):
        self.config = config if config is not None else {}
        self._session: aiohttp.ClientSession | None = None
        self._session_factory = session_factory
        self._auth_token: str | None = None
        self._auth_lock = asyncio.Lock()

    def base_url(self) -> str:
        return normalize_base_url(self.config.get("base_url", ""))

    def timeout(self) -> int:
        return _as_int(self.config.get("timeout", _DEFAULT_TIMEOUT), _DEFAULT_TIMEOUT, 2, 120)

    def configured(self) -> bool:
        return _as_bool(self.config.get("enabled"), False) and bool(self.base_url())

    def enabled_for(self, feature: str) -> bool:
        """Check whether a feature should route through MangaPilot."""
        if not self.configured():
            return False
        key_map = {
            "library": "use_for_library",
            "suread": "use_for_suread",
            "local_reader": "local_reader",
        }
        key = key_map.get(feature)
        if not key:
            return True
        return _as_bool(self.config.get(key), True)

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            if self._session_factory is not None:
                self._session = self._session_factory()
            else:
                sec = self.timeout()
                self._session = aiohttp.ClientSession(
                    timeout=aiohttp.ClientTimeout(total=sec, sock_connect=min(10, sec)),
                    cookie_jar=aiohttp.DummyCookieJar(),
                )
        return self._session

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None
        self._auth_token = None

    def _static_token(self) -> str:
        return str(self.config.get("token") or "").strip()

    def _credentials(self) -> tuple[str, str]:
        return (
            str(self.config.get("username") or "").strip(),
            str(self.config.get("password") or ""),
        )

    async def _auth_headers(self, *, force_login: bool = False) -> dict[str, str]:
        static = self._static_token()
        if static:
            return {"Authorization": f"Bearer {static}"}
        username, password = self._credentials()
        if not username:
            return {}
        if force_login or not self._auth_token:
            async with self._auth_lock:
                if force_login or not self._auth_token:
                    await self._login(username, password)
        return {"Authorization": f"Bearer {self._auth_token}"} if self._auth_token else {}

    async def _login(self, username: str, password: str) -> None:
        base = self.base_url()
        if not base:
            raise MangaPilotError("MangaPilot 地址未配置。")
        url = f"{base}/api/v1/user/login"
        session = await self._get_session()
        try:
            async with session.post(url, json={"username": username, "password": password}) as resp:
                status = resp.status
                raw = await resp.text()
        except asyncio.TimeoutError as exc:
            raise MangaPilotError("MangaPilot 登录超时。") from exc
        except aiohttp.ClientError as exc:
            raise MangaPilotError("无法连接 MangaPilot 服务。") from exc
        if status >= 400:
            raise MangaPilotError(f"MangaPilot 登录失败（HTTP {status}）。")
        try:
            body = json.loads(raw) if raw else {}
        except ValueError as exc:
            raise MangaPilotError("MangaPilot 登录响应无效。") from exc
        data = body.get("data") if isinstance(body, dict) and "data" in body else body
        token = data.get("access_token") if isinstance(data, dict) else None
        if not token:
            raise MangaPilotError("MangaPilot 登录响应缺少令牌。")
        self._auth_token = str(token)

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict | None = None,
        json_body: dict | None = None,
        expect_bytes: bool = False,
    ):
        base = self.base_url()
        if not base:
            raise MangaPilotError("MangaPilot 地址未配置，请先在设置中填写。")
        clean_path = path if path.startswith("/") else f"/{path}"
        url = f"{base}{clean_path}"
        query = {k: v for k, v in (params or {}).items() if v is not None}
        can_relogin = not self._static_token() and bool(self._credentials()[0])

        for attempt in range(2):
            headers = await self._auth_headers(force_login=(attempt == 1))
            if not expect_bytes:
                headers.setdefault("Accept", "application/json")
            session = await self._get_session()
            try:
                async with session.request(
                    method,
                    url,
                    params=query or None,
                    json=json_body,
                    headers=headers,
                    allow_redirects=False,
                ) as resp:
                    status = resp.status
                    if status == 401 and attempt == 0 and can_relogin:
                        continue
                    if expect_bytes:
                        if status >= 400:
                            raise MangaPilotError(f"MangaPilot 图片获取失败（HTTP {status}）。")
                        length = resp.headers.get("Content-Length")
                        if length and str(length).isdigit() and int(length) > MAX_IMAGE_BYTES:
                            raise MangaPilotError("图片超过 20 MiB，已跳过。")
                        chunks = []
                        total = 0
                        async for chunk in resp.content.iter_chunked(65536):
                            total += len(chunk)
                            if total > MAX_IMAGE_BYTES:
                                raise MangaPilotError("图片超过 20 MiB，已跳过。")
                            chunks.append(chunk)
                        data = b"".join(chunks)
                        if not data:
                            raise MangaPilotError("MangaPilot 返回的图片为空。")
                        return data
                    raw = await resp.text()
            except asyncio.TimeoutError as exc:
                raise MangaPilotError(f"MangaPilot 请求超时（{self.timeout()} 秒）。") from exc
            except aiohttp.ClientError as exc:
                raise MangaPilotError(f"无法连接 MangaPilot 服务：{type(exc).__name__}。") from exc

            try:
                payload = json.loads(raw) if raw else {}
            except ValueError as exc:
                if status >= 400:
                    raise MangaPilotError(f"MangaPilot 接口返回 HTTP {status}。") from exc
                raise MangaPilotError("MangaPilot 返回了无法解析的 JSON。") from exc

            if status >= 400:
                detail = ""
                if isinstance(payload, dict):
                    detail = str(payload.get("detail") or payload.get("message") or "").strip()[:160]
                msg = f"MangaPilot 接口返回 HTTP {status}"
                raise MangaPilotError(f"{msg}：{detail}" if detail else f"{msg}。")

            if isinstance(payload, dict) and "success" in payload:
                if not payload.get("success"):
                    detail = str(payload.get("message") or payload.get("detail") or "请求失败").strip()[:160]
                    raise MangaPilotError(f"MangaPilot 返回错误：{detail}")
                return payload.get("data")
            return payload

        raise MangaPilotError("MangaPilot 鉴权失败，请检查账号密码或令牌配置。")

    # ------------------------------------------------------------------ library
    async def library_stats(self) -> dict:
        data = await self._request("GET", "/api/v1/manga/stats")
        return data if isinstance(data, dict) else {}

    async def list_series(
        self,
        *,
        q: str | None = None,
        page: int = 1,
        count: int = 50,
        sort: str = "updated_at",
    ) -> dict:
        params: dict = {"page": max(1, int(page)), "count": max(1, min(200, int(count))), "sort": sort}
        if q and str(q).strip():
            params["q"] = str(q).strip()
        data = await self._request("GET", "/api/v1/manga/series", params=params)
        return data if isinstance(data, dict) else {"items": [], "total": 0, "page": page, "count": count}

    async def series_detail(self, series_id: int) -> dict:
        data = await self._request("GET", f"/api/v1/manga/series/{int(series_id)}")
        return data if isinstance(data, dict) else {}

    async def trigger_scan(self, *, force: bool = False, roots: list[str] | None = None) -> dict:
        body: dict = {"force": bool(force)}
        if roots:
            body["roots"] = list(roots)
        data = await self._request("POST", "/api/v1/manga/scan", json_body=body)
        return data if isinstance(data, dict) else {}

    async def scan_status(self) -> dict:
        data = await self._request("GET", "/api/v1/manga/scan/status")
        return data if isinstance(data, dict) else {}

    # ----------------------------------------------------------------- suwayomi
    async def suwayomi_sources(self) -> list[dict]:
        data = await self._request("GET", "/api/v1/manga/suwayomi/sources")
        return data if isinstance(data, list) else []

    async def suwayomi_search(
        self,
        source_id: str,
        *,
        q: str = "",
        page: int = 1,
        mode: str = "search",
    ) -> dict:
        data = await self._request(
            "GET",
            "/api/v1/manga/suwayomi/search",
            params={"source_id": str(source_id), "q": str(q or ""), "page": max(1, int(page)), "mode": mode},
        )
        return data if isinstance(data, dict) else {"items": [], "has_next_page": False, "page": page}

    async def suwayomi_library(self, *, category_id: int | None = None) -> dict:
        params = {"category_id": int(category_id)} if category_id is not None else None
        data = await self._request("GET", "/api/v1/manga/suwayomi/library", params=params)
        return data if isinstance(data, dict) else {"categories": [], "items": []}

    async def suwayomi_manga(self, manga_id: int, *, refresh: bool = False) -> dict:
        data = await self._request(
            "GET",
            f"/api/v1/manga/suwayomi/manga/{int(manga_id)}",
            params={"refresh": "true" if refresh else "false"},
        )
        return data if isinstance(data, dict) else {}

    async def suwayomi_pages(self, chapter_id: int) -> dict:
        data = await self._request("GET", f"/api/v1/manga/suwayomi/chapters/{int(chapter_id)}/pages")
        return data if isinstance(data, dict) else {"chapter_id": int(chapter_id), "page_count": 0, "pages": []}

    async def suwayomi_image(self, path: str) -> bytes:
        return await self._request("GET", "/api/v1/manga/suwayomi/image", params={"path": path}, expect_bytes=True)

    # ------------------------------------------------------------ local reader
    async def reader_recent(self) -> list[dict]:
        data = await self._request("GET", "/api/v1/manga/reader/recent")
        return data if isinstance(data, list) else []

    async def reader_book(self, item_id: int) -> dict:
        data = await self._request("GET", f"/api/v1/manga/reader/{int(item_id)}")
        return data if isinstance(data, dict) else {}

    async def reader_page(self, item_id: int, page: int) -> bytes:
        return await self._request(
            "GET",
            f"/api/v1/manga/reader/{int(item_id)}/pages/{int(page)}",
            expect_bytes=True,
        )

    async def reader_progress(self, item_id: int, page: int, revision: int, *, finished: bool = False) -> dict:
        data = await self._request(
            "POST",
            f"/api/v1/manga/reader/{int(item_id)}/progress",
            json_body={"page": int(page), "revision": int(revision), "finished": bool(finished)},
        )
        return data if isinstance(data, dict) else {}

    async def get_bytes(self, path: str) -> bytes:
        return await self._request("GET", path, expect_bytes=True)

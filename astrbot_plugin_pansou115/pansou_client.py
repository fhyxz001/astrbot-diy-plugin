from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Awaitable, Callable
from urllib.parse import parse_qs, urlparse

_SHARE_URL_RE = re.compile(
    r"https?://(?:www\.)?(?:115|115cdn|anxia)\.com/s/([a-zA-Z0-9]{4,32})",
    re.IGNORECASE,
)
_NOTE_PWD_RE = re.compile(
    r"(?:提取码|访问码|密码|pwd|code)\s*[:：]?\s*([a-zA-Z0-9]{4,8})",
    re.IGNORECASE,
)

RequestFn = Callable[..., Awaitable[tuple[int, str]]]


class PanSouError(Exception):
    """Raised when PanSou API returns an error or cannot be reached."""


@dataclass(slots=True)
class PanSouResource:
    """Normalized 115 resource returned by PanSou."""

    index: int
    title: str
    url: str
    share_code: str
    password: str = ""
    source: str = ""
    datetime: str = ""


def normalize_base_url(raw_url: str) -> str:
    """Normalize a user-provided PanSou base URL."""
    url = (raw_url or "").strip()
    if not url:
        raise PanSouError("未配置盘搜 (PanSou) 服务地址，请在插件设置中填写 pansou_url。")

    if not re.match(r"^https?://", url, re.IGNORECASE):
        url = f"http://{url}"

    url = url.rstrip("/")
    for suffix in ("/api/search", "/api"):
        if url.lower().endswith(suffix):
            url = url[: -len(suffix)]
            break

    return url.rstrip("/")


def parse_115_link(
    url: str,
    fallback_password: str = "",
    note: str = "",
) -> tuple[str, str]:
    """Extract (share_code, receive_code) from a 115 share URL and metadata."""
    url_str = (url or "").strip()
    match = _SHARE_URL_RE.search(url_str)
    if not match:
        return "", ""

    share_code = match.group(1)
    parsed = urlparse(url_str)
    query_params = parse_qs(parsed.query)

    pwd = ""
    for key in ("password", "pwd", "code", "receive_code"):
        values = query_params.get(key)
        if values and values[0]:
            pwd = values[0]
            break

    if not pwd and fallback_password:
        pwd = fallback_password

    if not pwd and note:
        note_match = _NOTE_PWD_RE.search(note)
        if note_match:
            pwd = note_match.group(1)

    pwd = pwd.strip().rstrip("#").strip()
    return share_code, pwd


def _clean_title(note: str, share_code: str) -> str:
    """Produce a concise, single-line display title for chat output."""
    text = (note or "").strip()
    if not text:
        return f"115 资源 ({share_code})"

    lines = [line.strip() for line in text.splitlines() if line.strip()]
    first_line = lines[0] if lines else text
    first_line = re.sub(r"\s+", " ", first_line).strip()
    if len(first_line) > 70:
        return f"{first_line[:67]}..."
    return first_line


def _extract_115_items(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Extract raw 115 items from PanSou response across common response shapes."""
    data = payload.get("data")
    if not isinstance(data, dict):
        data = payload

    merged = data.get("merged_by_type")
    if isinstance(merged, dict):
        items_115 = merged.get("115")
        if isinstance(items_115, list):
            return [item for item in items_115 if isinstance(item, dict)]

    raw_results = data.get("results")
    if not isinstance(raw_results, list):
        return []

    collected: list[dict[str, Any]] = []
    for entry in raw_results:
        if not isinstance(entry, dict):
            continue
        links = entry.get("links")
        if isinstance(links, list):
            note = str(entry.get("title") or entry.get("content") or entry.get("note") or "")
            source = str(entry.get("channel") or entry.get("source") or "")
            dt = str(entry.get("datetime") or "")
            for link in links:
                if not isinstance(link, dict):
                    continue
                link_type = str(link.get("type") or "").lower()
                link_url = str(link.get("url") or "")
                if link_type == "115" or _SHARE_URL_RE.search(link_url):
                    collected.append(
                        {
                            "url": link_url,
                            "password": link.get("password") or "",
                            "note": link.get("note") or note,
                            "source": link.get("source") or source,
                            "datetime": link.get("datetime") or dt,
                        }
                    )
        elif _SHARE_URL_RE.search(str(entry.get("url") or "")):
            collected.append(entry)

    return collected


class PanSouClient:
    """Async client for PanSou (/api/search and /api/auth/login)."""

    def __init__(
        self,
        base_url: str,
        username: str = "",
        password: str = "",
        token: str = "",
        timeout: int = 20,
        request_fn: RequestFn | None = None,
    ) -> None:
        self.base_url = normalize_base_url(base_url)
        self.username = (username or "").strip()
        self.password = password or ""
        self._token = (token or "").strip()
        self.timeout = max(3, int(timeout))
        self._request_fn = request_fn
        self._session: Any = None

    async def _ensure_session(self) -> Any:
        if self._session is None or getattr(self._session, "closed", False):
            import aiohttp

            client_timeout = aiohttp.ClientTimeout(total=self.timeout)
            self._session = aiohttp.ClientSession(timeout=client_timeout)
        return self._session

    async def close(self) -> None:
        """Close the underlying HTTP session if owned by this client."""
        if self._session is not None and not getattr(self._session, "closed", False):
            await self._session.close()
        self._session = None

    async def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, str]:
        url = f"{self.base_url}{path}"
        if self._request_fn is not None:
            return await self._request_fn(method, url, json_body=json_body, headers=headers)

        session = await self._ensure_session()
        try:
            async with session.request(method, url, json=json_body, headers=headers) as resp:
                text = await resp.text()
                return resp.status, text
        except Exception as exc:
            raise PanSouError(f"请求盘搜服务失败 ({url}): {exc}") from exc

    async def login(self) -> str:
        """Authenticate against PanSou /api/auth/login and cache JWT token."""
        if not self.username or not self.password:
            raise PanSouError("盘搜服务开启了鉴权，请在插件设置中填写盘搜用户名/密码或 Token。")

        status, text = await self._request(
            "POST",
            "/api/auth/login",
            json_body={"username": self.username, "password": self.password},
            headers={"Content-Type": "application/json"},
        )
        try:
            payload = json.loads(text) if text else {}
        except json.JSONDecodeError as exc:
            raise PanSouError(f"盘搜登录响应格式异常 (HTTP {status}): {text[:200]}") from exc

        if status >= 400:
            msg = payload.get("message") or payload.get("error") or f"HTTP {status}"
            raise PanSouError(f"盘搜登录失败: {msg}")

        data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
        token = str(data.get("token") or payload.get("token") or "").strip()
        if not token:
            raise PanSouError("盘搜登录成功但未返回有效 Token。")

        self._token = token
        return token

    async def _build_auth_headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if not self._token and self.username and self.password:
            await self.login()
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        return headers

    async def search_115(self, keyword: str, max_results: int = 10) -> list[PanSouResource]:
        """Search PanSou for 115 share resources matching the keyword."""
        kw = (keyword or "").strip()
        if not kw:
            raise PanSouError("搜索关键词不能为空。")

        limit = max(1, min(int(max_results), 50))
        body = {
            "kw": kw,
            "cloud_types": ["115"],
            "res": "merge",
        }

        headers = await self._build_auth_headers()
        status, text = await self._request("POST", "/api/search", json_body=body, headers=headers)

        if status == 401 and self.username and self.password:
            self._token = ""
            await self.login()
            headers = await self._build_auth_headers()
            status, text = await self._request("POST", "/api/search", json_body=body, headers=headers)

        if status == 401:
            raise PanSouError("盘搜 API 鉴权失败 (401)，请检查盘搜账号密码或 Token 配置。")

        try:
            payload = json.loads(text) if text else {}
        except json.JSONDecodeError as exc:
            raise PanSouError(f"盘搜返回了非 JSON 响应 (HTTP {status}): {text[:200]}") from exc

        if status >= 400:
            msg = payload.get("message") or payload.get("error") or f"HTTP {status}"
            raise PanSouError(f"盘搜查询失败: {msg}")

        code = payload.get("code")
        if code is not None and code not in (0, 200):
            msg = payload.get("message") or payload.get("error") or f"code={code}"
            raise PanSouError(f"盘搜查询返回错误: {msg}")

        raw_items = _extract_115_items(payload)
        seen: set[tuple[str, str]] = set()
        results: list[PanSouResource] = []

        for item in raw_items:
            raw_url = str(item.get("url") or "").strip()
            raw_pwd = str(item.get("password") or "").strip()
            note = str(item.get("note") or "").strip()
            share_code, parsed_pwd = parse_115_link(raw_url, raw_pwd, note)
            if not share_code:
                continue

            dedupe_key = (share_code, parsed_pwd)
            if dedupe_key in seen:
                continue
            seen.add(dedupe_key)

            results.append(
                PanSouResource(
                    index=len(results) + 1,
                    title=_clean_title(note, share_code),
                    url=raw_url,
                    share_code=share_code,
                    password=parsed_pwd,
                    source=str(item.get("source") or "").strip(),
                    datetime=str(item.get("datetime") or "").strip(),
                )
            )
            if len(results) >= limit:
                break

        return results

    async def check_health(self) -> tuple[bool, str]:
        """Check whether the PanSou server is reachable."""
        try:
            status, text = await self._request("GET", "/api/health")
            if status < 400:
                return True, f"连接正常 (HTTP {status})"
        except PanSouError as exc:
            return False, str(exc)

        # Fallback: some PanSou builds expose /api/search without /api/health
        try:
            headers = await self._build_auth_headers()
            status, _ = await self._request(
                "POST",
                "/api/search",
                json_body={"kw": "test", "cloud_types": ["115"], "res": "merge"},
                headers=headers,
            )
            if status < 400:
                return True, "搜索接口可用"
            return False, f"接口返回 HTTP {status}"
        except PanSouError as exc:
            return False, str(exc)

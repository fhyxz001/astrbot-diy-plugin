from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Awaitable, Callable
from urllib.parse import parse_qs, unquote, urlparse

_SHARE_URL_RE = re.compile(
    r"https?://(?:www\.)?(?:115|115cdn|anxia)\.com/s/([a-zA-Z0-9]{4,32})",
    re.IGNORECASE,
)
_NOTE_PWD_RE = re.compile(
    r"(?:提取码|访问码|密码|pwd|code)\s*[:：]?\s*([a-zA-Z0-9]{4,8})",
    re.IGNORECASE,
)

CLOUD_TYPE_LABELS: dict[str, str] = {
    "115": "115网盘",
    "baidu": "百度网盘",
    "quark": "夸克网盘",
    "aliyun": "阿里云盘",
    "tianyi": "天翼云盘",
    "uc": "UC网盘",
    "mobile": "移动云盘",
    "pikpak": "PikPak",
    "xunlei": "迅雷网盘",
    "123": "123云盘",
    "lanzou": "蓝奏云",
    "magnet": "磁力链接",
    "ed2k": "电驴(ed2k)",
    "others": "其他",
}

_PRIORITY_TYPE_ORDER: tuple[str, ...] = ("115", "magnet", "ed2k")

_URL_DOMAIN_TYPE_HINTS: tuple[tuple[tuple[str, ...], str], ...] = (
    (("pan.baidu.com", "yun.baidu.com"), "baidu"),
    (("pan.quark.cn",), "quark"),
    (("alipan.com", "aliyundrive.com"), "aliyun"),
    (("cloud.189.cn",), "tianyi"),
    (("drive.uc.cn",), "uc"),
    (("caiyun.139.com",), "mobile"),
    (("mypikpak.com",), "pikpak"),
    (("pan.xunlei.com",), "xunlei"),
    (("123pan.com", "123684.com", "123865.com", "123912.com"), "123"),
    (("lanzou",), "lanzou"),
)

RequestFn = Callable[..., Awaitable[tuple[int, str]]]


class PanSouError(Exception):
    """Raised when PanSou API returns an error or cannot be reached."""


@dataclass(slots=True)
class PanSouResource:
    """Normalized resource returned by PanSou."""

    index: int
    title: str
    url: str
    share_code: str = ""
    password: str = ""
    source: str = ""
    datetime: str = ""
    cloud_type: str = ""

    @property
    def is_115_share(self) -> bool:
        return bool(self.share_code)

    @property
    def is_offline_link(self) -> bool:
        lower = (self.url or "").strip().lower()
        return lower.startswith("magnet:?") or lower.startswith("ed2k://")

    @property
    def is_115_transferable(self) -> bool:
        return self.is_115_share or self.is_offline_link


def format_cloud_type(cloud_type: str) -> str:
    """Return a human-friendly Chinese label for a PanSou cloud type key."""
    key = (cloud_type or "").strip().lower()
    if not key:
        return "网盘"
    return CLOUD_TYPE_LABELS.get(key, cloud_type.strip())


def infer_cloud_type(url: str, declared_type: str = "") -> str:
    """Determine normalized PanSou cloud type from declared type or URL."""
    cleaned = (declared_type or "").strip().lower()
    if cleaned:
        return cleaned

    url_str = (url or "").strip()
    lower = url_str.lower()
    if _SHARE_URL_RE.search(url_str):
        return "115"
    if lower.startswith("magnet:?"):
        return "magnet"
    if lower.startswith("ed2k://"):
        return "ed2k"

    host = (urlparse(url_str).netloc or "").lower()
    for domains, ctype in _URL_DOMAIN_TYPE_HINTS:
        if any(dom in host for dom in domains):
            return ctype
    return "others"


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


def extract_link_password(
    url: str,
    fallback_password: str = "",
    note: str = "",
) -> str:
    """Extract share password / access code from URL query params, field, or note."""
    url_str = (url or "").strip()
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

    return pwd.strip().rstrip("#").strip()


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
    pwd = extract_link_password(url_str, fallback_password=fallback_password, note=note)
    return share_code, pwd


def _clean_title(
    note: str,
    *,
    cloud_type: str = "",
    share_code: str = "",
    url: str = "",
) -> str:
    """Produce a concise, single-line display title for chat output."""
    text = (note or "").strip()
    if not text and (url or "").strip().lower().startswith("magnet:?"):
        dn_vals = parse_qs(urlparse(url).query).get("dn")
        if dn_vals and dn_vals[0]:
            text = unquote(dn_vals[0]).strip()

    if not text:
        if share_code:
            return f"115 资源 ({share_code})"
        return f"{format_cloud_type(cloud_type)} 资源"

    lines = [line.strip() for line in text.splitlines() if line.strip()]
    first_line = lines[0] if lines else text
    first_line = re.sub(r"\s+", " ", first_line).strip()
    if len(first_line) > 70:
        return f"{first_line[:67]}..."
    return first_line


def _extract_items_by_type(
    payload: dict[str, Any],
    allowed_types: set[str] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Extract raw items grouped by cloud type across common PanSou response shapes."""
    data = payload.get("data")
    if not isinstance(data, dict):
        data = payload

    buckets: dict[str, list[dict[str, Any]]] = {}

    def _add_item(ctype: str, item: dict[str, Any]) -> None:
        if allowed_types is not None and ctype not in allowed_types:
            return
        entry = dict(item)
        entry["cloud_type"] = ctype
        buckets.setdefault(ctype, []).append(entry)

    merged = data.get("merged_by_type")
    if isinstance(merged, dict):
        for raw_type, type_items in merged.items():
            if not isinstance(type_items, list):
                continue
            for item in type_items:
                if not isinstance(item, dict):
                    continue
                raw_url = str(item.get("url") or "")
                ctype = infer_cloud_type(raw_url, str(raw_type or ""))
                _add_item(ctype, item)
        return buckets

    raw_results = data.get("results")
    if not isinstance(raw_results, list):
        return buckets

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
                link_url = str(link.get("url") or "")
                ctype = infer_cloud_type(link_url, str(link.get("type") or ""))
                _add_item(
                    ctype,
                    {
                        "url": link_url,
                        "password": link.get("password") or "",
                        "note": link.get("note") or note,
                        "source": link.get("source") or source,
                        "datetime": link.get("datetime") or dt,
                    },
                )
        else:
            raw_url = str(entry.get("url") or "")
            if raw_url:
                ctype = infer_cloud_type(raw_url, str(entry.get("type") or entry.get("cloud_type") or ""))
                _add_item(ctype, entry)

    return buckets


def _ordered_type_keys(keys: list[str]) -> list[str]:
    """Order cloud types with 115/magnet/ed2k first, preserving remaining order."""
    ordered = [t for t in _PRIORITY_TYPE_ORDER if t in keys]
    ordered.extend(t for t in keys if t not in ordered)
    return ordered


def _build_resources(
    buckets: dict[str, list[dict[str, Any]]],
    limit: int,
) -> list[PanSouResource]:
    """Round-robin across cloud types up to limit, then group cleanly by type."""
    if not buckets:
        return []

    type_order = _ordered_type_keys(list(buckets.keys()))
    seen: set[tuple[str, str, str]] = set()
    cursors = {ctype: 0 for ctype in type_order}
    picked_by_type: dict[str, list[PanSouResource]] = {ctype: [] for ctype in type_order}
    total_picked = 0

    while total_picked < limit:
        progressed = False
        for ctype in type_order:
            items = buckets[ctype]
            idx = cursors[ctype]
            while idx < len(items):
                item = items[idx]
                idx += 1
                raw_url = str(item.get("url") or "").strip()
                if not raw_url:
                    continue

                raw_pwd = str(item.get("password") or "").strip()
                note = str(item.get("note") or "").strip()
                share_code, pwd_115 = parse_115_link(raw_url, raw_pwd, note)
                if share_code:
                    resolved_type = "115"
                    parsed_pwd = pwd_115
                    dedupe_id = share_code
                else:
                    resolved_type = infer_cloud_type(raw_url, str(item.get("cloud_type") or ctype))
                    parsed_pwd = extract_link_password(raw_url, raw_pwd, note)
                    dedupe_id = raw_url

                dedupe_key = (resolved_type, dedupe_id, parsed_pwd)
                if dedupe_key in seen:
                    continue
                seen.add(dedupe_key)

                picked_by_type[ctype].append(
                    PanSouResource(
                        index=0,
                        title=_clean_title(
                            note,
                            cloud_type=resolved_type,
                            share_code=share_code,
                            url=raw_url,
                        ),
                        url=raw_url,
                        share_code=share_code,
                        password=parsed_pwd,
                        source=str(item.get("source") or "").strip(),
                        datetime=str(item.get("datetime") or "").strip(),
                        cloud_type=resolved_type,
                    )
                )
                total_picked += 1
                progressed = True
                break

            cursors[ctype] = idx
            if total_picked >= limit:
                break

        if not progressed:
            break

    results: list[PanSouResource] = []
    for ctype in type_order:
        for res in picked_by_type[ctype]:
            res.index = len(results) + 1
            results.append(res)
    return results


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

    async def search(
        self,
        keyword: str,
        max_results: int = 10,
        cloud_types: list[str] | None = None,
    ) -> list[PanSouResource]:
        """Search PanSou for resources matching the keyword across all or selected cloud types."""
        kw = (keyword or "").strip()
        if not kw:
            raise PanSouError("搜索关键词不能为空。")

        limit = max(1, min(int(max_results), 50))
        cleaned_types = [
            str(t).strip().lower() for t in (cloud_types or []) if str(t).strip()
        ]
        body: dict[str, Any] = {
            "kw": kw,
            "res": "merge",
        }
        if cleaned_types:
            body["cloud_types"] = cleaned_types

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

        allowed_set = set(cleaned_types) if cleaned_types else None
        buckets = _extract_items_by_type(payload, allowed_types=allowed_set)
        return _build_resources(buckets, limit=limit)

    async def search_115(self, keyword: str, max_results: int = 10) -> list[PanSouResource]:
        """Search PanSou specifically for 115 share resources matching the keyword."""
        return await self.search(keyword, max_results=max_results, cloud_types=["115"])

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
                json_body={"kw": "test", "res": "merge"},
                headers=headers,
            )
            if status < 400:
                return True, "搜索接口可用"
            return False, f"接口返回 HTTP {status}"
        except PanSouError as exc:
            return False, str(exc)

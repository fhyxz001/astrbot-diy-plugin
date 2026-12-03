"""RangPic 图床上传客户端。

海报上传到自建 RangPic（咸鱼图床），使用管理员账号登录后的会话上传，
并通过 ``expires_hours`` 让服务端在 1 小时后自动删除图片。
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from urllib.parse import urljoin, urlsplit, urlunsplit

import aiohttp

from .config import PluginSettings

DEFAULT_RANGPIC_URL = "http://122.51.115.245:17777"


class ImageHostError(Exception):
    """上传图床失败，message 可以直接展示给用户。"""


@dataclass(frozen=True)
class UploadResult:
    url: str
    provider: str
    image_id: str = ""


def normalize_image_host_url(raw: str) -> str:
    """补全协议并去掉末尾斜杠，例如 ``122.51.115.245:17777`` -> ``http://122.51.115.245:17777``。"""
    text = (raw or "").strip()
    if not text:
        return DEFAULT_RANGPIC_URL
    if not text.startswith(("http://", "https://")):
        text = "http://" + text
    try:
        parts = urlsplit(text)
    except ValueError:
        return DEFAULT_RANGPIC_URL
    if not parts.netloc:
        return DEFAULT_RANGPIC_URL
    return urlunsplit((parts.scheme, parts.netloc, parts.path.rstrip("/"), "", "")).rstrip("/")


class ImageHostClient:
    """将海报字节上传到 RangPic 并返回可访问直链。"""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        settings: PluginSettings,
        *,
        endpoints: dict[str, str] | None = None,
    ):
        self.session = session
        self.base_url = normalize_image_host_url(settings.image_host_url)
        self.username = (settings.image_host_username or "").strip()
        self.password = settings.image_host_password or ""
        self.expires_hours = max(1, int(settings.image_host_expires_hours or 1))
        self.privacy = "public"
        self.ssl = settings.verify_ssl
        self.timeout = min(120.0, max(15.0, settings.request_timeout))
        self._endpoints = dict(endpoints or {})
        self._logged_in = False

    # ------------------------------------------------------------- endpoints
    def _endpoint(self, key: str, fallback: str) -> str:
        return self._endpoints.get(key) or urljoin(self.base_url + "/", fallback.lstrip("/"))

    def _login_url(self) -> str:
        return self._endpoint("login", "/api/auth/login")

    def _upload_url(self) -> str:
        return self._endpoint("upload", "/api/upload")

    # ------------------------------------------------------------------ auth
    async def _ensure_login(self) -> None:
        if self._logged_in:
            return
        if not self.username or not self.password:
            raise ImageHostError("未配置图床管理员账号或密码")

        try:
            async with self.session.post(
                self._login_url(),
                json={"username": self.username, "password": self.password},
                ssl=self.ssl,
                timeout=aiohttp.ClientTimeout(total=self.timeout),
            ) as response:
                body = (await response.text()).strip()
                status = response.status
        except asyncio.TimeoutError as exc:
            raise ImageHostError(f"登录图床超时（{self.timeout:g} 秒）") from exc
        except aiohttp.ClientError as exc:
            raise ImageHostError(f"连接图床失败：{exc}") from exc
        except ValueError as exc:
            raise ImageHostError(f"图床地址不合法：{exc}") from exc

        if status != 200:
            raise ImageHostError(f"图床登录失败：{_error_detail(body, status)}")
        self._logged_in = True

    async def _post_upload(self, form: aiohttp.FormData) -> tuple[int, str]:
        """登录后再上传；若会话失效则重新登录并重试一次。"""
        await self._ensure_login()
        for attempt in range(2):
            try:
                async with self.session.post(
                    self._upload_url(),
                    data=form,
                    ssl=self.ssl,
                    timeout=aiohttp.ClientTimeout(total=self.timeout),
                ) as response:
                    status = response.status
                    body = (await response.text()).strip()
            except asyncio.TimeoutError as exc:
                raise ImageHostError(f"图床请求超时（{self.timeout:g} 秒）") from exc
            except aiohttp.ClientError as exc:
                raise ImageHostError(f"连接图床失败：{exc}") from exc
            except ValueError as exc:
                raise ImageHostError(f"图床地址不合法：{exc}") from exc

            if status != 401 or attempt == 1:
                return status, body
            self._logged_in = False
            await self._ensure_login()
        return status, body  # pragma: no cover

    # ---------------------------------------------------------------- upload
    async def upload(self, image_bytes: bytes, *, filename: str = "poster.jpg") -> UploadResult:
        """上传 JPEG 字节，返回图床直链。"""
        if not image_bytes:
            raise ImageHostError("海报图片为空，无法上传。")

        form = aiohttp.FormData()
        form.add_field("file", image_bytes, filename=filename, content_type="image/jpeg")
        form.add_field("privacy", self.privacy)
        form.add_field("expires_hours", str(self.expires_hours))

        status, body = await self._post_upload(form)
        if status != 200:
            raise ImageHostError(f"图床返回 HTTP {status}（{_error_detail(body, status)}）")

        image_id, direct = _parse_upload_response(body, self.base_url)
        return UploadResult(url=direct, provider="rangpic", image_id=image_id)


def _error_detail(body: str, status: int) -> str:
    if body:
        try:
            data = json.loads(body)
            if isinstance(data, dict) and data.get("error"):
                return str(data["error"])
        except json.JSONDecodeError:
            pass
        return body[:180]
    return f"HTTP {status}"


def _parse_upload_response(body: str, base_url: str) -> tuple[str, str]:
    """解析 ``/api/upload`` 响应，返回 (图片 id, 可访问直链)。"""
    if not body:
        raise ImageHostError("图床返回了空响应")
    try:
        data = json.loads(body)
    except json.JSONDecodeError as exc:
        raise ImageHostError(f"图床返回格式无法解析：{body[:180]}") from exc

    results = data.get("results") if isinstance(data, dict) else None
    if not isinstance(results, list) or not results:
        reason = data.get("error") if isinstance(data, dict) else None
        raise ImageHostError(f"图床响应异常：{reason or body[:180]}")

    first = results[0]
    if not isinstance(first, dict) or not first.get("ok"):
        reason = first.get("error") if isinstance(first, dict) else None
        raise ImageHostError(f"上传失败：{reason or body[:180]}")

    image = first.get("image") or {}
    image_id = str(image.get("id") or "").strip()
    if not image_id:
        raise ImageHostError("图床响应缺少图片 id")

    links = image.get("links") or {}
    direct = str(links.get("direct") or image.get("url") or "").strip()
    if not direct:
        raise ImageHostError("图床响应缺少图片直链")
    if direct.startswith(("http://", "https://")):
        url = direct
    else:
        url = urljoin(base_url + "/", direct.lstrip("/"))
    return image_id, url

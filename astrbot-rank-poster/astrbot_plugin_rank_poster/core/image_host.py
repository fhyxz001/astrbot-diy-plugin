"""图床上传客户端（支持 NSFW 内容，直接返回图片链接）。

默认支持无审查/允许合法 NSFW 内容的匿名图床：
- ``uguu``：https://uguu.se/upload（Pomf 协议，免账号、直链无广告，保留 3 小时）
- ``pixhost``：https://api.pixhost.to/images（免账号、永久、显式支持 NSFW）
- ``pomf``：Pomf 兼容接口（默认 https://pomf.lain.la/upload.php，可自定义端点）
- ``litterbox``：https://litterbox.catbox.moe/resources/internals/api.php（临时存储）
- ``catbox``：https://catbox.moe/user/api.php（永久存储，可选 userhash）
"""

from __future__ import annotations

import asyncio
import json
import re
from dataclasses import dataclass
from urllib.parse import urljoin

import aiohttp

from .config import VALID_IMAGE_HOSTS, VALID_LITTERBOX_TTLS, PluginSettings

UGUU_ENDPOINT = "https://uguu.se/upload"
PIXHOST_ENDPOINT = "https://api.pixhost.to/images"
POMF_DEFAULT_ENDPOINT = "https://pomf.lain.la/upload.php"
LITTERBOX_ENDPOINT = "https://litterbox.catbox.moe/resources/internals/api.php"
CATBOX_ENDPOINT = "https://catbox.moe/user/api.php"

# 公共图床 WAF 通常会拦截脚本类 User-Agent（报 403），使用常规浏览器请求头。
_BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}


class ImageHostError(Exception):
    """上传图床失败，message 可以直接展示给用户。"""


@dataclass(frozen=True)
class UploadResult:
    url: str
    provider: str


class ImageHostClient:
    """将拼图字节直接上传到支持 NSFW 的图床并返回链接。"""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        settings: PluginSettings,
        *,
        endpoints: dict[str, str] | None = None,
    ):
        self.session = session
        self.provider = (settings.image_host or "uguu").strip().lower()
        if self.provider not in VALID_IMAGE_HOSTS:
            self.provider = "uguu"
        self.userhash = (settings.image_host_userhash or "").strip()
        ttl = (settings.litterbox_ttl or "24h").strip().lower()
        self.litterbox_ttl = ttl if ttl in VALID_LITTERBOX_TTLS else "24h"
        self.custom_url = (settings.image_host_custom_url or "").strip()
        self.fallback = bool(settings.image_host_fallback)
        self.ssl = settings.verify_ssl
        self.timeout = min(120.0, max(15.0, settings.request_timeout))
        self.headers = dict(_BROWSER_HEADERS)
        self._endpoints = dict(endpoints or {})

    def _endpoint_for(self, provider: str) -> str:
        if provider in self._endpoints:
            return self._endpoints[provider]
        if provider == self.provider and self.custom_url:
            return self.custom_url
        if provider == "uguu":
            return UGUU_ENDPOINT
        if provider == "pixhost":
            return PIXHOST_ENDPOINT
        if provider == "pomf":
            return self.custom_url or POMF_DEFAULT_ENDPOINT
        if provider == "litterbox":
            return LITTERBOX_ENDPOINT
        if provider == "catbox":
            return CATBOX_ENDPOINT
        return UGUU_ENDPOINT

    def _candidate_providers(self) -> list[str]:
        candidates = [self.provider]
        if self.fallback:
            for alt in VALID_IMAGE_HOSTS:
                if alt not in candidates:
                    candidates.append(alt)
        return candidates

    async def upload(self, image_bytes: bytes, *, filename: str = "poster.jpg") -> UploadResult:
        """上传 JPEG 字节到图床；开启 fallback 时主图床失败会自动尝试备用图床。"""
        if not image_bytes:
            raise ImageHostError("海报图片为空，无法上传。")

        errors: list[str] = []
        for provider in self._candidate_providers():
            try:
                url = await self._upload_to(provider, image_bytes, filename)
                return UploadResult(url=url, provider=provider)
            except ImageHostError as exc:
                errors.append(f"{provider}: {exc}")
        raise ImageHostError("；".join(errors))

    async def _upload_to(self, provider: str, image_bytes: bytes, filename: str) -> str:
        endpoint = self._endpoint_for(provider)
        if not endpoint:
            raise ImageHostError("未配置上传地址")

        form = aiohttp.FormData()
        if provider in {"catbox", "litterbox"}:
            form.add_field("reqtype", "fileupload")
            if provider == "catbox" and self.userhash:
                form.add_field("userhash", self.userhash)
            if provider == "litterbox":
                form.add_field("time", self.litterbox_ttl)
            form.add_field(
                "fileToUpload",
                image_bytes,
                filename=filename,
                content_type="image/jpeg",
            )
        elif provider == "pixhost":
            form.add_field("content_type", "1")
            form.add_field("max_th_size", "420")
            form.add_field(
                "img",
                image_bytes,
                filename=filename,
                content_type="image/jpeg",
            )
        else:
            # uguu / pomf 均使用 files[] 表单字段
            form.add_field(
                "files[]",
                image_bytes,
                filename=filename,
                content_type="image/jpeg",
            )

        try:
            async with self.session.post(
                endpoint,
                data=form,
                headers=self.headers,
                ssl=self.ssl,
                timeout=aiohttp.ClientTimeout(total=self.timeout),
            ) as response:
                status = response.status
                body = (await response.text()).strip()
        except asyncio.TimeoutError as exc:
            raise ImageHostError(f"上传超时（{self.timeout:g} 秒）") from exc
        except aiohttp.ClientError as exc:
            raise ImageHostError(f"连接图床失败：{exc}") from exc
        except ValueError as exc:
            raise ImageHostError(f"图床地址不合法：{exc}") from exc

        if status != 200:
            snippet = body[:180] or f"HTTP {status}"
            raise ImageHostError(f"HTTP {status}（{snippet}）")

        return self._parse_response(provider, endpoint, body)

    @staticmethod
    def _parse_response(provider: str, endpoint: str, body: str) -> str:
        if not body:
            raise ImageHostError("图床返回了空响应")

        if provider in {"catbox", "litterbox"}:
            if body.startswith(("http://", "https://")):
                return body.splitlines()[0].strip()
            raise ImageHostError(f"返回异常：{body[:180]}")

        if body.startswith(("http://", "https://")):
            return body.splitlines()[0].strip()

        try:
            data = json.loads(body)
        except json.JSONDecodeError as exc:
            raise ImageHostError(f"返回格式无法解析：{body[:180]}") from exc

        if provider == "pixhost" and isinstance(data, dict):
            th_url = str(data.get("th_url") or "").strip()
            show_url = str(data.get("show_url") or "").strip()
            if th_url:
                direct = re.sub(
                    r"^(https?://)t(\d+\.pixhost\.to)/thumbs/",
                    r"\1img\2/images/",
                    th_url,
                )
                return direct
            if show_url:
                return show_url
            raise ImageHostError(f"PixHost 响应缺少链接：{body[:180]}")

        if isinstance(data, dict):
            if data.get("success") is False:
                reason = data.get("description") or data.get("error") or "未知错误"
                raise ImageHostError(str(reason))
            files = data.get("files")
            if isinstance(files, list) and files:
                first = files[0]
                if isinstance(first, dict) and first.get("url"):
                    return urljoin(endpoint, str(first["url"]).strip())
                if isinstance(first, str) and first.strip():
                    return urljoin(endpoint, first.strip())
            if data.get("url"):
                return urljoin(endpoint, str(data["url"]).strip())

        raise ImageHostError(f"未在响应中找到图片链接：{body[:180]}")

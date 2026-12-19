"""梦羽 AI Studio API 客户端。"""

from __future__ import annotations

import asyncio
import base64
import binascii
import logging
import os
import re
import time
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any
from urllib.parse import urljoin, urlsplit, urlunsplit

import httpx

from .errors import ApiError, ConfigError
from .models import MODELS_BY_INDEX, QWEN_EDIT_MODEL_INDEX
from .utils import (
    DEFAULT_BASE_URL,
    MAX_CFG,
    MAX_DIM,
    MAX_IMAGE_BYTES,
    MAX_STEPS,
    MIN_CFG,
    MIN_DIM,
    MIN_STEPS,
    build_generate_endpoint,
    clamp_float,
    clamp_int,
    is_http_url,
    normalize_api_key,
    normalize_base_url,
    normalize_proxy_url,
    sniff_image_mime,
    truncate,
)

logger = logging.getLogger(__name__)

USER_AGENT = "AstrBot-MengyuAI-Plugin/0.3.1"
HF_PROBE_URL = "https://huggingface.co/robots.txt"


@dataclass(frozen=True)
class GeneratedImage:
    """一张生成或编辑好的图片。"""

    data: bytes
    mime_type: str = "image/png"
    source: str = ""
    seed: int | None = None


@dataclass(frozen=True)
class ProbeItem:
    """单项网络连通性探测结果。"""

    ok: bool
    summary: str
    elapsed_ms: int = 0
    cf_ray: str = ""
    cf_blocked: bool = False


@dataclass(frozen=True)
class ProxyCheckReport:
    """梦羽服务与代理通道可用性报告（0 积分探测）。"""

    api_ok: bool
    hf_ok: bool
    trust_env: bool
    proxy_env: str
    api_probe: ProbeItem
    hf_probe: ProbeItem
    fallback_reason: str = ""
    configured_proxy: str = ""

    @property
    def cf_node(self) -> str:
        return _cf_node(self.api_probe.cf_ray)

    @property
    def ok(self) -> bool:
        return self.api_ok and self.hf_ok

    def short_status(self) -> str:
        if not self.api_ok:
            return self.api_probe.summary
        node = f"，CF 节点 {self.cf_node}" if self.cf_node else ""
        hf = "HF 图床通畅" if self.hf_ok else f"HF 图床异常（{self.hf_probe.summary}）"
        return f"{self.api_probe.summary}{node}；{hf}"

    def mode_label(self) -> str:
        if self.configured_proxy:
            return f"插件指定代理（{self.configured_proxy}）"
        if self.trust_env:
            return "跟随系统/容器环境变量"
        label = "强制直连（已忽略环境变量代理）"
        if self.fallback_reason:
            label += f"；{self.fallback_reason}"
        return label

    def format_report(self) -> str:
        if self.api_probe.cf_blocked:
            node = f"（节点 {self.cf_node}）" if self.cf_node else ""
            verdict = f"❌ 当前出口被 Cloudflare 人机验证拦截{node}，请更换代理节点"
        elif not self.api_ok:
            verdict = f"❌ 生图接口不可达：{self.api_probe.summary}"
        elif not self.hf_ok:
            verdict = "⚠️ 生图接口已穿透，但 Hugging Face 成图下载链路异常"
        else:
            node = f"（CF 节点 {self.cf_node}）" if self.cf_node else ""
            verdict = f"✅ 代理通道可用{node}，接口与成图下载链路均正常"

        node_line = f"｜节点 {self.cf_node}" if self.cf_node else ""
        api_ms = f"（{self.api_probe.elapsed_ms}ms{node_line}）" if self.api_probe.elapsed_ms else ""
        hf_ms = f"（{self.hf_probe.elapsed_ms}ms）" if self.hf_probe.elapsed_ms else ""

        lines = [
            "🌐 梦羽代理可用性检测（0 积分）",
            f"· 结论：{verdict}",
            f"· 代理模式：{self.mode_label()}",
            f"· 环境变量：{self.proxy_env or '（未配置）'}",
            f"· 生图接口：{'✅' if self.api_ok else '❌'} {self.api_probe.summary}{api_ms}",
            f"· 成图下载：{'✅' if self.hf_ok else '❌'} {self.hf_probe.summary}{hf_ms}",
        ]
        if self.api_ok:
            lines.append(
                "💡 本次仅验证穿透与连通；如需确认当前节点是否被 Hugging Face ZeroGPU 限额，"
                "可发送 `/梦羽 代理 实测`（用模型 0 试画 1 张，成功扣 1 积分，失败不扣）。"
            )
        else:
            lines.append(
                "💡 建议在插件设置修改「出站代理地址」或更换干净节点后，重新发送 `/梦羽 代理` 验证。"
            )
        return "\n".join(lines)


class MengyuApiClient:
    """调用梦羽 AI Studio ``POST /api/v1/generate_image`` 接口。"""

    def __init__(
        self,
        base_url: str = DEFAULT_BASE_URL,
        api_key: str = "",
        timeout: float = 120.0,
        transport: httpx.AsyncBaseTransport | None = None,
        trust_env: bool | None = None,
        proxy: str = "",
    ) -> None:
        self.base_url = normalize_base_url(base_url or DEFAULT_BASE_URL)
        self.api_key = normalize_api_key(api_key)
        self.timeout = max(10.0, float(timeout))
        self.proxy_url = normalize_proxy_url(proxy)
        self.proxy_error = ""

        # 显式配置了插件代理时关闭 trust_env，避免环境变量混用导致漏走直连或错走代理。
        use_trust_env = (
            False
            if self.proxy_url
            else ((transport is None) if trust_env is None else trust_env)
        )
        self.trust_env_active = bool(use_trust_env)
        self.proxy_fallback_reason = ""

        headers = {
            "Accept": "application/json, image/*;q=0.9, */*;q=0.8",
            "User-Agent": USER_AGENT,
        }
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"

        timeout_config = httpx.Timeout(self.timeout, connect=10.0)
        download_timeout = httpx.Timeout(min(self.timeout, 60.0), connect=10.0)
        if self.proxy_url:
            if not _valid_proxy_url(self.proxy_url):
                self.proxy_error = (
                    f"代理地址格式无效：{_mask_proxy_url(self.proxy_url)}，"
                    "请使用 http://host:port 或 socks5://host:port。"
                )
            else:
                try:
                    self._http = httpx.AsyncClient(
                        headers=headers,
                        timeout=timeout_config,
                        follow_redirects=True,
                        transport=transport,
                        trust_env=False,
                        proxy=self.proxy_url,
                    )
                    self._download_http = httpx.AsyncClient(
                        timeout=download_timeout,
                        follow_redirects=True,
                        transport=transport,
                        trust_env=False,
                        proxy=self.proxy_url,
                    )
                    return
                except ImportError:
                    self.proxy_error = (
                        "使用 SOCKS 代理需要安装 socksio（pip install httpx[socks]），"
                        "或改用 http:// 代理地址。"
                    )
                except (httpx.InvalidURL, ValueError):
                    self.proxy_error = f"代理地址格式无效：{_mask_proxy_url(self.proxy_url)}"

        try:
            self._http = httpx.AsyncClient(
                headers=headers,
                timeout=timeout_config,
                follow_redirects=True,
                transport=transport,
                trust_env=use_trust_env,
            )
            # 下载图片使用独立客户端，避免把 API Key 泄露给第三方图床或 CDN。
            self._download_http = httpx.AsyncClient(
                timeout=download_timeout,
                follow_redirects=True,
                transport=transport,
                trust_env=use_trust_env,
            )
        except (httpx.InvalidURL, ValueError):
            # 部分环境的 NO_PROXY 含 httpx 无法解析的条目（如 [::1]），
            # 会让构造客户端直接抛异常。退回忽略环境代理，保证插件能启动。
            self.trust_env_active = False
            self.proxy_fallback_reason = "NO_PROXY 含无法解析条目，已退回直连"
            self._http = httpx.AsyncClient(
                headers=headers,
                timeout=timeout_config,
                follow_redirects=True,
                transport=transport,
                trust_env=False,
            )
            self._download_http = httpx.AsyncClient(
                timeout=download_timeout,
                follow_redirects=True,
                transport=transport,
                trust_env=False,
            )

    @property
    def configured(self) -> bool:
        return bool(self.base_url and self.api_key)

    @property
    def endpoint(self) -> str:
        return build_generate_endpoint(self.base_url)

    async def close(self) -> None:
        await self._http.aclose()
        await self._download_http.aclose()

    async def check_proxy(self) -> ProxyCheckReport:
        """无损探测代理环境、Cloudflare 穿透、API 鉴权与 HF 下载链路（0 积分）。"""
        proxy_env = _format_proxy_env()
        configured = _mask_proxy_url(self.proxy_url) if self.proxy_url else ""
        if self.proxy_error:
            return ProxyCheckReport(
                api_ok=False,
                hf_ok=False,
                trust_env=self.trust_env_active,
                proxy_env=proxy_env,
                api_probe=ProbeItem(False, self.proxy_error),
                hf_probe=ProbeItem(False, "未探测"),
                fallback_reason=self.proxy_fallback_reason,
                configured_proxy=configured,
            )
        if not self.base_url:
            missing = ProbeItem(False, "未配置服务地址")
            return ProxyCheckReport(
                api_ok=False,
                hf_ok=False,
                trust_env=self.trust_env_active,
                proxy_env=proxy_env,
                api_probe=missing,
                hf_probe=ProbeItem(False, "未探测"),
                fallback_reason=self.proxy_fallback_reason,
                configured_proxy=configured,
            )
        if not self.api_key:
            missing = ProbeItem(False, "未配置 API Key")
            return ProxyCheckReport(
                api_ok=False,
                hf_ok=False,
                trust_env=self.trust_env_active,
                proxy_env=proxy_env,
                api_probe=missing,
                hf_probe=ProbeItem(False, "未探测"),
                fallback_reason=self.proxy_fallback_reason,
                configured_proxy=configured,
            )

        api_probe, hf_probe = await asyncio.gather(
            self._probe_api_endpoint(),
            self._probe_hf_download(),
        )
        return ProxyCheckReport(
            api_ok=api_probe.ok,
            hf_ok=hf_probe.ok,
            trust_env=self.trust_env_active,
            proxy_env=proxy_env,
            api_probe=api_probe,
            hf_probe=hf_probe,
            fallback_reason=self.proxy_fallback_reason,
            configured_proxy=configured,
        )

    async def _probe_api_endpoint(self) -> ProbeItem:
        """用空提示词探测 POST /api/v1/generate_image，验证 CF 穿透与鉴权而不扣费。"""
        started = time.monotonic()
        try:
            response = await self._http.post(
                self.endpoint,
                json={"prompt": ""},
                headers={"Content-Type": "application/json"},
                timeout=httpx.Timeout(8.0, connect=5.0),
            )
        except httpx.TimeoutException:
            return ProbeItem(False, "连接超时", _elapsed_ms(started))
        except httpx.HTTPError as exc:
            return ProbeItem(False, f"无法连接：{exc}", _elapsed_ms(started))

        ms = _elapsed_ms(started)
        ray = _cf_ray(response)
        if _is_cloudflare_challenge(response):
            return ProbeItem(
                False,
                f"被 Cloudflare 人机验证拦截（HTTP {response.status_code}）",
                ms,
                cf_ray=ray,
                cf_blocked=True,
            )
        if response.status_code in {401, 403}:
            return ProbeItem(False, "已穿透网关，但 API Key 鉴权失败", ms, cf_ray=ray)
        if response.status_code >= 500:
            return ProbeItem(
                False, f"服务端异常（HTTP {response.status_code}）", ms, cf_ray=ray
            )
        return ProbeItem(
            True, f"可达且未被 Cloudflare 拦截（HTTP {response.status_code}）", ms, cf_ray=ray
        )

    async def _probe_hf_download(self) -> ProbeItem:
        """探测 Hugging Face 下载通道（梦羽成图链接多托管于 *.hf.space）。"""
        started = time.monotonic()
        try:
            response = await self._download_http.get(
                HF_PROBE_URL,
                headers={"User-Agent": USER_AGENT},
                timeout=httpx.Timeout(6.0, connect=4.0),
            )
        except httpx.TimeoutException:
            return ProbeItem(False, "连接 huggingface.co 超时", _elapsed_ms(started))
        except httpx.HTTPError as exc:
            return ProbeItem(False, f"无法连接 huggingface.co：{exc}", _elapsed_ms(started))

        ms = _elapsed_ms(started)
        ray = _cf_ray(response)
        if _is_cloudflare_challenge(response):
            return ProbeItem(
                False,
                f"huggingface.co 触发验证拦截（HTTP {response.status_code}）",
                ms,
                cf_ray=ray,
                cf_blocked=True,
            )
        if response.status_code >= 500:
            return ProbeItem(
                False, f"huggingface.co 异常（HTTP {response.status_code}）", ms, cf_ray=ray
            )
        return ProbeItem(True, f"可达（HTTP {response.status_code}）", ms, cf_ray=ray)

    async def check_connection(self) -> tuple[bool, str]:
        """探测服务与代理可用性（不调用收费生图，避免扣积分）。"""
        report = await self.check_proxy()
        return report.api_ok, report.short_status()

    async def generate(
        self,
        prompt: str,
        *,
        negative_prompt: str = "",
        width: int = 512,
        height: int = 512,
        steps: int = 20,
        cfg: float = 7.0,
        model_index: int = 0,
        seed: int = -1,
        image_source: str = "",
    ) -> list[GeneratedImage]:
        """调用 /api/v1/generate_image 生成或编辑图片。"""
        if self.proxy_error:
            raise ConfigError(self.proxy_error)
        clean_prompt = str(prompt or "").strip()
        if not clean_prompt:
            raise ConfigError("提示词不能为空。")
        if not self.base_url:
            raise ConfigError("尚未配置梦羽 AI Studio 服务地址。")
        if not self.api_key:
            raise ConfigError(
                "尚未配置梦羽 AI Studio API Key，请先到 https://sd.exacg.cc/userinfo 获取并在插件配置中填写。"
            )

        idx = int(model_index)
        spec = MODELS_BY_INDEX.get(idx)
        if spec is None:
            raise ConfigError(
                f"无效的模型索引：{idx}，请使用 0~15（可发送 /梦羽 模型 查看列表）。"
            )
        if spec.is_video:
            raise ConfigError(
                f"模型 [{spec.index}] {spec.name} 为视频模型；"
                "梦羽开发者 API 暂未开放视频接口，请到官网 https://sd.exacg.cc/ 使用。"
            )

        clean_image_source = str(image_source or "").strip()
        if idx == QWEN_EDIT_MODEL_INDEX or spec.requires_image_source:
            if not clean_image_source or not is_http_url(clean_image_source):
                raise ConfigError(
                    f"模型 [{idx}] {spec.name} 需要传入可访问的原图 URL（image_source）。"
                )

        safe_width = clamp_int(width, MIN_DIM, MAX_DIM)
        safe_height = clamp_int(height, MIN_DIM, MAX_DIM)
        safe_steps = clamp_int(steps, MIN_STEPS, MAX_STEPS)
        safe_cfg = round(clamp_float(cfg, MIN_CFG, MAX_CFG), 2)
        safe_seed = -1 if seed is None or int(seed) < 0 else int(seed)

        payload: dict[str, Any] = {
            "prompt": clean_prompt,
            "negative_prompt": str(negative_prompt or ""),
            "width": safe_width,
            "height": safe_height,
            "steps": safe_steps,
            "cfg": safe_cfg,
            "model_index": idx,
            "seed": safe_seed,
        }
        if clean_image_source:
            payload["image_source"] = clean_image_source

        label = "图片编辑" if clean_image_source else "生图"
        response = await self._post(self.endpoint, label=label, json=payload)
        return await self._parse_response(response)

    async def _post(
        self,
        url: str,
        *,
        label: str,
        json: Any,
    ) -> httpx.Response:
        try:
            response = await self._http.post(
                url,
                json=json,
                headers={"Content-Type": "application/json"},
            )
        except httpx.TimeoutException as exc:
            raise ApiError(
                f"请求{label}接口超时（{self.timeout:g} 秒），可调大插件配置中的请求超时。"
            ) from exc
        except httpx.HTTPError as exc:
            raise ApiError(f"无法连接{label}接口：{exc}") from exc

        if response.status_code >= 400:
            raise ApiError(
                self._http_error_message(response, label),
                status_code=response.status_code,
            )
        return response

    async def _parse_response(
        self, response: httpx.Response
    ) -> list[GeneratedImage]:
        content_type = response.headers.get("content-type", "")
        if content_type.lower().startswith("image/"):
            return [
                self._image_from_bytes(
                    response.content, content_type, "response"
                )
            ]

        sniffed = sniff_image_mime(response.content)
        if sniffed:
            return [
                self._image_from_bytes(response.content, sniffed, "response")
            ]

        try:
            body = response.json()
        except ValueError as exc:
            raise ApiError(
                "接口返回了非 JSON 内容（HTTP "
                f"{response.status_code}）：{truncate(response.text)}"
            ) from exc

        if isinstance(body, dict) and _looks_like_error_body(body):
            raise ApiError(self._json_error_message(body))

        images = await self._images_from_body(body)
        if not images:
            if isinstance(body, dict):
                msg = _message_from_error(body)
                if msg:
                    raise ApiError(msg)
            raise ApiError(
                "接口没有返回可用图片，返回内容："
                f"{truncate(response.text)}"
            )
        return images

    async def _images_from_body(self, body: Any) -> list[GeneratedImage]:
        top_seed = _extract_seed(body)
        candidates: list[tuple[str, int | None]] = []
        for value, item_seed in _iter_image_candidates(
            body, inherited_seed=top_seed
        ):
            text = value.strip()
            if not text:
                continue
            if not (
                text.startswith(("http://", "https://", "data:", "/"))
                or _looks_like_base64(text)
                or _looks_like_relative_image_url(text)
            ):
                continue
            candidates.append((text, item_seed))
            if len(candidates) >= 8:
                break

        images: list[GeneratedImage] = []
        errors: list[str] = []
        for candidate, item_seed in candidates:
            try:
                image = await self._load_candidate(candidate, seed=item_seed)
            except ApiError as exc:
                errors.append(str(exc))
                continue
            images.append(image)

        if not images and errors:
            raise ApiError(errors[0])
        return images

    async def _load_candidate(
        self, value: str, *, seed: int | None = None
    ) -> GeneratedImage:
        if value.startswith("data:"):
            return self._image_from_data_uri(value, seed=seed)
        if value.startswith(("http://", "https://")):
            return await self._download_image(value, seed=seed)
        if value.startswith("/") or _looks_like_relative_image_url(value):
            return await self._download_image(
                self._absolute_url(value), seed=seed
            )

        data = _decode_base64(value)
        if not data:
            raise ApiError("接口返回的 base64 图片数据无法解码。")
        return self._image_from_bytes(data, "", "base64", seed=seed)

    def _image_from_data_uri(
        self, value: str, *, seed: int | None = None
    ) -> GeneratedImage:
        header, separator, payload = value.partition(",")
        if not separator or ";base64" not in header.lower():
            raise ApiError("接口返回了不支持的 data URI 图片格式。")
        data = _decode_base64(payload)
        if not data:
            raise ApiError("接口返回的 data URI 图片数据无法解码。")
        mime = header[5:].split(";", 1)[0].strip()
        return self._image_from_bytes(data, mime, "data-uri", seed=seed)

    def _image_from_bytes(
        self,
        data: bytes,
        mime_type: str,
        source: str,
        *,
        seed: int | None = None,
    ) -> GeneratedImage:
        if not data:
            raise ApiError("接口返回了空图片。")
        if len(data) > MAX_IMAGE_BYTES:
            raise ApiError(
                "图片体积超过 "
                f"{MAX_IMAGE_BYTES // (1024 * 1024)} MB，已拒绝保存。"
            )

        sniffed = sniff_image_mime(data)
        declared = (mime_type or "").split(";", 1)[0].strip().lower()
        if not sniffed and not declared.startswith("image/"):
            raise ApiError("接口返回的数据不是可识别的图片。")
        return GeneratedImage(
            data=data,
            mime_type=sniffed or declared or "image/png",
            source=source,
            seed=seed,
        )

    def _absolute_url(self, value: str) -> str:
        parts = urlsplit(self.base_url)
        origin = f"{parts.scheme}://{parts.netloc}/"
        return urljoin(origin, value.lstrip("/"))

    async def _download_image(
        self, url: str, *, seed: int | None = None
    ) -> GeneratedImage:
        headers = {"User-Agent": USER_AGENT}
        if self.api_key and _same_origin(url, self.base_url):
            headers["Authorization"] = f"Bearer {self.api_key}"

        try:
            response = await self._download_http.get(url, headers=headers)
        except httpx.TimeoutException as exc:
            raise ApiError("下载生成图片超时。") from exc
        except httpx.HTTPError as exc:
            raise ApiError(f"下载生成图片失败：{exc}") from exc

        if response.status_code != 200:
            raise ApiError(
                f"下载生成图片失败（HTTP {response.status_code}）。"
            )
        return self._image_from_bytes(
            response.content,
            response.headers.get("content-type", ""),
            url,
            seed=seed,
        )

    @staticmethod
    def _http_error_message(
        response: httpx.Response, label: str = "生图"
    ) -> str:
        code = response.status_code
        if _is_cloudflare_challenge(response):
            node = _cf_node(_cf_ray(response))
            node_hint = f"，节点 {node}" if node else ""
            return (
                f"请求被 Cloudflare 人机验证拦截（HTTP {code}{node_hint}），"
                "当前代理或出口 IP 不可用，请更换代理节点后重试。"
            )
        detail = _response_error_detail(response)
        if code in {401, 403}:
            prefix = "接口鉴权失败，请检查 API Key"
        elif code == 402:
            prefix = "账户积分不足（HTTP 402）"
        elif code == 404:
            prefix = "接口地址不存在（HTTP 404），请检查服务地址"
        elif code == 429:
            prefix = "请求过于频繁或额度不足（HTTP 429）"
        elif code >= 500:
            if "ZeroGPU runs limit" in detail:
                return (
                    f"{label}服务异常（HTTP {code}）：梦羽上游 Hugging Face ZeroGPU 算力配额已满"
                    "（多与当前代理出口 IP 或节点负载有关），请尝试更换代理节点、切换模型或稍后再试。"
                )
            prefix = f"{label}服务异常（HTTP {code}）"
        else:
            prefix = f"接口返回 HTTP {code}"
        return f"{prefix}：{detail}" if detail else prefix

    @staticmethod
    def _json_error_message(body: Any) -> str:
        return _message_from_error(body) or truncate(str(body))


def _extract_seed(obj: Any) -> int | None:
    if not isinstance(obj, dict):
        return None
    raw = obj.get("seed")
    if isinstance(raw, bool) or raw is None:
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def _looks_like_error_body(body: dict[str, Any]) -> bool:
    if body.get("error"):
        return True
    if body.get("success") is False or body.get("ok") is False:
        return True
    status = body.get("status")
    if isinstance(status, str) and status.lower() in {"error", "failed", "fail"}:
        return True
    code = body.get("code")
    if isinstance(code, int) and code not in {0, 200} and not _has_image_payload(body):
        return True
    return False


def _has_image_payload(body: dict[str, Any]) -> bool:
    for key in (
        "url",
        "image_url",
        "img_url",
        "b64_json",
        "b64",
        "base64",
        "image_base64",
        "image",
        "images",
        "urls",
        "data",
        "output",
        "result",
        "results",
    ):
        if body.get(key):
            return True
    return False


def _iter_image_candidates(
    value: Any, depth: int = 0, inherited_seed: int | None = None
) -> Iterator[tuple[str, int | None]]:
    """从常见响应结构中惰性提取 (图片字段, seed)。"""
    if depth > 5:
        return
    if isinstance(value, str):
        yield value, inherited_seed
        return
    if isinstance(value, list):
        for item in value:
            yield from _iter_image_candidates(
                item, depth + 1, inherited_seed=inherited_seed
            )
        return
    if not isinstance(value, dict):
        return

    local_seed = _extract_seed(value)
    if local_seed is None:
        local_seed = inherited_seed

    for key in ("b64_json", "b64", "base64", "image_base64", "img_base64"):
        item = value.get(key)
        if isinstance(item, str) and item.strip():
            yield item, local_seed
            return
    for key in ("url", "image_url", "img_url", "src", "download_url", "file_url"):
        item = value.get(key)
        if isinstance(item, str) and item.strip():
            yield item, local_seed
            return

    image = value.get("image")
    if isinstance(image, str) and image.strip():
        yield image, local_seed
        return
    if isinstance(image, (dict, list)):
        yield from _iter_image_candidates(
            image, depth + 1, inherited_seed=local_seed
        )
        return

    for key in ("data", "images", "urls", "output", "result", "results"):
        if key in value:
            yield from _iter_image_candidates(
                value[key], depth + 1, inherited_seed=local_seed
            )


def _looks_like_base64(value: str) -> bool:
    compact = re.sub(r"\s+", "", value)
    if len(compact) < 24:
        return False
    return bool(re.fullmatch(r"[A-Za-z0-9+/=_-]+", compact))


def _looks_like_relative_image_url(value: str) -> bool:
    return bool(
        re.search(
            r"\.(?:png|jpe?g|webp|gif|bmp|avif)(?:\?.*)?$",
            value,
            flags=re.IGNORECASE,
        )
    )


def _decode_base64(value: str) -> bytes:
    compact = re.sub(r"\s+", "", value or "")
    if not compact:
        return b""
    if len(compact) > MAX_IMAGE_BYTES * 4 // 3 + 16:
        return b""
    compact = compact.replace("-", "+").replace("_", "/")
    compact += "=" * (-len(compact) % 4)
    try:
        return base64.b64decode(compact, validate=True)
    except (binascii.Error, ValueError):
        return b""


def _same_origin(url: str, base_url: str) -> bool:
    left = _origin(url)
    right = _origin(base_url)
    return bool(left and right and left == right)


def _origin(url: str) -> tuple[str, str, int] | None:
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return None
    if not parts.hostname:
        return None
    if port is None:
        port = 443 if parts.scheme.lower() == "https" else 80
    return parts.scheme.lower(), parts.hostname.lower(), port


def _response_error_detail(response: httpx.Response) -> str:
    try:
        return _message_from_error(response.json()) or truncate(response.text)
    except ValueError:
        return truncate(response.text)


def _message_from_error(body: Any) -> str:
    if not isinstance(body, dict):
        return ""
    error = body.get("error")
    if isinstance(error, dict):
        message = error.get("message") or error.get("detail") or error.get("code")
        if message:
            return truncate(message)
    elif isinstance(error, str) and error.strip():
        return truncate(error)
    for key in ("message", "detail", "msg", "reason"):
        message = body.get(key)
        if isinstance(message, str) and message.strip():
            return truncate(message)
    return ""


def _elapsed_ms(started: float) -> int:
    return max(1, int(round((time.monotonic() - started) * 1000)))


def _cf_ray(response: httpx.Response) -> str:
    return str(response.headers.get("cf-ray") or "").strip()


def _cf_node(ray: str) -> str:
    if "-" not in ray:
        return ""
    return ray.rsplit("-", 1)[-1].strip().upper()


def _is_cloudflare_challenge(response: httpx.Response) -> bool:
    if str(response.headers.get("cf-mitigated") or "").strip().lower() == "challenge":
        return True
    ctype = str(response.headers.get("content-type") or "").lower()
    if "text/html" not in ctype:
        return False
    snippet = response.text[:4096]
    return any(
        marker in snippet
        for marker in ("Just a moment...", "challenges.cloudflare.com", "_cf_chl_opt")
    )


def _valid_proxy_url(raw: str) -> bool:
    try:
        parts = urlsplit(raw)
    except ValueError:
        return False
    return parts.scheme.lower() in {"http", "https", "socks5", "socks5h", "socks4"} and bool(parts.hostname)


def _mask_proxy_url(raw: str) -> str:
    text = raw.strip()
    if not text:
        return ""
    try:
        parts = urlsplit(text)
    except ValueError:
        return text
    if not parts.username and not parts.password:
        return text
    host = parts.hostname or ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    netloc = f"***@{host}"
    if parts.port is not None:
        netloc = f"{netloc}:{parts.port}"
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


def _format_proxy_env() -> str:
    entries: list[str] = []
    for name in ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "NO_PROXY"):
        val = os.environ.get(name) or os.environ.get(name.lower()) or ""
        val = val.strip()
        if not val:
            continue
        shown = val if name == "NO_PROXY" else _mask_proxy_url(val)
        entries.append(f"{name}={shown}")
    return "；".join(entries)

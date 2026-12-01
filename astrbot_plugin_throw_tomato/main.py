"""扔番茄 AstrBot 插件。"""

from __future__ import annotations

import asyncio
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.message_components import Image, Reply
from astrbot.api.star import Context, Star, register

if __package__:
    from .processor import CompositedImage, throw_tomato_on_image
else:
    from processor import CompositedImage, throw_tomato_on_image

try:
    from astrbot.core.utils.astrbot_path import get_astrbot_plugin_data_path
except Exception:  # pragma: no cover - 兼容旧版 AstrBot

    def get_astrbot_plugin_data_path() -> str:
        return str(Path.cwd() / "data" / "plugin_data")


PLUGIN_NAME = "astrbot_plugin_throw_tomato"
TRIGGER_WORD = "扔番茄"
CANCEL_WORDS = {"取消", "算了", "不扔了", "cancel"}
_CLEANUP_INTERVAL_SECONDS = 3600.0


@dataclass(frozen=True)
class RuntimeSettings:
    allow_group: bool
    pending_timeout_seconds: int
    tomato_scale_min: float
    tomato_scale_max: float
    center_offset_ratio: float
    random_rotate: bool
    retention_hours: int


@dataclass
class PendingTomato:
    expires_at: float


@register(
    PLUGIN_NAME,
    "hexbkyoma",
    "发送「扔番茄」后回复「上图！」，在用户发送的图片中心随机位置贴上番茄图并返回",
    "1.0.0",
)
class ThrowTomatoPlugin(Star):
    def __init__(
        self, context: Context, config: AstrBotConfig | None = None
    ) -> None:
        super().__init__(context)
        self.config = config if config is not None else {}
        self.tomato_path = Path(__file__).resolve().parent / "assets" / "tomato.png"
        self.output_dir = Path(get_astrbot_plugin_data_path()) / PLUGIN_NAME / "images"
        self._pending: dict[str, PendingTomato] = {}
        self._last_cleanup = 0.0
        self._cleanup_lock = asyncio.Lock()

        if not self.tomato_path.is_file():
            logger.warning("扔番茄插件缺少素材文件：%s", self.tomato_path)
        else:
            logger.info("扔番茄插件已加载。")

    def _cfg_bool(self, key: str, default: bool) -> bool:
        value = self.config.get(key, default)
        if isinstance(value, bool):
            return value
        if value is None:
            return default
        if isinstance(value, (int, float)):
            return bool(value)
        text = str(value).strip().lower()
        if text in {"1", "true", "yes", "on", "是", "开", "启用"}:
            return True
        if text in {"0", "false", "no", "off", "否", "关", "禁用"}:
            return False
        return default

    def _cfg_int(self, key: str, default: int, minimum: int, maximum: int) -> int:
        try:
            value = int(self.config.get(key, default))
        except (TypeError, ValueError):
            value = default
        return max(minimum, min(maximum, value))

    def _cfg_float(
        self, key: str, default: float, minimum: float, maximum: float
    ) -> float:
        try:
            value = float(self.config.get(key, default))
        except (TypeError, ValueError):
            value = default
        return max(minimum, min(maximum, value))

    def _read_settings(self) -> RuntimeSettings:
        scale_min = self._cfg_float("tomato_scale_min", 0.32, 0.05, 0.9)
        scale_max = self._cfg_float("tomato_scale_max", 0.48, scale_min, 0.95)
        return RuntimeSettings(
            allow_group=self._cfg_bool("allow_group", True),
            pending_timeout_seconds=self._cfg_int(
                "pending_timeout_seconds", 180, 15, 3600
            ),
            tomato_scale_min=scale_min,
            tomato_scale_max=scale_max,
            center_offset_ratio=self._cfg_float("center_offset_ratio", 0.18, 0.0, 0.45),
            random_rotate=self._cfg_bool("random_rotate", True),
            retention_hours=self._cfg_int("image_retention_hours", 24, 1, 24 * 30),
        )

    @staticmethod
    def _get_message_text(event: AstrMessageEvent) -> str:
        getter = getattr(event, "get_message_str", None)
        if callable(getter):
            raw = getter()
            if isinstance(raw, str):
                return raw.strip()
        raw = getattr(event, "message_str", "")
        return str(raw or "").strip()

    @staticmethod
    def _pending_key(event: AstrMessageEvent) -> str:
        origin = getattr(event, "unified_msg_origin", "") or str(
            getattr(event, "session", "")
        )
        sender = ""
        get_sender_id = getattr(event, "get_sender_id", None)
        if callable(get_sender_id):
            sender = str(get_sender_id() or "")
        return f"{origin}:{sender}"

    @staticmethod
    def _is_group_event(event: AstrMessageEvent) -> bool:
        get_group_id = getattr(event, "get_group_id", None)
        if callable(get_group_id):
            return bool(get_group_id())
        return False

    @staticmethod
    def _is_trigger_text(text: str) -> bool:
        cleaned = text.strip().lstrip("/!！").strip()
        return cleaned == TRIGGER_WORD

    @staticmethod
    def _is_cancel_text(text: str) -> bool:
        cleaned = text.strip(" \t\r\n。.!！?？/").lower()
        return cleaned in CANCEL_WORDS

    @staticmethod
    def _mark_handled(event: AstrMessageEvent) -> None:
        setattr(event, "_throw_tomato_handled", True)
        should_call_llm = getattr(event, "should_call_llm", None)
        if callable(should_call_llm):
            should_call_llm(False)
        stop_event = getattr(event, "stop_event", None)
        if callable(stop_event):
            stop_event()

    @filter.command("扔番茄")
    async def cmd_throw_tomato(self, event: AstrMessageEvent):
        """响应 /扔番茄 指令。"""
        if getattr(event, "_throw_tomato_handled", False):
            return
        async for result in self._start_tomato_flow(event):
            yield result

    @filter.event_message_type(filter.EventMessageType.ALL)
    async def on_message(self, event: AstrMessageEvent):
        """处理无前缀「扔番茄」触发以及等待发图阶段的后续图片。"""
        if getattr(event, "_throw_tomato_handled", False):
            return

        settings = self._read_settings()
        if self._is_group_event(event) and not settings.allow_group:
            return

        text = self._get_message_text(event)
        key = self._pending_key(event)
        now = time.monotonic()

        pending = self._pending.get(key)
        if pending is not None and pending.expires_at <= now:
            self._pending.pop(key, None)
            pending = None

        if self._is_trigger_text(text):
            async for result in self._start_tomato_flow(event, settings=settings):
                yield result
            return

        if pending is None:
            return

        if text and self._is_cancel_text(text):
            self._pending.pop(key, None)
            self._mark_handled(event)
            yield event.plain_result("已取消扔番茄。")
            return

        images = await self._collect_images(event)
        if not images:
            return

        self._pending.pop(key, None)
        self._mark_handled(event)
        async for result in self._process_and_reply(event, images[0], settings):
            yield result

    async def _start_tomato_flow(
        self,
        event: AstrMessageEvent,
        *,
        settings: RuntimeSettings | None = None,
    ):
        if settings is None:
            settings = self._read_settings()

        if self._is_group_event(event) and not settings.allow_group:
            return

        self._mark_handled(event)
        images = await self._collect_images(event)
        if images:
            self._pending.pop(self._pending_key(event), None)
            async for result in self._process_and_reply(event, images[0], settings):
                yield result
            return

        self._remember_pending(self._pending_key(event), settings.pending_timeout_seconds)
        yield event.plain_result("上图！")

    def _remember_pending(self, key: str, timeout_seconds: int) -> None:
        now = time.monotonic()
        if len(self._pending) > 256:
            self._pending = {
                k: v for k, v in self._pending.items() if v.expires_at > now
            }
        self._pending[key] = PendingTomato(expires_at=now + timeout_seconds)

    async def _process_and_reply(
        self,
        event: AstrMessageEvent,
        image_bytes: bytes,
        settings: RuntimeSettings,
    ):
        try:
            composited: CompositedImage = await asyncio.to_thread(
                throw_tomato_on_image,
                image_bytes,
                self.tomato_path,
                scale_min=settings.tomato_scale_min,
                scale_max=settings.tomato_scale_max,
                center_offset_ratio=settings.center_offset_ratio,
                random_rotate=settings.random_rotate,
            )
            out_path = await self._save_output(composited.data, composited.extension)
            await self._maybe_cleanup(settings.retention_hours)
        except Exception as exc:
            logger.exception("扔番茄图片处理失败: %s", exc)
            yield event.plain_result(
                "图片处理失败，请换一张常见格式的图片（PNG/JPG/WEBP/GIF）再试试。"
            )
            return

        yield event.image_result(str(out_path))

    async def _save_output(self, data: bytes, extension: str) -> Path:
        await asyncio.to_thread(self.output_dir.mkdir, parents=True, exist_ok=True)
        filename = f"{time.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:8]}.{extension}"
        path = self.output_dir / filename
        await asyncio.to_thread(path.write_bytes, data)
        return path

    async def _maybe_cleanup(self, retention_hours: int) -> None:
        now = time.monotonic()
        if now - self._last_cleanup < _CLEANUP_INTERVAL_SECONDS:
            return
        async with self._cleanup_lock:
            now = time.monotonic()
            if now - self._last_cleanup < _CLEANUP_INTERVAL_SECONDS:
                return
            self._last_cleanup = now
            await asyncio.to_thread(self._cleanup_sync, retention_hours)

    def _cleanup_sync(self, retention_hours: int) -> None:
        if not self.output_dir.is_dir():
            return
        cutoff = time.time() - max(1, retention_hours) * 3600
        try:
            entries = list(self.output_dir.iterdir())
        except OSError:
            return
        for path in entries:
            if path.is_symlink() or not path.is_file():
                continue
            try:
                if path.stat().st_mtime < cutoff:
                    path.unlink()
            except OSError:
                continue

    @staticmethod
    def _extract_image_components(event: AstrMessageEvent) -> list[Image]:
        message_obj = getattr(event, "message_obj", None)
        message = getattr(message_obj, "message", None) or []
        components: list[Image] = []
        for component in message:
            if isinstance(component, Image):
                components.append(component)
            elif isinstance(component, Reply):
                chain = getattr(component, "chain", None)
                if isinstance(chain, (list, tuple)):
                    components.extend(
                        item for item in chain if isinstance(item, Image)
                    )
        return components

    async def _collect_images(self, event: AstrMessageEvent) -> list[bytes]:
        components = self._extract_image_components(event)
        images: list[bytes] = []
        for component in components:
            data = await self._read_image(component)
            if data:
                images.append(data)
        return images

    @staticmethod
    async def _read_image(component: Image) -> bytes:
        converter = getattr(component, "convert_to_file_path", None)
        if callable(converter):
            try:
                path = await converter()
                if path:
                    data = await asyncio.to_thread(Path(path).read_bytes)
                    if data:
                        return data
            except Exception:
                logger.debug("转换消息图片失败，尝试本地路径", exc_info=True)

        for attr in ("path", "file"):
            value = getattr(component, attr, "")
            if not isinstance(value, str) or not value:
                continue
            candidate = value[7:] if value.startswith("file://") else value
            try:
                path = Path(candidate)
                if path.is_file():
                    return await asyncio.to_thread(path.read_bytes)
            except OSError:
                continue
        return b""

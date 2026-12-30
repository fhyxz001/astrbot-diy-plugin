"""AstrBot ChatGPT2API 生图插件。"""

from __future__ import annotations

import asyncio
import math
import time
from dataclasses import dataclass
from pathlib import Path

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.message_components import Image, Plain, Reply
from astrbot.api.star import Context, Star, register

if __package__:
    # AstrBot 以 data.plugins.<插件目录>.main 的形式导入插件
    from .core.client import ChatGpt2ApiClient
    from .core.errors import ImageGenerationError
    from .core.storage import ImageStore
    from .core.utils import (
        CONTINUE_EDIT_COMMANDS,
        DEFAULT_COMMANDS,
        EDIT_COMMANDS,
        HELP_SUBCOMMANDS,
        MAX_IMAGE_BYTES,
        STATUS_SUBCOMMANDS,
        InlineOptions,
        extract_prompt,
        guess_image_extension,
        is_cancel_edit,
        is_use_last_image,
        parse_inline_options,
        starts_with_command,
    )
else:  # 兼容直接运行/独立调试
    from core.client import ChatGpt2ApiClient
    from core.errors import ImageGenerationError
    from core.storage import ImageStore
    from core.utils import (
        CONTINUE_EDIT_COMMANDS,
        DEFAULT_COMMANDS,
        EDIT_COMMANDS,
        HELP_SUBCOMMANDS,
        MAX_IMAGE_BYTES,
        STATUS_SUBCOMMANDS,
        InlineOptions,
        extract_prompt,
        guess_image_extension,
        is_cancel_edit,
        is_use_last_image,
        parse_inline_options,
        starts_with_command,
    )

try:
    from astrbot.core.utils.astrbot_path import get_astrbot_plugin_data_path
except Exception:  # pragma: no cover - 兼容旧版 AstrBot

    def get_astrbot_plugin_data_path() -> str:
        return str(Path.cwd() / "data" / "plugin_data")


PLUGIN_NAME = "astrbot_plugin_chatgpt2api_image"
MAX_PROMPT_LENGTH = 4000
# 发送 /改图 提示词后，等待用户补发图片的有效时间。
PENDING_EDIT_TTL = 300.0
# “先发图后发 /改图”时自动关联最近来图的时间窗口。
RECENT_INCOMING_AUTO_TTL = 120.0
ALL_COMMANDS = DEFAULT_COMMANDS + EDIT_COMMANDS + CONTINUE_EDIT_COMMANDS


@dataclass(frozen=True)
class RuntimeSettings:
    base_url: str
    api_key: str
    model: str
    image_count: int
    size: str
    quality: str
    request_timeout: int
    cooldown_seconds: int
    allow_group: bool
    retention_hours: int
    max_concurrency: int
    last_image_ttl: int
    show_progress_hint: bool
    merge_multi_images: bool
    show_revised_prompt: bool
    enable_llm_tool: bool
    upload_to_image_host: bool = False

    @property
    def client_signature(self) -> tuple[str, str, str, int, str, str]:
        return (
            self.base_url,
            self.api_key,
            self.model,
            self.request_timeout,
            self.size,
            self.quality,
        )


@dataclass
class PendingEdit:
    prompt: str
    expires_at: float
    inline: InlineOptions | None = None


@dataclass
class CachedImage:
    path: Path
    created_at: float
    expires_at: float


@dataclass
class RecentIncoming:
    components: list[Image]
    created_at: float
    expires_at: float


HELP_TEXT = """ChatGPT2API 生图与改图
/st <提示词>      根据提示词生成图片（带图或引用图时自动改图）
/改图 <提示词>    编辑图片；未带图时支持等待补发，或回复「用上一张」
/微调 <提示词>    直接基于上一张生成/编辑的图片继续修改
/st 状态          查看当前模型、参数配置与服务连通状态
/st 帮助          查看本说明

快捷参数（可选，写在提示词末尾或中间均可）：
· 数量：--n 2          （1-4 张）
· 比例：--ar 16:9      （支持 1:1 / 16:9 / 9:16 / 3:2 / 2:3）
· 尺寸：--size 1024x1536  或 --横屏 / --竖屏 / --方图
· 质量：--q high       （low / medium / high / auto，或 --高清）
· 图床：--图床 / --upload（上传至公共图床并附带链接，--不上传 可单次关闭）

改图技巧：
1. 先发 /改图 提示词，再发图片（等待期间可回复「取消」或「用上一张」）；
2. 微信等平台也可先发图片，2 分钟内再发 /改图 提示词即可自动关联。

也可以使用 /生图、/绘图，或 /修图、/图片编辑、/继续改。"""


@register(
    PLUGIN_NAME,
    "DIY",
    "通过 ChatGPT2API 的 OpenAI 兼容接口，用 /st 生成图片或用 /改图 编辑图片",
    "0.3.0",
)
class ChatGpt2ApiImagePlugin(Star):
    # Optional host guard; standalone calls are always current.
    interaction_current = staticmethod(lambda: True)

    def __init__(
        self, context: Context, config: AstrBotConfig | None = None
    ) -> None:
        super().__init__(context)
        self.config = config if config is not None else {}

        settings = self._read_settings()
        self._apply_settings_fields(settings)
        self._client_signature = settings.client_signature
        self.client = self._build_client(settings)

        data_dir = Path(get_astrbot_plugin_data_path()) / PLUGIN_NAME
        self.store = ImageStore(
            data_dir / "images",
            retention_hours=settings.retention_hours,
        )

        self._max_concurrency = settings.max_concurrency
        self._semaphore = asyncio.Semaphore(settings.max_concurrency)
        self._active_tasks = 0
        self._queued_tasks = 0
        self._cooldown_lock = asyncio.Lock()
        self._cooldowns: dict[str, float] = {}
        self._pending_edits: dict[str, PendingEdit] = {}
        self._last_generated: dict[str, CachedImage] = {}
        self._recent_incoming: dict[str, RecentIncoming] = {}

        logger.info(
            "ChatGPT2API 生图插件已加载：%s（模型：%s）",
            self.client.base_url or "未配置服务地址",
            self.client.model or "未配置模型",
        )

    def _config_text(self, key: str) -> str:
        return str(self.config.get(key) or "").strip()

    def _config_bool(self, key: str, default: bool) -> bool:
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

    def _config_int(
        self,
        key: str,
        default: int,
        minimum: int,
        maximum: int,
    ) -> int:
        try:
            value = int(self.config.get(key, default))
        except (TypeError, ValueError):
            value = default
        return max(minimum, min(maximum, value))

    def _read_settings(self) -> RuntimeSettings:
        return RuntimeSettings(
            base_url=self._config_text("base_url"),
            api_key=self._config_text("api_key"),
            model=self._config_text("model") or "gpt-image-2.6",
            image_count=self._config_int("image_count", 1, 1, 4),
            size=self._config_text("size"),
            quality=self._config_text("quality"),
            request_timeout=self._config_int("request_timeout", 120, 10, 600),
            cooldown_seconds=self._config_int("cooldown_seconds", 10, 0, 600),
            allow_group=self._config_bool("allow_group", True),
            retention_hours=self._config_int("image_retention_hours", 24, 1, 24 * 30),
            max_concurrency=self._config_int("max_concurrency", 2, 1, 8),
            last_image_ttl=self._config_int("last_image_ttl", 600, 60, 3600),
            show_progress_hint=self._config_bool("show_progress_hint", True),
            merge_multi_images=self._config_bool("merge_multi_images", True),
            show_revised_prompt=self._config_bool("show_revised_prompt", False),
            enable_llm_tool=self._config_bool("enable_llm_tool", True),
            upload_to_image_host=self._config_bool("upload_to_image_host", False),
        )

    def _apply_settings_fields(self, settings: RuntimeSettings) -> None:
        self.image_count = settings.image_count
        self.request_timeout = settings.request_timeout
        self.cooldown_seconds = settings.cooldown_seconds
        self.allow_group = settings.allow_group

    @staticmethod
    def _build_client(settings: RuntimeSettings) -> ChatGpt2ApiClient:
        return ChatGpt2ApiClient(
            base_url=settings.base_url,
            api_key=settings.api_key,
            model=settings.model,
            timeout=float(settings.request_timeout),
            size=settings.size,
            quality=settings.quality,
        )

    async def _sync_settings(self) -> RuntimeSettings:
        """每次处理请求前热读取配置，WebUI 修改后无需重载插件。"""
        settings = self._read_settings()
        self._apply_settings_fields(settings)
        self.store.retention_hours = settings.retention_hours

        if settings.client_signature != self._client_signature:
            old_client = self.client
            self.client = self._build_client(settings)
            self._client_signature = settings.client_signature
            try:
                await old_client.close()
            except Exception:
                logger.debug("关闭旧 ChatGPT2API 客户端失败", exc_info=True)

        if (
            settings.max_concurrency != self._max_concurrency
            and self._active_tasks == 0
            and self._queued_tasks == 0
        ):
            self._max_concurrency = settings.max_concurrency
            self._semaphore = asyncio.Semaphore(settings.max_concurrency)
        return settings

    @filter.command("st", alias={"生图", "绘图"})
    async def generate_image(self, event: AstrMessageEvent):
        """根据提示词生成图片；附带或引用图片时改为编辑该图片。"""
        self._pending_edits.pop(self._pending_key(event), None)
        settings = await self._sync_settings()
        raw_prompt = extract_prompt(event.message_str, DEFAULT_COMMANDS)
        lowered = raw_prompt.lower()
        if not raw_prompt or lowered in HELP_SUBCOMMANDS:
            yield event.plain_result(HELP_TEXT)
            return
        if lowered in STATUS_SUBCOMMANDS:
            yield event.plain_result(await self._build_status_text(settings))
            return

        inline = parse_inline_options(raw_prompt, max_count=4)
        if not inline.prompt:
            yield event.plain_result(
                "请在参数后面填写提示词，例如：/st 一只橘猫 --ar 16:9"
            )
            return

        async for result in self._handle_request(
            event, inline.prompt, inline=inline, settings=settings
        ):
            yield result

    @filter.command("改图", alias={"修图", "图片编辑", "edit"})
    async def edit_image(self, event: AstrMessageEvent):
        """编辑图片。未携带图片时会关联刚发的图片或等待补发。"""
        key = self._pending_key(event)
        self._pending_edits.pop(key, None)
        settings = await self._sync_settings()
        raw_prompt = extract_prompt(event.message_str, EDIT_COMMANDS)
        lowered = raw_prompt.lower()
        if not raw_prompt or lowered in HELP_SUBCOMMANDS:
            yield event.plain_result(HELP_TEXT)
            return
        if lowered in STATUS_SUBCOMMANDS:
            yield event.plain_result(await self._build_status_text(settings))
            return

        inline = parse_inline_options(raw_prompt, max_count=4)
        if not inline.prompt:
            yield event.plain_result(
                "请填写编辑要求，例如：/改图 把背景改成夜景 --n 2"
            )
            return

        async for result in self._handle_request(
            event,
            inline.prompt,
            require_image=True,
            inline=inline,
            settings=settings,
        ):
            yield result

    @filter.command("微调", alias={"继续改"})
    async def continue_edit_image(self, event: AstrMessageEvent):
        """直接基于最近一次生成或编辑的图片继续修改。"""
        key = self._pending_key(event)
        self._pending_edits.pop(key, None)
        settings = await self._sync_settings()
        raw_prompt = extract_prompt(event.message_str, CONTINUE_EDIT_COMMANDS)
        lowered = raw_prompt.lower()
        if not raw_prompt or lowered in HELP_SUBCOMMANDS:
            yield event.plain_result(HELP_TEXT)
            return
        if lowered in STATUS_SUBCOMMANDS:
            yield event.plain_result(await self._build_status_text(settings))
            return

        inline = parse_inline_options(raw_prompt, max_count=4)
        if not inline.prompt:
            yield event.plain_result("请填写微调要求，例如：/微调 加上太阳镜")
            return

        images = await self._collect_images(event)
        previous = None
        if not images:
            bridge = getattr(self, '_image_bridge', None)
            previous = bridge.previous(event) if bridge else None
            last_bytes = (await previous.read() if previous is not None
                          else await self._load_last_generated(key))
            if previous is not None and not last_bytes:
                yield event.plain_result('上一张成图已不可用，请重新发送原图。')
                return
            if last_bytes:
                images = [last_bytes]
            else:
                # 若没有近期成图，则降级为普通 /改图 流程（检查最近来图或进入等待）。
                async for result in self._handle_request(
                    event,
                    inline.prompt,
                    require_image=True,
                    inline=inline,
                    settings=settings,
                    fallback_notice="📭 暂无可继续微调的近期成图，已转为改图模式。",
                ):
                    yield result
                return

        async for result in self._handle_request(
            event,
            inline.prompt,
            require_image=True,
            images=images,
            inline=inline,
            settings=settings,
            bridge_origin=previous.identity if previous else None,
        ):
            yield result

    @filter.event_message_type(filter.EventMessageType.ALL)
    async def handle_pending_edit_image(self, event: AstrMessageEvent):
        """处理待改图用户的取消/用上一张/补发图片，以及缓存“先图后文”来图。"""
        if starts_with_command(event.message_str, ALL_COMMANDS):
            return

        key = self._pending_key(event)
        now = time.monotonic()
        pending = self._pending_edits.get(key)

        if pending is not None:
            if pending.expires_at <= now:
                self._pending_edits.pop(key, None)
                pending = None
            else:
                if is_cancel_edit(event.message_str):
                    self._pending_edits.pop(key, None)
                    event.should_call_llm(False)
                    event.stop_event()
                    yield event.plain_result("👌 已取消本次改图。")
                    return

                if is_use_last_image(event.message_str):
                    bridge = getattr(self, '_image_bridge', None)
                    previous = bridge.previous(event) if bridge else None
                    last_bytes = await previous.read() if previous else await self._load_last_generated(key)
                    if not self.interaction_current():
                        return
                    event.should_call_llm(False)
                    event.stop_event()
                    if not last_bytes:
                        yield event.plain_result(
                            "⚠️ 上一张图片已过期或不存在，请发送一张新图片，或回复「取消」。"
                        )
                        return
                    self._pending_edits.pop(key, None)
                    settings = await self._sync_settings()
                    async for result in self._handle_request(
                        event,
                        pending.prompt,
                        require_image=True,
                        images=[last_bytes],
                        bridge_origin=previous.identity if previous else None,
                        inline=pending.inline,
                        settings=settings,
                    ):
                        yield result
                    return

                images = await self._collect_images(event)
                if not self.interaction_current() or not images:
                    return

                self._pending_edits.pop(key, None)
                event.should_call_llm(False)
                event.stop_event()
                settings = await self._sync_settings()
                async for result in self._handle_request(
                    event,
                    pending.prompt,
                    require_image=True,
                    images=images,
                    inline=pending.inline,
                    settings=settings,
                ):
                    yield result
                return

        # 非等待状态下，轻量记录本条消息中的 Image 组件（不立即下载），用于“先发图后发 /改图”。
        components = self._extract_image_components(event)
        if components:
            settings = self._read_settings()
            self._remember_recent_incoming(key, components, settings.last_image_ttl)

    @filter.llm_tool(name="chatgpt2api_generate_image")
    async def llm_generate_image(
        self,
        event: AstrMessageEvent,
        prompt: str,
        size: str = "",
        count: int = 1,
    ):
        """使用 ChatGPT2API 根据文本描述生成图片并直接发送给用户。当用户明确请求画图、生成图片、绘制插画或海报时调用。

        Args:
            prompt(string): 清晰、具体的画面描述提示词。
            size(string): 可选尺寸，如 1024x1024、1536x1024（横屏）、1024x1536（竖屏），留空则用默认配置。
            count(number): 可选生成数量（1-4），默认为 1。
        """
        settings = await self._sync_settings()
        if not settings.enable_llm_tool:
            yield event.plain_result("当前插件已关闭大模型自动生图工具，请使用 /st 指令。")
            return

        clean_prompt = str(prompt or "").strip()
        if not clean_prompt:
            yield event.plain_result("生成图片失败：提示词不能为空。")
            return

        try:
            safe_count = max(1, min(4, int(count)))
        except (TypeError, ValueError):
            safe_count = settings.image_count

        inline = InlineOptions(
            prompt=clean_prompt,
            count=safe_count,
            size=str(size or "").strip() or None,
        )
        async for result in self._handle_request(
            event,
            clean_prompt,
            inline=inline,
            settings=settings,
            from_llm_tool=True,
        ):
            yield result

    async def _handle_request(
        self,
        event: AstrMessageEvent,
        prompt: str,
        require_image: bool = False,
        images: list[bytes] | None = None,
        *,
        inline: InlineOptions | None = None,
        settings: RuntimeSettings | None = None,
        fallback_notice: str = "",
        from_llm_tool: bool = False,
        bridge_origin=None,
        original_prompt: str = "",
    ):
        if settings is None:
            settings = await self._sync_settings()

        if event.get_group_id() and not settings.allow_group:
            yield event.plain_result(
                "该指令仅支持私聊使用，请联系管理员开启群聊权限。"
            )
            return

        if not self.client.configured:
            yield event.plain_result(
                "尚未配置 ChatGPT2API 服务地址或模型，"
                "请先在插件配置中填写 base_url 和 model。"
            )
            return

        if len(prompt) > MAX_PROMPT_LENGTH:
            yield event.plain_result(
                f"提示词过长（{len(prompt)} 字符），请控制在 {MAX_PROMPT_LENGTH} 字符以内。"
            )
            return

        key = self._pending_key(event)
        auto_picked_recent = False

        if images is None:
            images = await self._collect_images(event)

        if require_image and not images:
            recent_bytes = await self._consume_recent_incoming(key)
            if recent_bytes:
                images = [recent_bytes]
                auto_picked_recent = True

        if require_image and not images:
            self._remember_pending_edit(event, prompt, inline=inline)
            minutes = int(PENDING_EDIT_TTL // 60)
            bridge = getattr(self, '_image_bridge', None)
            has_last = (bridge and bridge.previous(event)) or await self._has_last_generated(key)
            lines = []
            if fallback_notice:
                lines.append(fallback_notice)
            lines.append(
                f"收到，请在 {minutes} 分钟内发送要编辑的图片（仅限一张）。"
            )
            if has_last:
                lines.append(
                    "💡 也可以回复「用上一张」继续修改刚才的图片，或回复「取消」退出。"
                )
            else:
                lines.append("💡 回复「取消」可退出本次改图等待。")
            lines.append(f"编辑要求：{prompt}")
            yield event.plain_result("\n".join(lines))
            return

        if images and len(images[0]) > MAX_IMAGE_BYTES:
            yield event.plain_result(
                "图片体积超过 "
                f"{MAX_IMAGE_BYTES // (1024 * 1024)} MB，无法编辑。"
            )
            return

        remaining, cooldown_key, prev_cooldown = await self._take_cooldown(
            event, settings
        )
        if remaining:
            yield event.plain_result(f"冷却中，请 {remaining} 秒后再试。")
            return

        editing = bool(images)
        action = "图片编辑" if editing else "生成"
        req_count = (
            inline.count
            if inline and inline.count is not None
            else settings.image_count
        )
        req_size = inline.size if inline and inline.size is not None else None
        req_quality = (
            inline.quality if inline and inline.quality is not None else None
        )

        if len(images) > 1 and not from_llm_tool:
            yield event.plain_result(
                f"ℹ️ 检测到 {len(images)} 张图片，当前仅使用第 1 张进行编辑。"
            )

        if settings.show_progress_hint and not from_llm_tool:
            queue_ahead = (
                self._queued_tasks + 1
                if self._active_tasks >= self._max_concurrency
                else 0
            )
            if auto_picked_recent:
                prefix = "🖼️ 已自动使用你刚才发送的图片，"
            else:
                prefix = "🖌️ " if editing else "🎨 "
            if queue_ahead > 0:
                wait_hint = f"正在排队中（前面还有 {queue_ahead} 个任务），请稍候…"
            elif editing:
                wait_hint = "正在编辑图片，请稍候…"
            else:
                count_hint = f" {req_count} 张" if req_count > 1 else ""
                wait_hint = f"正在生成{count_hint}图片，请稍候…"
            yield event.plain_result(f"{prefix}{wait_hint}")

        bridge = getattr(self, '_image_bridge', None)

        def retry_hint():
            return bridge.failed(event, 'gpt', original_prompt or prompt, prompt,
                                 editing=editing, origin=bridge_origin) if bridge else ''

        started = time.monotonic()
        self._queued_tasks += 1
        entered_semaphore = False
        try:
            async with self._semaphore:
                entered_semaphore = True
                self._queued_tasks -= 1
                self._active_tasks += 1
                try:
                    if editing:
                        results = await self.client.edit(
                            prompt,
                            images[0],
                            n=req_count,
                            size=req_size,
                            quality=req_quality,
                        )
                    else:
                        results = await self.client.generate(
                            prompt,
                            n=req_count,
                            size=req_size,
                            quality=req_quality,
                        )
                    paths = [
                        await self.store.save(image.data, image.mime_type)
                        for image in results
                    ]
                finally:
                    self._active_tasks -= 1
        except ImageGenerationError as exc:
            if not entered_semaphore:
                self._queued_tasks = max(0, self._queued_tasks - 1)
            await self._restore_cooldown(cooldown_key, prev_cooldown)
            logger.warning("ChatGPT2API %s失败：%s", action, exc)
            yield event.plain_result(f"{action}失败：{exc}" + retry_hint())
            return
        except asyncio.CancelledError:
            if not entered_semaphore:
                self._queued_tasks = max(0, self._queued_tasks - 1)
            await self._restore_cooldown(cooldown_key, prev_cooldown)
            raise
        except Exception:
            if not entered_semaphore:
                self._queued_tasks = max(0, self._queued_tasks - 1)
            await self._restore_cooldown(cooldown_key, prev_cooldown)
            logger.exception("ChatGPT2API %s插件处理异常", action)
            yield event.plain_result(
                f"{action}失败：插件内部错误，请查看 AstrBot 日志。" + retry_hint()
            )
            return

        if not paths:
            await self._restore_cooldown(cooldown_key, prev_cooldown)
            yield event.plain_result(f"{action}失败：接口没有返回图片。" + retry_hint())
            return
        self._remember_last_generated(key, paths[0], settings.last_image_ttl)
        if bridge:
            for index, (path, result) in enumerate(zip(paths, results)):
                bridge.generated(event, path, result.source, settings.last_image_ttl,
                                 engine='gpt', model=settings.model, original=original_prompt or prompt,
                                 prompt=result.revised_prompt or prompt, origin=bridge_origin, primary=index == 0)

        try:
            await self.store.maybe_cleanup()
        except Exception:
            logger.warning("清理过期生图文件失败", exc_info=True)

        elapsed = time.monotonic() - started
        logger.info(
            "ChatGPT2API %s完成：%s 张，耗时 %.1f 秒",
            action,
            len(paths),
            elapsed,
        )

        revised_prompts: list[str] = []
        if settings.show_revised_prompt:
            for item in results:
                if item.revised_prompt and item.revised_prompt not in revised_prompts:
                    revised_prompts.append(item.revised_prompt)

        caption_lines: list[str] = []
        if len(paths) > 1:
            caption_lines.append(
                f"已{'编辑' if editing else '生成'} {len(paths)} 张图片"
                f"（耗时 {elapsed:.0f} 秒）"
            )
        if revised_prompts:
            caption_lines.append(f"📝 润色提示词：{revised_prompts[0]}")

        should_upload = (
            inline.upload
            if inline and inline.upload is not None
            else settings.upload_to_image_host
        )
        if should_upload:
            caption_lines.extend(await self._upload_results(results))

        caption = "\n".join(caption_lines)

        if settings.merge_multi_images and (len(paths) > 1 or caption):
            chain = []
            if caption:
                chain.append(Plain(caption + "\n"))
            chain.extend(Image.fromFileSystem(str(path)) for path in paths)
            yield event.chain_result(chain)
            return

        if caption:
            yield event.plain_result(caption)
        for path in paths:
            yield event.image_result(str(path))

    async def _build_status_text(self, settings: RuntimeSettings) -> str:
        ok, conn_msg = await self.client.check_connection()
        conn_icon = "✅" if ok else "❌"
        lines = [
            f"⚙️ ChatGPT2API 状态：{conn_icon} {conn_msg}",
            f"· 服务地址：{self.client.base_url or '未配置'}",
            f"· API Key：{'已配置' if self.client.api_key else '未配置'}",
            f"· 默认模型：{self.client.model or '未配置'}",
            f"· 默认数量：{settings.image_count}｜尺寸：{settings.size or '默认'}｜质量：{settings.quality or '默认'}",
            f"· 并发状态：运行中 {self._active_tasks}/{self._max_concurrency}（排队 {self._queued_tasks}）｜冷却：{settings.cooldown_seconds} 秒",
            f"· 交互开关：进度提示={'开' if settings.show_progress_hint else '关'}｜合并多图={'开' if settings.merge_multi_images else '关'}｜润色提示={'开' if settings.show_revised_prompt else '关'}｜AI 工具={'开' if settings.enable_llm_tool else '关'}｜上传图床={'开' if settings.upload_to_image_host else '关'}",
        ]
        return "\n".join(lines)

    async def _upload_results(self, results) -> list[str]:
        host = getattr(self, "_shared_host", None)
        if host is None or not host.configured():
            return ["⚠️ 图床上传已开启，但尚未启用或配置公共图床（RangPic）。"]
        urls: list[str] = []
        failed = 0
        for index, item in enumerate(results, start=1):
            ext = guess_image_extension(item.data, item.mime_type, item.source)
            filename = f"gpt_{int(time.time())}_{index}.{ext}"
            try:
                url = await host.upload_bytes(item.data, filename)
                if url:
                    urls.append(str(url))
                else:
                    failed += 1
            except Exception as exc:
                failed += 1
                logger.warning("ChatGPT2API 图床上传失败（第 %d 张）：%s", index, exc)
        lines: list[str] = []
        if len(urls) == 1 and len(results) == 1:
            lines.append(f"🔗 图床链接：{urls[0]}")
        elif urls:
            lines.append("🔗 图床链接：")
            for idx, url in enumerate(urls, start=1):
                lines.append(f"  {idx}. {url}")
        if failed:
            lines.append(f"⚠️ 有 {failed} 张图片上传图床失败，请查看 AstrBot 日志。")
        return lines

    @staticmethod
    def _pending_key(event: AstrMessageEvent) -> str:
        origin = getattr(event, "unified_msg_origin", "") or str(
            getattr(event, "session", "")
        )
        return f"{origin}:{event.get_sender_id() or ''}"

    def _remember_pending_edit(
        self,
        event: AstrMessageEvent,
        prompt: str,
        *,
        inline: InlineOptions | None = None,
    ) -> None:
        now = time.monotonic()
        if not self.interaction_current():
            return
        if len(self._pending_edits) > 128:
            self._pending_edits = {
                key: item
                for key, item in self._pending_edits.items()
                if item.expires_at > now
            }
        self._pending_edits[self._pending_key(event)] = PendingEdit(
            prompt=prompt,
            expires_at=now + PENDING_EDIT_TTL,
            inline=inline,
        )

    def _remember_last_generated(self, key: str, path: Path, ttl: int) -> None:
        now = time.monotonic()
        if not self.interaction_current():
            return
        if len(self._last_generated) > 256:
            self._last_generated = {
                k: v for k, v in self._last_generated.items() if v.expires_at > now
            }
        self._last_generated[key] = CachedImage(
            path=path, created_at=now, expires_at=now + ttl
        )

    async def _has_last_generated(self, key: str) -> bool:
        entry = self._last_generated.get(key)
        if entry is None or entry.expires_at <= time.monotonic():
            self._last_generated.pop(key, None)
            return False
        exists = await asyncio.to_thread(entry.path.is_file)
        if not exists:
            self._last_generated.pop(key, None)
            return False
        return True

    async def _load_last_generated(self, key: str) -> bytes:
        entry = self._last_generated.get(key)
        if entry is None or entry.expires_at <= time.monotonic():
            self._last_generated.pop(key, None)
            return b""
        try:
            if await asyncio.to_thread(entry.path.is_file):
                return await asyncio.to_thread(entry.path.read_bytes)
        except OSError:
            pass
        self._last_generated.pop(key, None)
        return b""

    def _remember_recent_incoming(
        self, key: str, components: list[Image], ttl: int
    ) -> None:
        now = time.monotonic()
        if len(self._recent_incoming) > 256:
            self._recent_incoming = {
                k: v for k, v in self._recent_incoming.items() if v.expires_at > now
            }
        window = min(float(ttl), RECENT_INCOMING_AUTO_TTL)
        self._recent_incoming[key] = RecentIncoming(
            components=components,
            created_at=now,
            expires_at=now + window,
        )

    async def _consume_recent_incoming(self, key: str) -> bytes:
        entry = self._recent_incoming.get(key)
        if entry is None or entry.expires_at <= time.monotonic():
            self._recent_incoming.pop(key, None)
            return b""

        # 若最近刚生图过，且来图早于上次成图，则不再自动拿旧图改图，避免误用。
        last_gen = self._last_generated.get(key)
        if last_gen is not None and entry.created_at <= last_gen.created_at:
            return b""

        self._recent_incoming.pop(key, None)
        for component in entry.components:
            data = await self._read_image(component)
            if data:
                return data
        return b""

    @staticmethod
    def _extract_image_components(event: AstrMessageEvent) -> list[Image]:
        message = getattr(event.message_obj, "message", None) or []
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
        """提取消息中附带或被引用消息里的图片数据。"""
        components = self._extract_image_components(event)
        images: list[bytes] = []
        for component in components:
            data = await self._read_image(component)
            if data:
                images.append(data)
        return images

    @staticmethod
    async def _read_image(component: Image) -> bytes:
        try:
            path = await component.convert_to_file_path()
            if path:
                data = await asyncio.to_thread(Path(path).read_bytes)
                if data:
                    return data
        except Exception:
            logger.debug("转换消息图片失败，尝试本地路径", exc_info=True)

        # 兼容部分适配器只提供本地路径的情况。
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

    async def _take_cooldown(
        self, event: AstrMessageEvent, settings: RuntimeSettings
    ) -> tuple[int, str, float | None]:
        """返回 (剩余冷却秒数, 冷却 key, 之前的时间戳)；0 表示本次请求已放行。"""
        if settings.cooldown_seconds <= 0:
            return 0, "", None

        key = (
            f"{event.get_group_id() or ''}:"
            f"{event.get_sender_id() or event.unified_msg_origin}"
        )
        now = time.monotonic()
        async with self._cooldown_lock:
            last = self._cooldowns.get(key)
            if last is not None:
                remaining = settings.cooldown_seconds - (now - last)
                if remaining > 0:
                    return max(1, math.ceil(remaining)), key, last
            self._cooldowns[key] = now

            if len(self._cooldowns) > 2048:
                cutoff = now - settings.cooldown_seconds - 3600
                self._cooldowns = {
                    item_key: value
                    for item_key, value in self._cooldowns.items()
                    if value >= cutoff
                }
        return 0, key, last

    async def _restore_cooldown(
        self, key: str, previous_timestamp: float | None
    ) -> None:
        """请求失败时回滚冷却时间，避免报错后仍让用户干等。"""
        if not key:
            return
        async with self._cooldown_lock:
            if previous_timestamp is None:
                self._cooldowns.pop(key, None)
            else:
                self._cooldowns[key] = previous_timestamp

    async def terminate(self) -> None:
        await self.client.close()

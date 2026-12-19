"""AstrBot 梦羽 AI Studio 生图与改图插件。"""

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
    from .core.client import GeneratedImage, MengyuApiClient
    from .core.errors import ImageGenerationError
    from .core.models import (
        MODELS_BY_INDEX,
        QWEN_EDIT_MODEL_INDEX,
        Z_IMAGE_MODEL_INDEX,
        format_model_list,
        format_model_name,
    )
    from .core.storage import ImageStore
    from .core.utils import (
        CONTINUE_EDIT_COMMANDS,
        DEFAULT_BASE_URL,
        DEFAULT_COMMANDS,
        EDIT_COMMANDS,
        HELP_SUBCOMMANDS,
        MAX_CFG,
        MAX_DIM,
        MAX_STEPS,
        MIN_CFG,
        MIN_DIM,
        MIN_STEPS,
        MODEL_SUBCOMMANDS,
        STATUS_SUBCOMMANDS,
        InlineOptions,
        clamp_float,
        clamp_int,
        extract_first_http_url,
        extract_prompt,
        is_cancel_edit,
        is_http_url,
        is_public_http_url,
        is_use_last_image,
        parse_inline_options,
        starts_with_command,
    )
else:
    from core.client import GeneratedImage, MengyuApiClient
    from core.errors import ImageGenerationError
    from core.models import (
        MODELS_BY_INDEX,
        QWEN_EDIT_MODEL_INDEX,
        Z_IMAGE_MODEL_INDEX,
        format_model_list,
        format_model_name,
    )
    from core.storage import ImageStore
    from core.utils import (
        CONTINUE_EDIT_COMMANDS,
        DEFAULT_BASE_URL,
        DEFAULT_COMMANDS,
        EDIT_COMMANDS,
        HELP_SUBCOMMANDS,
        MAX_CFG,
        MAX_DIM,
        MAX_STEPS,
        MIN_CFG,
        MIN_DIM,
        MIN_STEPS,
        MODEL_SUBCOMMANDS,
        STATUS_SUBCOMMANDS,
        InlineOptions,
        clamp_float,
        clamp_int,
        extract_first_http_url,
        extract_prompt,
        is_cancel_edit,
        is_http_url,
        is_public_http_url,
        is_use_last_image,
        parse_inline_options,
        starts_with_command,
    )

try:
    from astrbot.core.utils.astrbot_path import get_astrbot_plugin_data_path
except Exception:  # pragma: no cover - 兼容旧版 AstrBot

    def get_astrbot_plugin_data_path() -> str:
        return str(Path.cwd() / "data" / "plugin_data")


PLUGIN_NAME = "astrbot_plugin_mengyu_ai"
MAX_PROMPT_LENGTH = 4000
PENDING_EDIT_TTL = 300.0
RECENT_INCOMING_AUTO_TTL = 120.0
ALL_COMMANDS = DEFAULT_COMMANDS + EDIT_COMMANDS + CONTINUE_EDIT_COMMANDS


@dataclass(frozen=True)
class RuntimeSettings:
    base_url: str
    api_key: str
    model_index: int
    edit_model_index: int
    default_negative_prompt: str
    width: int
    height: int
    steps: int
    z_image_auto_steps: bool
    cfg: float
    seed: int
    image_count: int
    request_timeout: int
    max_concurrency: int
    cooldown_seconds: int
    allow_group: bool
    retention_hours: int
    last_image_ttl: int
    show_progress_hint: bool
    merge_multi_images: bool
    show_generation_info: bool
    enable_llm_tool: bool

    @property
    def client_signature(self) -> tuple[str, str, int]:
        return (self.base_url, self.api_key, self.request_timeout)


@dataclass
class PendingEdit:
    prompt: str
    expires_at: float
    inline: InlineOptions | None = None


@dataclass
class CachedImage:
    path: Path
    source_url: str
    created_at: float
    expires_at: float


@dataclass
class RecentIncoming:
    components: list[Image]
    created_at: float
    expires_at: float


HELP_TEXT = """梦羽 AI Studio 生图与改图
/梦羽 <提示词>      文生图（带图、引用图或 --img 时自动切换为改图）
/梦羽改图 <提示词>  使用 Qwen Image Edit（模型 14）编辑图片
/梦羽微调 <提示词>  基于上一张生成的网络图片继续修改
/梦羽 模型          查看可用模型索引列表（0~14）
/梦羽 状态          查看当前配置、模型参数与服务连通状态
/梦羽 帮助          查看本帮助（也可用 /my、/mengyu）

常用快捷参数（可写在提示词任意位置）：
· 模型：--m 13          （填索引 0~14 或别名，如 --m qwen / --m z-image）
· 负面：--neg "blurry"  （覆盖默认负面提示词）
· 尺寸：--w 768 --h 1024 或 --size 1024x1024 或 --ar 16:9 / --横屏 / --竖屏
· 采样：--steps 20 --cfg 7.0 --seed 12345
· 数量：--n 2           （1~4 张，注意按次扣除积分）
· 原图：--img https://... （直接指定改图原图 URL）

改图说明：
· Qwen Image Edit（模型 14）要求原图具备可访问的公网 URL；
· 发送带公网图链的图片/引用图、使用 --img URL，或先用 /梦羽 生图后再用 /梦羽微调，均可直接改图；
· 等待补发原图期间可回复「用上一张」或「取消」。"""


@register(
    PLUGIN_NAME,
    "DIY",
    "通过梦羽 AI Studio（sd.exacg.cc）API 进行文生图与 Qwen Image Edit 改图",
    "0.1.0",
)
class MengyuAiPlugin(Star):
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
            "梦羽 AI Studio 插件已加载：%s（默认模型：%s）",
            self.client.base_url or DEFAULT_BASE_URL,
            format_model_name(settings.model_index),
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
        self, key: str, default: int, minimum: int, maximum: int
    ) -> int:
        try:
            value = int(self.config.get(key, default))
        except (TypeError, ValueError):
            value = default
        return clamp_int(value, minimum, maximum)

    def _config_float(
        self, key: str, default: float, minimum: float, maximum: float
    ) -> float:
        try:
            value = float(self.config.get(key, default))
        except (TypeError, ValueError):
            value = default
        return round(clamp_float(value, minimum, maximum), 2)

    def _read_settings(self) -> RuntimeSettings:
        return RuntimeSettings(
            base_url=self._config_text("base_url") or DEFAULT_BASE_URL,
            api_key=self._config_text("api_key"),
            model_index=self._config_int("model_index", 0, 0, 18),
            edit_model_index=self._config_int(
                "edit_model_index", QWEN_EDIT_MODEL_INDEX, 0, 14
            ),
            default_negative_prompt=self._config_text(
                "default_negative_prompt"
            ),
            width=self._config_int("width", 512, MIN_DIM, MAX_DIM),
            height=self._config_int("height", 512, MIN_DIM, MAX_DIM),
            steps=self._config_int("steps", 20, MIN_STEPS, MAX_STEPS),
            z_image_auto_steps=self._config_bool("z_image_auto_steps", True),
            cfg=self._config_float("cfg", 7.0, MIN_CFG, MAX_CFG),
            seed=self._config_int("seed", -1, -1, 2**63 - 1),
            image_count=self._config_int("image_count", 1, 1, 4),
            request_timeout=self._config_int("request_timeout", 120, 10, 600),
            max_concurrency=self._config_int("max_concurrency", 2, 1, 8),
            cooldown_seconds=self._config_int("cooldown_seconds", 10, 0, 600),
            allow_group=self._config_bool("allow_group", True),
            retention_hours=self._config_int(
                "image_retention_hours", 24, 1, 24 * 30
            ),
            last_image_ttl=self._config_int("last_image_ttl", 600, 60, 3600),
            show_progress_hint=self._config_bool("show_progress_hint", True),
            merge_multi_images=self._config_bool("merge_multi_images", True),
            show_generation_info=self._config_bool(
                "show_generation_info", False
            ),
            enable_llm_tool=self._config_bool("enable_llm_tool", True),
        )

    def _apply_settings_fields(self, settings: RuntimeSettings) -> None:
        self.image_count = settings.image_count
        self.request_timeout = settings.request_timeout
        self.cooldown_seconds = settings.cooldown_seconds
        self.allow_group = settings.allow_group

    @staticmethod
    def _build_client(settings: RuntimeSettings) -> MengyuApiClient:
        return MengyuApiClient(
            base_url=settings.base_url,
            api_key=settings.api_key,
            timeout=float(settings.request_timeout),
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
                logger.debug("关闭旧梦羽 AI 客户端失败", exc_info=True)

        if (
            settings.max_concurrency != self._max_concurrency
            and self._active_tasks == 0
            and self._queued_tasks == 0
        ):
            self._max_concurrency = settings.max_concurrency
            self._semaphore = asyncio.Semaphore(settings.max_concurrency)
        return settings

    @filter.command("梦羽", alias={"my", "mengyu", "梦羽生图"})
    async def generate_image(self, event: AstrMessageEvent):
        """根据提示词生成图片；带图、引用图或指定 --img 时自动改为编辑模式。"""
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
        if lowered in MODEL_SUBCOMMANDS:
            yield event.plain_result(format_model_list())
            return

        inline = parse_inline_options(raw_prompt, max_count=4)
        if inline.invalid_model:
            yield event.plain_result(
                f"未知模型“{inline.invalid_model}”，请发送 /梦羽 模型 查看可用模型索引（0~14）。"
            )
            return
        if not inline.prompt:
            yield event.plain_result(
                "请在参数后面填写提示词，例如：/梦羽 一只橘猫 --ar 16:9 --m 13"
            )
            return

        async for result in self._handle_request(
            event, inline.prompt, inline=inline, settings=settings
        ):
            yield result

    @filter.command("梦羽改图", alias={"myedit", "梦羽编辑"})
    async def edit_image(self, event: AstrMessageEvent):
        """使用 Qwen Image Edit（模型 14）编辑图片。"""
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
        if lowered in MODEL_SUBCOMMANDS:
            yield event.plain_result(format_model_list())
            return

        inline = parse_inline_options(raw_prompt, max_count=4)
        if inline.invalid_model:
            yield event.plain_result(
                f"未知模型“{inline.invalid_model}”，请发送 /梦羽 模型 查看可用模型索引（0~14）。"
            )
            return
        if not inline.prompt:
            yield event.plain_result(
                "请填写改图要求，例如：/梦羽改图 把背景改成晚霞 --img https://..."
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

    @filter.command("梦羽微调", alias={"梦羽继续改"})
    async def continue_edit_image(self, event: AstrMessageEvent):
        """基于上一张生成的网络图片继续用 Qwen Image Edit 修改。"""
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
        if inline.invalid_model:
            yield event.plain_result(
                f"未知模型“{inline.invalid_model}”，请发送 /梦羽 模型 查看可用模型索引（0~14）。"
            )
            return
        if not inline.prompt:
            yield event.plain_result(
                "请填写微调要求，例如：/梦羽微调 给人物加上太阳镜"
            )
            return

        source_url = inline.image_source or ""
        components = []
        if not source_url:
            components = self._extract_image_components(event)
            if components:
                source_url, _ = self._pick_url_from_components(
                    components, settings.base_url
                )
        bridge = getattr(self, '_image_bridge', None)
        previous = bridge.previous(event) if bridge and not source_url and not components else None
        if previous is not None:
            async for result in self._handle_request(
                event, inline.prompt, require_image=True, bridge_image=previous,
                inline=inline, settings=settings,
            ):
                yield result
            return
        if not source_url:
            source_url = self._get_last_generated_url(key)

        if not source_url:
            async for result in self._handle_request(
                event,
                inline.prompt,
                require_image=True,
                inline=inline,
                settings=settings,
                fallback_notice="📭 暂无可用于微调的近期图片 URL，已转为改图模式。",
            ):
                yield result
            return

        async for result in self._handle_request(
            event,
            inline.prompt,
            require_image=True,
            image_source=source_url,
            inline=inline,
            settings=settings,
        ):
            yield result

    @filter.event_message_type(filter.EventMessageType.ALL)
    async def handle_pending_edit_image(self, event: AstrMessageEvent):
        """处理待改图用户的取消/用上一张/补发图片或链接，以及缓存近期来图。"""
        if starts_with_command(event.message_str, ALL_COMMANDS):
            return

        key = self._pending_key(event)
        now = time.monotonic()
        pending = self._pending_edits.get(key)

        if pending is not None:
            if pending.expires_at <= now:
                self._pending_edits.pop(key, None)
            else:
                if is_cancel_edit(event.message_str):
                    self._pending_edits.pop(key, None)
                    event.should_call_llm(False)
                    event.stop_event()
                    yield event.plain_result("👌 已取消本次梦羽改图。")
                    return

                if is_use_last_image(event.message_str):
                    last_url = self._get_last_generated_url(key)
                    event.should_call_llm(False)
                    event.stop_event()
                    if not last_url:
                        yield event.plain_result(
                            "⚠️ 暂无可用的上一张公网图片链接（或已过期），请发送带网络链接的图片、直接发送图片 URL，或回复「取消」。"
                        )
                        return
                    self._pending_edits.pop(key, None)
                    settings = await self._sync_settings()
                    async for result in self._handle_request(
                        event,
                        pending.prompt,
                        require_image=True,
                        image_source=last_url,
                        inline=pending.inline,
                        settings=settings,
                    ):
                        yield result
                    return

                settings = await self._sync_settings()
                components = self._extract_image_components(event)
                url, had_non_public = self._pick_url_from_components(
                    components, settings.base_url
                )
                if not url:
                    text_url, _ = extract_first_http_url(event.message_str)
                    if text_url and self._is_acceptable_image_url(
                        text_url, settings.base_url
                    ):
                        url = text_url
                    elif text_url:
                        had_non_public = True

                if url:
                    self._pending_edits.pop(key, None)
                    event.should_call_llm(False)
                    event.stop_event()
                    async for result in self._handle_request(
                        event,
                        pending.prompt,
                        require_image=True,
                        image_source=url,
                        inline=pending.inline,
                        settings=settings,
                    ):
                        yield result
                    return

                if components or had_non_public:
                    event.should_call_llm(False)
                    event.stop_event()
                    yield event.plain_result(
                        "⚠️ 未能从该图片中获取公网可访问的 URL，Qwen Image Edit 接口无法直接读取本地图片。"
                        "请发送图片公网链接（http/https），或回复「取消」。"
                    )
                    return
                return

        components = self._extract_image_components(event)
        if components:
            settings = self._read_settings()
            self._remember_recent_incoming(
                key, components, settings.last_image_ttl
            )

    @filter.llm_tool(name="mengyu_generate_image")
    async def llm_generate_image(
        self,
        event: AstrMessageEvent,
        prompt: str,
        model_index: int = -1,
        width: int = 0,
        height: int = 0,
        steps: int = 0,
        cfg: float = 0.0,
        negative_prompt: str = "",
        seed: int = -1,
    ):
        """使用梦羽 AI Studio（sd.exacg.cc）根据文本描述生成图片并发送给用户。当用户明确要求画图或调用梦羽生图时使用。

        Args:
            prompt(string): 清晰的画面描述提示词（英文 tag 或自然语言，Z-Image 模型 13 适合自然语言）。
            model_index(number): 可选模型索引 0~13（默认 -1 表示使用插件配置默认模型；13 为 Z-Image）。
            width(number): 可选图片宽度（64~2048），传 0 表示使用默认配置。
            height(number): 可选图片高度（64~2048），传 0 表示使用默认配置。
            steps(number): 可选采样步数（1~50），传 0 表示使用默认配置（Z-Image 推荐 8）。
            cfg(number): 可选 CFG 引导强度（1.0~10.0），传 0 表示使用默认配置。
            negative_prompt(string): 可选负面提示词，留空表示使用默认配置。
            seed(number): 可选随机种子，-1 表示随机。
        """
        settings = await self._sync_settings()
        if not settings.enable_llm_tool:
            yield event.plain_result(
                "当前插件已关闭大模型自动生图工具，请使用 /梦羽 指令。"
            )
            return

        clean_prompt = str(prompt or "").strip()
        if not clean_prompt:
            yield event.plain_result("生成图片失败：提示词不能为空。")
            return

        chosen_model: int | None = None
        if isinstance(model_index, (int, float)) and int(model_index) >= 0:
            chosen_model = int(model_index)

        inline = InlineOptions(
            prompt=clean_prompt,
            model_index=chosen_model,
            negative_prompt=str(negative_prompt).strip()
            if negative_prompt
            else None,
            width=clamp_int(int(width), MIN_DIM, MAX_DIM)
            if width and int(width) > 0
            else None,
            height=clamp_int(int(height), MIN_DIM, MAX_DIM)
            if height and int(height) > 0
            else None,
            steps=clamp_int(int(steps), MIN_STEPS, MAX_STEPS)
            if steps and int(steps) > 0
            else None,
            cfg=round(clamp_float(float(cfg), MIN_CFG, MAX_CFG), 2)
            if cfg and float(cfg) > 0
            else None,
            seed=int(seed) if seed is not None and int(seed) >= 0 else None,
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
        image_source: str = "",
        *,
        bridge_image=None,
        inline: InlineOptions | None = None,
        settings: RuntimeSettings | None = None,
        fallback_notice: str = "",
        from_llm_tool: bool = False,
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
                "尚未配置梦羽 AI Studio API Key，请先在插件配置中填写 api_key（可在 https://sd.exacg.cc/userinfo 获取）。"
            )
            return

        if len(prompt) > MAX_PROMPT_LENGTH:
            yield event.plain_result(
                f"提示词过长（{len(prompt)} 字符），请控制在 {MAX_PROMPT_LENGTH} 字符以内。"
            )
            return

        key = self._pending_key(event)
        resolved_source = (
            image_source or (inline.image_source if inline else "") or ""
        ).strip()
        components = self._extract_image_components(event)
        had_local_only_image = False
        auto_picked_recent = False

        if not resolved_source and components:
            resolved_source, had_local_only_image = (
                self._pick_url_from_components(components, settings.base_url)
            )

        if bridge_image is None and require_image and not resolved_source and not had_local_only_image:
            recent_url, recent_local_only = self._consume_recent_incoming_url(
                key, settings.base_url
            )
            if recent_url:
                resolved_source = recent_url
                auto_picked_recent = True
            elif recent_local_only:
                had_local_only_image = True

        # 判断是否处于改图语义
        explicit_model = inline.model_index if inline else None
        is_edit_mode = (
            require_image
            or bool(resolved_source)
            or bool(components)
            or explicit_model == QWEN_EDIT_MODEL_INDEX
        )

        if explicit_model is not None:
            model_index = explicit_model
        elif is_edit_mode:
            model_index = settings.edit_model_index
        else:
            model_index = settings.model_index

        spec = MODELS_BY_INDEX.get(model_index)
        if spec is None:
            yield event.plain_result(
                f"无效的模型索引：{model_index}，请发送 /梦羽 模型 查看可用模型列表。"
            )
            return
        if spec.is_video:
            yield event.plain_result(
                f"模型 [{spec.index}] {spec.name} 为视频模型，文档标注暂不支持 API 调用。"
            )
            return

        needs_source = is_edit_mode or spec.requires_image_source
        if bridge_image is None and needs_source and not resolved_source:
            if had_local_only_image:
                yield event.plain_result(
                    "未能从附带图片中获取到可公网访问的图片 URL（仅收到本地/内网图片）。\n"
                    "梦羽 AI Studio 的 Qwen Image Edit 接口需要 `image_source` 公网 URL，"
                    "请附加 `--img https://...` 参数，或先用 `/梦羽` 生图后再用 `/梦羽微调` 修改。"
                )
                return
            self._remember_pending_edit(event, prompt, inline=inline)
            minutes = int(PENDING_EDIT_TTL // 60)
            has_last_url = bool(self._get_last_generated_url(key))
            lines = []
            if fallback_notice:
                lines.append(fallback_notice)
            lines.append(
                f"收到，请在 {minutes} 分钟内发送要编辑的图片（需带可访问网络图链）或直接发送图片 URL。"
            )
            if has_last_url:
                lines.append(
                    "💡 也可以回复「用上一张」继续修改刚才的图片，或回复「取消」退出。"
                )
            else:
                lines.append("💡 回复「取消」可退出本次改图等待。")
            lines.append(f"编辑要求：{prompt}")
            yield event.plain_result("\n".join(lines))
            return

        remaining, cooldown_key, prev_cooldown = await self._take_cooldown(
            event, settings
        )
        if remaining:
            yield event.plain_result(f"冷却中，请 {remaining} 秒后再试。")
            return

        if bridge_image is not None:
            resolved_source = await self._image_bridge.public_url(
                event, bridge_image, self, settings.base_url,
            )
            if not resolved_source:
                await self._restore_cooldown(cooldown_key, prev_cooldown)
                yield event.plain_result('梦羽需要有效的公网图片链接。请改用 ChatGPT2API，或指定 --img 公网图链。')
                return

        req_count = (
            inline.count
            if inline and inline.count is not None
            else settings.image_count
        )
        req_width = (
            inline.width
            if inline and inline.width is not None
            else settings.width
        )
        req_height = (
            inline.height
            if inline and inline.height is not None
            else settings.height
        )
        if inline and inline.steps is not None:
            req_steps = inline.steps
        elif settings.z_image_auto_steps and model_index == Z_IMAGE_MODEL_INDEX:
            req_steps = 8
        else:
            req_steps = settings.steps
        req_cfg = (
            inline.cfg if inline and inline.cfg is not None else settings.cfg
        )
        req_seed = (
            inline.seed if inline and inline.seed is not None else settings.seed
        )
        req_negative = (
            inline.negative_prompt
            if inline and inline.negative_prompt is not None
            else settings.default_negative_prompt
        )
        action = "图片编辑" if resolved_source else "生成"

        if settings.show_progress_hint and not from_llm_tool:
            queue_ahead = (
                self._queued_tasks + 1
                if self._active_tasks >= self._max_concurrency
                else 0
            )
            if auto_picked_recent:
                prefix = "🖼️ 已自动关联你刚发送的图片，"
            else:
                prefix = "🖌️ " if resolved_source else "🎨 "
            if queue_ahead > 0:
                wait_hint = f"正在排队中（前面还有 {queue_ahead} 个任务），请稍候…"
            elif resolved_source:
                wait_hint = f"正在使用 [{model_index}] 编辑图片，请稍候…"
            else:
                count_hint = f" {req_count} 张" if req_count > 1 else ""
                wait_hint = (
                    f"正在使用 [{model_index}] 生成{count_hint}图片，请稍候…"
                )
            yield event.plain_result(f"{prefix}{wait_hint}")

        started = time.monotonic()
        self._queued_tasks += 1
        entered_semaphore = False
        generated: list[GeneratedImage] = []
        partial_error = ""

        try:
            async with self._semaphore:
                entered_semaphore = True
                self._queued_tasks -= 1
                self._active_tasks += 1
                try:
                    for idx_call in range(req_count):
                        call_seed = (
                            req_seed + idx_call if req_seed >= 0 else -1
                        )
                        try:
                            batch = await self.client.generate(
                                prompt,
                                negative_prompt=req_negative,
                                width=req_width,
                                height=req_height,
                                steps=req_steps,
                                cfg=req_cfg,
                                model_index=model_index,
                                seed=call_seed,
                                image_source=resolved_source,
                            )
                        except ImageGenerationError as exc:
                            if generated:
                                partial_error = str(exc)
                                break
                            raise
                        generated.extend(batch)
                    paths = [
                        await self.store.save(img.data, img.mime_type)
                        for img in generated
                    ]
                finally:
                    self._active_tasks -= 1
        except ImageGenerationError as exc:
            if not entered_semaphore:
                self._queued_tasks = max(0, self._queued_tasks - 1)
            await self._restore_cooldown(cooldown_key, prev_cooldown)
            logger.warning("梦羽 AI %s失败：%s", action, exc)
            yield event.plain_result(f"{action}失败：{exc}")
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
            logger.exception("梦羽 AI %s插件处理异常", action)
            yield event.plain_result(
                f"{action}失败：插件内部错误，请查看 AstrBot 日志。"
            )
            return

        if paths:
            last_url = next(
                (
                    img.source
                    for img in generated
                    if is_http_url(img.source)
                    and self._is_acceptable_image_url(
                        img.source, settings.base_url
                    )
                ),
                "",
            )
            self._remember_last_generated(
                key, paths[0], last_url, settings.last_image_ttl
            )
            bridge = getattr(self, '_image_bridge', None)
            if bridge:
                bridge.generated(event, paths[0], generated[0].source, settings.last_image_ttl)

        try:
            await self.store.maybe_cleanup()
        except Exception:
            logger.warning("清理过期生图文件失败", exc_info=True)

        elapsed = time.monotonic() - started
        logger.info(
            "梦羽 AI %s完成：%s 张（模型 %s），耗时 %.1f 秒",
            action,
            len(paths),
            model_index,
            elapsed,
        )

        caption_lines: list[str] = []
        if len(paths) > 1:
            caption_lines.append(
                f"已{'编辑' if resolved_source else '生成'} {len(paths)} 张图片（耗时 {elapsed:.1f} 秒）"
            )
        if settings.show_generation_info:
            seed_val = next(
                (img.seed for img in generated if img.seed is not None),
                req_seed,
            )
            caption_lines.append(
                f"🎨 模型：{format_model_name(model_index)}｜"
                f"{req_width}x{req_height}｜步数 {req_steps}｜CFG {req_cfg:g}｜种子 {seed_val}｜{elapsed:.1f}s"
            )
        if partial_error:
            caption_lines.append(f"⚠️ 部分生成中断：{partial_error}")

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
            f"⚙️ 梦羽 AI Studio 状态：{conn_icon} {conn_msg}",
            f"· 接口地址：{self.client.endpoint or '未配置'}",
            f"· API Key：{'已配置' if self.client.api_key else '未配置'}",
            f"· 默认生图模型：{format_model_name(settings.model_index)}",
            f"· 默认改图模型：{format_model_name(settings.edit_model_index)}",
            f"· 默认参数：{settings.width}x{settings.height}｜steps={settings.steps}（Z-Image 自动8步={'开' if settings.z_image_auto_steps else '关'}）｜cfg={settings.cfg:g}｜seed={settings.seed}｜数量={settings.image_count}",
            f"· 默认负面词：{settings.default_negative_prompt or '（无）'}",
            f"· 并发状态：运行中 {self._active_tasks}/{self._max_concurrency}（排队 {self._queued_tasks}）｜冷却：{settings.cooldown_seconds} 秒",
            f"· 交互开关：进度提示={'开' if settings.show_progress_hint else '关'}｜合并多图={'开' if settings.merge_multi_images else '关'}｜展示参数={'开' if settings.show_generation_info else '关'}｜AI 工具={'开' if settings.enable_llm_tool else '关'}",
        ]
        return "\n".join(lines)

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

    def _remember_last_generated(
        self, key: str, path: Path, source_url: str, ttl: int
    ) -> None:
        now = time.monotonic()
        if len(self._last_generated) > 256:
            self._last_generated = {
                k: v for k, v in self._last_generated.items() if v.expires_at > now
            }
        self._last_generated[key] = CachedImage(
            path=path,
            source_url=source_url,
            created_at=now,
            expires_at=now + ttl,
        )

    def _get_last_generated_url(self, key: str) -> str:
        entry = self._last_generated.get(key)
        if entry is None or entry.expires_at <= time.monotonic():
            self._last_generated.pop(key, None)
            return ""
        return entry.source_url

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

    def _consume_recent_incoming_url(
        self, key: str, base_url: str
    ) -> tuple[str, bool]:
        entry = self._recent_incoming.get(key)
        if entry is None or entry.expires_at <= time.monotonic():
            self._recent_incoming.pop(key, None)
            return "", False

        last_gen = self._last_generated.get(key)
        if last_gen is not None and entry.created_at <= last_gen.created_at:
            return "", False

        self._recent_incoming.pop(key, None)
        return self._pick_url_from_components(entry.components, base_url)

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

    @classmethod
    def bridge_url_allowed(cls, url: str, base_url: str) -> bool:
        return is_public_http_url(url) and cls._is_acceptable_image_url(url, base_url)

    @staticmethod
    def _is_acceptable_image_url(url: str, base_url: str) -> bool:
        if not is_http_url(url):
            return False
        if not is_public_http_url(base_url):
            # 若用户自建了内网网关，则允许内网图片 URL
            return True
        return is_public_http_url(url)

    @classmethod
    def _pick_url_from_components(
        cls, components: list[Image], base_url: str
    ) -> tuple[str, bool]:
        """从消息图片组件中挑选可访问 URL。返回 (url, 是否存在非公网本地图)。"""
        if not components:
            return "", False
        saw_non_public = False
        for component in components:
            for attr in ("url", "file", "path"):
                val = getattr(component, attr, "")
                if not isinstance(val, str):
                    continue
                candidate = val.strip()
                if not is_http_url(candidate):
                    continue
                if cls._is_acceptable_image_url(candidate, base_url):
                    return candidate, False
                saw_non_public = True
        return "", saw_non_public or True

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

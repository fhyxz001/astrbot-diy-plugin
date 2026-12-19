"""AstrBot 梦羽 AI Studio 生图与改图插件。"""

from __future__ import annotations

import asyncio
import math
import time
from dataclasses import dataclass, replace
from pathlib import Path

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.message_components import Image, Plain, Reply
from astrbot.api.star import Context, Star, register

try:
    from astrbot.api.event import MessageChain
except Exception:  # pragma: no cover - 兼容旧版 AstrBot
    try:
        from astrbot.core.message.message_event_result import MessageChain
    except Exception:
        MessageChain = None

if __package__:
    from .core.client import GeneratedImage, MengyuApiClient
    from .core.errors import ImageGenerationError
    from .core.models import (
        MODELS_BY_INDEX,
        CATEGORY_VIDEO,
        OPERATION_EDIT,
        OPERATION_IMAGE,
        OPERATION_VIDEO,
        QWEN_EDIT_MODEL_INDEX,
        Z_IMAGE_MODEL_INDEX,
        format_category_menu,
        format_model_list,
        format_model_menu,
        format_model_name,
        format_operation_menu,
        format_video_notice,
        model_candidates,
        parse_category_choice,
        parse_operation_choice,
        recommended_model_index,
        resolve_model_index,
    )
    from .core.source_size import source_size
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
        CATEGORY_VIDEO,
        OPERATION_EDIT,
        OPERATION_IMAGE,
        OPERATION_VIDEO,
        QWEN_EDIT_MODEL_INDEX,
        Z_IMAGE_MODEL_INDEX,
        format_category_menu,
        format_model_list,
        format_model_menu,
        format_model_name,
        format_operation_menu,
        format_video_notice,
        model_candidates,
        parse_category_choice,
        parse_operation_choice,
        recommended_model_index,
        resolve_model_index,
    )
    from core.source_size import source_size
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
GUIDE_TTL = 600.0
RECENT_INCOMING_AUTO_TTL = 120.0
ALL_COMMANDS = DEFAULT_COMMANDS + EDIT_COMMANDS + CONTINUE_EDIT_COMMANDS


@dataclass(frozen=True)
class RuntimeSettings:
    base_url: str
    api_key: str
    default_negative_prompt: str
    width: int
    height: int
    steps: int
    z_image_auto_steps: bool
    use_model_presets: bool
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
class GuideState:
    """梦羽创作向导的临时会话状态。"""

    stage: str  # category | operation | model | prompt
    expires_at: float
    category: str = ""
    operation: str = ""
    prompt: str = ""
    inline: InlineOptions | None = None
    model_index: int | None = None
    image_source: str = ""
    had_local_only_image: bool = False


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
/梦羽               打开创作向导：先选二次元/插画系、写实/通用系或视频系，再确认生图/改图/出视频
/梦羽 <提示词>      带上提示词进入向导，随后选方向与模型
/梦羽改图 <提示词>  直接使用 Qwen Image Edit（模型 15）编辑图片
/梦羽微调 <提示词>  基于上一张生成的网络图片继续修改
/梦羽 模型          查看可用模型索引列表（0~17，按方向分组）
/梦羽 状态          查看当前配置、模型参数与服务连通状态
/梦羽 帮助          查看本帮助（也可用 /my、/mengyu）

常用快捷参数（可写在提示词任意位置）：
· 模型：--m 14          （填索引 0~15 或别名，如 --m qwen / --m z-image；传了 --m 会跳过模型向导）
· 负面：--neg "blurry"  （覆盖默认负面提示词）
· 尺寸：--w 768 --h 1024 或 --size 1024x1024 或 --ar 16:9 / --横屏 / --竖屏
· 默认按模型推荐参数生成，单次可覆盖：--steps 28 --cfg 5 --seed 12345
· 数量：--n 2           （1~4 张，注意按次扣除积分）
· 原图：--img https://... （直接指定改图原图 URL）

改图说明：
· Qwen Image Edit（模型 15）要求原图具备可访问的公网 URL；
· 发送带公网图链的图片/引用图、使用 --img URL，或先用 /梦羽 生图后再用 /梦羽微调，均可直接改图；
· 等待补发原图期间可回复「用上一张」或「取消」。

模型不再写死在插件设置里：每次「梦羽」都会先问方向和操作，再按方向/操作选模型；视频模型（16~17）开发者 API 暂不支持。"""


@register(
    PLUGIN_NAME,
    "DIY",
    "通过梦羽 AI Studio（sd.exacg.cc）API 进行文生图与 Qwen Image Edit 改图",
    "0.2.1",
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
        self._guides: dict[str, GuideState] = {}
        self._last_generated: dict[str, CachedImage] = {}
        self._recent_incoming: dict[str, RecentIncoming] = {}

        logger.info(
            "梦羽 AI Studio 插件已加载：%s（模型由创作向导选择）",
            self.client.base_url or DEFAULT_BASE_URL,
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
            default_negative_prompt=self._config_text(
                "default_negative_prompt"
            ),
            width=self._config_int("width", 512, MIN_DIM, MAX_DIM),
            height=self._config_int("height", 512, MIN_DIM, MAX_DIM),
            steps=self._config_int("steps", 20, MIN_STEPS, MAX_STEPS),
            z_image_auto_steps=self._config_bool("z_image_auto_steps", True),
            use_model_presets=self._config_bool("use_model_presets", True),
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

    def has_pending_guide(self, event: AstrMessageEvent) -> bool:
        guide = self._guides.get(self._pending_key(event))
        return guide is not None and guide.expires_at > time.monotonic()

    def clear_guide(self, event: AstrMessageEvent) -> None:
        self._guides.pop(self._pending_key(event), None)

    async def _send_to_session(
        self, event: AstrMessageEvent, components: list
    ) -> bool:
        """绕过事件管道，直接向当前会话主动发送一条消息。

        AstrBot 的管道在事件被 ``stop_event()``（本插件的全消息监听器、或
        其它插件的前置/后置钩子）后会关闭尚未执行完的异步生成器，yield
        之后的代码不会继续执行。因此进度提示、拆分发送的中间消息不能再
        依赖 yield，必须主动发送；最终结果仍作为唯一的 yield 交给框架。
        """
        if not components or MessageChain is None:
            return False
        session = getattr(event, "unified_msg_origin", "") or ""
        context = getattr(self, "context", None)
        send_message = getattr(context, "send_message", None)
        if not session or not callable(send_message):
            return False
        try:
            sent = await send_message(
                session, MessageChain(chain=list(components))
            )
        except Exception:
            logger.warning(
                "梦羽：主动发送消息到会话失败，改为通过事件结果发送",
                exc_info=True,
            )
            return False
        if sent is False:
            logger.warning(
                "梦羽：未找到会话 %s 对应的平台，主动消息未发送", session
            )
            return False
        return True

    async def start_guide(self, event: AstrMessageEvent):
        """供工具箱/独立插件在用户只说「梦羽」时启动向导。"""
        settings = await self._sync_settings()
        async for result in self._begin_guide(
            event, prompt="", inline=None, settings=settings
        ):
            yield result

    async def _begin_guide(
        self,
        event: AstrMessageEvent,
        *,
        prompt: str,
        inline: InlineOptions | None,
        settings: RuntimeSettings,
    ):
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

        clean_prompt = str(prompt or "").strip()
        if len(clean_prompt) > MAX_PROMPT_LENGTH:
            yield event.plain_result(
                f"提示词过长（{len(clean_prompt)} 字符），请控制在 {MAX_PROMPT_LENGTH} 字符以内。"
            )
            return

        key = self._pending_key(event)
        now = time.monotonic()
        image_source = ""
        had_local_only = False
        if inline is not None and inline.image_source:
            image_source = inline.image_source.strip()
        components = self._extract_image_components(event)
        if components:
            url, local_only = self._pick_url_from_components(
                components, settings.base_url
            )
            if url:
                image_source = url
                had_local_only = False
            elif local_only:
                had_local_only = True

        self._pending_edits.pop(key, None)
        self._guides[key] = GuideState(
            stage="category",
            expires_at=now + GUIDE_TTL,
            prompt=clean_prompt,
            inline=inline,
            image_source=image_source,
            had_local_only_image=had_local_only,
        )
        yield event.plain_result(format_category_menu())

    def _guide_question(self, guide: GuideState) -> str:
        if guide.stage == "operation":
            return format_operation_menu(guide.category)
        if guide.stage == "model":
            return format_model_menu(guide.category, OPERATION_IMAGE)
        if guide.stage == "prompt":
            if guide.operation == OPERATION_EDIT:
                return "请发送改图要求（并附上原图或公网图链）。"
            return "请发送提示词（想画什么）。"
        return format_category_menu()

    async def _guide_handle_message(
        self,
        event: AstrMessageEvent,
        key: str,
        guide: GuideState,
        settings: RuntimeSettings,
    ):
        raw_text = str(event.message_str or "").strip()
        normalized = raw_text.strip(" \t\r\n\u3000。.!！?？,，;；:：")
        if normalized and is_cancel_edit(normalized):
            self._guides.pop(key, None)
            yield event.plain_result("👌 已取消梦羽创作。")
            return

        components = self._extract_image_components(event)
        if components:
            url, local_only = self._pick_url_from_components(
                components, settings.base_url
            )
            if url:
                guide.image_source = url
                guide.had_local_only_image = False
            elif local_only:
                guide.had_local_only_image = True
            if not raw_text:
                if guide.stage == "prompt" and guide.operation == OPERATION_EDIT:
                    yield event.plain_result(
                        "已收到图片，请再发送改图要求（例如：把背景换成晚霞）。"
                    )
                else:
                    yield event.plain_result(
                        "已收到图片。请继续按提示回复：\n" + self._guide_question(guide)
                    )
                return

        if not raw_text:
            return

        if normalized.lower() in {"返回", "上一步", "重选", "back"}:
            if guide.stage == "model":
                guide.stage = "operation"
                guide.operation = ""
                guide.model_index = None
                yield event.plain_result(format_operation_menu(guide.category))
                return
            if guide.stage == "operation":
                guide.stage = "category"
                guide.category = ""
                guide.operation = ""
                yield event.plain_result(format_category_menu())
                return
            if guide.stage == "prompt":
                self._guides.pop(key, None)
                yield event.plain_result(
                    "已退出提示词输入；重新发送「梦羽」可再选模型。"
                )
                return

        if guide.stage == "category":
            category = parse_category_choice(raw_text)
            if not category:
                yield event.plain_result(
                    "没识别到方向，请回复：1 二次元/插画系、2 写实/通用系、3 视频系；回复「取消」退出。"
                )
                return
            guide.category = category
            if category == CATEGORY_VIDEO:
                self._guides.pop(key, None)
                yield event.plain_result(format_video_notice())
                return
            operation = parse_operation_choice(raw_text)
            if operation:
                guide.operation = operation
                async for result in self._guide_after_operation(
                    event, key, guide, settings
                ):
                    yield result
                return
            guide.stage = "operation"
            yield event.plain_result(format_operation_menu(category))
            return

        if guide.stage == "operation":
            operation = parse_operation_choice(raw_text)
            if not operation:
                yield event.plain_result(
                    "没识别到操作，请回复：1 生图、2 改图、3 出视频；回复「返回」重选方向，回复「取消」退出。"
                )
                return
            guide.operation = operation
            async for result in self._guide_after_operation(
                event, key, guide, settings
            ):
                yield result
            return

        if guide.stage == "model":
            candidates = model_candidates(guide.category, OPERATION_IMAGE)
            selected = self._resolve_guide_model(
                raw_text, guide.category, candidates
            )
            if selected is None or selected not in {
                spec.index for spec in candidates
            }:
                yield event.plain_result(
                    "该方向没有这个模型，请重新选择：\n"
                    + format_model_menu(guide.category, OPERATION_IMAGE)
                )
                return
            guide.model_index = selected
            async for result in self._guide_after_model(
                event, key, guide, settings
            ):
                yield result
            return

        if guide.stage == "prompt":
            options = parse_inline_options(raw_text)
            if not options.prompt:
                yield event.plain_result("请在参数之外填写提示词。")
                return
            guide.prompt = options.prompt
            guide.inline = options
            if options.image_source and guide.operation == OPERATION_EDIT:
                guide.image_source = options.image_source
            async for result in self._guide_finalize(
                event, key, guide, settings
            ):
                yield result

    def _resolve_guide_model(
        self, text: str, category: str, candidates: list
    ) -> int | None:
        normalized = str(text or "").strip().lower()
        if normalized in {"默认", "推荐", "默认模型", "随便", "default", "auto"}:
            return recommended_model_index(category, OPERATION_IMAGE)
        index = resolve_model_index(text)
        if index is not None and index in {spec.index for spec in candidates}:
            return index
        return None

    async def _guide_after_operation(
        self,
        event: AstrMessageEvent,
        key: str,
        guide: GuideState,
        settings: RuntimeSettings,
    ):
        if guide.operation == OPERATION_VIDEO:
            self._guides.pop(key, None)
            yield event.plain_result(format_video_notice())
            return
        if guide.operation == OPERATION_EDIT:
            guide.model_index = QWEN_EDIT_MODEL_INDEX
            async for result in self._guide_after_model(
                event, key, guide, settings
            ):
                yield result
            return
        guide.stage = "model"
        guide.model_index = None
        yield event.plain_result(format_model_menu(guide.category, OPERATION_IMAGE))

    async def _guide_after_model(
        self,
        event: AstrMessageEvent,
        key: str,
        guide: GuideState,
        settings: RuntimeSettings,
    ):
        if not guide.prompt:
            guide.stage = "prompt"
            if guide.operation == OPERATION_EDIT:
                yield event.plain_result(
                    "🖼️ 已选 [15] Qwen Image Edit2511版。\n"
                    "请发送改图要求（例如：把背景换成晚霞，其余不变），并附上原图或公网图片 URL；"
                    "之后补发图片也可以。回复「取消」退出。"
                )
            else:
                spec = MODELS_BY_INDEX[guide.model_index]
                yield event.plain_result(
                    f"已选模型 {format_model_name(guide.model_index)}。{spec.note}\n"
                    f"推荐：{spec.preset_label()}\n"
                    "请发送提示词（想画什么）；回复「取消」退出。"
                )
            return
        async for result in self._guide_finalize(event, key, guide, settings):
            yield result

    async def _guide_finalize(
        self,
        event: AstrMessageEvent,
        key: str,
        guide: GuideState,
        settings: RuntimeSettings,
    ):
        self._guides.pop(key, None)
        prompt = guide.prompt.strip()
        if not prompt:
            yield event.plain_result("提示词不能为空，请重新发送「梦羽」。")
            return
        model_index = guide.model_index
        if model_index is None:
            model_index = (
                QWEN_EDIT_MODEL_INDEX
                if guide.operation == OPERATION_EDIT
                else recommended_model_index(
                    guide.category, OPERATION_IMAGE
                )
            )
        source_inline = guide.inline or InlineOptions(prompt=prompt)
        if guide.operation == OPERATION_EDIT or model_index == QWEN_EDIT_MODEL_INDEX:
            inline = replace(source_inline, prompt=prompt, model_index=model_index)
            async for result in self._handle_request(
                event,
                prompt,
                require_image=True,
                image_source=guide.image_source,
                inline=inline,
                settings=settings,
            ):
                yield result
            return
        inline = replace(
            source_inline,
            prompt=prompt,
            model_index=model_index,
            image_source=None,
        )
        async for result in self._handle_request(
            event,
            prompt,
            inline=inline,
            settings=settings,
        ):
            yield result

    @filter.command("梦羽", alias={"my", "mengyu", "梦羽生图"})
    async def generate_image(self, event: AstrMessageEvent):
        """打开梦羽创作向导，或按提示词开始生成/改图。"""
        key = self._pending_key(event)
        self._pending_edits.pop(key, None)
        self._guides.pop(key, None)
        settings = await self._sync_settings()
        raw_prompt = extract_prompt(event.message_str, DEFAULT_COMMANDS)
        lowered = raw_prompt.lower()
        if not raw_prompt:
            async for result in self._begin_guide(
                event, prompt="", inline=None, settings=settings
            ):
                yield result
            return
        if lowered in HELP_SUBCOMMANDS:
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
                f"未知模型“{inline.invalid_model}”，请发送 /梦羽 模型 查看可用模型索引（0~15）。"
            )
            return
        if not inline.prompt:
            yield event.plain_result(
                "请在参数后面填写提示词，例如：/梦羽 一只橘猫 --ar 16:9 --m 14"
            )
            return
        if inline.model_index is None:
            async for result in self._begin_guide(
                event, prompt=inline.prompt, inline=inline, settings=settings
            ):
                yield result
            return

        async for result in self._handle_request(
            event, inline.prompt, inline=inline, settings=settings
        ):
            yield result

    @filter.command("梦羽改图", alias={"myedit", "梦羽编辑"})
    async def edit_image(self, event: AstrMessageEvent):
        """使用 Qwen Image Edit（模型 15）编辑图片。"""
        key = self._pending_key(event)
        self._pending_edits.pop(key, None)
        self._guides.pop(key, None)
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
                f"未知模型“{inline.invalid_model}”，请发送 /梦羽 模型 查看可用模型索引（0~15）。"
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
        self._guides.pop(key, None)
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
                f"未知模型“{inline.invalid_model}”，请发送 /梦羽 模型 查看可用模型索引（0~15）。"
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
        raw_message = str(event.message_str or "").strip()
        bare = raw_message.strip(" \t\r\n\u3000。.!！?？")
        if (
            bare == "梦羽"
            and not raw_message.startswith(("/", "!", "！"))
        ):
            key = self._pending_key(event)
            self._pending_edits.pop(key, None)
            self._guides.pop(key, None)
            event.should_call_llm(False)
            event.stop_event()
            settings = await self._sync_settings()
            async for result in self._begin_guide(
                event, prompt="", inline=None, settings=settings
            ):
                yield result
            return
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

        guide = self._guides.get(key)
        if guide is not None:
            if guide.expires_at <= now:
                self._guides.pop(key, None)
                event.should_call_llm(False)
                event.stop_event()
                yield event.plain_result(
                    "⏳ 梦羽创作向导已超时（10 分钟），请重新发送「梦羽」。"
                )
                return
            settings = await self._sync_settings()
            event.should_call_llm(False)
            event.stop_event()
            async for result in self._guide_handle_message(
                event, key, guide, settings
            ):
                yield result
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
        """使用梦羽 AI Studio（sd.exacg.cc）生成或编辑图片。

        调用前先确认用户想做什么方向（二次元/插画系、写实/通用系、视频系）以及操作（生图、改图、出视频）；
        用户没有明确方向/模型时，把 model_index 留为 -1，插件会弹出创作向导让用户选择，不要自行套用默认模型。
        视频模型（16~17）开发者 API 暂不支持，不要调用生成。

        Args:
            prompt(string): 清晰的画面描述提示词（英文 tag 或自然语言，Z-Image 模型 14 适合自然语言）。
            model_index(number): 可选模型索引 0~15；-1 表示先进入创作向导。二次元/插画系 0~12，Moss Image=13，Z-Image=14（自动 8 步），Qwen 改图=15（需要原图 URL）。
            width(number): 可选图片宽度（64~2048），传 0 表示使用默认配置。
            height(number): 可选图片高度（64~2048），传 0 表示使用默认配置。
            steps(number): 可选采样步数（1~50），传 0 表示使用默认配置（Z-Image 自动 8 步）。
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
        if chosen_model is None:
            async for result in self._begin_guide(
                event, prompt=clean_prompt, inline=inline, settings=settings
            ):
                yield result
            return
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
            model_index = QWEN_EDIT_MODEL_INDEX
        else:
            yield event.plain_result(
                "请先发送「梦羽」进入创作向导，选择方向和模型后再生成；也可在提示词后加 --m 模型索引。"
            )
            return

        spec = MODELS_BY_INDEX.get(model_index)
        if spec is None:
            yield event.plain_result(
                f"无效的模型索引：{model_index}，请发送 /梦羽 模型 查看可用模型列表。"
            )
            return
        if spec.is_video:
            yield event.plain_result(
                f"模型 [{spec.index}] {spec.name} 为视频模型；"
                "梦羽开发者 API 暂未开放视频接口，请到官网 https://sd.exacg.cc/ 使用。"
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
        use_presets = settings.use_model_presets
        width, height = settings.width, settings.height
        if use_presets:
            if spec.size:
                width, height = spec.size
            enriched = spec.apply_tags(prompt)
            if len(enriched) <= MAX_PROMPT_LENGTH:
                prompt = enriched
        req_width = (inline and inline.width) or width
        req_height = (inline and inline.height) or height
        auto_steps = settings.z_image_auto_steps if model_index == Z_IMAGE_MODEL_INDEX else use_presets
        req_steps = (inline and inline.steps) or (spec.recommended_steps if auto_steps else settings.steps)
        req_cfg = (inline and inline.cfg) or (use_presets and spec.cfg) or settings.cfg
        match_source = use_presets and spec.requires_image_source and not (
            inline and inline.width and inline.height
        )
        size_fallback = False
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
            # 进度提示必须主动发送，不能 yield：一旦事件被 stop_event()，
            # 框架会在第一个 yield 后关闭本生成器，生图代码就永远不会执行。
            await self._send_to_session(
                event, [Plain(f"{prefix}{wait_hint}")]
            )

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
                    if match_source:
                        original = await source_size(resolved_source)
                        if original:
                            req_width = (inline and inline.width) or original[0]
                            req_height = (inline and inline.height) or original[1]
                        else:
                            size_fallback = True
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
        if size_fallback:
            caption_lines.append(f"未读到原图尺寸，本次使用 {req_width}×{req_height}；可用 --size 指定。")
        if partial_error:
            caption_lines.append(f"⚠️ 部分生成中断：{partial_error}")

        caption = "\n".join(caption_lines)

        if not paths:
            yield event.plain_result(f"{action}失败：接口没有返回图片。")
            return

        image_components = [Image.fromFileSystem(str(path)) for path in paths]

        if from_llm_tool or settings.merge_multi_images:
            chain = []
            if caption:
                chain.append(Plain(caption + "\n"))
            chain.extend(image_components)
            yield event.chain_result(chain)
            return

        # 不合并为一条消息时：文字与每张图片分开发送。只把最后一条 yield
        # 给框架，其余主动发送，保证事件已被 stop_event() 时前面的消息也
        # 不会丢。
        messages: list[list] = []
        if caption:
            messages.append([Plain(caption)])
        messages.extend([image] for image in image_components)
        pending: list = []
        for components in messages[:-1]:
            if not await self._send_to_session(event, components):
                pending.extend(components)
        yield event.chain_result(pending + list(messages[-1]))

    async def _build_status_text(self, settings: RuntimeSettings) -> str:
        ok, conn_msg = await self.client.check_connection()
        conn_icon = "✅" if ok else "❌"
        lines = [
            f"⚙️ 梦羽 AI Studio 状态：{conn_icon} {conn_msg}",
            f"· 接口地址：{self.client.endpoint or '未配置'}",
            f"· API Key：{'已配置' if self.client.api_key else '未配置'}",
            "· 模型选择：由「梦羽」创作向导按方向与操作决定（设置中不锁死默认模型）",
            f"· 模型预设：{'开（/梦羽 模型 查看）' if settings.use_model_presets else '关'}",
            f"· 全局回退：{settings.width}x{settings.height}｜steps={settings.steps}（Z-Image 自动8步={'开' if settings.z_image_auto_steps else '关'}）｜cfg={settings.cfg:g}｜seed={settings.seed}｜数量={settings.image_count}",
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

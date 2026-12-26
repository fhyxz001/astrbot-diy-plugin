"""AstrBot 梦羽 AI Studio 生图与改图插件。"""

from __future__ import annotations

import asyncio
import math
import re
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
    from .core.generation_memory import Drawing, TimedStore
    from .core.prompt_engine import PromptEngine
    from .core.client import GeneratedImage, MengyuApiClient
    from .core.errors import ApiError, ImageGenerationError
    from .core.models import (
        MODELS_BY_INDEX,
        CATEGORY_PROMPT,
        CATEGORY_VIDEO,
        OPERATION_EDIT,
        OPERATION_IMAGE,
        OPERATION_PROMPT,
        OPERATION_VIDEO,
        QWEN_EDIT_MODEL_INDEX,
        Z_IMAGE_MODEL_INDEX,
        format_category_menu,
        format_model_list,
        format_model_menu,
        format_model_name,
        format_operation_menu,
        format_quick_menu,
        format_switch_model_menu,
        format_video_notice,
        model_candidates,
        parse_category_choice,
        parse_leading_model,
        parse_model_list,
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
        PROXY_SUBCOMMANDS,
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
    from core.generation_memory import Drawing, TimedStore
    from core.prompt_engine import PromptEngine
    from core.client import GeneratedImage, MengyuApiClient
    from core.errors import ApiError, ImageGenerationError
    from core.models import (
        MODELS_BY_INDEX,
        CATEGORY_PROMPT,
        CATEGORY_VIDEO,
        OPERATION_EDIT,
        OPERATION_IMAGE,
        OPERATION_PROMPT,
        OPERATION_VIDEO,
        QWEN_EDIT_MODEL_INDEX,
        Z_IMAGE_MODEL_INDEX,
        format_category_menu,
        format_model_list,
        format_model_menu,
        format_model_name,
        format_operation_menu,
        format_quick_menu,
        format_switch_model_menu,
        format_video_notice,
        model_candidates,
        parse_category_choice,
        parse_leading_model,
        parse_model_list,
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
        PROXY_SUBCOMMANDS,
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


def _tool_int(value, default: int, minimum: int, maximum: int) -> int:
    """工具数值参数容错：LLM 可能传 null、数字字符串或小数。"""
    if value is None or isinstance(value, bool):
        return default
    if isinstance(value, str):
        value = value.strip()
        if not value:
            return default
    try:
        if isinstance(value, str) and any(ch in value.lower() for ch in (".", "e")):
            number = int(float(value))
        else:
            number = int(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return max(minimum, min(maximum, number))


def _tool_optional_int(value, minimum: int, maximum: int) -> int | None:
    number = _tool_int(value, 0, -(2**63), 2**63 - 1)
    return max(minimum, min(maximum, number)) if number > 0 else None


def _tool_optional_float(value, minimum: float, maximum: float) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        value = value.strip()
        if not value:
            return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(number) or number <= 0:
        return None
    return round(max(minimum, min(maximum, number)), 2)


@dataclass(frozen=True)
class RuntimeSettings:
    base_url: str
    api_key: str
    proxy_url: str
    proxy_follow_env: bool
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
    def client_signature(self) -> tuple[str, str, int, str, bool]:
        return (
            self.base_url,
            self.api_key,
            self.request_timeout,
            self.proxy_url,
            self.proxy_follow_env,
        )


@dataclass
class PendingEdit:
    prompt: str
    expires_at: float
    inline: InlineOptions | None = None
    preview: bool = False


@dataclass
class GuideState:
    """梦羽创作向导的临时会话状态。"""

    stage: str  # quick | category | operation | model | prompt | prompt_optimize
    expires_at: float
    category: str = ""
    operation: str = ""
    prompt: str = ""
    inline: InlineOptions | None = None
    model_index: int | None = None
    image_source: str = ""
    had_local_only_image: bool = False
    prompt_format: str = "tags"
    enhancement: int = -1
    optimized_prompt: str = ""
    optimized_negative: str = ""
    optimized_model: int | None = None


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
/梦羽               打开精简快速菜单（直接发描述或「0 描述」1 步出图）
/梦羽 <描述>        自动选模型并绘图；/梦羽 0 <描述> 免 --m 指定模型直出
/梦羽 向导 [描述]   打开完整分步向导（方向 → 操作 → 模型）
/梦羽 生成提示词 <描述>  只生成英文正负面提示词并直接返回（不绘图、不扣积分）
/梦羽 转换 <描述>   预览提示词；回复生成、扩写或取消
/梦羽 重画 / 复现 / 换模型 0 / 提示词 / 原文 / 参数 / 清除
（生图 500 失败后 5 分钟内，也可直接回复「换 0」用原提示词重试）
/梦羽 角色列表 / 角色详情 丛雨
/梦羽 添加角色 名字 | 英文标签 | 特征标签（管理员）；删除角色 名字
/梦羽改图 <提示词>  直接使用 Qwen Image Edit（模型 15）编辑图片
/梦羽微调 <提示词>  基于上一张生成的网络图片继续修改
/梦羽 模型          查看可用模型索引列表（0~17，按方向分组）
/梦羽 代理          检测当前代理、Cloudflare 穿透与 HF 图床连通性（0 积分；加 实测 可真发 1 张验证额度）
/梦羽 状态          查看当前配置、模型参数与服务连通状态
/梦羽 帮助          查看本帮助（也可用 /my、/mengyu）

常用快捷参数（可写在提示词任意位置）：
· 模型：--m 14          （填索引 0~15 或别名，如 --m qwen / --m z-image；传了 --m 会跳过模型向导）
· 负面：--neg "blurry"  （覆盖默认负面提示词）
· 增强：--level 0~3（原文、忠实、补全、创意）；--raw 跳过转换
· 尺寸：--w 768 --h 1024 或 --size 1024x1024 或 --ar 16:9 / --横屏 / --竖屏
· 默认按模型推荐参数生成，单次可覆盖：--steps 28 --cfg 5 --seed 12345
· 数量：--n 2           （1~4 张，注意按次扣除积分）
· 原图：--img https://... （直接指定改图原图 URL）

改图说明：
· Qwen Image Edit（模型 15）要求原图具备可访问的公网 URL；
· 发送带公网图链的图片/引用图、使用 --img URL，或先用 /梦羽 生图后再用 /梦羽微调，均可直接改图；
· 等待补发原图期间可回复「用上一张」或「取消」。

视频模型（16~17）开发者 API 暂不支持。"""


@register(
    PLUGIN_NAME,
    "DIY",
    "通过梦羽 AI Studio（sd.exacg.cc）API 进行文生图与 Qwen Image Edit 改图",
    "0.3.4",
)
class MengyuAiPlugin(Star):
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
        self.engine = PromptEngine(context, self.config, data_dir)
        self._history = TimedStore()
        self._previews = TimedStore()
        self._last_failed = TimedStore()
        self._last_models: dict[str, int] = {}
        self._tool_calls = TimedStore(1024)
        self._busy = set()
        self._convert_slots = asyncio.Semaphore(4)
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
            "梦羽 AI Studio 插件已加载：%s",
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
            proxy_url=self._config_text("proxy_url"),
            proxy_follow_env=self._config_bool("proxy_follow_env", True),
            default_negative_prompt=self._config_text(
                "default_negative_prompt"
            ),
            width=self._config_int("width", 832, MIN_DIM, MAX_DIM),
            height=self._config_int("height", 1216, MIN_DIM, MAX_DIM),
            steps=self._config_int("steps", 28, MIN_STEPS, MAX_STEPS),
            z_image_auto_steps=self._config_bool("z_image_auto_steps", False),
            use_model_presets=self._config_bool("use_model_presets", True),
            cfg=self._config_float("cfg", 7.0, MIN_CFG, MAX_CFG),
            seed=self._config_int("seed", 0, -1, 2**63 - 1),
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
            trust_env=None if settings.proxy_url else settings.proxy_follow_env,
            proxy=settings.proxy_url,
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

    @staticmethod
    def _preview_reply(event: AstrMessageEvent) -> str:
        """预览确认词忽略空白与常见句末标点，兼容直接回复「生成。」。"""
        return str(getattr(event, "message_str", "") or "").strip(
            " \t\r\n\u3000。.!！?？"
        )

    def _disabled_models(self) -> set[int]:
        return set(parse_model_list(self.config.get("disabled_models")))

    def _fallback_models(self, failed_model: int, disabled: set[int]) -> list[int]:
        candidates = parse_model_list(self.config.get("fallback_models"), max_index=14)
        return [idx for idx in candidates if idx != failed_model and idx not in disabled]

    def _default_quick_model(self, key: str) -> int:
        disabled = self._disabled_models()
        remembered = self._last_models.get(key)
        if remembered is not None and 0 <= remembered < QWEN_EDIT_MODEL_INDEX and remembered not in disabled:
            return remembered
        anime = self._config_int("anime_model", 11, 0, 12)
        if anime not in disabled:
            return anime
        for idx in (11, 0, 8, 13, 14, *range(15)):
            if idx not in disabled:
                return idx
        return anime

    def _retry_suggestions(self, failed_model: int, disabled: set[int]) -> list[int]:
        result: list[int] = []
        for idx in (*self._fallback_models(failed_model, disabled), 0, 11, 13, 8, 14):
            if idx != failed_model and idx not in disabled and idx not in result:
                result.append(idx)
            if len(result) >= 2:
                break
        return result

    @staticmethod
    def _parse_retry_switch(text: object) -> int | None:
        cleaned = str(text or "").strip(" \t\r\n\u3000。.!！?？,，")
        match = re.match(
            r"^(?:换|换模型|切换|改用|retry)\s*([a-zA-Z0-9_.\u4e00-\u9fff-]+)$",
            cleaned,
            flags=re.IGNORECASE,
        )
        if not match:
            return None
        idx = resolve_model_index(match.group(1))
        if idx is None or not 0 <= idx < QWEN_EDIT_MODEL_INDEX:
            return None
        return idx

    def has_pending_guide(self, event: AstrMessageEvent) -> bool:
        key = self._pending_key(event)
        if self._previews.get(key) and self._preview_reply(event) in ('生成', '扩写', '取消'):
            return True
        if self._last_failed.get(key) and self._parse_retry_switch(event.message_str) is not None:
            return True
        guide = self._guides.get(key)
        return guide is not None and guide.expires_at > time.monotonic()

    def clear_guide(self, event: AstrMessageEvent) -> None:
        key = self._pending_key(event)
        self._previews.pop(key)
        self._last_failed.pop(key)
        self._guides.pop(key, None)

    async def _send_to_session(
        self, event: AstrMessageEvent, components: list
    ) -> bool:
        """绕过事件管道，直接向当前会话主动发送一条消息。

        AstrBot 的管道在事件被 ``stop_event()``（本插件的全消息监听器、或
        其它插件的前置/后置钩子）后会关闭尚未执行完的异步生成器，yield
        之后的代码不会继续执行。因此进度提示、拆分发送的中间消息不能再
        依赖 yield，必须主动发送；最终结果仍作为唯一的 yield 交给框架。
        """
        if not self.interaction_current() or not components or MessageChain is None:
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
        quick: bool = True,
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

        if not self.interaction_current():
            return
        self._pending_edits.pop(key, None)
        self._previews.pop(key)
        if len(self._guides) > 128:
            self._guides = {
                k: v for k, v in self._guides.items() if v.expires_at > now
            }
        self._guides[key] = GuideState(
            stage="quick" if quick else "category",
            expires_at=now + GUIDE_TTL,
            prompt=clean_prompt,
            inline=inline,
            image_source=image_source,
            had_local_only_image=had_local_only,
        )
        if quick:
            yield event.plain_result(
                format_quick_menu(self._default_quick_model(key), self._disabled_models())
            )
            return
        yield event.plain_result(format_category_menu())

    def _guide_question(self, guide: GuideState) -> str:
        if guide.stage == "quick":
            return "直接发描述出图（或「编号 描述」指定模型）；其他：换模型 / 改图 / 提示词 / 取消。"
        if guide.stage == "operation":
            return format_operation_menu(guide.category)
        if guide.stage == "model":
            return format_model_menu(guide.category, OPERATION_IMAGE)
        if guide.stage == "prompt_optimize":
            return "请直接发送想优化的画面描述（或回复「扩写」「自然语言」「返回」「取消」）。"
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
                    if url or guide.image_source:
                        yield event.plain_result(
                            "已收到图片，请再发送改图要求（例如：把背景换成晚霞）。"
                        )
                    else:
                        yield event.plain_result(
                            "⚠️ 未能从该图片中获取公网可访问的 URL（仅收到本地/内网图片）。\n"
                            "请发送图片公网链接（http/https），再发送改图要求，或回复「取消」退出。"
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
            if guide.stage in {"operation", "prompt_optimize"}:
                guide.stage = "category"
                guide.category = ""
                guide.operation = ""
                guide.optimized_prompt = ""
                guide.optimized_negative = ""
                guide.optimized_model = None
                yield event.plain_result(format_category_menu())
                return
            if guide.stage == "prompt":
                self._guides.pop(key, None)
                yield event.plain_result(
                    "已退出提示词输入；重新发送「梦羽」可再选模型。"
                )
                return

        if guide.stage == "quick":
            lowered = normalized.lower()
            guide.expires_at = time.monotonic() + GUIDE_TTL
            if lowered in {"换模型", "切换", "切换模型", "选模型", "换", "全部", "模型", "列表", "完整", "models", "all", "switch"}:
                yield event.plain_result(
                    format_switch_model_menu(
                        self._default_quick_model(key), self._disabled_models()
                    )
                )
                return
            if lowered in {"向导", "完整向导", "菜单", "guide"}:
                guide.stage = "category"
                yield event.plain_result(format_category_menu())
                return
            if lowered in {"提示词", "优化", "提示词优化", "润色", "生词", "prompt"}:
                guide.category = CATEGORY_PROMPT
                guide.operation = OPERATION_PROMPT
                guide.stage = "prompt_optimize"
                if guide.prompt:
                    async for result in self._guide_optimize_prompt(
                        event, key, guide, guide.prompt, initial=True
                    ):
                        yield result
                    return
                yield event.plain_result(
                    "✨ 已进入「提示词优化」模式（不画图、不扣积分）\n"
                    "请直接发送想优化的画面描述；可顺带写明画风（二次元 / 写实 / 自然语言 / 像素）或 --m 0。\n"
                    "回复「返回」回菜单，回复「取消」退出。"
                )
                return
            if lowered in {"视频", "出视频", "video", "16", "17"}:
                self._guides.pop(key, None)
                yield event.plain_result(format_video_notice())
                return
            if lowered in {"改图", "编辑", "修图", "edit", "qwen", "15"}:
                guide.operation = OPERATION_EDIT
                guide.model_index = QWEN_EDIT_MODEL_INDEX
                async for result in self._guide_after_model(
                    event, key, guide, settings
                ):
                    yield result
                return
            if lowered in {"默认", "default"}:
                guide.model_index = self._default_quick_model(key)
                guide.operation = OPERATION_IMAGE
                async for result in self._guide_after_model(
                    event, key, guide, settings
                ):
                    yield result
                return
            bare_model = resolve_model_index(normalized)
            if bare_model is not None and 0 <= bare_model < QWEN_EDIT_MODEL_INDEX:
                self._last_models[key] = bare_model
                guide.operation = OPERATION_IMAGE
                guide.model_index = bare_model
                async for result in self._guide_after_model(
                    event, key, guide, settings
                ):
                    yield result
                return
            lead_model, lead_rest = parse_leading_model(raw_text, allow_aliases=True)
            options = parse_inline_options(
                lead_rest if lead_model is not None else raw_text, max_count=4
            )
            if options.invalid_model:
                yield event.plain_result(
                    f"未知模型“{options.invalid_model}”，请检查 --m 参数或重试。"
                )
                return
            prompt_text = options.prompt.strip()
            if not prompt_text:
                yield event.plain_result(self._guide_question(guide))
                return
            chosen = (
                options.model_index
                if options.model_index is not None
                else (lead_model if lead_model is not None else self._default_quick_model(key))
            )
            guide.prompt = prompt_text
            guide.inline = options
            guide.model_index = chosen
            if 0 <= chosen < QWEN_EDIT_MODEL_INDEX:
                self._last_models[key] = chosen
            guide.operation = OPERATION_EDIT if chosen == QWEN_EDIT_MODEL_INDEX else OPERATION_IMAGE
            async for result in self._guide_finalize(event, key, guide, settings):
                yield result
            return

        if guide.stage == "category":
            category = parse_category_choice(raw_text)
            if not category:
                yield event.plain_result(
                    "没识别到方向，请回复：1 二次元/插画系、2 写实/通用系、3 视频系、4 提示词优化；回复「取消」退出。"
                )
                return
            guide.category = category
            guide.expires_at = time.monotonic() + GUIDE_TTL
            if category == CATEGORY_VIDEO:
                self._guides.pop(key, None)
                yield event.plain_result(format_video_notice())
                return
            if category == CATEGORY_PROMPT:
                guide.operation = OPERATION_PROMPT
                guide.stage = "prompt_optimize"
                if guide.prompt:
                    async for result in self._guide_optimize_prompt(
                        event, key, guide, guide.prompt, initial=True
                    ):
                        yield result
                    return
                yield event.plain_result(
                    "✨ 已进入「提示词优化」模式（不画图、不扣积分）\n"
                    "请直接发送想优化的画面、角色或 Logo 描述；"
                    "可顺带写明画风（二次元 / 写实 / 自然语言 / 像素）或 --m 3。\n"
                    "回复「返回」重选菜单，回复「取消」退出。"
                )
                return
            operation = parse_operation_choice(raw_text, allow_index=False)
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
            guide.expires_at = time.monotonic() + GUIDE_TTL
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
            guide.expires_at = time.monotonic() + GUIDE_TTL
            async for result in self._guide_after_model(
                event, key, guide, settings
            ):
                yield result
            return

        if guide.stage == "prompt_optimize":
            async for result in self._guide_optimize_prompt(
                event, key, guide, raw_text
            ):
                yield result
            return

        if guide.stage == "prompt":
            options = parse_inline_options(raw_text, max_count=4)
            if options.invalid_model:
                yield event.plain_result(
                    f"未知模型“{options.invalid_model}”，请检查 --m 参数或重新输入提示词。"
                )
                return
            prompt_text = options.prompt
            extracted_url = ""
            if guide.operation == OPERATION_EDIT and not options.image_source:
                text_url, rest = extract_first_http_url(prompt_text)
                if text_url:
                    if self._is_acceptable_image_url(text_url, settings.base_url):
                        extracted_url = text_url
                        guide.had_local_only_image = False
                        prompt_text = rest
                    else:
                        if not rest.strip():
                            yield event.plain_result(
                                "⚠️ 该链接不是可公网访问的图片 URL，Qwen 改图需要公网图链；"
                                "请发送公网图片链接，再发送改图要求，或回复「取消」退出。"
                            )
                            return
                        if not guide.image_source:
                            guide.had_local_only_image = True
                        prompt_text = rest
            if not prompt_text:
                if extracted_url:
                    guide.image_source = extracted_url
                    guide.expires_at = time.monotonic() + GUIDE_TTL
                    yield event.plain_result(
                        "已收到图片链接，请再发送改图要求（例如：把背景换成晚霞）。"
                    )
                else:
                    yield event.plain_result("请在参数之外填写提示词。")
                return
            guide.prompt = prompt_text
            if guide.inline is not None:
                prev = guide.inline
                options = InlineOptions(
                    prompt=prompt_text,
                    model_index=options.model_index if options.model_index is not None else prev.model_index,
                    negative_prompt=options.negative_prompt if options.negative_prompt is not None else prev.negative_prompt,
                    width=options.width if options.width is not None else prev.width,
                    height=options.height if options.height is not None else prev.height,
                    steps=options.steps if options.steps is not None else prev.steps,
                    cfg=options.cfg if options.cfg is not None else prev.cfg,
                    seed=options.seed if options.seed is not None else prev.seed,
                    count=options.count if options.count is not None else prev.count,
                    image_source=options.image_source or prev.image_source,
                    level=options.level if options.level != -1 else prev.level,
                    style=options.style or prev.style,
                )
            else:
                options = replace(options, prompt=prompt_text)
            guide.inline = options
            if guide.operation == OPERATION_EDIT:
                if options.image_source:
                    guide.image_source = options.image_source
                    guide.had_local_only_image = False
                elif extracted_url:
                    guide.image_source = extracted_url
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
        if guide.model_index is not None and 0 <= guide.model_index < QWEN_EDIT_MODEL_INDEX:
            self._last_models[key] = guide.model_index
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
            if (
                not guide.image_source
                and not source_inline.image_source
                and guide.had_local_only_image
            ):
                yield event.plain_result(
                    "未能从附带图片中获取到可公网访问的图片 URL（仅收到本地/内网图片）。\n"
                    "梦羽 AI Studio 的 Qwen Image Edit 接口需要 `image_source` 公网 URL，"
                    "请附加 `--img https://...` 参数，或先用 `/梦羽` 生图后再用 `/梦羽微调` 修改。"
                )
                return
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

    def _previous(self, key: str) -> Drawing | None:
        return self._history.get(key) if self._config_bool('enable_memory', True) else None

    async def _answer_preview(self, event, text):
        key = self._pending_key(event)
        draft = self._previews.pop(key)
        if not draft:
            yield event.plain_result('暂无有效预览，请重新发送 /梦羽 转换 描述。')
        elif text == '取消':
            yield event.plain_result('已取消预览。')
        elif text == '扩写':
            async for result in self._handle_request(
                event, draft.description, inline=replace(draft.options, level=3),
                image_source=draft.source, preview=True, bridge_origin=draft.bridge_origin,
                original_prompt=draft.original_prompt,
            ):
                yield result
            if self.interaction_current() and self._previews.get(key) is None:
                self._previews.put(key, draft, PENDING_EDIT_TTL)
        else:
            async for result in self._handle_request(
                event, draft.description, inline=draft.options, image_source=draft.source,
                snapshot=draft, confirmed=True,
            ):
                yield result

    async def _history_command(self, event, command, argument):
        key = self._pending_key(event)
        if command == '清除':
            self._history.pop(key)
            self._previews.pop(key)
            self._recent_incoming.pop(key, None)
            self._last_generated.pop(key, None)
            yield event.plain_result('已清除当前用户在本会话的梦羽绘图记录。')
            return
        last = self._previous(key)
        if not last:
            yield event.plain_result('暂无绘图记录，可能已过期或未启用绘图记忆。')
            return
        if command in ('提示词', '原文', '参数'):
            yield event.plain_result({'提示词': last.prompts(), '原文': last.description,
                                      '参数': last.parameters()}[command])
            return
        if command == '换模型':
            model = resolve_model_index(argument) if argument else None
            if model is None or not 0 <= model < QWEN_EDIT_MODEL_INDEX:
                yield event.plain_result('请指定生图模型，例如 /梦羽 换模型 3。')
                return
            description = last.scene or last.description
            async for result in self._handle_request(
                event, description, inline=InlineOptions(prompt=description, model_index=model),
            ):
                yield result
            return
        if command == '复现' and last.seed < 0:
            yield event.plain_result('上次未返回实际种子，无法复现。可发送 /梦羽 重画。')
            return
        repeat = replace(last, seed=last.seed if command == '复现' else -1, count=1)
        async for result in self._handle_request(
            event, repeat.description, inline=repeat.options, image_source=repeat.source,
            snapshot=repeat,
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
        if lowered in PROXY_SUBCOMMANDS:
            yield event.plain_result(await self._build_proxy_check_text())
            return

        command, *args = raw_prompt.split(maxsplit=1)
        arg = args[0] if args else ''
        if command.lower() in PROXY_SUBCOMMANDS or command == '实测':
            parts = arg.split()
            if command == '实测':
                async for result in self._run_live_proxy_probe(event, parts[0] if parts else ''):
                    yield result
                return
            if parts and parts[0].lower() in {'实测', 'test', 'live'}:
                async for result in self._run_live_proxy_probe(event, parts[1] if len(parts) > 1 else ''):
                    yield result
                return
            yield event.plain_result(await self._build_proxy_check_text())
            return
        if command in ('生成', '扩写', '取消') and not arg:
            async for result in self._answer_preview(event, command):
                yield result
            return
        if command in ('重画', '复现', '换模型', '提示词', '原文', '参数', '清除'):
            async for result in self._history_command(event, command, arg):
                yield result
            return
        if command in ('角色列表', '角色详情', '添加角色', '删除角色'):
            if command in ('添加角色', '删除角色') and not event.is_admin():
                yield event.plain_result('仅 AstrBot 管理员可以修改角色库。')
                return
            yield event.plain_result(self.engine.characters.command(raw_prompt))
            return
        if command in ('生成提示词', '提示词生成', '生词'):
            inline = parse_inline_options(arg, max_count=1)
            if inline.invalid_model:
                yield event.plain_result(
                    f"未知模型“{inline.invalid_model}”，请发送 /梦羽 模型 查看可用模型索引（0~14）。"
                )
                return
            if not inline.prompt:
                yield event.plain_result(
                    "请在后面填写画面描述，例如：/梦羽 生成提示词 穿和服的丛雨在樱花树下"
                )
                return
            async with self._convert_slots:
                text = await self._generate_prompt_text(
                    event,
                    inline.prompt,
                    model_index=inline.model_index if inline.model_index is not None else -1,
                    style=inline.style,
                    negative=inline.negative_prompt,
                    enhancement=inline.level,
                )
            yield event.plain_result(text)
            return
        preview = command in ('转换', '预览')
        manual = command == '向导'
        inline = parse_inline_options(arg if preview or manual else raw_prompt, max_count=4)
        if inline.invalid_model:
            yield event.plain_result(
                f"未知模型“{inline.invalid_model}”，请发送 /梦羽 模型 查看可用模型索引（0~15）。"
            )
            return
        if not inline.prompt and not manual:
            yield event.plain_result(
                "请在参数后面填写提示词，例如：/梦羽 一只橘猫 --ar 16:9 --m 14"
            )
            return
        if manual or (inline.model_index is None and not preview and not self._config_bool('auto_route', True)):
            async for result in self._begin_guide(
                event, prompt=inline.prompt, inline=inline, settings=settings,
                quick=not manual,
            ):
                yield result
            return

        require_image = False
        if not preview and not manual and inline.model_index is None:
            lead_model, lead_rest = parse_leading_model(raw_prompt, allow_aliases=False)
            if lead_model is not None:
                lead_opts = parse_inline_options(lead_rest, max_count=4)
                if lead_opts.invalid_model:
                    yield event.plain_result(
                        f"未知模型“{lead_opts.invalid_model}”，请发送 /梦羽 模型 查看可用模型索引（0~15）。"
                    )
                    return
                if lead_opts.prompt:
                    inline = replace(
                        lead_opts,
                        model_index=lead_opts.model_index if lead_opts.model_index is not None else lead_model,
                    )
                    require_image = inline.model_index == QWEN_EDIT_MODEL_INDEX

        async for result in self._handle_request(
            event, inline.prompt, require_image=require_image, inline=inline, settings=settings, preview=preview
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
        bare = self._preview_reply(event)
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
        is_prefixed = raw_message.startswith(("/", "!", "！"))
        if is_prefixed and starts_with_command(event.message_str, ALL_COMMANDS):
            return
        if not is_prefixed and starts_with_command(
            event.message_str,
            tuple(cmd for cmd in ALL_COMMANDS if cmd != "my"),
        ):
            return

        key = self._pending_key(event)
        now = time.monotonic()
        if bare in ('生成', '扩写', '取消') and self._previews.get(key):
            event.should_call_llm(False)
            event.stop_event()
            async for result in self._answer_preview(event, bare):
                yield result
            return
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
                    bridge = getattr(self, '_image_bridge', None)
                    previous = bridge.previous(event) if bridge else None
                    last_url = '' if previous else self._get_last_generated_url(key)
                    event.should_call_llm(False)
                    event.stop_event()
                    if not previous and not last_url:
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
                        bridge_image=previous,
                        inline=pending.inline,
                        preview=pending.preview,
                        settings=settings,
                    ):
                        yield result
                    return

                settings = await self._sync_settings()
                if not self.interaction_current():
                    return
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
                        preview=pending.preview,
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
            if not self.interaction_current():
                return
            event.should_call_llm(False)
            event.stop_event()
            async for result in self._guide_handle_message(
                event, key, guide, settings
            ):
                yield result
            return

        failed_draft = self._last_failed.get(key)
        if failed_draft is not None:
            retry_model = self._parse_retry_switch(raw_message)
            if retry_model is not None:
                self._last_failed.pop(key)
                event.should_call_llm(False)
                event.stop_event()
                settings = await self._sync_settings()
                retry_drawing = replace(
                    failed_draft,
                    model=retry_model,
                    options=replace(failed_draft.options, model_index=retry_model),
                )
                async for result in self._handle_request(
                    event,
                    retry_drawing.description,
                    inline=retry_drawing.options,
                    snapshot=retry_drawing,
                    confirmed=True,
                    settings=settings,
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
        action: str = 'auto',
        style: str = '',
        aspect_ratio: str = '',
        enhancement: int = -1,
        count: int = 1,
    ):
        """用户明确要求直接画图、壁纸、头像、插画或修改图片时调用一次，不用询问模型或英文标签。

        只需 prompt。插件自行选择模型、转换标签、配置参数并发送图片。不可重复提交或虚构链接。
        若用户只是想“生成/写一段提示词”而不出图，请改用 mengyu_generate_prompt，不要调用本工具。
        不为讨论、评价、教程或视频请求调用。不要自行添加质量词、负面词或采样参数。

        Args:
            prompt(string): 用户原始中文描述，按对话补全明确指代，如“画你”用当前角色名；编辑时只传修改要求。
            model_index(number): 默认 -1 自动选择；仅用户指定模型时填 0~15。
            width(number): 可选图片宽度（64~2048），传 0 表示使用默认配置。
            height(number): 可选图片高度（64~2048），传 0 表示使用默认配置。
            steps(number): 可选采样步数（1~50），传 0 表示使用默认配置（Z-Image 自动 8 步）。
            cfg(number): 可选 CFG 引导强度（1.0~10.0），传 0 表示使用默认配置。
            negative_prompt(string): 可选负面提示词，留空表示使用默认配置。
            seed(number): 可选随机种子，-1 表示随机。
            action(string): auto 自动，edit 修改附图或上一张，continue 继承上次描述换场景或风格重绘，redraw 原提示词重画，preview 仅预览。
            style(string): 用户指定的画风，默认空。
            aspect_ratio(string): 用户明确指定的比例，如 16:9，否则空。
            enhancement(number): -1 默认，0 原文，1 忠实，2 补全，3 创意。
            count(number): 用户明确指定的张数，默认 1，最多 4。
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
        action = (
            action.strip().lower()
            if isinstance(action, str) and action.strip()
            else "auto"
        )
        style_text = style.strip() if isinstance(style, str) else ""
        style_value = "" if style_text.lower() in ("auto", "自动") else style_text
        aspect_text = str(aspect_ratio or "").strip().replace("：", ":")
        ratio = (
            parse_inline_options(f"--ar {aspect_text}")
            if re.fullmatch(r"\d{1,2}:\d{1,2}", aspect_text)
            else None
        )
        negative_text = (
            str(negative_prompt).strip() if negative_prompt is not None else ""
        )
        parsed_model = _tool_int(model_index, -1, -1, 999999)
        width_value = _tool_optional_int(width, MIN_DIM, MAX_DIM)
        height_value = _tool_optional_int(height, MIN_DIM, MAX_DIM)
        steps_value = _tool_optional_int(steps, MIN_STEPS, MAX_STEPS)
        cfg_value = _tool_optional_float(cfg, MIN_CFG, MAX_CFG)
        seed_value = _tool_int(seed, -1, -1, 2**63 - 1)

        key = self._pending_key(event)
        message_id = getattr(event.message_obj, 'message_id', None)
        request_id = (key, str(message_id) if message_id else clean_prompt, action)
        if self._tool_calls.get(request_id):
            yield event.plain_result('本条绘图请求已处理，请勿重复提交。')
            return
        self._tool_calls.put(request_id, True, 120 if message_id else 5)
        last = self._previous(key)
        has_last_url = bool(self._get_last_generated_url(key))
        chosen_model: int | None = None
        if parsed_model >= 0:
            chosen_model = parsed_model
        attached = bool(self._extract_image_components(event))
        editing = action == 'edit' or chosen_model == QWEN_EDIT_MODEL_INDEX
        if action in ('auto', 'preview') and chosen_model is None:
            editing = attached or bool((last or has_last_url) and re.search(
                r'^(?:把|给)?(?:这张|上张|上一张|原图|背景|衣服|头发|她的|他的)?(?:改成|换成|换为|改为|加上|去掉|移除|换掉)', clean_prompt))
        if (editing or attached or (action == 'redraw' and last and last.source)) and not self._config_bool('enable_llm_edit', True):
            yield event.plain_result('自动改图已关闭，请使用 /梦羽改图。')
            return
        if action == 'redraw':
            async for result in self._history_command(event, '重画', ''):
                yield result
            return
        if action == 'continue':
            if not last:
                yield event.plain_result('没有可继承的绘图记录，请描述要画的主体。')
                return
            combined = f'{last.scene or last.description}。新要求优先：{clean_prompt}'
            clean_prompt = combined[-MAX_PROMPT_LENGTH:]
        explicit_url = ""
        if editing:
            chosen_model = QWEN_EDIT_MODEL_INDEX
            if not attached:
                text_url, _ = extract_first_http_url(event.message_str)
                if text_url and self._is_acceptable_image_url(text_url, settings.base_url):
                    explicit_url = text_url
        inline = InlineOptions(
            prompt=clean_prompt,
            model_index=chosen_model,
            level=_tool_int(enhancement, -1, -1, 3),
            style=style_value,
            count=_tool_int(count, 1, 1, 4),
            negative_prompt=negative_text or None,
            width=width_value if width_value is not None else (ratio.width if ratio else None),
            height=height_value if height_value is not None else (ratio.height if ratio else None),
            steps=steps_value,
            cfg=cfg_value,
            seed=seed_value if seed_value >= 0 else None,
            image_source=explicit_url or None,
        )
        if chosen_model is None and not self._config_bool('auto_route', True):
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
            require_image=editing,
            preview=action == 'preview',
            use_previous=editing and not attached and not explicit_url,
        ):
            yield result

    @filter.llm_tool(name="mengyu_generate_prompt")
    async def llm_generate_prompt(
        self,
        event: AstrMessageEvent,
        description: str,
        model_index: int = -1,
        style: str = "",
        prompt_format: str = "tags",
        enhancement: int = -1,
    ) -> str:
        """用户要求帮忙生成、编写、翻译或润色 AI 绘图英文提示词（但不要求实际画图）时调用。

        返回英文正面提示词、负面提示词及推荐参数，不提交生图、不消耗梦羽积分。

        Args:
            description(string): 用户的画面或主题描述（如角色、服饰、场景、构图、风格、Logo 要求等）。
            model_index(number): 可选目标模型索引 0~14，默认 -1 自动选择。
            style(string): 可选画风，如 anime、pixel、pencil、illustration、realistic、logo 等，默认空。
            prompt_format(string): tags 输出 Danbooru 英文标签（默认），natural 输出英文自然语言描述（适合 Flux/SD3/Logo）。
            enhancement(number): -1 默认（智能补全），1 忠实转换，2 补全细节，3 创意扩写。
        """
        settings = await self._sync_settings()
        if not settings.enable_llm_tool:
            return "当前插件已关闭大模型工具，请使用 `/梦羽 生成提示词 <描述>` 指令。"
        async with self._convert_slots:
            return await self._generate_prompt_text(
                event,
                description,
                model_index=_tool_int(model_index, -1, -1, 999999),
                style=style,
                prompt_format=prompt_format,
                enhancement=_tool_int(enhancement, -1, -1, 3),
            )

    async def _generate_prompt_text(
        self,
        event: AstrMessageEvent,
        description: str,
        *,
        model_index: int = -1,
        style: str = "",
        prompt_format: str = "tags",
        negative: str | None = None,
        enhancement: int = -1,
        state_target: GuideState | None = None,
    ) -> str:
        clean_desc = str(description or "").strip()
        if not clean_desc:
            return "生成提示词失败：请提供画面或主题描述。"
        if len(clean_desc) > MAX_PROMPT_LENGTH:
            return f"生成提示词失败：描述过长（{len(clean_desc)} 字符），请控制在 {MAX_PROMPT_LENGTH} 字符以内。"

        persona = self._config_text("persona_character")
        if persona:
            clean_desc = re.sub(
                r"(?<=画)一?张?你(?!们)|^你(?=穿|戴|坐|站|在|的|拿|抱|和|$)",
                lambda _: persona,
                clean_desc,
            )

        style_text = str(style or "").strip()
        if style_text.lower() in {"auto", "自动"}:
            style_text = ""
        fmt = str(prompt_format or "tags").strip().lower()
        want_natural = fmt in {"natural", "sentence", "prose", "自然语言"} or bool(
            re.search(r"英文自然语言|自然语言提示词|flux|sd3|midjourney", f"{clean_desc} {style_text}", re.I)
        )

        if model_index >= 0:
            if model_index not in MODELS_BY_INDEX or model_index >= QWEN_EDIT_MODEL_INDEX:
                return f"无效的模型索引：{model_index}，请使用 0~{QWEN_EDIT_MODEL_INDEX - 1}。"
            chosen = model_index
        else:
            chosen = self.engine.route(clean_desc, style_text)
            if not want_natural and chosen in {13, Z_IMAGE_MODEL_INDEX}:
                # 默认「tags」格式保证输出英文 Danbooru 标签，不落到 Z-Image 中文策略。
                if re.search(r"写实|摄影|真实照片|real|photo", f"{clean_desc} {style_text}", re.I):
                    want_natural = True
                else:
                    chosen = self._config_int("anime_model", 11, 0, 12)

        spec = MODELS_BY_INDEX[chosen]
        strategy_override = (
            "english_natural"
            if (want_natural or chosen in {13, Z_IMAGE_MODEL_INDEX})
            else ""
        )
        level = (
            max(2, self._config_int("enhancement_level", 2, 0, 3))
            if enhancement < 0
            else enhancement
        )
        try:
            prepared = await self.engine.prepare(
                getattr(event, "unified_msg_origin", "") or "",
                clean_desc,
                chosen,
                level=level,
                negative=negative,
                style=style_text,
                strategy_override=strategy_override,
                force_convert=True,
            )
        except ImageGenerationError as exc:
            return f"生成提示词失败：{exc}"
        except Exception:
            logger.warning("梦羽英文提示词生成异常", exc_info=True)
            return "生成提示词失败：请检查当前会话的聊天模型是否可用。"

        if state_target is not None and self.interaction_current():
            state_target.optimized_prompt = prepared.prompt
            state_target.optimized_negative = prepared.negative
            state_target.optimized_model = chosen

        size = prepared.size or spec.size or (832, 1216)
        steps = 8 if (spec.index == Z_IMAGE_MODEL_INDEX and self._config_bool("z_image_auto_steps", False)) else spec.recommended_steps
        cfg_val = spec.cfg if spec.cfg is not None else self._config_float("cfg", 7.0, MIN_CFG, MAX_CFG)
        lines = [
            f"✨ 梦羽英文提示词（{format_model_name(chosen)} · {prepared.strategy}）",
            f"正面：\n{prepared.prompt}",
        ]
        if prepared.negative:
            lines.append(f"负面：\n{prepared.negative}")
        lines.append(f"建议参数：{size[0]}×{size[1]} · {steps} 步 · CFG {cfg_val:g}")
        return "\n".join(lines)

    async def _guide_optimize_prompt(
        self,
        event: AstrMessageEvent,
        key: str,
        guide: GuideState,
        raw_text: str,
        *,
        initial: bool = False,
    ):
        text = raw_text.strip()
        lowered = text.strip(" \t\r\n\u3000。.!！?？,，").lower()
        if not initial and lowered in {"好了", "完成", "够了", "谢谢", "可以了", "done", "ok"}:
            self._guides.pop(key, None)
            yield event.plain_result("👌 已退出提示词优化；需要时再发「梦羽」即可。")
            return

        if not initial and guide.optimized_prompt and lowered in {"gpt画", "gpt生成", "用gpt画", "用gpt生成", "chatgpt画"}:
            bridge = getattr(self, "_image_bridge", None)
            if not (bridge and getattr(bridge, "can_draw_with_gpt", lambda: False)()):
                yield event.plain_result(
                    "当前未开启「图片互通」联动或未启用 ChatGPT2API 模块；"
                    "可回复「生成」改用梦羽出图，或先在设置开启联动。"
                )
                return
            self._guides.pop(key, None)
            async for result in bridge.draw_with_gpt(event, guide.optimized_prompt, original=guide.prompt):
                yield result
            return

        compare = lowered in {"两个都画", "双引擎对比"} and not initial
        if compare and not guide.optimized_prompt:
            yield event.plain_result("请先发送画面描述，优化提示词后再对比。")
            return
        if not initial and guide.optimized_prompt and (compare or lowered in {"生成", "出图", "画吧", "直接画", "开始画"}):
            model_idx = guide.optimized_model if guide.optimized_model is not None else 11
            if model_idx == Z_IMAGE_MODEL_INDEX or guide.prompt_format == "natural":
                model_idx = 13 if model_idx in {13, Z_IMAGE_MODEL_INDEX} else model_idx
            spec = MODELS_BY_INDEX[model_idx]
            size = spec.size or (832, 1216)
            steps = 8 if (model_idx == Z_IMAGE_MODEL_INDEX and self._config_bool("z_image_auto_steps", False)) else spec.recommended_steps
            cfg_val = spec.cfg if spec.cfg is not None else self._config_float("cfg", 7.0, MIN_CFG, MAX_CFG)
            inline = InlineOptions(
                prompt=guide.optimized_prompt,
                model_index=model_idx,
                negative_prompt=guide.optimized_negative,
                level=0,
            )
            snapshot = Drawing(
                description=guide.prompt or text,
                options=inline,
                model=model_idx,
                prompt=guide.optimized_prompt,
                negative=guide.optimized_negative,
                strategy=guide.prompt_format,
                level=max(2, guide.enhancement if guide.enhancement >= 0 else 2),
                width=size[0],
                height=size[1],
                steps=steps,
                cfg=cfg_val,
                seed=self._config_int("seed", 0, -1, 2**63 - 1),
                count=1,
                source="",
                scene=guide.prompt or text,
            )
            if compare:
                bridge = getattr(self, '_image_bridge', None)
                if not bridge or not bridge.can_draw_with_gpt():
                    yield event.plain_result('请先开启图片互通并启用 GPT，或回复「生成」只用梦羽。')
                    return
                async for result in bridge.compare(event, snapshot):
                    yield result
                return
            self._guides.pop(key, None)
            async for result in self._handle_request(
                event,
                guide.prompt or text,
                inline=inline,
                snapshot=snapshot,
                confirmed=True,
            ):
                yield result
            return

        options = parse_inline_options(text, max_count=1)
        if options.invalid_model:
            yield event.plain_result(
                f"未知模型“{options.invalid_model}”，请检查 --m 参数或继续描述想要的效果。"
            )
            return

        desc = options.prompt.strip()
        if options.model_index is not None:
            guide.model_index = options.model_index
        if options.level != -1:
            guide.enhancement = options.level
        if options.style:
            guide.inline = replace(guide.inline, style=options.style) if guide.inline else options

        if not initial and guide.optimized_prompt:
            if lowered in {"扩写", "详细点", "丰富点", "加细节"}:
                guide.enhancement = 3
                desc = guide.prompt
            elif lowered in {"精简", "忠实", "简单点", "简洁点"}:
                guide.enhancement = 1
                desc = guide.prompt
            elif lowered in {"自然语言", "英文句子", "自然描述"}:
                guide.prompt_format = "natural"
                desc = guide.prompt
            elif lowered in {"标签", "danbooru", "tag", "tags"}:
                guide.prompt_format = "tags"
                desc = guide.prompt
            elif lowered in {"写实", "真实风"}:
                guide.prompt_format = "natural"
                guide.model_index = 13
                desc = guide.prompt
            elif lowered in {"二次元", "动漫", "插画"}:
                guide.prompt_format = "tags"
                guide.model_index = self._config_int("anime_model", 11, 0, 12)
                desc = guide.prompt
            elif lowered.startswith(("重来", "重新", "换个")):
                cleaned = re.sub(r"^(?:重来|重新|换个)[：: ]*", "", desc).strip()
                if not cleaned:
                    yield event.plain_result("请发送新的画面描述。")
                    return
                desc = cleaned
            elif desc and re.match(
                r"^(?:再|多|把|给|加|加上|增加|补充|去掉|移除|不要|换成|改成|换为|改为|背景|衣服|发型|姿势|光线|视角|风格)",
                desc,
            ):
                desc = f"{guide.prompt}；{desc}"

        if not desc:
            yield event.plain_result("请发送画面描述，或回复「扩写」「自然语言」「取消」。")
            return

        guide.prompt = desc
        guide.expires_at = time.monotonic() + GUIDE_TTL
        async with self._convert_slots:
            output = await self._generate_prompt_text(
                event,
                desc,
                model_index=guide.model_index if guide.model_index is not None else -1,
                style=guide.inline.style if guide.inline else "",
                prompt_format=guide.prompt_format,
                negative=options.negative_prompt,
                enhancement=guide.enhancement,
                state_target=guide,
            )
        if output.startswith(("✨ 梦羽英文提示词",)):
            bridge = getattr(self, "_image_bridge", None)
            has_gpt = bool(bridge and getattr(bridge, "can_draw_with_gpt", lambda: False)())
            draw_tip = "回复「生成」（梦羽）或「GPT画」（ChatGPT2API）直接出图；「两个都画」各生成一张，分别消耗额度" if has_gpt else "回复「生成」直接用这组词出图"
            output += (
                f"\n\n💬 可直接复制使用；继续发「扩写 / 精简 / 自然语言 / 加点樱花」可继续微调，"
                f"{draw_tip}，或回复「返回」「取消」。"
            )
        yield event.plain_result(output)

    async def _handle_request(
        self, event, prompt, *args, **kwargs,
    ):
        key = self._pending_key(event)
        if key in self._busy:
            yield event.plain_result('上一次绘图还在处理中，请稍候。')
            return
        self._busy.add(key)
        try:
            results = [item async for item in self._run_request(event, prompt, *args, **kwargs)]
        finally:
            self._busy.discard(key)
        for result in results:
            yield result

    async def _prepare_drawing(self, event, description, options, spec, settings, source):
        async with self._convert_slots:
            prepared = await self.engine.prepare(
                getattr(event, "unified_msg_origin", "") or "",
                description, spec.index, level=options.level,
                negative=options.negative_prompt, style=options.style,
            )
            if not prepared.prompt.strip() or len(prepared.prompt) > MAX_PROMPT_LENGTH:
                raise ImageGenerationError('转换结果为空或过长，请简化描述或加 --raw。')
            presets = settings.use_model_presets
            size = prepared.size or (spec.size if presets else None) or (settings.width, settings.height)
            fallback = False
            if presets and spec.requires_image_source and not (options.width and options.height):
                original = await source_size(source)
                fallback = not original
                size = original or size
        auto_steps = settings.z_image_auto_steps if spec.index == Z_IMAGE_MODEL_INDEX else presets
        scene = description
        previous = self._previous(self._pending_key(event))
        if source and previous and source == previous.output_url:
            scene = f'{previous.scene}。后续修改：{description}'[-MAX_PROMPT_LENGTH:]
        default_steps = (
            8 if (spec.index == Z_IMAGE_MODEL_INDEX and settings.z_image_auto_steps)
            else (spec.recommended_steps if auto_steps else settings.steps)
        )
        return Drawing(
            description=description, options=options, model=spec.index, source=source,
            prompt=prepared.prompt, negative=prepared.negative, strategy=prepared.strategy,
            level=prepared.level, width=options.width or size[0], height=options.height or size[1],
            steps=options.steps or default_steps,
            cfg=options.cfg or (presets and spec.cfg) or settings.cfg,
            seed=options.seed if options.seed is not None else settings.seed,
            count=options.count or settings.image_count, fallback=fallback, scene=scene,
        )

    async def _run_request(
        self,
        event: AstrMessageEvent,
        prompt: str,
        require_image: bool = False,
        image_source: str = "",
        *,
        bridge_image=None,
        bridge_origin=None,
        original_prompt: str = "",
        ignore_attachments: bool = False,
        inline: InlineOptions | None = None,
        settings: RuntimeSettings | None = None,
        fallback_notice: str = "",
        from_llm_tool: bool = False,
        preview: bool = False,
        snapshot: Drawing | None = None,
        confirmed: bool = False,
        use_previous: bool = False,
    ):
        if settings is None:
            settings = await self._sync_settings()

        if event.get_group_id() and not settings.allow_group:
            yield event.plain_result(
                "该指令仅支持私聊使用，请联系管理员开启群聊权限。"
            )
            return

        preview = preview or (not confirmed and self._config_bool('confirm_generation', False))
        if not preview and not self.client.configured:
            yield event.plain_result(
                "尚未配置梦羽 AI Studio API Key，请先在插件配置中填写 api_key（可在 https://sd.exacg.cc/userinfo 获取）。"
            )
            return

        if len(prompt) > MAX_PROMPT_LENGTH:
            yield event.plain_result(
                f"提示词过长（{len(prompt)} 字符），请控制在 {MAX_PROMPT_LENGTH} 字符以内。"
            )
            return

        if not self.interaction_current():
            return
        key = self._pending_key(event)
        self._previews.pop(key)
        persona = self._config_text('persona_character')
        if persona and not snapshot:
            original_prompt = original_prompt or prompt
            prompt = re.sub(r'(?<=画)一?张?你(?!们)|^你(?=穿|戴|坐|站|在|的|拿|抱|和|$)', lambda _: persona, prompt)
        explicit_inline_source = (inline.image_source if inline else "") or ""
        resolved_source = (image_source or "").strip()
        components = [] if snapshot or ignore_attachments else self._extract_image_components(event)
        if bridge_image is not None:
            bridge_origin = bridge_image.identity
        had_local_only_image = False
        auto_picked_recent = False

        if not resolved_source and explicit_inline_source:
            candidate_source = explicit_inline_source.strip()
            if self._is_acceptable_image_url(candidate_source, settings.base_url):
                resolved_source = candidate_source
            else:
                had_local_only_image = True

        if not resolved_source and not had_local_only_image and components:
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

        if use_previous and not resolved_source and not had_local_only_image:
            resolved_source = self._get_last_generated_url(key)

        # 判断是否处于改图语义
        explicit_model = inline.model_index if inline else None
        is_edit_mode = (
            require_image
            or bool(resolved_source)
            or bool(components)
            or explicit_model == QWEN_EDIT_MODEL_INDEX
        )

        if snapshot:
            model_index = snapshot.model
        elif explicit_model is not None:
            model_index = explicit_model
        elif is_edit_mode:
            model_index = QWEN_EDIT_MODEL_INDEX
        else:
            try:
                model_index = self.engine.route(prompt, inline.style if inline else '')
            except ImageGenerationError as exc:
                yield event.plain_result(str(exc))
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

        if (
            explicit_model is not None
            and explicit_model != QWEN_EDIT_MODEL_INDEX
            and (require_image or is_edit_mode)
        ):
            if require_image:
                yield event.plain_result(
                    f"改图固定使用模型 [{QWEN_EDIT_MODEL_INDEX}] Qwen Image Edit，"
                    f"请去掉 --m {explicit_model} 后重试。"
                )
            else:
                yield event.plain_result(
                    f"模型 [{explicit_model}] 不支持图片输入；"
                    "如需按图修改请去掉 --m 或使用 /梦羽改图。"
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
            self._remember_pending_edit(event, prompt, inline=inline, preview=preview)
            minutes = int(PENDING_EDIT_TTL // 60)
            bridge = getattr(self, '_image_bridge', None)
            has_last_url = (bridge and bridge.previous(event)) or self._get_last_generated_url(key)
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

        cooldown_key, prev_cooldown = '', None
        if not preview:
            remaining, cooldown_key, prev_cooldown = await self._take_cooldown(event, settings)
            if remaining:
                if confirmed and snapshot:
                    self._previews.put(key, snapshot, PENDING_EDIT_TTL)
                yield event.plain_result(f"冷却中，请 {remaining} 秒后再试。")
                return

        if bridge_image is not None:
            resolved_source = await self._image_bridge.public_url(
                event, bridge_image, self, settings.base_url,
            )
            if not resolved_source:
                await self._restore_cooldown(cooldown_key, prev_cooldown)
                tip = self._image_bridge.failed(event, 'mengyu', original_prompt or prompt, prompt,
                                                editing=True, origin=bridge_origin)
                yield event.plain_result('梦羽需要有效的公网图片链接。请改用 ChatGPT2API，或指定 --img 公网图链。' + tip)
                return

        if not snapshot and self._config_bool('show_conversion', False):
            await self._send_to_session(event, [Plain(f'正在为 {format_model_name(model_index)} 整理提示词…')])
        try:
            options = replace(inline or InlineOptions(prompt=prompt), model_index=model_index)
            drawing = snapshot or await self._prepare_drawing(
                event, prompt, options, spec, settings, resolved_source,
            )
            if not snapshot and (bridge_origin is not None or original_prompt):
                drawing = replace(drawing, bridge_origin=bridge_origin, original_prompt=original_prompt)
        except (Exception, asyncio.CancelledError) as exc:
            await self._restore_cooldown(cooldown_key, prev_cooldown)
            if isinstance(exc, asyncio.CancelledError):
                raise
            if isinstance(exc, ImageGenerationError):
                yield event.plain_result(f'提示词处理失败：{exc}')
            else:
                logger.warning('梦羽提示词处理异常：%s', type(exc).__name__)
                yield event.plain_result('提示词处理失败，未提交绘图。请检查模型设置或加 --raw 直出。')
            return
        if not self.interaction_current():
            await self._restore_cooldown(cooldown_key, prev_cooldown)
            return
        if preview:
            self._previews.put(key, drawing, PENDING_EDIT_TTL)
            yield event.plain_result(drawing.preview())
            return
        req_count, req_seed = drawing.count, drawing.seed
        req_width, req_height = drawing.width, drawing.height
        req_steps, req_cfg = drawing.steps, drawing.cfg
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
        fallback_from: int | None = None
        disabled = self._disabled_models()
        bridge = getattr(self, '_image_bridge', None)

        def retry_hint():
            return bridge.failed(event, 'mengyu', drawing.original_prompt or drawing.description,
                                 drawing.prompt, editing=bool(resolved_source),
                                 origin=drawing.bridge_origin, snapshot=drawing) if bridge else ''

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
                                drawing.prompt,
                                negative_prompt=drawing.negative,
                                width=req_width,
                                height=req_height,
                                steps=req_steps,
                                cfg=req_cfg,
                                model_index=model_index,
                                seed=call_seed,
                                image_source=resolved_source,
                            )
                        except ApiError as exc:
                            can_fallback = (
                                exc.status_code == 500
                                and not resolved_source
                                and not generated
                                and fallback_from is None
                                and "ZeroGPU" not in str(exc)
                            )
                            backups = self._fallback_models(model_index, disabled) if can_fallback else []
                            if backups:
                                fallback_from = model_index
                                model_index = backups[0]
                                drawing = replace(
                                    drawing,
                                    model=model_index,
                                    options=replace(drawing.options, model_index=model_index),
                                )
                                logger.warning(
                                    "梦羽模型 [%s] HTTP 500，自动回退到 [%s] 重试：%s",
                                    fallback_from, model_index, exc,
                                )
                                batch = await self.client.generate(
                                    drawing.prompt,
                                    negative_prompt=drawing.negative,
                                    width=req_width,
                                    height=req_height,
                                    steps=req_steps,
                                    cfg=req_cfg,
                                    model_index=model_index,
                                    seed=call_seed,
                                    image_source=resolved_source,
                                )
                            else:
                                if generated:
                                    partial_error = str(exc)
                                    break
                                raise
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
            msg = f"{action}失败：{exc}"
            if self.interaction_current() and not resolved_source:
                self._last_failed.put(key, drawing, PENDING_EDIT_TTL)
                suggestions = self._retry_suggestions(model_index, disabled)
                if suggestions:
                    tips = " 或 ".join(f"「换 {idx}」" for idx in suggestions)
                    msg += f"\n💡 已保留刚才的提示词（5 分钟内有效），可直接回复{tips}换模型重试（无需重新输入）。"
            yield event.plain_result(msg + retry_hint())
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
                f"{action}失败：插件内部错误，请查看 AstrBot 日志。" + retry_hint()
            )
            return

        if not self.interaction_current():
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
            if not resolved_source and 0 <= model_index < QWEN_EDIT_MODEL_INDEX:
                self._last_models[key] = model_index
                self._last_failed.pop(key)
            if self._config_bool('enable_memory', True):
                seed = generated[0].seed if generated[0].seed is not None else req_seed
                self._history.put(key, replace(drawing, seed=seed, output_url=last_url),
                                  60 * self._config_int('memory_minutes', 30, 1, 1440))
            self._remember_last_generated(
                key, paths[0], last_url, settings.last_image_ttl
            )
            if bridge:
                for index, (path, image) in enumerate(zip(paths, generated)):
                    bridge.generated(event, path, image.source, settings.last_image_ttl,
                                     engine='mengyu', model=format_model_name(model_index),
                                     original=drawing.original_prompt or drawing.description,
                                     prompt=drawing.prompt, negative=drawing.negative,
                                     origin=drawing.bridge_origin, primary=index == 0)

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
        if fallback_from is not None:
            caption_lines.append(
                f"⚠️ 原模型 {format_model_name(fallback_from)} 异常（HTTP 500），已自动改用 {format_model_name(model_index)} 生成。"
            )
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
        if self._config_bool('show_prompt', False):
            caption_lines.append(drawing.prompts())
        if drawing.fallback:
            caption_lines.append(f"未读到原图尺寸，本次使用 {req_width}×{req_height}；可用 --size 指定。")
        if partial_error:
            caption_lines.append(f"⚠️ 部分生成中断：{partial_error}")

        caption = "\n".join(caption_lines)

        if not paths:
            await self._restore_cooldown(cooldown_key, prev_cooldown)
            yield event.plain_result(f"{action}失败：接口没有返回图片。" + retry_hint())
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

    async def _build_proxy_check_text(self) -> str:
        if hasattr(self.client, "check_proxy"):
            report = await self.client.check_proxy()
            return report.format_report()
        ok, msg = await self.client.check_connection()
        return f"🌐 梦羽代理/连通性检测：{'✅' if ok else '❌'} {msg}"

    async def _run_live_proxy_probe(self, event: AstrMessageEvent, model_arg: str):
        if event.get_group_id() and not event.is_admin():
            yield event.plain_result(
                "群聊中仅管理员可执行付费实测；免费代理检测请发送 `/梦羽 代理`。"
            )
            return
        if not self.client.configured:
            yield event.plain_result(
                "尚未配置梦羽 AI Studio API Key，请先在插件配置中填写 api_key。"
            )
            return
        idx = 0
        if model_arg:
            resolved = resolve_model_index(model_arg)
            if resolved is None or not 0 <= resolved < QWEN_EDIT_MODEL_INDEX:
                yield event.plain_result(
                    f"无效的实测模型“{model_arg}”，请指定 0~{QWEN_EDIT_MODEL_INDEX - 1} 的生图模型，或留空默认用 0。"
                )
                return
            idx = resolved

        cf_node = ""
        if hasattr(self.client, "check_proxy"):
            report = await self.client.check_proxy()
            cf_node = report.cf_node
            if not report.api_ok:
                yield event.plain_result(report.format_report())
                return

        await self._send_to_session(
            event,
            [Plain(f"🧪 正在通过当前代理实测 {format_model_name(idx)}（512×512，成功扣 1 积分，失败不扣）…")],
        )
        started = time.monotonic()
        try:
            images = await self.client.generate(
                "a beautiful anime girl, detailed face, high quality",
                negative_prompt="blurry, low quality, distorted",
                width=512,
                height=512,
                steps=8 if idx == Z_IMAGE_MODEL_INDEX else 20,
                cfg=7.0,
                model_index=idx,
                seed=-1,
            )
            paths = [
                await self.store.save(img.data, img.mime_type)
                for img in images
            ]
        except ImageGenerationError as exc:
            node_hint = f"（CF 节点 {cf_node}）" if cf_node else ""
            yield event.plain_result(
                f"❌ 代理实测失败{node_hint}：{exc}"
            )
            return
        except Exception:
            logger.exception("梦羽代理实测异常")
            yield event.plain_result("❌ 代理实测时发生插件内部错误，请查看 AstrBot 日志。")
            return

        if not paths:
            yield event.plain_result("❌ 代理实测未返回图片。")
            return

        elapsed = time.monotonic() - started
        node_hint = f"｜CF 节点 {cf_node}" if cf_node else ""
        caption = f"✅ 代理实测成功：{format_model_name(idx)}｜耗时 {elapsed:.1f}s{node_hint}"
        yield event.chain_result([Plain(caption + "\n"), Image.fromFileSystem(str(paths[0]))])

    async def _build_status_text(self, settings: RuntimeSettings) -> str:
        proxy_line = ""
        if hasattr(self.client, "check_proxy"):
            report = await self.client.check_proxy()
            ok, conn_msg = report.api_ok, report.short_status()
            proxy_line = report.mode_label()
            if not report.configured_proxy and report.proxy_env:
                proxy_line = f"{proxy_line}（{report.proxy_env}）"
        else:
            ok, conn_msg = await self.client.check_connection()
        conn_icon = "✅" if ok else "❌"
        lines = [
            f"⚙️ 梦羽 AI Studio 状态：{conn_icon} {conn_msg}",
            f"· 接口地址：{self.client.endpoint or '未配置'}",
            f"· API Key：{'已配置' if self.client.api_key else '未配置'}",
            *([f"· 代理环境：{proxy_line}"] if proxy_line else []),
            f"· 自动选模：{'开' if self._config_bool('auto_route', True) else '关'}｜AI 转换：{'开' if self._config_bool('enable_conversion', True) else '关'}｜增强等级：{self._config_int('enhancement_level', 2, 0, 3)}",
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
        preview: bool = False,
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
            preview=preview,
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

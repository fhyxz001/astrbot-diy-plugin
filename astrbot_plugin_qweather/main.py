"""AstrBot 高德天气通勤助手插件。

功能概览：
1. 对接高德开放平台 Web 服务 API：地理编码（/v3/geocode/geo）、行政区域
   （/v3/config/district，兜底）与天气查询（/v3/weather/weatherInfo，
   extensions=base 实况 / all 预报）；
2. 支持配置高德 Web 服务 Key 与默认省市地区，支持命令查询任意省市天气；
3. 每天早上 07:00（时间与过滤规则可配置）自动检测当日天气：
   晴天、阴天、多云等平稳天气静默跳过，仅在雨天、雪天、冰雹、雾天、霾、沙尘、
   强风等影响通勤的天气时主动私聊提醒；
4. 晚间（默认 18:00 起）提前检查次日是否存在影响通勤的天气，命中则私聊提醒一次。
5. 天气查询回复与定时推送文案可结合 AstrBot 当前人格进行 AI 润色
   （可配置模型/人格/超时，失败自动回退原始模板文案）。
"""

from __future__ import annotations

import asyncio
import hashlib
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.star import Context, Star, register

if __package__:
    from .core.client import AmapClient, AmapError
    from .core.commute import (
        DEFAULT_COMMUTE_KEYWORDS,
        assess_commute_weather,
        format_daily_commute_push,
        format_evening_next_day_push,
        format_weather_query,
    )
    from .core.models import PushTarget, WeatherReport
    from .core.polisher import polish_weather_text
    from .core.state import PluginStateStore
    from .core.utils import (
        as_bool,
        as_int,
        as_text,
        extract_command_arg,
        is_time_in_window,
        is_valid_push_time,
        is_valid_umo,
        parse_keywords,
        parse_push_time,
        parse_region_query,
        resolve_timezone,
    )
else:
    from core.client import AmapClient, AmapError
    from core.commute import (
        DEFAULT_COMMUTE_KEYWORDS,
        assess_commute_weather,
        format_daily_commute_push,
        format_evening_next_day_push,
        format_weather_query,
    )
    from core.models import PushTarget, WeatherReport
    from core.polisher import polish_weather_text
    from core.state import PluginStateStore
    from core.utils import (
        as_bool,
        as_int,
        as_text,
        extract_command_arg,
        is_time_in_window,
        is_valid_push_time,
        is_valid_umo,
        parse_keywords,
        parse_push_time,
        parse_region_query,
        resolve_timezone,
    )

try:
    from astrbot.core.utils.astrbot_path import get_astrbot_plugin_data_path
except Exception:  # pragma: no cover - 兼容测试或旧版 AstrBot

    def get_astrbot_plugin_data_path() -> str:
        return str(Path.cwd() / "data" / "plugin_data")


PLUGIN_NAME = "astrbot_plugin_qweather"
WEATHER_COMMANDS = ("天气", "weather", "tq")

# 定时推送允许的滞后补偿窗口（分钟），防止进程于 07:00 附近重启漏推，同时避免白天晚些时候误推。
DAILY_CATCHUP_MINUTES = 30
# 晚间次日天气检查的最小间隔（分钟），避免调度循环过于频繁地请求接口。
EVENING_CHECK_INTERVAL_MINUTES = 30

HELP_TEXT = """高德天气通勤助手
/天气 [省 市 | 城市]      查询实时天气与未来3天预报（留空查默认地区）
/天气 绑定 [省 市]        在私聊中绑定每日通勤天气提醒
/天气 解绑                取消当前私聊的绑定订阅
/天气 状态                查看高德 API 配置、推送时间与过滤规则
/天气 测试推送 [强制]     立即执行一次早间推送检测（加“强制”可忽略晴阴过滤）
/天气 帮助                显示本帮助"""


@dataclass(frozen=True)
class RuntimeSettings:
    """插件运行时配置快照。"""

    amap_key: str
    province: str
    city: str
    bind_umo: str
    daily_push_enabled: bool
    daily_push_hour: int
    daily_push_minute: int
    daily_push_time_text: str
    timezone_name: str
    commute_filter_enabled: bool
    commute_keywords: tuple[str, ...]
    commute_wind_threshold: int
    evening_forecast_enabled: bool
    evening_forecast_start_hour: int
    evening_forecast_start_minute: int
    evening_forecast_start_text: str
    quiet_hours_enabled: bool
    quiet_start_hour: int
    quiet_start_minute: int
    quiet_start_text: str
    quiet_end_hour: int
    quiet_end_minute: int
    quiet_end_text: str
    api_cache_minutes: int
    extra_targets: tuple[PushTarget, ...]
    request_timeout: int
    enable_llm_tool: bool
    ai_polish_enabled: bool
    ai_provider_id: str
    ai_persona_id: str
    ai_timeout_seconds: int

    @property
    def client_signature(self) -> tuple[str, int, int]:
        return (
            self.amap_key,
            self.request_timeout,
            self.api_cache_minutes,
        )


@register(
    PLUGIN_NAME,
    "hexbkyoma",
    "高德天气查询与每日早7点通勤恶劣天气私聊提醒",
    "2.1.1",
)
class AmapWeatherPlugin(Star):
    """AstrBot 高德天气插件主类。"""

    def __init__(
        self,
        context: Context,
        config: AstrBotConfig | dict[str, Any] | None = None,
        *,
        client: AmapClient | None = None,
        state_store: PluginStateStore | None = None,
    ) -> None:
        super().__init__(context)
        self.config: Any = config if config is not None else {}
        # 必须在 _read_settings() 之前初始化，配置告警去重依赖该集合。
        self._warned_time_keys: set[str] = set()

        settings = self._read_settings()
        self._client_signature = settings.client_signature
        self._external_client = client is not None
        self.client = client if client is not None else self._build_client(settings)

        data_dir = Path(get_astrbot_plugin_data_path()) / PLUGIN_NAME
        self.state = (
            state_store
            if state_store is not None
            else PluginStateStore(data_dir / "state.json")
        )

        self._scheduler_task: asyncio.Task[None] | None = None
        self._push_lock = asyncio.Lock()
        self._closing = False
        self._last_evening_check_mono = 0.0

    async def initialize(self) -> None:
        """插件激活时启动后台定时推送任务。"""
        if self._scheduler_task is not None and not self._scheduler_task.done():
            return
        self._closing = False
        settings = await self._sync_settings()
        self._scheduler_task = asyncio.create_task(
            self._scheduler_loop(),
            name="amap_weather_scheduler",
        )
        targets = self._collect_push_targets(settings)
        logger.info(
            "高德天气插件已启动：定时推送=%s（%s %s），通勤过滤=%s，"
            "晚间次日提醒=%s，AI 润色=%s，生效目标数=%d。",
            "开启" if settings.daily_push_enabled else "关闭",
            settings.daily_push_time_text,
            settings.timezone_name,
            "开启" if settings.commute_filter_enabled else "关闭",
            "开启" if settings.evening_forecast_enabled else "关闭",
            "开启" if settings.ai_polish_enabled else "关闭",
            len(targets),
        )
        if not settings.amap_key:
            logger.warning(
                "高德天气插件尚未配置 amap_key，所有天气请求都将失败；"
                "请到高德开放平台控制台创建「Web服务」类型的 Key。"
            )

    async def terminate(self) -> None:
        """插件卸载或重载时取消后台任务并释放 HTTP 连接池。"""
        self._closing = True
        if self._scheduler_task is not None and not self._scheduler_task.done():
            self._scheduler_task.cancel()
            await asyncio.gather(self._scheduler_task, return_exceptions=True)
        self._scheduler_task = None

        if not self._external_client:
            try:
                await self.client.close()
            except Exception:
                logger.debug("关闭高德天气 HTTP 客户端异常。", exc_info=True)
        logger.info("高德天气插件已停止。")

    @staticmethod
    def _build_client(settings: RuntimeSettings) -> AmapClient:
        return AmapClient(
            api_key=settings.amap_key,
            timeout=float(settings.request_timeout),
            cache_ttl_seconds=float(settings.api_cache_minutes * 60),
        )

    def _config_missing_text(self) -> str:
        """按缺失项返回可操作的配置提示文案。"""
        settings = self._read_settings()
        if not settings.amap_key:
            return (
                "尚未配置高德 Web 服务 Key，请先在插件配置中填写 amap_key"
                "（高德开放平台 → 应用管理 → 我的应用 → 添加 Key → 服务平台选「Web服务」）。"
            )
        return ""

    def _parse_hhmm_setting(
        self, key: str, default: tuple[int, int]
    ) -> tuple[int, int]:
        default_str = f"{default[0]:02d}:{default[1]:02d}"
        raw_time = as_text(self.config.get(key) or default_str)
        if not is_valid_push_time(raw_time):
            warn_sig = f"{key}:{raw_time}"
            if raw_time and warn_sig not in self._warned_time_keys:
                self._warned_time_keys.add(warn_sig)
                logger.warning(
                    "%s 配置格式无效：%s，已回退为 %s。",
                    key,
                    raw_time,
                    default_str,
                )
            return default
        return parse_push_time(raw_time, default=default)

    def _read_settings(self) -> RuntimeSettings:
        hour, minute = self._parse_hhmm_setting("daily_push_time", (7, 0))
        eve_hour, eve_minute = self._parse_hhmm_setting(
            "evening_forecast_start_time", (18, 0)
        )
        qs_hour, qs_minute = self._parse_hhmm_setting(
            "quiet_start_time", (2, 0)
        )
        qe_hour, qe_minute = self._parse_hhmm_setting("quiet_end_time", (7, 0))

        return RuntimeSettings(
            amap_key=as_text(self.config.get("amap_key")),
            province=as_text(self.config.get("province")),
            city=as_text(self.config.get("city")),
            bind_umo=str(self.config.get("bind_umo") or "").strip(),
            daily_push_enabled=as_bool(
                self.config.get("daily_push_enabled"), True
            ),
            daily_push_hour=hour,
            daily_push_minute=minute,
            daily_push_time_text=f"{hour:02d}:{minute:02d}",
            timezone_name=as_text(self.config.get("timezone")) or "Asia/Shanghai",
            commute_filter_enabled=as_bool(
                self.config.get("commute_filter_enabled"), True
            ),
            commute_keywords=parse_keywords(
                self.config.get("commute_weather_keywords"),
                DEFAULT_COMMUTE_KEYWORDS,
            ),
            commute_wind_threshold=as_int(
                self.config.get("commute_wind_scale_threshold"), 6, 0, 12
            ),
            evening_forecast_enabled=as_bool(
                self.config.get("evening_forecast_enabled"), True
            ),
            evening_forecast_start_hour=eve_hour,
            evening_forecast_start_minute=eve_minute,
            evening_forecast_start_text=f"{eve_hour:02d}:{eve_minute:02d}",
            quiet_hours_enabled=as_bool(
                self.config.get("quiet_hours_enabled"), True
            ),
            quiet_start_hour=qs_hour,
            quiet_start_minute=qs_minute,
            quiet_start_text=f"{qs_hour:02d}:{qs_minute:02d}",
            quiet_end_hour=qe_hour,
            quiet_end_minute=qe_minute,
            quiet_end_text=f"{qe_hour:02d}:{qe_minute:02d}",
            api_cache_minutes=as_int(
                self.config.get("api_cache_minutes"), 5, 0, 60
            ),
            extra_targets=self._parse_extra_targets(),
            request_timeout=as_int(self.config.get("request_timeout"), 15, 5, 60),
            enable_llm_tool=as_bool(self.config.get("enable_llm_tool"), True),
            ai_polish_enabled=as_bool(self.config.get("ai_polish_enabled"), True),
            ai_provider_id=as_text(self.config.get("ai_provider_id")),
            ai_persona_id=as_text(self.config.get("ai_persona_id")),
            ai_timeout_seconds=as_int(
                self.config.get("ai_timeout_seconds"), 30, 5, 120
            ),
        )

    def _parse_extra_targets(self) -> tuple[PushTarget, ...]:
        raw_items = self.config.get("extra_targets", [])
        if isinstance(raw_items, dict):
            if isinstance(raw_items.get("items"), list):
                raw_items = raw_items["items"]
            elif "city" in raw_items or "bind_umo" in raw_items:
                raw_items = [raw_items]
            else:
                raw_items = [
                    v for v in raw_items.values() if isinstance(v, dict)
                ]
        if not isinstance(raw_items, list):
            return ()

        targets: list[PushTarget] = []
        for idx, entry in enumerate(raw_items, start=1):
            if not isinstance(entry, dict):
                continue
            if not as_bool(entry.get("enabled"), True):
                continue
            province = as_text(entry.get("province"))
            city = as_text(entry.get("city"))
            bind_umo = str(entry.get("bind_umo") or "").strip()
            if not (city or province) or not is_valid_umo(bind_umo):
                logger.warning(
                    "第 %d 个 extra_targets 缺少城市或 bind_umo 格式有误，已跳过。",
                    idx,
                )
                continue
            targets.append(
                PushTarget(
                    key=self._make_target_key(province, city, bind_umo),
                    province=province,
                    city=city,
                    bind_umo=bind_umo,
                    source="extra",
                )
            )
        return tuple(targets)

    @staticmethod
    def _make_target_key(province: str, city: str, bind_umo: str) -> str:
        raw = f"{province.strip()}\0{city.strip()}\0{bind_umo.strip()}"
        return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]

    def _collect_push_targets(self, settings: RuntimeSettings) -> list[PushTarget]:
        """汇总并去重所有推送目标（默认配置 + 额外列表 + 私聊绑定）。"""
        candidates: list[PushTarget] = []

        if (settings.city or settings.province) and is_valid_umo(settings.bind_umo):
            candidates.append(
                PushTarget(
                    key=self._make_target_key(
                        settings.province, settings.city, settings.bind_umo
                    ),
                    province=settings.province,
                    city=settings.city,
                    bind_umo=settings.bind_umo,
                    source="default",
                )
            )

        candidates.extend(settings.extra_targets)

        for sub in self.state.list_subscriptions():
            candidates.append(
                PushTarget(
                    key=self._make_target_key(
                        sub.province, sub.city, sub.bind_umo
                    ),
                    province=sub.province,
                    city=sub.city,
                    bind_umo=sub.bind_umo,
                    source="subscription",
                )
            )

        deduped: list[PushTarget] = []
        seen_keys: set[str] = set()
        for target in candidates:
            if target.key in seen_keys:
                continue
            seen_keys.add(target.key)
            deduped.append(target)
        return deduped

    async def _sync_settings(self) -> RuntimeSettings:
        settings = self._read_settings()
        if (
            not self._external_client
            and settings.client_signature != self._client_signature
        ):
            old_client = self.client
            self.client = self._build_client(settings)
            self._client_signature = settings.client_signature
            try:
                await old_client.close()
            except Exception:
                logger.debug("关闭旧高德天气客户端异常。", exc_info=True)
        return settings

    def _resolve_region_for_event(
        self,
        raw_query: str,
        event: AstrMessageEvent,
        settings: RuntimeSettings,
    ) -> tuple[str, str]:
        """按指令参数 -> 当前会话绑定地区 -> 全局默认地区优先级解析省市。"""
        if raw_query.strip():
            return parse_region_query(raw_query)

        sub = self.state.get_subscription(event.unified_msg_origin)
        if sub and (sub.city or sub.province):
            return sub.province, sub.city

        return settings.province, settings.city

    @staticmethod
    def _mark_handled(event: AstrMessageEvent) -> None:
        setattr(event, "_amap_weather_handled", True)
        should_call_llm = getattr(event, "should_call_llm", None)
        if callable(should_call_llm):
            should_call_llm(False)
        stop_event = getattr(event, "stop_event", None)
        if callable(stop_event):
            stop_event()

    async def _polish_weather_text(
        self,
        text: str,
        umo: str,
        settings: RuntimeSettings,
        *,
        scene: str = "query",
    ) -> str:
        """结合人格润色天气文案；润色失败时静默回退为原始模板文案。"""
        if not settings.ai_polish_enabled:
            return text
        try:
            return await polish_weather_text(
                self.context,
                umo=umo,
                base_text=text,
                provider_id=settings.ai_provider_id,
                persona_id=settings.ai_persona_id,
                timeout=float(settings.ai_timeout_seconds),
                scene=scene,
            )
        except Exception:
            logger.debug("天气文案 AI 润色失败，回退原始文案。", exc_info=True)
            return text

    async def _dispatch_weather_arg(
        self,
        event: AstrMessageEvent,
        arg: str,
        settings: RuntimeSettings,
    ):
        lowered = arg.lower()

        if lowered in {"帮助", "help", "?"}:
            yield event.plain_result(HELP_TEXT)
            return

        if lowered in {"状态", "status"}:
            yield event.plain_result(self._format_status(event, settings))
            return

        if lowered in {"解绑", "取消绑定", "退订", "unbind"}:
            removed = self.state.remove_subscription(event.unified_msg_origin)
            if removed:
                yield event.plain_result("已取消当前私聊的每日通勤天气提醒。")
            else:
                yield event.plain_result("当前会话尚未绑定任何推送订阅。")
            return

        if (
            lowered == "绑定"
            or lowered.startswith("绑定 ")
            or lowered == "订阅"
            or lowered.startswith("订阅 ")
        ):
            region_arg = arg[2:].strip()
            async for msg in self._handle_bind(event, region_arg, settings):
                yield msg
            return

        if lowered == "测试推送" or lowered.startswith("测试推送 "):
            force = "强制" in lowered or "force" in lowered
            async for msg in self._handle_test_push(event, settings, force=force):
                yield msg
            return

        async for msg in self._handle_weather_query(event, arg, settings):
            yield msg

    @filter.command("天气", alias={"weather", "tq"})
    async def weather_command(self, event: AstrMessageEvent):
        """查询天气或管理私聊通勤推送绑定。"""
        if getattr(event, "_amap_weather_handled", False):
            return
        self._mark_handled(event)
        settings = await self._sync_settings()
        arg = extract_command_arg(event.message_str, WEATHER_COMMANDS)
        async for msg in self._dispatch_weather_arg(event, arg, settings):
            yield msg

    @filter.event_message_type(filter.EventMessageType.ALL)
    async def on_bare_private_command(self, event: AstrMessageEvent):
        """支持私聊中直接发送无前缀的“天气”“天气 城市”指令。"""
        if getattr(event, "_amap_weather_handled", False):
            return
        get_group_id = getattr(event, "get_group_id", None)
        if callable(get_group_id) and get_group_id():
            return

        text = str(getattr(event, "message_str", "") or "").strip()
        if not text:
            return
        stripped = text.lstrip("/!！.。").strip()

        if stripped == "天气" or stripped.startswith("天气 "):
            self._mark_handled(event)
            settings = await self._sync_settings()
            arg = extract_command_arg(stripped, WEATHER_COMMANDS)
            async for msg in self._dispatch_weather_arg(event, arg, settings):
                yield msg
            return

    @filter.llm_tool("query_weather")
    async def llm_query_weather(
        self,
        event: AstrMessageEvent,
        city: str = "",
        province: str = "",
    ):
        """查询中国省市实时天气与未来3天预报。当用户询问天气、气温或降雨时调用。

        Args:
            city(string): 城市或区县名称（如“深圳市”“朝阳区”），留空则使用插件默认配置地区。
            province(string): 可选省份或直辖市名称（如“广东省”“北京市”），用于同名城市消歧。
        """
        settings = await self._sync_settings()
        if not settings.enable_llm_tool:
            return "当前已禁用高德天气大模型工具，请使用 /天气 指令。"
        if not self.client.configured:
            return self._config_missing_text() or "尚未配置高德天气接口凭据。"

        prov = province.strip()
        city_name = city.strip()
        if not prov and not city_name:
            prov, city_name = self._resolve_region_for_event("", event, settings)
        elif city_name and not prov:
            prov, city_name = parse_region_query(city_name)

        if not city_name and not prov:
            return "未提供城市名称，且插件尚未配置默认省市地区。"

        try:
            report = await self.client.fetch_weather_report(prov, city_name)
            return format_weather_query(report)
        except AmapError as exc:
            return f"查询高德天气失败：{exc}"
        except Exception:
            logger.exception("LLM 工具查询高德天气异常")
            return "查询高德天气失败：服务内部异常。"

    async def _handle_weather_query(
        self,
        event: AstrMessageEvent,
        region_arg: str,
        settings: RuntimeSettings,
    ):
        if not self.client.configured:
            yield event.plain_result(
                self._config_missing_text() or "尚未配置高德天气接口凭据。"
            )
            return

        province, city = self._resolve_region_for_event(region_arg, event, settings)
        if not province and not city:
            yield event.plain_result(
                "请指定要查询的城市，例如：/天气 广东省 深圳市\n或先在插件配置中设置默认省市。"
            )
            return

        try:
            report = await self.client.fetch_weather_report(province, city)
        except AmapError as exc:
            yield event.plain_result(f"天气查询失败：{exc}")
            return
        except Exception:
            logger.exception("查询高德天气异常")
            yield event.plain_result("天气查询失败：服务异常，请稍后再试。")
            return

        base_text = format_weather_query(report)
        polished = await self._polish_weather_text(
            base_text,
            event.unified_msg_origin,
            settings,
            scene="query",
        )
        yield event.plain_result(polished)

    async def _handle_bind(
        self,
        event: AstrMessageEvent,
        region_arg: str,
        settings: RuntimeSettings,
    ):
        if event.get_group_id():
            yield event.plain_result(
                "定时通勤天气提醒仅支持私聊推送；请私聊机器人发送 `/天气 绑定 [省 市]`。"
            )
            return
        if not self.client.configured:
            yield event.plain_result(
                self._config_missing_text() or "尚未配置高德天气接口凭据。"
            )
            return

        umo = event.unified_msg_origin
        if not is_valid_umo(umo):
            yield event.plain_result(f"当前会话 UMO 格式异常（{umo}），无法绑定。")
            return

        province, city = parse_region_query(
            region_arg, settings.province, settings.city
        )
        if not province and not city:
            yield event.plain_result(
                "请指定绑定地区，例如：/天气 绑定 广东省 深圳市"
            )
            return

        try:
            location = await self.client.lookup_city(province, city)
        except AmapError as exc:
            yield event.plain_result(f"地区校验失败，未保存绑定：{exc}")
            return

        self.state.upsert_subscription(umo, province, city)
        filter_desc = (
            "仅雨/雪/雹/雾/强风等影响通勤天气时提醒"
            if settings.commute_filter_enabled
            else "每日必推"
        )
        yield event.plain_result(
            f"✅ 已绑定私聊推送：\n"
            f"• 地区：{location.display_name}\n"
            f"• 每日检查时间：{settings.daily_push_time_text}（{settings.timezone_name}）\n"
            f"• 推送策略：{filter_desc}"
        )

    async def _handle_test_push(
        self,
        event: AstrMessageEvent,
        settings: RuntimeSettings,
        *,
        force: bool = False,
    ):
        if not self.client.configured:
            yield event.plain_result(
                self._config_missing_text() or "尚未配置高德天气接口凭据。"
            )
            return

        targets = self._collect_push_targets(settings)
        if not targets:
            # 若未全局配置 UMO，则在私聊中按默认/绑定地区试跑当前会话
            if event.get_group_id():
                yield event.plain_result(
                    "尚未配置 bind_umo，且当前为群聊；请先配置 bind_umo 或在私聊中发送 `/天气 绑定`。"
                )
                return
            province, city = self._resolve_region_for_event("", event, settings)
            if not province and not city:
                yield event.plain_result("尚未配置默认省市地区。")
                return
            targets = [
                PushTarget(
                    key="adhoc",
                    province=province,
                    city=city,
                    bind_umo=event.unified_msg_origin,
                    source="adhoc",
                )
            ]

        summary_lines: list[str] = []
        for target in targets:
            try:
                report = await self.client.fetch_weather_report(
                    target.province,
                    target.city,
                )
            except AmapError as exc:
                summary_lines.append(f"❌ {target.region_label} 查询失败：{exc}")
                continue

            assessment = assess_commute_weather(
                report,
                filter_enabled=settings.commute_filter_enabled and not force,
                keywords=settings.commute_keywords,
                wind_threshold=settings.commute_wind_threshold,
            )
            if not assessment.should_push:
                today_text = (
                    f"{report.daily[0].text_day}/{report.daily[0].text_night}"
                    if report.daily
                    else (report.now.text if report.now else "平稳")
                )
                summary_lines.append(
                    f"⏭️ {report.location.display_name} -> {target.bind_umo}："
                    f"今日天气平稳（{today_text}），按规则跳过推送。（可用 `/天气 测试推送 强制` 预览）"
                )
                continue

            text = format_daily_commute_push(report, assessment)
            text = await self._polish_weather_text(
                text,
                target.bind_umo,
                settings,
                scene="daily",
            )
            sent = await self._send_private_message(target.bind_umo, text)
            if sent:
                summary_lines.append(
                    f"✅ {report.location.display_name} -> {target.bind_umo}：已发送测试提醒。"
                )
            else:
                summary_lines.append(
                    f"⚠️ {report.location.display_name} -> {target.bind_umo}：发送失败，请检查 UMO。"
                )

        yield event.plain_result("\n".join(summary_lines))

    def _format_status(
        self, event: AstrMessageEvent, settings: RuntimeSettings
    ) -> str:
        targets = self._collect_push_targets(settings)
        default_region = (
            f"{settings.province} {settings.city}".strip() or "未配置"
        )
        lines = [
            "高德天气插件状态",
            f"• 高德 Key：{'已配置' if settings.amap_key else '未配置'}",
            "• 接口：高德 Web 服务 API（/v3/weather/weatherInfo + /v3/geocode/geo）",
            f"• 默认地区：{default_region}",
            f"• 每日推送：{'开启' if settings.daily_push_enabled else '关闭'}（{settings.daily_push_time_text} {settings.timezone_name}）",
            f"• 通勤过滤：{'开启（晴/阴/多云跳过，雨雪雹雾等提醒）' if settings.commute_filter_enabled else '关闭（每日必推）'}",
            f"• 风力阈值：{settings.commute_wind_threshold} 级" if settings.commute_wind_threshold > 0 else "• 风力阈值：不限制",
            f"• 晚间次日提醒：{'开启' if settings.evening_forecast_enabled else '关闭'}（{settings.evening_forecast_start_text} 起监测次日恶劣天气）",
            f"• 凌晨免打扰：{'开启' if settings.quiet_hours_enabled else '关闭'}（{settings.quiet_start_text}~{settings.quiet_end_text} 禁止主动推送）",
            f"• 接口缓存：{settings.api_cache_minutes} 分钟",
            (
                f"• AI 润色：开启（超时 {settings.ai_timeout_seconds} 秒，"
                f"模型 {settings.ai_provider_id or '跟随会话'}，"
                f"人格 {settings.ai_persona_id or '跟随会话/默认'}，失败回退原文）"
                if settings.ai_polish_enabled
                else "• AI 润色：关闭"
            ),
            f"• 当前会话 UMO：{event.unified_msg_origin}",
            f"• 已生效推送目标（{len(targets)} 个）：",
        ]
        if targets:
            for item in targets:
                lines.append(
                    f"  - [{item.source}] {item.region_label} -> {item.bind_umo}"
                )
        else:
            lines.append("  - 暂无（请配置 bind_umo 或在私聊发送 `/天气 绑定 [省 市]`）")
        return "\n".join(lines)

    @staticmethod
    def _is_quiet_hours(current: datetime, settings: RuntimeSettings) -> bool:
        """判断是否处于凌晨免打扰时段（默认 02:00~07:00 严禁主动推送）。"""
        if not settings.quiet_hours_enabled:
            return False
        now_minutes = current.hour * 60 + current.minute
        return is_time_in_window(
            now_minutes,
            (settings.quiet_start_hour, settings.quiet_start_minute),
            (settings.quiet_end_hour, settings.quiet_end_minute),
        )

    @staticmethod
    def _resolve_evening_target_date(
        current: datetime, settings: RuntimeSettings
    ) -> str:
        """若当前处于晚间次日提醒时段，返回目标预报日期 YYYY-MM-DD；否则返回空字符串。"""
        if not settings.evening_forecast_enabled:
            return ""
        now_minutes = current.hour * 60 + current.minute
        start_hm = (
            settings.evening_forecast_start_hour,
            settings.evening_forecast_start_minute,
        )
        end_hm = (
            (settings.quiet_start_hour, settings.quiet_start_minute)
            if settings.quiet_hours_enabled
            else (5, 0)
        )
        if not is_time_in_window(now_minutes, start_hm, end_hm):
            return ""

        start_minutes = start_hm[0] * 60 + start_hm[1]
        if now_minutes >= start_minutes:
            # 傍晚/深夜（如 18:00~23:59）：提醒明天
            return (current + timedelta(days=1)).strftime("%Y-%m-%d")
        # 午夜过后到 02:00 前（如 00:00~01:59）：提醒即将到来的今天白天
        return current.strftime("%Y-%m-%d")

    async def _scheduler_loop(self) -> None:
        """后台调度循环：每分钟检查每日定时推送，并按间隔检查晚间次日天气。"""
        # 启动后稍等数秒，待平台适配器就绪后再开始首轮检查。
        try:
            await asyncio.sleep(5)
            while not self._closing:
                try:
                    settings = await self._sync_settings()
                    if self.client.configured:
                        tz = resolve_timezone(settings.timezone_name)
                        now_local = datetime.now(tz)
                        if not self._is_quiet_hours(now_local, settings):
                            if settings.daily_push_enabled:
                                await self._process_daily_push(
                                    settings, now_dt=now_local
                                )
                            if settings.evening_forecast_enabled:
                                loop_now = asyncio.get_running_loop().time()
                                interval_sec = EVENING_CHECK_INTERVAL_MINUTES * 60
                                if (
                                    self._last_evening_check_mono <= 0.0
                                    or loop_now - self._last_evening_check_mono
                                    >= interval_sec
                                ):
                                    self._last_evening_check_mono = loop_now
                                    await self._process_evening_forecast_alert(
                                        settings, now_dt=now_local
                                    )
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.exception("高德天气后台调度循环发生未预期异常。")

                await asyncio.sleep(30)
        except asyncio.CancelledError:
            return

    async def _process_daily_push(
        self,
        settings: RuntimeSettings | None = None,
        *,
        now_dt: datetime | None = None,
    ) -> int:
        """执行每日定时天气检查与通勤提醒推送，返回本次实际发送条数。"""
        async with self._push_lock:
            if settings is None:
                settings = await self._sync_settings()
            if not settings.daily_push_enabled or not self.client.configured:
                return 0

            targets = self._collect_push_targets(settings)
            if not targets:
                return 0

            tz = resolve_timezone(settings.timezone_name)
            current = (
                now_dt.astimezone(tz) if now_dt is not None else datetime.now(tz)
            )
            if self._is_quiet_hours(current, settings):
                return 0

            scheduled = current.replace(
                hour=settings.daily_push_hour,
                minute=settings.daily_push_minute,
                second=0,
                microsecond=0,
            )
            elapsed_seconds = (current - scheduled).total_seconds()
            if elapsed_seconds < 0 or elapsed_seconds > DAILY_CATCHUP_MINUTES * 60:
                return 0

            today_str = current.strftime("%Y-%m-%d")
            sent_count = 0
            report_cache: dict[tuple[str, str], WeatherReport] = {}

            for target in targets:
                if self.state.get_last_daily_date(target.key) == today_str:
                    continue

                region_key = (target.province.strip(), target.city.strip())
                try:
                    report = report_cache.get(region_key)
                    if report is None:
                        report = await self.client.fetch_weather_report(
                            target.province,
                            target.city,
                        )
                        report_cache[region_key] = report
                except AmapError as exc:
                    logger.warning(
                        "每日天气检查失败（%s）：%s", target.region_label, exc
                    )
                    continue
                except Exception:
                    logger.exception(
                        "每日天气检查异常（%s）。", target.region_label
                    )
                    continue

                assessment = assess_commute_weather(
                    report,
                    filter_enabled=settings.commute_filter_enabled,
                    keywords=settings.commute_keywords,
                    wind_threshold=settings.commute_wind_threshold,
                )
                if not assessment.should_push:
                    logger.info(
                        "每日天气检查完成（%s）：今日无影响通勤天气，跳过推送。",
                        report.location.display_name,
                    )
                    self.state.mark_daily_done(target.key, today_str)
                    continue

                message = format_daily_commute_push(report, assessment)
                message = await self._polish_weather_text(
                    message,
                    target.bind_umo,
                    settings,
                    scene="daily",
                )
                if await self._send_private_message(target.bind_umo, message):
                    self.state.mark_daily_done(target.key, today_str)
                    sent_count += 1
                    logger.info(
                        "已发送每日通勤天气私聊提醒：%s -> %s（原因：%s）",
                        report.location.display_name,
                        target.bind_umo,
                        "、".join(assessment.reasons) or "定时全量推送",
                    )

            return sent_count

    async def _process_evening_forecast_alert(
        self,
        settings: RuntimeSettings | None = None,
        *,
        now_dt: datetime | None = None,
    ) -> int:
        """晚间检查第二天预报：若存在影响通勤天气则提前提醒一次（按日期持久化防重）。"""
        async with self._push_lock:
            if settings is None:
                settings = await self._sync_settings()
            if (
                not settings.evening_forecast_enabled
                or not self.client.configured
            ):
                return 0

            tz = resolve_timezone(settings.timezone_name)
            current = (
                now_dt.astimezone(tz) if now_dt is not None else datetime.now(tz)
            )
            if self._is_quiet_hours(current, settings):
                return 0

            target_date_str = self._resolve_evening_target_date(
                current, settings
            )
            if not target_date_str:
                return 0

            targets = self._collect_push_targets(settings)
            if not targets:
                return 0

            sent_count = 0
            forecast_cache: dict[tuple[str, str], tuple[Any, list[Any]]] = {}

            for target in targets:
                if self.state.has_evening_forecast_warned(
                    target.key, target_date_str
                ):
                    continue

                region_key = (target.province.strip(), target.city.strip())
                try:
                    cached = forecast_cache.get(region_key)
                    if cached is None:
                        location = await self.client.lookup_city(
                            target.province, target.city
                        )
                        daily_list = await self.client.get_weather_3d(location)
                        cached = (location, daily_list)
                        forecast_cache[region_key] = cached
                    else:
                        location, daily_list = cached
                except AmapError as exc:
                    logger.warning(
                        "晚间次日天气检查失败（%s）：%s",
                        target.region_label,
                        exc,
                    )
                    continue
                except Exception:
                    logger.exception(
                        "晚间次日天气检查异常（%s）。",
                        target.region_label,
                    )
                    continue

                target_day = next(
                    (d for d in daily_list if d.fx_date == target_date_str),
                    None,
                )
                if target_day is None:
                    continue

                assessment = assess_commute_weather(
                    WeatherReport(
                        location=location,
                        now=None,
                        daily=[target_day],
                    ),
                    filter_enabled=True,
                    keywords=settings.commute_keywords,
                    wind_threshold=settings.commute_wind_threshold,
                )
                if not assessment.should_push:
                    continue

                message = format_evening_next_day_push(
                    location, target_day, assessment
                )
                message = await self._polish_weather_text(
                    message,
                    target.bind_umo,
                    settings,
                    scene="evening",
                )
                if await self._send_private_message(target.bind_umo, message):
                    self.state.mark_evening_forecast_warned(
                        target.key, target_date_str
                    )
                    sent_count += 1
                    logger.info(
                        "已发送晚间次日通勤天气提醒：%s（%s）-> %s",
                        location.display_name,
                        target_date_str,
                        target.bind_umo,
                    )

            return sent_count

    async def _send_private_message(self, umo: str, text: str) -> bool:
        """通过 AstrBot Context 发送主动私聊消息。"""
        try:
            chain = MessageChain().message(text)
            result = await self.context.send_message(umo, chain)
            if result is False:
                logger.warning("主动私聊推送返回失败：UMO=%s", umo)
                return False
            return True
        except Exception:
            logger.exception("发送主动私聊消息异常：UMO=%s", umo)
            return False

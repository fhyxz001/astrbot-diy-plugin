from __future__ import annotations

import logging
import sys
import tempfile
import types
import unittest
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _ensure_astrbot_stubs() -> None:
    if "astrbot" in sys.modules:
        return

    astrbot_mod = types.ModuleType("astrbot")
    api_mod = types.ModuleType("astrbot.api")
    event_mod = types.ModuleType("astrbot.api.event")
    star_mod = types.ModuleType("astrbot.api.star")

    class AstrBotConfig(dict):
        pass

    class MessageChain:
        def __init__(self) -> None:
            self.parts: list[str] = []

        def message(self, text: str):
            self.parts.append(text)
            return self

    class AstrMessageEvent:
        def __init__(
            self,
            message_str: str = "",
            umo: str = "aiocqhttp:FriendMessage:10001",
            group_id: str = "",
        ) -> None:
            self.message_str = message_str
            self.unified_msg_origin = umo
            self._group_id = group_id

        def get_group_id(self) -> str:
            return self._group_id

        def plain_result(self, text: str) -> str:
            return text

    class FilterStub:
        class EventMessageType:
            ALL = "all"

        @staticmethod
        def command(*args, **kwargs):
            def decorator(fn):
                return fn

            return decorator

        @staticmethod
        def llm_tool(*args, **kwargs):
            def decorator(fn):
                return fn

            return decorator

        @staticmethod
        def event_message_type(*args, **kwargs):
            def decorator(fn):
                return fn

            return decorator

    class Context:
        pass

    class Star:
        def __init__(self, context=None) -> None:
            self.context = context

    def register(*args, **kwargs):
        def decorator(cls):
            return cls

        return decorator

    api_mod.AstrBotConfig = AstrBotConfig
    api_mod.logger = logging.getLogger("astrbot.qweather.test")
    event_mod.AstrMessageEvent = AstrMessageEvent
    event_mod.MessageChain = MessageChain
    event_mod.filter = FilterStub
    star_mod.Context = Context
    star_mod.Star = Star
    star_mod.register = register

    sys.modules["astrbot"] = astrbot_mod
    sys.modules["astrbot.api"] = api_mod
    sys.modules["astrbot.api.event"] = event_mod
    sys.modules["astrbot.api.star"] = star_mod


_ensure_astrbot_stubs()
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from astrbot.api.event import AstrMessageEvent  # noqa: E402
from core.models import (  # noqa: E402
    LocationInfo,
    WeatherAlert,
    WeatherDaily,
    WeatherNow,
    WeatherReport,
)
from core.state import PluginStateStore  # noqa: E402
from core.utils import resolve_timezone  # noqa: E402
from main import QWeatherPlugin  # noqa: E402


class FakeQWeatherClient:
    def __init__(self) -> None:
        self.configured = True
        self.weather_host = "mock.qweatherapi.com"
        self.geo_host = "mock.qweatherapi.com"
        self.reports_by_city: dict[str, WeatherReport] = {}
        self.alerts_by_city: dict[str, list[WeatherAlert]] = {}
        self.daily_by_city: dict[str, list[WeatherDaily]] = {}

    async def close(self) -> None:
        return None

    async def lookup_city(self, province: str = "", city: str = "") -> LocationInfo:
        key = city or province
        if key in self.reports_by_city:
            return self.reports_by_city[key].location
        return LocationInfo(
            id="101280601",
            name=city or "深圳",
            adm1=province or "广东省",
            adm2=city or "深圳",
            lat="22.54",
            lon="114.08",
        )

    async def get_weather_3d(
        self, location: LocationInfo, *, use_cache: bool = True
    ) -> list[WeatherDaily]:
        for city_name, days in self.daily_by_city.items():
            if city_name:
                return days
        return []

    async def get_alerts(
        self,
        location: LocationInfo,
        *,
        mode: str = "auto",
        use_cache: bool = True,
    ) -> list[WeatherAlert]:
        return self.alerts_by_city.get(location.name, [])

    async def fetch_weather_report(
        self,
        province: str = "",
        city: str = "",
        *,
        alert_mode: str = "auto",
        include_alerts: bool = True,
    ) -> WeatherReport:
        key = city or province
        return self.reports_by_city[key]


class FakeContext:
    def __init__(self) -> None:
        self.sent: list[tuple[str, list[str]]] = []

    async def send_message(self, umo: str, chain) -> bool:
        self.sent.append((umo, list(chain.parts)))
        return True


def _sample_report(
    city_name: str, text_day: str, text_night: str = "阴"
) -> WeatherReport:
    return WeatherReport(
        location=LocationInfo(
            id="101280601",
            name=city_name,
            adm1="广东省",
            adm2=city_name,
            lat="22.54",
            lon="114.08",
        ),
        now=WeatherNow(
            obs_time="2026-12-09T07:00+08:00",
            temp="19",
            feels_like="18",
            icon="100" if text_day in {"晴", "阴"} else "305",
            text=text_day,
            wind_dir="东风",
            wind_scale="2",
            wind_speed="10",
            humidity="70",
            precip="0.0",
            vis="12",
        ),
        daily=[
            WeatherDaily(
                fx_date="2026-12-09",
                temp_max="23",
                temp_min="16",
                icon_day="100" if text_day in {"晴", "阴"} else "305",
                text_day=text_day,
                icon_night="104",
                text_night=text_night,
                wind_dir_day="东风",
                wind_scale_day="3",
                wind_dir_night="东风",
                wind_scale_night="2",
                humidity="70",
                precip="0.0",
                vis="12",
            )
        ],
        alerts=[],
    )


class PluginFlowTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.state_file = Path(self.temp.name) / "state.json"

    async def test_daily_7am_push_skips_sunny_and_pushes_rain(self) -> None:
        ctx = FakeContext()
        client = FakeQWeatherClient()
        store = PluginStateStore(self.state_file)

        config = {
            "api_key": "test-key",
            "province": "广东省",
            "city": "深圳市",
            "bind_umo": "aiocqhttp:FriendMessage:12345",
            "daily_push_enabled": True,
            "daily_push_time": "07:00",
            "timezone": "Asia/Shanghai",
            "commute_filter_enabled": True,
        }
        plugin = QWeatherPlugin(ctx, config, client=client, state_store=store)
        tz = resolve_timezone("Asia/Shanghai")

        # 1. 06:55 未到点，不触发
        client.reports_by_city["深圳市"] = _sample_report("深圳市", "小雨")
        count = await plugin._process_daily_push(
            now_dt=datetime(2026, 12, 9, 6, 55, tzinfo=tz)
        )
        self.assertEqual(count, 0)
        self.assertEqual(ctx.sent, [])

        # 2. 07:01 晴天/阴天 -> 跳过推送，且记录当日已检查
        client.reports_by_city["深圳市"] = _sample_report("深圳市", "阴", "晴")
        count = await plugin._process_daily_push(
            now_dt=datetime(2026, 12, 9, 7, 1, tzinfo=tz)
        )
        self.assertEqual(count, 0)
        self.assertEqual(ctx.sent, [])

        # 3. 次日 07:02 小雨 -> 主动私聊提醒；同日再次运行不重复发送
        client.reports_by_city["深圳市"] = _sample_report("深圳市", "中雨", "阴")
        count = await plugin._process_daily_push(
            now_dt=datetime(2026, 12, 10, 7, 2, tzinfo=tz)
        )
        self.assertEqual(count, 1)
        self.assertEqual(len(ctx.sent), 1)
        self.assertEqual(ctx.sent[0][0], "aiocqhttp:FriendMessage:12345")
        self.assertIn("今日通勤天气提醒", ctx.sent[0][1][0])

        count_dup = await plugin._process_daily_push(
            now_dt=datetime(2026, 12, 10, 7, 10, tzinfo=tz)
        )
        self.assertEqual(count_dup, 0)
        self.assertEqual(len(ctx.sent), 1)

    async def test_alert_poll_deduplication_and_persistence(self) -> None:
        ctx = FakeContext()
        client = FakeQWeatherClient()
        store = PluginStateStore(self.state_file)
        config = {
            "api_key": "test-key",
            "province": "广东省",
            "city": "深圳市",
            "bind_umo": "aiocqhttp:FriendMessage:12345",
            "alert_push_enabled": True,
        }
        plugin = QWeatherPlugin(ctx, config, client=client, state_store=store)
        alert = WeatherAlert(
            alert_id="sz-rain-1",
            title="深圳市气象台发布暴雨橙色预警",
            event_type="暴雨",
            severity="severe",
            color="orange",
            issued_time="2026-12-09T08:00+08:00",
            description="强降雨持续。",
        )
        client.alerts_by_city["深圳市"] = [alert]
        daytime = datetime(2026, 12, 9, 10, 0, tzinfo=resolve_timezone("Asia/Shanghai"))

        self.assertEqual(await plugin._process_alert_poll(now_dt=daytime), 1)
        self.assertEqual(len(ctx.sent), 1)
        self.assertIn("气象预警提醒", ctx.sent[0][1][0])

        # 同一预警不重复推送（即使重启重新加载状态文件，或 issuedTime 变化但内容未变）
        reloaded_store = PluginStateStore(self.state_file)
        plugin2 = QWeatherPlugin(
            ctx, config, client=client, state_store=reloaded_store
        )
        self.assertEqual(await plugin2._process_alert_poll(now_dt=daytime), 0)
        self.assertEqual(len(ctx.sent), 1)

        client.alerts_by_city["深圳市"] = [
            WeatherAlert(
                alert_id="sz-rain-1-refreshed",
                title="深圳市气象台发布暴雨橙色预警",
                event_type="暴雨",
                severity="severe",
                color="orange",
                issued_time="2026-12-09T09:00+08:00",
                description="强降雨持续。",
            )
        ]
        self.assertEqual(await plugin2._process_alert_poll(now_dt=daytime), 0)
        self.assertEqual(len(ctx.sent), 1)

    async def test_quiet_hours_after_2am_and_evening_next_day_alert(self) -> None:
        ctx = FakeContext()
        client = FakeQWeatherClient()
        store = PluginStateStore(self.state_file)
        config = {
            "api_key": "test-key",
            "province": "山东省",
            "city": "泰安市",
            "bind_umo": "aiocqhttp:FriendMessage:12345",
            "alert_push_enabled": True,
            "evening_forecast_enabled": True,
            "evening_forecast_start_time": "18:00",
            "quiet_hours_enabled": True,
            "quiet_start_time": "02:00",
            "quiet_end_time": "07:00",
        }
        plugin = QWeatherPlugin(ctx, config, client=client, state_store=store)
        tz = resolve_timezone("Asia/Shanghai")

        day_today = WeatherDaily(
            fx_date="2026-12-09",
            temp_max="10",
            temp_min="2",
            icon_day="100",
            text_day="晴",
            icon_night="101",
            text_night="多云",
            wind_dir_day="北风",
            wind_scale_day="2",
            wind_dir_night="北风",
            wind_scale_night="2",
            humidity="50",
            precip="0.0",
            vis="15",
        )
        day_tomorrow_rain = WeatherDaily(
            fx_date="2026-12-10",
            temp_max="6",
            temp_min="-1",
            icon_day="305",
            text_day="小雨",
            icon_night="400",
            text_night="小雪",
            wind_dir_day="东北风",
            wind_scale_day="4",
            wind_dir_night="北风",
            wind_scale_night="3",
            humidity="85",
            precip="8.0",
            vis="5",
        )
        client.daily_by_city["泰安市"] = [day_today, day_tomorrow_rain]
        client.alerts_by_city["泰安市"] = [
            WeatherAlert(
                alert_id="ta-snow-1",
                title="泰安市气象台发布道路结冰黄色预警",
                event_type="道路结冰",
                severity="moderate",
                color="yellow",
                issued_time="2026-12-10T02:30+08:00",
            )
        ]

        # 1. 白天 15:00 未到晚间预警窗口（18:00），不触发次日预报预警
        self.assertEqual(
            await plugin._process_evening_forecast_alert(
                now_dt=datetime(2026, 12, 9, 15, 0, tzinfo=tz)
            ),
            0,
        )

        # 2. 晚间 20:30：命中明天(2026-12-10)雨雪，发送一次次日通勤提前预警
        self.assertEqual(
            await plugin._process_evening_forecast_alert(
                now_dt=datetime(2026, 12, 9, 20, 30, tzinfo=tz)
            ),
            1,
        )
        self.assertEqual(len(ctx.sent), 1)
        self.assertIn("明日通勤天气提前预警", ctx.sent[0][1][0])
        self.assertIn("2026-12-10", ctx.sent[0][1][0])

        # 3. 同一晚 22:30 及跨午夜 00:30（且即使重启加载状态）：同一天(2026-12-10)严禁重复推送
        self.assertEqual(
            await plugin._process_evening_forecast_alert(
                now_dt=datetime(2026, 12, 9, 22, 30, tzinfo=tz)
            ),
            0,
        )
        reloaded = PluginStateStore(self.state_file)
        plugin_reloaded = QWeatherPlugin(
            ctx, config, client=client, state_store=reloaded
        )
        self.assertEqual(
            await plugin_reloaded._process_evening_forecast_alert(
                now_dt=datetime(2026, 12, 10, 0, 30, tzinfo=tz)
            ),
            0,
        )
        self.assertEqual(len(ctx.sent), 1)

        # 4. 凌晨 02:00 ~ 06:59 免打扰时段：官方预警、次日预警均严禁主动推送
        self.assertEqual(
            await plugin_reloaded._process_alert_poll(
                now_dt=datetime(2026, 12, 10, 2, 15, tzinfo=tz)
            ),
            0,
        )
        self.assertEqual(
            await plugin_reloaded._process_evening_forecast_alert(
                now_dt=datetime(2026, 12, 10, 3, 0, tzinfo=tz)
            ),
            0,
        )
        self.assertEqual(len(ctx.sent), 1)

        # 5. 07:05 退出免打扰后，官方预警恢复推送（且只推送一次）
        self.assertEqual(
            await plugin_reloaded._process_alert_poll(
                now_dt=datetime(2026, 12, 10, 7, 5, tzinfo=tz)
            ),
            1,
        )
        self.assertEqual(len(ctx.sent), 2)
        self.assertIn("道路结冰黄色预警", ctx.sent[1][1][0])
        self.assertEqual(
            await plugin_reloaded._process_alert_poll(
                now_dt=datetime(2026, 12, 10, 7, 35, tzinfo=tz)
            ),
            0,
        )
        self.assertEqual(len(ctx.sent), 2)

    async def test_legacy_v7_alert_mode_and_missing_host_hint(self) -> None:
        store = PluginStateStore(self.state_file)
        plugin = QWeatherPlugin(
            FakeContext(),
            {
                "api_key": "test-key",
                "api_host": "demo.qweatherapi.com",
                "province": "广东省",
                "city": "深圳市",
                "alert_api_mode": "v7",
            },
            client=FakeQWeatherClient(),
            state_store=store,
        )
        # 旧版 /v7/warning/now 已停服，配置值应自动回退为 v1
        self.assertEqual(plugin._read_settings().alert_api_mode, "v1")

        without_host = QWeatherPlugin(
            FakeContext(),
            {"api_key": "test-key"},
            client=FakeQWeatherClient(),
            state_store=PluginStateStore(self.state_file),
        )
        self.assertIn("api_host", without_host._config_missing_text())

    async def test_commands_weather_alert_and_private_bind(self) -> None:
        ctx = FakeContext()
        client = FakeQWeatherClient()
        client.reports_by_city["深圳市"] = _sample_report("深圳市", "晴", "多云")
        client.reports_by_city["杭州市"] = _sample_report("杭州市", "小雪", "阴")
        client.alerts_by_city["杭州市"] = [
            WeatherAlert(
                alert_id="hz-1",
                title="杭州市暴雪蓝色预警",
                event_type="暴雪",
            )
        ]

        store = PluginStateStore(self.state_file)
        config = {
            "api_key": "test-key",
            "province": "广东省",
            "city": "深圳市",
        }
        plugin = QWeatherPlugin(ctx, config, client=client, state_store=store)

        # 群聊禁止绑定
        group_ev = AstrMessageEvent(
            "/天气 绑定 浙江省 杭州市",
            umo="aiocqhttp:GroupMessage:999",
            group_id="999",
        )
        replies = [r async for r in plugin.weather_command(group_ev)]
        self.assertIn("仅支持私聊", replies[0])

        # 私聊绑定成功，再发送 /天气 无参数应查询绑定的杭州
        priv_ev = AstrMessageEvent(
            "/天气 绑定 浙江省 杭州市",
            umo="aiocqhttp:FriendMessage:888",
        )
        replies = [r async for r in plugin.weather_command(priv_ev)]
        self.assertIn("已绑定私聊推送", replies[0])

        query_ev = AstrMessageEvent(
            "/天气",
            umo="aiocqhttp:FriendMessage:888",
        )
        replies = [r async for r in plugin.weather_command(query_ev)]
        self.assertIn("杭州市", replies[0])
        self.assertIn("小雪", replies[0])

        # /天气预警 杭州市
        alert_ev = AstrMessageEvent(
            "/天气预警 杭州市",
            umo="aiocqhttp:FriendMessage:888",
        )
        replies = [r async for r in plugin.alert_command(alert_ev)]
        self.assertIn("杭州市暴雪蓝色预警", replies[0])

        # 私聊无前缀直接发送 "天气" 也能触发，且普通句子 "天气真好" 不误触
        bare_ev = AstrMessageEvent(
            "天气",
            umo="aiocqhttp:FriendMessage:888",
        )
        bare_replies = [r async for r in plugin.on_bare_private_command(bare_ev)]
        self.assertEqual(len(bare_replies), 1)
        self.assertIn("杭州市", bare_replies[0])
        # 防重复触发
        dup_replies = [r async for r in plugin.weather_command(bare_ev)]
        self.assertEqual(dup_replies, [])

        chat_ev = AstrMessageEvent(
            "天气真好",
            umo="aiocqhttp:FriendMessage:888",
        )
        chat_replies = [r async for r in plugin.on_bare_private_command(chat_ev)]
        self.assertEqual(chat_replies, [])


if __name__ == "__main__":
    unittest.main()

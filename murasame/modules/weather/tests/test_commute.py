from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.commute import (  # noqa: E402
    DEFAULT_COMMUTE_KEYWORDS,
    assess_commute_weather,
    format_daily_commute_push,
    format_weather_query,
)
from core.models import (  # noqa: E402
    LocationInfo,
    WeatherDaily,
    WeatherNow,
    WeatherReport,
)


def _make_report(
    *,
    now_text: str = "晴",
    now_wind: str = "2",
    day_text: str = "晴",
    night_text: str = "多云",
    day_wind: str = "3",
    night_wind: str = "2",
) -> WeatherReport:
    return WeatherReport(
        location=LocationInfo(
            id="330100",
            name="杭州市",
            adm1="浙江省",
            adm2="杭州市",
            lat="30.28",
            lon="120.15",
        ),
        now=WeatherNow(
            obs_time="2026-12-09 07:00:00",
            text=now_text,
            temp="10",
            wind_dir="北风",
            wind_scale=now_wind,
            humidity="65",
        ),
        daily=[
            WeatherDaily(
                fx_date="2026-12-09",
                temp_max="15",
                temp_min="7",
                text_day=day_text,
                text_night=night_text,
                wind_dir_day="北风",
                wind_scale_day=day_wind,
                wind_dir_night="东北风",
                wind_scale_night=night_wind,
            )
        ],
    )


class CommuteTests(unittest.TestCase):
    def test_sunny_cloudy_overcast_skipped_when_filter_enabled(self) -> None:
        for text_day, text_night in (
            ("晴", "晴"),
            ("阴", "多云"),
            ("多云", "阴"),
        ):
            report = _make_report(
                now_text=text_day,
                day_text=text_day,
                night_text=text_night,
            )
            res = assess_commute_weather(
                report,
                filter_enabled=True,
                keywords=DEFAULT_COMMUTE_KEYWORDS,
                wind_threshold=6,
            )
            self.assertFalse(res.should_push, f"意外触发推送: {text_day}/{text_night}")
            self.assertEqual(res.reasons, [])

    def test_sunny_pushed_when_filter_disabled(self) -> None:
        report = _make_report(now_text="晴", day_text="晴", night_text="晴")
        res = assess_commute_weather(
            report,
            filter_enabled=False,
            keywords=DEFAULT_COMMUTE_KEYWORDS,
            wind_threshold=6,
        )
        self.assertTrue(res.should_push)
        msg = format_daily_commute_push(report, res)
        self.assertIn("今日天气早报", msg)

    def test_adverse_commute_conditions_trigger_push(self) -> None:
        cases = [
            ("小雨", "阴", "晴"),
            ("晴", "雷阵雨伴有冰雹", "多云"),
            ("阴", "阴", "小雪"),
            ("大雾", "多云", "晴"),
            ("阴", "霾", "阴"),
        ]
        for now_t, day_t, night_t in cases:
            report = _make_report(now_text=now_t, day_text=day_t, night_text=night_t)
            res = assess_commute_weather(
                report,
                filter_enabled=True,
                keywords=DEFAULT_COMMUTE_KEYWORDS,
                wind_threshold=6,
            )
            self.assertTrue(res.should_push, f"应触发推送: {now_t}/{day_t}/{night_t}")
            msg = format_daily_commute_push(report, res)
            self.assertIn("今日通勤天气提醒", msg)
            self.assertIn("出行建议", msg)

    def test_strong_wind_triggers_push(self) -> None:
        report = _make_report(day_wind="5-7")
        res = assess_commute_weather(
            report,
            filter_enabled=True,
            keywords=DEFAULT_COMMUTE_KEYWORDS,
            wind_threshold=6,
        )
        self.assertTrue(res.should_push)
        self.assertTrue(any("风力" in r for r in res.reasons))

    def test_query_text_has_no_alert_section(self) -> None:
        report = _make_report(now_text="晴", day_text="晴", night_text="多云")
        msg = format_weather_query(report)
        self.assertIn("杭州市", msg)
        self.assertIn("当前实况", msg)
        self.assertIn("未来 3 天预报", msg)
        self.assertNotIn("预警", msg)
        self.assertNotIn("能见度：km", msg)


if __name__ == "__main__":
    unittest.main()

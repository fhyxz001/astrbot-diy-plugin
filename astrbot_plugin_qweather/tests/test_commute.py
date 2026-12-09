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
    WeatherAlert,
    WeatherDaily,
    WeatherNow,
    WeatherReport,
)


def _make_report(
    *,
    now_text: str = "晴",
    now_icon: str = "100",
    now_wind: str = "2",
    day_text: str = "晴",
    day_icon: str = "100",
    night_text: str = "多云",
    night_icon: str = "101",
    day_wind: str = "3",
    night_wind: str = "2",
    alerts: list[WeatherAlert] | None = None,
) -> WeatherReport:
    return WeatherReport(
        location=LocationInfo(
            id="101210101",
            name="杭州",
            adm1="浙江省",
            adm2="杭州",
            lat="30.28",
            lon="120.15",
        ),
        now=WeatherNow(
            obs_time="2026-12-09T07:00+08:00",
            temp="10",
            feels_like="9",
            icon=now_icon,
            text=now_text,
            wind_dir="北风",
            wind_scale=now_wind,
            wind_speed="12",
            humidity="65",
            precip="0.0",
            vis="15",
        ),
        daily=[
            WeatherDaily(
                fx_date="2026-12-09",
                temp_max="15",
                temp_min="7",
                icon_day=day_icon,
                text_day=day_text,
                icon_night=night_icon,
                text_night=night_text,
                wind_dir_day="北风",
                wind_scale_day=day_wind,
                wind_dir_night="东北风",
                wind_scale_night=night_wind,
                humidity="60",
                precip="0.0",
                vis="15",
            )
        ],
        alerts=alerts or [],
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

    def test_strong_wind_and_alert_trigger_push(self) -> None:
        wind_report = _make_report(day_wind="5-7")
        wind_res = assess_commute_weather(
            wind_report,
            filter_enabled=True,
            keywords=DEFAULT_COMMUTE_KEYWORDS,
            wind_threshold=6,
        )
        self.assertTrue(wind_res.should_push)
        self.assertTrue(any("风力" in r for r in wind_res.reasons))

        alert_report = _make_report(
            alerts=[
                WeatherAlert(
                    alert_id="a1",
                    title="杭州市气象台发布道路结冰黄色预警",
                    event_type="道路结冰",
                    severity="moderate",
                    color="yellow",
                )
            ]
        )
        alert_res = assess_commute_weather(
            alert_report,
            filter_enabled=True,
            keywords=DEFAULT_COMMUTE_KEYWORDS,
            wind_threshold=6,
        )
        self.assertTrue(alert_res.should_push)
        query_msg = format_weather_query(alert_report)
        self.assertIn("道路结冰黄色预警", query_msg)


if __name__ == "__main__":
    unittest.main()

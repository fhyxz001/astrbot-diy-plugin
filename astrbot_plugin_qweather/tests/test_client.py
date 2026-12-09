from __future__ import annotations

import sys
import unittest
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.client import QWeatherClient, QWeatherError  # noqa: E402


class ClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_lookup_weather_and_alert_v1_on_custom_host(self) -> None:
        seen_requests: list[tuple[str, str, dict[str, str]]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen_requests.append(
                (request.url.host, request.url.path, dict(request.headers))
            )
            if request.url.path == "/geo/v2/city/lookup":
                return httpx.Response(
                    200,
                    json={
                        "code": "200",
                        "location": [
                            {
                                "id": "101280601",
                                "name": "深圳",
                                "adm1": "广东省",
                                "adm2": "深圳",
                                "country": "中国",
                                "lat": "22.54712",
                                "lon": "114.08534",
                            }
                        ],
                    },
                )
            if request.url.path == "/v7/weather/now":
                return httpx.Response(
                    200,
                    json={
                        "code": "200",
                        "now": {
                            "obsTime": "2026-12-09T07:00+08:00",
                            "temp": "18",
                            "feelsLike": "17",
                            "icon": "305",
                            "text": "小雨",
                            "windDir": "东北风",
                            "windScale": "3",
                            "windSpeed": "15",
                            "humidity": "88",
                            "precip": "1.2",
                            "vis": "8",
                        },
                    },
                )
            if request.url.path == "/v7/weather/3d":
                return httpx.Response(
                    200,
                    json={
                        "code": "200",
                        "daily": [
                            {
                                "fxDate": "2026-12-09",
                                "tempMax": "21",
                                "tempMin": "15",
                                "iconDay": "306",
                                "textDay": "中雨",
                                "iconNight": "305",
                                "textNight": "小雨",
                                "windDirDay": "东北风",
                                "windScaleDay": "3-4",
                                "windDirNight": "东北风",
                                "windScaleNight": "3",
                                "humidity": "85",
                                "precip": "12.0",
                                "vis": "10",
                            }
                        ],
                    },
                )
            if request.url.path == "/weatheralert/v1/current/22.55/114.09":
                return httpx.Response(
                    200,
                    json={
                        "metadata": {"zeroResult": False},
                        "alerts": [
                            {
                                "id": "alert-001",
                                "senderName": "深圳市气象台",
                                "issuedTime": "2026-12-09T06:40+08:00",
                                "headline": "深圳市气象台发布暴雨黄色预警",
                                "severity": "moderate",
                                "color": {"code": "yellow"},
                                "eventType": {"name": "暴雨", "code": "1002"},
                                "description": "预计未来6小时全市将出现强降水。",
                                "instruction": "请做好防雨防涝措施。",
                            }
                        ],
                    },
                )
            return httpx.Response(404, json={"code": "404"})

        client = QWeatherClient(
            "secret-key",
            "https://myhost.qweatherapi.com",
            transport=httpx.MockTransport(handler),
        )
        try:
            report = await client.fetch_weather_report("广东省", "深圳市")
            self.assertEqual(report.location.id, "101280601")
            self.assertEqual(report.location.display_name, "广东省 深圳")
            self.assertIsNotNone(report.now)
            self.assertEqual(report.now.text, "小雨")
            self.assertEqual(len(report.daily), 1)
            self.assertEqual(report.daily[0].text_day, "中雨")
            self.assertEqual(len(report.alerts), 1)
            self.assertEqual(report.alerts[0].event_type, "暴雨")
            # 确认 API Key 通过请求头发送且专属 Host 同时服务 Geo 与 Weather
            self.assertTrue(
                all(
                    host == "myhost.qweatherapi.com"
                    and headers.get("x-qw-api-key") == "secret-key"
                    for host, _, headers in seen_requests
                )
            )
            # 二次查询应命中城市缓存，不再调用 /geo/v2/city/lookup
            seen_requests.clear()
            await client.fetch_weather_report("广东省", "深圳市")
            paths = [p for _, p, _ in seen_requests]
            self.assertNotIn("/geo/v2/city/lookup", paths)
        finally:
            await client.close()

    async def test_alert_auto_fallback_to_v7_and_auth_error(self) -> None:
        seen_paths: list[tuple[str, str]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen_paths.append((request.url.host, request.url.path))
            if request.url.path == "/v2/city/lookup":
                adm = request.url.params.get("adm", "")
                if adm == "山东省":
                    return httpx.Response(200, json={"code": "404"})
                return httpx.Response(
                    200,
                    json={
                        "code": "200",
                        "location": [
                            {
                                "id": "101120801",
                                "name": "泰安",
                                "adm1": "山东省",
                                "adm2": "泰安",
                                "lat": "36.19489",
                                "lon": "117.08761",
                            }
                        ],
                    },
                )
            if request.url.path.startswith("/weatheralert/v1/"):
                return httpx.Response(404, json={"error": {"detail": "Not found"}})
            if request.url.path == "/v7/warning/now":
                return httpx.Response(
                    200,
                    json={
                        "code": "200",
                        "warning": [
                            {
                                "id": "v7-1",
                                "sender": "泰安市气象台",
                                "pubTime": "2026-12-09T06:00+08:00",
                                "title": "泰安市气象台发布大雾黄色预警",
                                "typeName": "大雾",
                                "level": "黄色",
                                "severity": "Moderate",
                                "text": "能见度不足500米。",
                            }
                        ],
                    },
                )
            return httpx.Response(401, json={"code": "401"})

        client = QWeatherClient(
            "legacy-key",
            "",
            transport=httpx.MockTransport(handler),
        )
        try:
            loc = await client.lookup_city("山东省", "泰安市")
            self.assertEqual(loc.id, "101120801")
            self.assertIn(("geoapi.qweather.com", "/v2/city/lookup"), seen_paths)

            alerts = await client.get_alerts(loc, mode="auto")
            self.assertEqual(len(alerts), 1)
            self.assertEqual(alerts[0].event_type, "大雾")
            self.assertEqual(alerts[0].color, "黄色")
            self.assertIn(
                ("devapi.qweather.com", "/weatheralert/v1/current/36.19/117.09"),
                seen_paths,
            )

            with self.assertRaises(QWeatherError) as ctx:
                await client.get_weather_now(loc.id)
            self.assertEqual(ctx.exception.code, "401")
            self.assertIn("devapi.qweather.com/v7/weather/now", str(ctx.exception))
        finally:
            await client.close()


if __name__ == "__main__":
    unittest.main()

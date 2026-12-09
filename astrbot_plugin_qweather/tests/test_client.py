from __future__ import annotations

import sys
import unittest
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.client import QWeatherClient, QWeatherError  # noqa: E402
from core.models import LocationInfo  # noqa: E402


def _problem(status: int, title: str, detail: str) -> httpx.Response:
    return httpx.Response(
        status,
        headers={"Content-Type": "application/problem+json"},
        json={
            "error": {
                "status": status,
                "type": f"https://dev.qweather.com/docs/resource/error-code/#{title}",
                "title": title,
                "detail": detail,
            }
        },
    )


class ClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_v1_weather_alert_and_cache(self) -> None:
        seen_requests: list[tuple[str, str, dict[str, str], httpx.QueryParams]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen_requests.append(
                (
                    request.url.host,
                    request.url.path,
                    dict(request.headers),
                    request.url.params,
                )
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
                                "tz": "Asia/Shanghai",
                            }
                        ],
                    },
                )
            if request.url.path == "/weather/v1/current/22.55/114.09":
                return httpx.Response(
                    200,
                    json={
                        "metadata": {"tag": "current-tag"},
                        "validTime": "2026-12-08T23:00Z",
                        "condition": {"text": "小雨", "code": "305"},
                        "temperature": {"value": 18.4, "unit": "°C"},
                        "feelsLike": {"value": 17.2, "unit": "°C"},
                        "humidity": 0.88,
                        "wind": {
                            "direction": {"degree": 45, "compass": "ne"},
                            "speed": {"value": 4.2, "unit": "m/s"},
                            "scale": 3,
                        },
                        "precipitation": {
                            "amount": {"value": 1.2, "unit": "mm"},
                            "intensity": {"value": 1.2, "unit": "mm/h"},
                            "type": "rain",
                        },
                        "visibility": {"value": 8000, "unit": "m"},
                        "cloudCover": 0.2,
                        "uvIndex": 1,
                    },
                )
            if request.url.path == "/weather/v1/daily/22.55/114.09":
                return httpx.Response(
                    200,
                    json={
                        "metadata": {"tag": "daily-tag"},
                        "days": [
                            {
                                "forecastStartTime": "2026-12-08T22:00Z",
                                "forecastEndTime": "2026-12-09T22:00Z",
                                "astro": {
                                    "sunrise": "2026-12-08T22:50Z",
                                    "sunset": "2026-12-09T09:00Z",
                                },
                                "temperatureMax": {"value": 21.4, "unit": "°C"},
                                "temperatureMin": {"value": 15.2, "unit": "°C"},
                                "uvIndexMax": 3,
                                "daytime": {
                                    "condition": {"text": "中雨", "code": "306"},
                                    "humidity": 0.85,
                                    "wind": {
                                        "direction": {
                                            "degree": 45,
                                            "compass": "ne",
                                        },
                                        "speed": {"value": 4.2, "unit": "m/s"},
                                        "scale": 3,
                                    },
                                    "precipitation": {
                                        "amount": {"value": 12.0, "unit": "mm"},
                                        "probability": 0.8,
                                        "type": "rain",
                                    },
                                },
                                "nighttime": {
                                    "condition": {"text": "小雨", "code": "305"},
                                    "humidity": 0.9,
                                    "wind": {
                                        "direction": {
                                            "degree": 360,
                                            "compass": "n",
                                        },
                                        "speed": {"value": 2.0, "unit": "m/s"},
                                        "scale": 2,
                                    },
                                    "precipitation": {
                                        "amount": {"value": 0.0, "unit": "mm"},
                                        "probability": 0.1,
                                        "type": "none",
                                    },
                                },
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
                                "id": "alert-cancelled",
                                "messageType": {"code": "cancel"},
                                "headline": "已取消的预警",
                            },
                            {
                                "id": "alert-001",
                                "senderName": "深圳市气象台",
                                "issuedTime": "2026-12-09T06:40+08:00",
                                "messageType": {"code": "alert"},
                                "headline": "深圳市气象台发布暴雨黄色预警",
                                "severity": "moderate",
                                "color": {"code": "yellow"},
                                "eventType": {"name": "暴雨", "code": "1002"},
                                "description": "预计未来6小时全市将出现强降水。",
                                "instruction": "请做好防雨防涝措施。",
                            },
                        ],
                    },
                )
            return _problem(404, "Not Found", "unknown path")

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
            assert report.now is not None
            self.assertEqual(report.now.text, "小雨")
            self.assertEqual(report.now.icon, "305")
            self.assertEqual(report.now.temp, "18.4")
            self.assertEqual(report.now.wind_dir, "东北风")
            self.assertEqual(report.now.wind_scale, "3")
            self.assertEqual(report.now.humidity, "88")
            self.assertEqual(report.now.vis, "8")
            self.assertEqual(report.now.obs_time, "2026-12-09 07:00")

            self.assertEqual(len(report.daily), 1)
            day = report.daily[0]
            self.assertEqual(day.fx_date, "2026-12-09")
            self.assertEqual(day.text_day, "中雨")
            self.assertEqual(day.text_night, "小雨")
            self.assertEqual((day.temp_min, day.temp_max), ("15.2", "21.4"))
            self.assertEqual(day.humidity, "85")
            self.assertEqual(day.precip, "12")
            self.assertEqual(day.sunrise, "06:50")
            self.assertEqual(day.sunset, "17:00")

            # cancel 性质的预警不计入生效预警
            self.assertEqual(len(report.alerts), 1)
            self.assertEqual(report.alerts[0].event_type, "暴雨")
            self.assertEqual(report.alerts[0].color, "yellow")

            # 所有请求均发往专属 Host，并通过 X-QW-Api-Key 请求头认证
            self.assertTrue(
                all(
                    host == "myhost.qweatherapi.com"
                    and headers.get("x-qw-api-key") == "secret-key"
                    for host, _, headers, _ in seen_requests
                )
            )
            paths = [path for _, path, _, _ in seen_requests]
            self.assertIn("/geo/v2/city/lookup", paths)
            self.assertIn("/weather/v1/current/22.55/114.09", paths)
            self.assertIn("/weather/v1/daily/22.55/114.09", paths)
            self.assertIn("/weatheralert/v1/current/22.55/114.09", paths)

            params_by_path = {
                path: params for _, path, _, params in seen_requests
            }
            self.assertEqual(params_by_path["/weather/v1/current/22.55/114.09"]["lang"], "zh")
            self.assertEqual(
                params_by_path["/weather/v1/current/22.55/114.09"]["localTime"], "true"
            )
            self.assertEqual(
                params_by_path["/weather/v1/daily/22.55/114.09"]["days"], "3"
            )
            self.assertEqual(
                params_by_path["/weatheralert/v1/current/22.55/114.09"]["lang"], "zh"
            )

            # 二次查询应命中城市与天气/预警缓存，不再发起网络请求
            seen_requests.clear()
            await client.fetch_weather_report("广东省", "深圳市")
            self.assertEqual(seen_requests, [])
        finally:
            await client.close()

    async def test_geo_retries_without_adm_on_400(self) -> None:
        seen_params: list[httpx.QueryParams] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen_params.append(request.url.params)
            if request.url.params.get("adm"):
                return _problem(
                    400, "Invalid Parameters", "Invalid params: adm"
                )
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
                            "tz": "Asia/Shanghai",
                        }
                    ],
                },
            )

        client = QWeatherClient(
            "secret-key",
            "myhost.qweatherapi.com",
            transport=httpx.MockTransport(handler),
        )
        try:
            loc = await client.lookup_city("山东省", "泰安市")
            self.assertEqual(loc.id, "101120801")
            # 第一次带 adm 请求 400，应自动回退到纯城市名检索
            self.assertGreaterEqual(len(seen_params), 2)
            self.assertTrue(seen_params[0].get("adm"))
            self.assertFalse(seen_params[-1].get("adm"))
        finally:
            await client.close()

    async def test_security_restriction_error_hint(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                403,
                headers={"Content-Type": "application/problem+json"},
                json={
                    "error": {
                        "status": 403,
                        "type": (
                            "https://dev.qweather.com/docs/resource/error-code/"
                            "#security-restriction"
                        ),
                        "title": "Security Restriction",
                        "detail": (
                            "Request is denied by security restriction settings."
                        ),
                    }
                },
            )

        client = QWeatherClient(
            "secret-key",
            "nd7jpm6bxd.re.qweatherapi.com",
            transport=httpx.MockTransport(handler),
        )
        try:
            with self.assertRaises(QWeatherError) as ctx:
                await client.lookup_city("广东省", "深圳市")
            message = str(ctx.exception)
            self.assertIn("SECURITY RESTRICTION", message)
            self.assertIn("应用限制", message)
            self.assertIn("IP 限制", message)
            self.assertIn("API 限制", message)
            self.assertEqual(ctx.exception.code, "403")
        finally:
            await client.close()

    async def test_missing_host_and_problem_json_errors(self) -> None:
        client = QWeatherClient("secret-key", "")
        try:
            self.assertFalse(client.configured)
            with self.assertRaises(QWeatherError) as ctx:
                await client.lookup_city("北京市")
            self.assertIn("api_host", str(ctx.exception))
        finally:
            await client.close()

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/weather/v1/current/22.55/114.09":
                return _problem(
                    401, "Unauthorized", "Authentication failed, check your KEY/Token"
                )
            return _problem(403, "Invalid Host", "An invalid or unauthorized API Host.")

        client = QWeatherClient(
            "bad-key",
            "myhost.qweatherapi.com",
            transport=httpx.MockTransport(handler),
        )
        try:
            location = LocationInfo(
                id="101280601", name="深圳", lat="22.54712", lon="114.08534"
            )
            with self.assertRaises(QWeatherError) as ctx:
                await client.get_weather_now(location)
            self.assertEqual(ctx.exception.code, "401")
            self.assertEqual(ctx.exception.status_code, 401)
            self.assertIn("API Key 认证失败", str(ctx.exception))

            with self.assertRaises(QWeatherError) as ctx:
                await client.get_alerts(location)
            self.assertEqual(ctx.exception.code, "403")
            self.assertIn("Invalid Host", str(ctx.exception))
        finally:
            await client.close()


if __name__ == "__main__":
    unittest.main()

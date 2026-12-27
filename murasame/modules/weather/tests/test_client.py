from __future__ import annotations

import sys
import unittest
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.client import AmapClient, AmapError  # noqa: E402
from core.models import LocationInfo  # noqa: E402


def _ok(payload: dict) -> httpx.Response:
    body = {"status": "1", "count": "1", "info": "OK", "infocode": "10000"}
    body.update(payload)
    return httpx.Response(200, json=body)


def _fail(infocode: str, info: str) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "status": "0",
            "info": info,
            "infocode": infocode,
            "count": "0",
        },
    )


class ClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_geocode_weather_report_and_cache(self) -> None:
        seen: list[tuple[str, httpx.QueryParams]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append((request.url.path, request.url.params))
            if request.url.path == "/v3/geocode/geo":
                return _ok(
                    {
                        "geocodes": [
                            {
                                "province": "广东省",
                                "city": "深圳市",
                                "district": "南山区",
                                "adcode": "440305",
                                "location": "113.930,22.533",
                                "level": "区县",
                            }
                        ]
                    }
                )
            if request.url.path == "/v3/weather/weatherInfo":
                extensions = request.url.params.get("extensions")
                self.assertEqual(request.url.params.get("city"), "440305")
                if extensions == "base":
                    return _ok(
                        {
                            "lives": [
                                {
                                    "province": "广东省",
                                    "city": "深圳市",
                                    "adcode": "440305",
                                    "weather": "小雨",
                                    "temperature": "18",
                                    "winddirection": "东北",
                                    "windpower": "3",
                                    "humidity": "88",
                                    "reporttime": "2026-12-09 09:00:00",
                                }
                            ]
                        }
                    )
                if extensions == "all":
                    return _ok(
                        {
                            "forecasts": [
                                {
                                    "city": "深圳市",
                                    "adcode": "440305",
                                    "province": "广东省",
                                    "reporttime": "2026-12-09 09:00:00",
                                    "casts": [
                                        {
                                            "date": "2026-12-09",
                                            "dayweather": "中雨",
                                            "nightweather": "小雨",
                                            "daytemp": "21",
                                            "nighttemp": "15",
                                            "daywind": "东北",
                                            "daypower": "3-4",
                                            "nightwind": "北",
                                            "nightpower": "3",
                                        },
                                        {
                                            "date": "2026-12-10",
                                            "dayweather": "晴",
                                            "nightweather": "多云",
                                            "daytemp": "23",
                                            "nighttemp": "16",
                                            "daywind": "南",
                                            "daypower": "≤3",
                                            "nightwind": "东南",
                                            "nightpower": "2",
                                        },
                                    ],
                                }
                            ]
                        }
                    )
            return httpx.Response(404, json={})

        client = AmapClient(
            "amap-key",
            transport=httpx.MockTransport(handler),
        )
        try:
            report = await client.fetch_weather_report("广东省", "深圳市")
            self.assertEqual(report.location.id, "440305")
            self.assertEqual(report.location.display_name, "广东省 深圳市 南山区")

            self.assertIsNotNone(report.now)
            assert report.now is not None
            self.assertEqual(report.now.text, "小雨")
            self.assertEqual(report.now.temp, "18")
            self.assertEqual(report.now.wind_dir, "东北风")
            self.assertEqual(report.now.wind_scale, "3")
            self.assertEqual(report.now.humidity, "88")
            self.assertEqual(report.now.obs_time, "2026-12-09 09:00:00")

            self.assertEqual(len(report.daily), 2)
            day = report.daily[0]
            self.assertEqual(day.fx_date, "2026-12-09")
            self.assertEqual(day.text_day, "中雨")
            self.assertEqual(day.text_night, "小雨")
            self.assertEqual((day.temp_min, day.temp_max), ("15", "21"))
            self.assertEqual(day.wind_dir_day, "东北风")
            self.assertEqual(day.wind_scale_day, "3-4")

            # key 通过查询参数传递，不放在请求头
            self.assertTrue(
                all(params.get("key") == "amap-key" for _, params in seen)
            )
            paths = [path for path, _ in seen]
            self.assertIn("/v3/geocode/geo", paths)
            self.assertIn("/v3/weather/weatherInfo", paths)

            # 二次查询命中地区与天气缓存
            seen.clear()
            await client.fetch_weather_report("广东省", "深圳市")
            self.assertEqual(seen, [])
        finally:
            await client.close()

    async def test_geocode_retry_and_district_fallback(self) -> None:
        calls: list[httpx.QueryParams] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/v3/geocode/geo":
                calls.append(request.url.params)
                if len(calls) == 1:
                    return _fail("20000", "INVALID_PARAMS")
                return _ok({"geocodes": []})
            if request.url.path == "/v3/config/district":
                calls.append(request.url.params)
                return _ok(
                    {
                        "districts": [
                            {
                                "name": "泰安",
                                "adcode": "370900",
                                "center": "117.087614,36.194968",
                                "level": "city",
                            }
                        ]
                    }
                )
            return httpx.Response(404, json={})

        client = AmapClient(
            "amap-key",
            transport=httpx.MockTransport(handler),
        )
        try:
            loc = await client.lookup_city("山东省", "泰安市")
            self.assertEqual(loc.id, "370900")
            self.assertEqual(loc.adm1, "山东省")
            self.assertEqual((loc.lat, loc.lon), ("36.194968", "117.087614"))
            # 第一次参数非法后重试第二个地址，最后行政区域兜底
            self.assertEqual(len(calls), 3)
            self.assertEqual(calls[0].get("address"), "山东省泰安市")
            self.assertEqual(calls[1].get("address"), "泰安市")
            self.assertEqual(calls[1].get("city"), "山东省")
            self.assertEqual(calls[2].get("keywords"), "泰安市")
        finally:
            await client.close()

    async def test_error_hints_and_missing_key(self) -> None:
        client = AmapClient("")
        try:
            self.assertFalse(client.configured)
            with self.assertRaises(AmapError) as ctx:
                await client.lookup_city("北京市")
            self.assertIn("amap_key", str(ctx.exception))
        finally:
            await client.close()

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/v3/geocode/geo":
                return _fail("10001", "INVALID_USER_KEY")
            if request.url.path == "/v3/weather/weatherInfo":
                return _ok({"lives": []})
            return httpx.Response(404, json={})

        client = AmapClient(
            "bad-key",
            transport=httpx.MockTransport(handler),
        )
        try:
            with self.assertRaises(AmapError) as ctx:
                await client.lookup_city("北京市")
            self.assertEqual(ctx.exception.code, "10001")
            self.assertIn("10001", str(ctx.exception))
            self.assertIn("Key", str(ctx.exception))

            location = LocationInfo(id="110000", name="北京市")
            with self.assertRaises(AmapError) as ctx:
                await client.get_weather_now(location)
            self.assertIn("实况天气", str(ctx.exception))
        finally:
            await client.close()

    async def test_region_not_found(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/v3/geocode/geo":
                return _ok({"geocodes": []})
            if request.url.path == "/v3/config/district":
                return _ok({"districts": []})
            return httpx.Response(404, json={})

        client = AmapClient(
            "amap-key",
            transport=httpx.MockTransport(handler),
        )
        try:
            with self.assertRaises(AmapError) as ctx:
                await client.lookup_city("海外", "不存在市")
            self.assertIn("未找到地区", str(ctx.exception))
        finally:
            await client.close()


if __name__ == "__main__":
    unittest.main()

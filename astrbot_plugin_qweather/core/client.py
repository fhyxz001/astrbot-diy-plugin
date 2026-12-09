"""高德地图天气异步 API 客户端。

对接高德开放平台 Web 服务 API（https://lbs.amap.com/api/webservice/guide/api-advanced/weatherinfo）：

- 地理编码：``GET https://restapi.amap.com/v3/geocode/geo``（地址 -> adcode/经纬度）
- 行政区域：``GET https://restapi.amap.com/v3/config/district``（地理编码失败时兜底）
- 天气查询：``GET https://restapi.amap.com/v3/weather/weatherInfo``
  - ``extensions=base`` 实况天气（lives）
  - ``extensions=all`` 每日预报（forecasts.casts）

说明：

- 高德天气仅覆盖中国（含港澳部分区域），城市入参是 **adcode**，因此先做地理编码；
- 身份认证通过 ``key`` 查询参数传递（Web 服务类型 Key）；
- 接口成功时 ``status == "1"``，失败时 HTTP 仍为 200，需按 ``infocode`` 判定；
- 高德不提供气象灾害预警接口，本插件不再包含预警功能。
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

import httpx

from .models import (
    LocationInfo,
    WeatherDaily,
    WeatherNow,
    WeatherReport,
)
from .utils import DEFAULT_AMAP_HOST, normalize_wind_dir

GEOCODE_PATH = "/v3/geocode/geo"
DISTRICT_PATH = "/v3/config/district"
WEATHER_PATH = "/v3/weather/weatherInfo"

# 高德官方城市名多为中文简体，固定使用中文输出。
GEO_CACHE_TTL_SECONDS = 24 * 60 * 60

_INFocode_HINTS: dict[str, str] = {
    "10001": "高德 Key 不正确或已过期，请重新复制 Web 服务 Key。",
    "10002": "该 Key 无权使用此服务：请确认 Key 类型为「Web服务」，且未限制该接口。",
    "10003": "高德 Key 今日访问量已超限，请明天再试或提升配额。",
    "10004": "高德接口访问过于频繁（QPS 超限），请稍后再试。",
    "10005": "请求 IP 不在高德 Key 的 IP 白名单内，请到控制台补充服务器出口 IP。",
    "10006": "高德 Key 绑定的域名无效，请到控制台重新设置或关闭域名白名单。",
    "10007": "高德 Key 开启了数字签名，但请求未携带正确签名，请关闭数字签名或改用未签名的 Key。",
    "10009": "请求 Key 与绑定平台不符：请创建并使用「Web服务」类型的 Key。",
    "10010": "单 IP 请求次数超限，已被高德临时封停，请稍后重试或提交工单。",
    "10012": "该 Key 权限不足，服务请求被拒绝。",
    "10013": "高德 Key 已被删除，请重新创建。",
    "10026": "高德账号处于封禁状态，请登录控制台申诉。",
    "20000": "请求参数非法，请检查省市名称。",
    "20001": "缺少必填参数，请检查插件配置。",
    "20003": "高德服务返回未知错误，请稍后重试。",
    "40000": "高德账户余额已耗尽，请充值后重试。",
    "40002": "高德购买的服务已到期，请续费后重试。",
}


class AmapError(Exception):
    """高德天气接口调用异常。"""

    def __init__(
        self,
        message: str,
        *,
        code: str = "",
        status_code: int | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.code = code
        self.status_code = status_code


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _text(value: Any) -> str:
    """高德在字段缺失时可能返回空数组 []，统一转换为空字符串。"""
    if value is None or isinstance(value, bool):
        return ""
    if isinstance(value, (list, dict)):
        return ""
    return str(value).strip()


def _number(value: Any) -> str:
    """保留数值含义的紧凑文本（如 "25.0" -> "25"）。"""
    text = _text(value)
    if not text:
        return ""
    try:
        number = float(text)
    except ValueError:
        return text
    if number.is_integer():
        return str(int(number))
    return f"{number:.1f}".rstrip("0").rstrip(".")


def _split_location(raw: Any) -> tuple[str, str]:
    """高德 location 字段格式为 "经度,纬度"。"""
    text = _text(raw)
    if "," not in text:
        return "", ""
    lon, lat = (part.strip() for part in text.split(",", 1))
    return lat, lon


class AmapClient:
    """高德天气异步 HTTP 客户端。"""

    def __init__(
        self,
        api_key: str,
        host: str = DEFAULT_AMAP_HOST,
        *,
        timeout: float = 15.0,
        cache_ttl_seconds: float = 300.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.api_key = (api_key or "").strip()
        cleaned_host = (host or "").strip()
        for prefix in ("https://", "http://"):
            if cleaned_host.lower().startswith(prefix):
                cleaned_host = cleaned_host[len(prefix) :]
        self.host = cleaned_host.split("/", 1)[0].strip() or DEFAULT_AMAP_HOST
        self.timeout = max(5.0, float(timeout))
        self.cache_ttl_seconds = max(0.0, float(cache_ttl_seconds))
        self._transport = transport
        self._client: httpx.AsyncClient | None = None
        self._geo_cache: dict[tuple[str, str], tuple[float, LocationInfo]] = {}
        self._now_cache: dict[str, tuple[float, WeatherNow]] = {}
        self._daily_cache: dict[str, tuple[float, list[WeatherDaily]]] = {}

    @property
    def configured(self) -> bool:
        return bool(self.api_key)

    async def _ensure_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                timeout=self.timeout,
                transport=self._transport,
            )
        return self._client

    async def close(self) -> None:
        """关闭底层连接池。"""
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()
        self._client = None

    def clear_cache(self) -> None:
        """清空地区与天气响应缓存。"""
        self._geo_cache.clear()
        self._now_cache.clear()
        self._daily_cache.clear()

    async def _request_json(
        self,
        path: str,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if not self.api_key:
            raise AmapError(
                "尚未配置高德 Web 服务 Key，请在插件配置中填写 amap_key。"
            )

        query: dict[str, Any] = {
            key: value
            for key, value in (params or {}).items()
            if value is not None and value != ""
        }
        query["key"] = self.api_key
        query.setdefault("output", "JSON")

        url = f"https://{self.host}{path}"
        client = await self._ensure_client()
        try:
            response = await client.get(url, params=query)
        except httpx.TimeoutException as exc:
            raise AmapError(f"请求高德天气超时（>{int(self.timeout)}秒）") from exc
        except httpx.HTTPError as exc:
            raise AmapError(f"请求高德天气网络异常：{exc}") from exc

        payload: dict[str, Any] | None = None
        try:
            data = response.json()
            if isinstance(data, dict):
                payload = data
        except ValueError:
            payload = None

        if response.status_code >= 400 or payload is None:
            raise AmapError(
                f"高德天气返回异常响应（HTTP {response.status_code}）"
                f" [接口: {path}]",
                code=str(response.status_code),
                status_code=response.status_code,
            )

        if str(payload.get("status") or "") == "1":
            return payload

        infocode = _text(payload.get("infocode"))
        info = _text(payload.get("info"))
        hint = _INFocode_HINTS.get(infocode)
        message = hint or info or "高德天气接口返回失败"
        if info and info not in message:
            message = f"{message}（{info}）"
        message = f"{message} [接口: {path}, infocode={infocode}]"
        raise AmapError(message, code=infocode)

    @staticmethod
    def _strip_admin_suffix(name: str) -> str:
        cleaned = (name or "").strip()
        for suffix in (
            "特别行政区",
            "维吾尔自治区",
            "壮族自治区",
            "回族自治区",
            "自治区",
            "自治州",
            "地区",
            "省",
            "市",
            "区",
            "县",
            "旗",
        ):
            if len(cleaned) > len(suffix) + 1 and cleaned.endswith(suffix):
                return cleaned[: -len(suffix)]
        return cleaned

    async def lookup_city(
        self, province: str = "", city: str = ""
    ) -> LocationInfo:
        """把中文省市解析为高德 adcode 与经纬度，带内存缓存。"""
        prov = (province or "").strip()
        city_name = (city or "").strip()
        if not city_name and prov:
            city_name, prov = prov, ""
        if not city_name:
            raise AmapError("未指定城市或地区。")

        cache_key = (prov, city_name)
        now_ts = time.monotonic()
        cached = self._geo_cache.get(cache_key)
        if cached and cached[0] > now_ts:
            return cached[1]

        location = await self._geocode(prov, city_name)
        self._geo_cache[cache_key] = (
            now_ts + GEO_CACHE_TTL_SECONDS,
            location,
        )
        return location

    async def _geocode(self, province: str, city: str) -> LocationInfo:
        """地址 -> adcode；先试完整地址，再试纯城市名，最后用行政区域接口兜底。"""
        attempts: list[tuple[str, str]] = []
        full = f"{province}{city}".strip()
        if full:
            attempts.append((full, ""))
        if full != city:
            attempts.append((city, province))
        elif province:
            attempts.append((city, province))

        last_error: AmapError | None = None
        for address, city_hint in attempts:
            params: dict[str, Any] = {"address": address}
            if city_hint:
                params["city"] = city_hint
            try:
                data = await self._request_json(GEOCODE_PATH, params)
            except AmapError as exc:
                last_error = exc
                if exc.code in {"20000", "20001"}:
                    continue
                raise
            geocodes = [
                item for item in _as_list(data.get("geocodes")) if isinstance(item, dict)
            ]
            if geocodes:
                picked = self._pick_geocode(geocodes, province, city)
                location = self._location_from_geocode(picked, province, city)
                if location is not None:
                    return location

        try:
            return await self._district_lookup(province, city)
        except AmapError as exc:
            last_error = exc

        if last_error is not None:
            raise last_error
        region = f"{province} {city}".strip()
        raise AmapError(f"未找到地区“{region}”，请检查省市名称是否正确。")

    def _pick_geocode(
        self, geocodes: list[dict[str, Any]], province: str, city: str
    ) -> dict[str, Any]:
        if len(geocodes) == 1:
            return geocodes[0]

        short_prov = self._strip_admin_suffix(province)
        short_city = self._strip_admin_suffix(city)
        best = geocodes[0]
        best_score = -1
        for item in geocodes:
            score = 0
            item_province = _text(item.get("province"))
            item_city = _text(item.get("city"))
            item_district = _text(item.get("district"))
            if short_city and short_city in {
                self._strip_admin_suffix(item_district),
                self._strip_admin_suffix(item_city),
                self._strip_admin_suffix(item_province),
            }:
                score += 4
            if short_prov and short_prov == self._strip_admin_suffix(item_province):
                score += 3
            if _text(item.get("level")) in {"市", "区县", "开发区"}:
                score += 1
            if score > best_score:
                best = item
                best_score = score
        return best

    def _location_from_geocode(
        self,
        geocode: dict[str, Any],
        province: str,
        city: str,
    ) -> LocationInfo | None:
        adcode = _text(geocode.get("adcode"))
        if not adcode:
            return None
        province_name = _text(geocode.get("province")) or province
        city_name = _text(geocode.get("city")) or city
        district_name = _text(geocode.get("district"))
        lat, lon = _split_location(geocode.get("location"))
        return LocationInfo(
            id=adcode,
            name=district_name or city_name or province_name or city,
            adm1=province_name,
            adm2=city_name,
            country="中国",
            lat=lat,
            lon=lon,
            tz="Asia/Shanghai",
        )

    async def _district_lookup(self, province: str, city: str) -> LocationInfo:
        """行政区域查询兜底：按区县/城市名精确匹配 adcode。"""
        data = await self._request_json(
            DISTRICT_PATH,
            {"keywords": city, "subdistrict": 0},
        )
        short_city = self._strip_admin_suffix(city)
        candidates = [
            item for item in _as_list(data.get("districts")) if isinstance(item, dict)
        ]
        picked: dict[str, Any] | None = None
        for item in candidates:
            name = _text(item.get("name"))
            if not name or not _text(item.get("adcode")):
                continue
            if self._strip_admin_suffix(name) == short_city:
                picked = item
                break
        if picked is None and candidates and _text(candidates[0].get("adcode")):
            picked = candidates[0]
        if picked is None:
            region = f"{province} {city}".strip()
            raise AmapError(f"未找到地区“{region}”，请检查省市名称是否正确。")

        lat, lon = _split_location(picked.get("center"))
        return LocationInfo(
            id=_text(picked.get("adcode")),
            name=_text(picked.get("name")) or city,
            adm1=province,
            adm2=city,
            country="中国",
            lat=lat,
            lon=lon,
            tz="Asia/Shanghai",
        )

    async def get_weather_now(
        self, location: LocationInfo, *, use_cache: bool = True
    ) -> WeatherNow:
        """获取实况天气（extensions=base），支持短期缓存。"""
        cache_key = location.id
        now_ts = time.monotonic()
        if use_cache and self.cache_ttl_seconds > 0:
            cached = self._now_cache.get(cache_key)
            if cached and cached[0] > now_ts:
                return cached[1]

        data = await self._request_json(
            WEATHER_PATH,
            {"city": location.id, "extensions": "base"},
        )
        lives = [item for item in _as_list(data.get("lives")) if isinstance(item, dict)]
        if not lives:
            raise AmapError(
                f"高德未返回“{location.display_name}”的实况天气，请更换地区或稍后重试。"
            )
        item = lives[0]
        result = WeatherNow(
            obs_time=_text(item.get("reporttime")),
            text=_text(item.get("weather")),
            temp=_number(item.get("temperature")),
            wind_dir=normalize_wind_dir(item.get("winddirection")),
            wind_scale=_text(item.get("windpower")),
            humidity=_text(item.get("humidity")),
        )
        if self.cache_ttl_seconds > 0:
            self._now_cache[cache_key] = (now_ts + self.cache_ttl_seconds, result)
        return result

    async def get_weather_3d(
        self, location: LocationInfo, *, use_cache: bool = True
    ) -> list[WeatherDaily]:
        """获取逐日天气预报（extensions=all），支持短期缓存。"""
        cache_key = location.id
        now_ts = time.monotonic()
        if use_cache and self.cache_ttl_seconds > 0:
            cached = self._daily_cache.get(cache_key)
            if cached and cached[0] > now_ts:
                return list(cached[1])

        data = await self._request_json(
            WEATHER_PATH,
            {"city": location.id, "extensions": "all"},
        )
        forecasts = [
            item for item in _as_list(data.get("forecasts")) if isinstance(item, dict)
        ]
        if not forecasts:
            raise AmapError(
                f"高德未返回“{location.display_name}”的天气预报，请更换地区或稍后重试。"
            )
        casts = [
            item
            for item in _as_list(forecasts[0].get("casts"))
            if isinstance(item, dict)
        ]
        # 与旧版行为保持一致：取今日起 3 天。
        items = [self._parse_cast(cast) for cast in casts[:3]]
        if self.cache_ttl_seconds > 0:
            self._daily_cache[cache_key] = (
                now_ts + self.cache_ttl_seconds,
                list(items),
            )
        return items

    @staticmethod
    def _parse_cast(cast: dict[str, Any]) -> WeatherDaily:
        return WeatherDaily(
            fx_date=_text(cast.get("date")),
            temp_max=_number(cast.get("daytemp")),
            temp_min=_number(cast.get("nighttemp")),
            text_day=_text(cast.get("dayweather")),
            text_night=_text(cast.get("nightweather")),
            wind_dir_day=normalize_wind_dir(cast.get("daywind")),
            wind_scale_day=_text(cast.get("daypower")),
            wind_dir_night=normalize_wind_dir(cast.get("nightwind")),
            wind_scale_night=_text(cast.get("nightpower")),
        )

    async def fetch_weather_report(
        self,
        province: str = "",
        city: str = "",
    ) -> WeatherReport:
        """获取指定地区的完整天气报告（地区解析 + 实况 + 3 日预报）。"""
        location = await self.lookup_city(province, city)
        now_res, daily_res = await asyncio.gather(
            self.get_weather_now(location),
            self.get_weather_3d(location),
            return_exceptions=True,
        )
        if isinstance(now_res, Exception) and isinstance(daily_res, Exception):
            raise now_res

        now_data = None if isinstance(now_res, Exception) else now_res
        daily_data = [] if isinstance(daily_res, Exception) else daily_res
        return WeatherReport(
            location=location,
            now=now_data,
            daily=daily_data,
        )

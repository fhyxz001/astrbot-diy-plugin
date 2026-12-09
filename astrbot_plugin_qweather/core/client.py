"""和风天气异步 API 客户端。"""

from __future__ import annotations

import time
from typing import Any

import httpx

from .models import (
    LocationInfo,
    WeatherAlert,
    WeatherDaily,
    WeatherNow,
    WeatherReport,
)
from .utils import DEFAULT_API_HOST, DEFAULT_GEO_HOST, normalize_api_host

_GEO_CACHE_TTL_SECONDS = 24 * 60 * 60
_STATUS_ERROR_HINTS: dict[str, str] = {
    "400": "请求参数有误，请检查省市地区或配置格式。",
    "401": "API Key 认证失败，请检查和风天气 api_key 是否正确。",
    "402": "和风天气账户余额不足或已超过免费额度限制。",
    "403": "无访问权限，请确认专属 api_host 与 API Key 所属项目匹配，或该接口在当前套餐内可用。",
    "404": "未找到匹配的地区或天气数据，请核对省市名称。",
    "429": "和风天气请求频率超限（QPM），请稍后再试。",
}


class QWeatherError(Exception):
    """和风天气接口调用异常。"""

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


class QWeatherClient:
    """和风天气异步 HTTP 客户端。"""

    def __init__(
        self,
        api_key: str,
        api_host: str = "",
        *,
        timeout: float = 15.0,
        cache_ttl_seconds: float = 300.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.api_key = (api_key or "").strip()
        self.api_host = normalize_api_host(api_host)
        self.timeout = max(5.0, float(timeout))
        self.cache_ttl_seconds = max(0.0, float(cache_ttl_seconds))
        self._transport = transport
        self._client: httpx.AsyncClient | None = None
        self._geo_cache: dict[tuple[str, str], tuple[float, LocationInfo]] = {}
        self._now_cache: dict[str, tuple[float, WeatherNow]] = {}
        self._daily_cache: dict[str, tuple[float, list[WeatherDaily]]] = {}
        self._alert_cache: dict[tuple[str, str], tuple[float, list[WeatherAlert]]] = {}

    @property
    def configured(self) -> bool:
        return bool(self.api_key)

    @property
    def weather_host(self) -> str:
        return self.api_host or DEFAULT_API_HOST

    @property
    def geo_host(self) -> str:
        # 专属域名（*.qweatherapi.com）同时承载 GeoAPI 与 Weather API；
        # 仅在未配置专属域名回退 devapi 时使用 geoapi.qweather.com。
        if self.api_host and self.api_host not in {
            "devapi.qweather.com",
            "api.qweather.com",
        }:
            return self.api_host
        return DEFAULT_GEO_HOST

    @property
    def geo_lookup_path(self) -> str:
        # 专属域名使用 /geo/v2/city/lookup；旧版公共域名 geoapi.qweather.com 使用 /v2/city/lookup。
        if self.geo_host == DEFAULT_GEO_HOST:
            return "/v2/city/lookup"
        return "/geo/v2/city/lookup"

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
        """清空城市与天气/预警响应缓存。"""
        self._geo_cache.clear()
        self._now_cache.clear()
        self._daily_cache.clear()
        self._alert_cache.clear()

    async def _request_json(
        self,
        host: str,
        path: str,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if not self.api_key:
            raise QWeatherError("尚未配置和风天气 api_key。")

        url = f"https://{host}{path}"
        headers = {
            "X-QW-Api-Key": self.api_key,
            "Accept": "application/json",
        }
        client = await self._ensure_client()
        try:
            response = await client.get(url, params=params, headers=headers)
        except httpx.TimeoutException as exc:
            raise QWeatherError(f"请求和风天气超时（>{int(self.timeout)}秒）") from exc
        except httpx.HTTPError as exc:
            raise QWeatherError(f"请求和风天气网络异常：{exc}") from exc

        payload: dict[str, Any] | None = None
        try:
            data = response.json()
            if isinstance(data, dict):
                payload = data
        except ValueError:
            payload = None

        if response.status_code >= 400:
            err_code = str(response.status_code)
            detail = ""
            if payload:
                error_obj = payload.get("error")
                if isinstance(error_obj, dict):
                    detail = str(
                        error_obj.get("detail") or error_obj.get("title") or ""
                    ).strip()
                elif payload.get("code"):
                    err_code = str(payload.get("code"))
            hint = _STATUS_ERROR_HINTS.get(err_code, "")
            message = hint or detail or f"HTTP {response.status_code}"
            if detail and hint and detail not in hint:
                message = f"{hint}（{detail}）"
            message = f"{message} [接口: {host}{path}, code={err_code}]"
            raise QWeatherError(
                message,
                code=err_code,
                status_code=response.status_code,
            )

        if payload is None:
            raise QWeatherError(f"和风天气返回了非 JSON 响应 [接口: {host}{path}]。")

        # v7 / geo v2 返回 "code": "200"；weatheralert v1 不含顶层 code 字段而是 metadata/alerts。
        if "code" in payload and str(payload["code"]) != "200":
            code = str(payload["code"])
            hint = _STATUS_ERROR_HINTS.get(code, f"和风天气返回错误码：{code}")
            raise QWeatherError(
                f"{hint} [接口: {host}{path}, code={code}]",
                code=code,
                status_code=response.status_code,
            )

        return payload

    @staticmethod
    def _contains_cjk(text: str) -> bool:
        return any("\u4e00" <= ch <= "\u9fff" for ch in text)

    @staticmethod
    def _strip_admin_suffix(name: str) -> str:
        cleaned = (name or "").strip()
        for suffix in (
            "特别行政区",
            "维吾尔自治区",
            "壮族自治区",
            "回族自治区",
            "自治区",
            "省",
            "市",
            "地区",
        ):
            if len(cleaned) > len(suffix) + 1 and cleaned.endswith(suffix):
                return cleaned[: -len(suffix)]
        return cleaned

    async def lookup_city(
        self, province: str = "", city: str = ""
    ) -> LocationInfo:
        """通过省市名称检索和风天气 LocationInfo，带内存缓存。"""
        prov = (province or "").strip()
        city_name = (city or "").strip()
        if not city_name and prov:
            # 仅填了省份/直辖市时，直接以之作为查询目标
            city_name, prov = prov, ""
        if not city_name:
            raise QWeatherError("未指定城市或地区。")

        cache_key = (prov, city_name)
        now_ts = time.monotonic()
        cached = self._geo_cache.get(cache_key)
        if cached and cached[0] > now_ts:
            return cached[1]

        short_prov = self._strip_admin_suffix(prov) if prov else ""
        short_city = self._strip_admin_suffix(city_name)
        raw_attempts: list[tuple[str, str]] = [
            (short_prov, short_city) if prov else ("", short_city),
            (prov, city_name),
        ]
        if prov:
            # 若带 adm 参数仍未命中，回退纯城市名检索并由 _pick_best_location 按省份优选。
            raw_attempts.append(("", short_city))
            raw_attempts.append(("", city_name))
            raw_attempts.append(("", f"{short_prov or prov}{short_city or city_name}"))

        attempts: list[tuple[str, str]] = []
        for pair in raw_attempts:
            if pair[1] and pair not in attempts:
                attempts.append(pair)

        last_error: QWeatherError | None = None
        locations: list[dict[str, Any]] = []
        for idx, (adm_arg, loc_arg) in enumerate(attempts):
            params: dict[str, Any] = {
                "location": loc_arg,
                "lang": "zh",
                "number": 10 if not adm_arg and prov else 5,
            }
            if adm_arg:
                params["adm"] = adm_arg
            if self._contains_cjk(f"{adm_arg}{loc_arg}"):
                params["range"] = "cn"

            try:
                data = await self._request_json(
                    self.geo_host, self.geo_lookup_path, params=params
                )
                raw_locs = data.get("location")
                if isinstance(raw_locs, list) and raw_locs:
                    locations = [
                        item for item in raw_locs if isinstance(item, dict)
                    ]
                    if locations:
                        break
            except QWeatherError as exc:
                last_error = exc
                if exc.code != "404" or idx == len(attempts) - 1:
                    raise

        if not locations:
            if last_error is not None:
                raise last_error
            region = f"{prov} {city_name}".strip()
            raise QWeatherError(f"未找到地区“{region}”，请检查省市名称是否正确。", code="404")

        picked = self._pick_best_location(locations, prov, city_name)
        info = LocationInfo(
            id=str(picked.get("id") or "").strip(),
            name=str(picked.get("name") or city_name).strip(),
            adm1=str(picked.get("adm1") or "").strip(),
            adm2=str(picked.get("adm2") or "").strip(),
            country=str(picked.get("country") or "").strip(),
            lat=str(picked.get("lat") or "").strip(),
            lon=str(picked.get("lon") or "").strip(),
            tz=str(picked.get("tz") or "").strip(),
        )
        if not info.id:
            raise QWeatherError("和风天气地区响应缺少 Location ID。")

        self._geo_cache[cache_key] = (now_ts + _GEO_CACHE_TTL_SECONDS, info)
        return info

    @classmethod
    def _pick_best_location(
        cls, locations: list[dict[str, Any]], province: str, city: str
    ) -> dict[str, Any]:
        """当返回多个同名地点时，优先匹配省/上级市完全相符的条目。"""
        if len(locations) == 1:
            return locations[0]

        short_prov = cls._strip_admin_suffix(province)
        short_city = cls._strip_admin_suffix(city)
        best = locations[0]
        best_score = -1
        for item in locations:
            score = 0
            name = str(item.get("name") or "")
            adm1 = str(item.get("adm1") or "")
            adm2 = str(item.get("adm2") or "")
            if short_city and cls._strip_admin_suffix(name) == short_city:
                score += 4
            if short_prov and (
                cls._strip_admin_suffix(adm1) == short_prov
                or cls._strip_admin_suffix(adm2) == short_prov
            ):
                score += 3
            if str(item.get("type") or "") == "city":
                score += 1
            if score > best_score:
                best = item
                best_score = score
        return best

    async def get_weather_now(
        self, location_id: str, *, use_cache: bool = True
    ) -> WeatherNow:
        """获取实时天气 (/v7/weather/now)，支持短期缓存。"""
        now_ts = time.monotonic()
        if use_cache and self.cache_ttl_seconds > 0:
            cached = self._now_cache.get(location_id)
            if cached and cached[0] > now_ts:
                return cached[1]

        data = await self._request_json(
            self.weather_host,
            "/v7/weather/now",
            params={"location": location_id, "lang": "zh"},
        )
        now = data.get("now")
        if not isinstance(now, dict):
            raise QWeatherError("实况天气响应格式异常。")
        result = WeatherNow(
            obs_time=str(now.get("obsTime") or ""),
            temp=str(now.get("temp") or ""),
            feels_like=str(now.get("feelsLike") or ""),
            icon=str(now.get("icon") or ""),
            text=str(now.get("text") or ""),
            wind_dir=str(now.get("windDir") or ""),
            wind_scale=str(now.get("windScale") or ""),
            wind_speed=str(now.get("windSpeed") or ""),
            humidity=str(now.get("humidity") or ""),
            precip=str(now.get("precip") or ""),
            vis=str(now.get("vis") or ""),
            cloud=str(now.get("cloud") or ""),
        )
        if self.cache_ttl_seconds > 0:
            self._now_cache[location_id] = (
                now_ts + self.cache_ttl_seconds,
                result,
            )
        return result

    async def get_weather_3d(
        self, location_id: str, *, use_cache: bool = True
    ) -> list[WeatherDaily]:
        """获取未来 3 天逐日天气预报 (/v7/weather/3d)，支持短期缓存。"""
        now_ts = time.monotonic()
        if use_cache and self.cache_ttl_seconds > 0:
            cached = self._daily_cache.get(location_id)
            if cached and cached[0] > now_ts:
                return list(cached[1])

        data = await self._request_json(
            self.weather_host,
            "/v7/weather/3d",
            params={"location": location_id, "lang": "zh"},
        )
        raw_daily = data.get("daily")
        if not isinstance(raw_daily, list):
            raise QWeatherError("逐日天气预报响应格式异常。")
        items: list[WeatherDaily] = []
        for entry in raw_daily:
            if not isinstance(entry, dict):
                continue
            items.append(
                WeatherDaily(
                    fx_date=str(entry.get("fxDate") or ""),
                    temp_max=str(entry.get("tempMax") or ""),
                    temp_min=str(entry.get("tempMin") or ""),
                    icon_day=str(entry.get("iconDay") or ""),
                    text_day=str(entry.get("textDay") or ""),
                    icon_night=str(entry.get("iconNight") or ""),
                    text_night=str(entry.get("textNight") or ""),
                    wind_dir_day=str(entry.get("windDirDay") or ""),
                    wind_scale_day=str(entry.get("windScaleDay") or ""),
                    wind_dir_night=str(entry.get("windDirNight") or ""),
                    wind_scale_night=str(entry.get("windScaleNight") or ""),
                    humidity=str(entry.get("humidity") or ""),
                    precip=str(entry.get("precip") or ""),
                    vis=str(entry.get("vis") or ""),
                    uv_index=str(entry.get("uvIndex") or ""),
                    sunrise=str(entry.get("sunrise") or ""),
                    sunset=str(entry.get("sunset") or ""),
                )
            )
        if self.cache_ttl_seconds > 0:
            self._daily_cache[location_id] = (
                now_ts + self.cache_ttl_seconds,
                list(items),
            )
        return items

    async def get_alerts(
        self,
        location: LocationInfo,
        *,
        mode: str = "auto",
        use_cache: bool = True,
    ) -> list[WeatherAlert]:
        """获取官方天气预警。支持新版 Weather Alert v1 与经典 Warning v7。"""
        normalized_mode = (mode or "auto").strip().lower()
        cache_key = (location.id, normalized_mode)
        now_ts = time.monotonic()
        if use_cache and self.cache_ttl_seconds > 0:
            cached = self._alert_cache.get(cache_key)
            if cached and cached[0] > now_ts:
                return list(cached[1])

        if normalized_mode == "v7":
            alerts = await self._get_alerts_v7(location.id)
        elif normalized_mode == "v1":
            alerts = await self._get_alerts_v1(location)
        else:
            # auto 模式：优先新版 v1（若具备经纬度），在 400/403/404 时回退 v7
            alerts = None
            if location.lat and location.lon:
                try:
                    alerts = await self._get_alerts_v1(location)
                except QWeatherError as exc:
                    if exc.code not in {"400", "403", "404"} and exc.status_code not in {
                        400,
                        403,
                        404,
                    }:
                        raise
            if alerts is None:
                alerts = await self._get_alerts_v7(location.id)

        if self.cache_ttl_seconds > 0:
            self._alert_cache[cache_key] = (
                now_ts + self.cache_ttl_seconds,
                list(alerts),
            )
        return alerts

    @staticmethod
    def _format_coord(raw: str) -> str:
        """新版 WeatherAlert v1 建议经纬度保留 2 位小数。"""
        text = (raw or "").strip()
        if not text:
            return ""
        try:
            return f"{float(text):.2f}"
        except ValueError:
            return text

    async def _get_alerts_v1(self, location: LocationInfo) -> list[WeatherAlert]:
        lat = self._format_coord(location.lat)
        lon = self._format_coord(location.lon)
        if not lat or not lon:
            raise QWeatherError("缺少地区经纬度，无法调用新版天气预警接口。")
        path = f"/weatheralert/v1/current/{lat}/{lon}"
        data = await self._request_json(
            self.weather_host,
            path,
            params={"localTime": "true", "lang": "zh-Hans"},
        )
        raw_alerts = data.get("alerts")
        if not isinstance(raw_alerts, list):
            return []
        alerts: list[WeatherAlert] = []
        for entry in raw_alerts:
            if not isinstance(entry, dict):
                continue
            event_type_obj = entry.get("eventType")
            event_type = ""
            if isinstance(event_type_obj, dict):
                event_type = str(event_type_obj.get("name") or "").strip()
            color_obj = entry.get("color")
            color = ""
            if isinstance(color_obj, dict):
                color = str(color_obj.get("code") or "").strip()
            alerts.append(
                WeatherAlert(
                    alert_id=str(entry.get("id") or "").strip(),
                    title=str(entry.get("headline") or "").strip(),
                    sender=str(entry.get("senderName") or "").strip(),
                    event_type=event_type,
                    severity=str(entry.get("severity") or "").strip(),
                    color=color,
                    issued_time=str(entry.get("issuedTime") or "").strip(),
                    effective_time=str(entry.get("effectiveTime") or "").strip(),
                    expire_time=str(entry.get("expireTime") or "").strip(),
                    description=str(entry.get("description") or "").strip(),
                    instruction=str(entry.get("instruction") or "").strip(),
                )
            )
        return alerts

    async def _get_alerts_v7(self, location_id: str) -> list[WeatherAlert]:
        data = await self._request_json(
            self.weather_host,
            "/v7/warning/now",
            params={"location": location_id, "lang": "zh"},
        )
        raw_warnings = data.get("warning")
        if not isinstance(raw_warnings, list):
            return []
        alerts: list[WeatherAlert] = []
        for entry in raw_warnings:
            if not isinstance(entry, dict):
                continue
            alerts.append(
                WeatherAlert(
                    alert_id=str(entry.get("id") or "").strip(),
                    title=str(entry.get("title") or "").strip(),
                    sender=str(entry.get("sender") or "").strip(),
                    event_type=str(entry.get("typeName") or "").strip(),
                    severity=str(entry.get("severity") or "").strip(),
                    color=str(
                        entry.get("level") or entry.get("severityColor") or ""
                    ).strip(),
                    issued_time=str(entry.get("pubTime") or "").strip(),
                    effective_time=str(entry.get("startTime") or "").strip(),
                    expire_time=str(entry.get("endTime") or "").strip(),
                    description=str(entry.get("text") or "").strip(),
                    instruction="",
                )
            )
        return alerts

    async def fetch_weather_report(
        self,
        province: str = "",
        city: str = "",
        *,
        alert_mode: str = "auto",
        include_alerts: bool = True,
    ) -> WeatherReport:
        """获取指定地区的完整天气报告（位置解析 + 实时 + 3日预报 + 预警）。"""
        import asyncio

        location = await self.lookup_city(province, city)
        now_task = self.get_weather_now(location.id)
        daily_task = self.get_weather_3d(location.id)

        if include_alerts:
            now_res, daily_res, alert_res = await asyncio.gather(
                now_task,
                daily_task,
                self.get_alerts(location, mode=alert_mode),
                return_exceptions=True,
            )
        else:
            now_res, daily_res = await asyncio.gather(
                now_task,
                daily_task,
                return_exceptions=True,
            )
            alert_res = []

        if isinstance(now_res, Exception) and isinstance(daily_res, Exception):
            raise now_res

        now_data = None if isinstance(now_res, Exception) else now_res
        daily_data = [] if isinstance(daily_res, Exception) else daily_res
        alerts: list[WeatherAlert] = []
        alert_error = ""
        if isinstance(alert_res, Exception):
            alert_error = str(alert_res)
        else:
            alerts = alert_res

        return WeatherReport(
            location=location,
            now=now_data,
            daily=daily_data,
            alerts=alerts,
            alert_error=alert_error,
        )

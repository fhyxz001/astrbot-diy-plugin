"""和风天气异步 API 客户端。

对接和风天气 2026 版开发文档（https://dev.qweather.com/docs/api/）中的现行接口：

- 城市搜索：``GET {api_host}/geo/v2/city/lookup``
- 实时天气：``GET {api_host}/weather/v1/current/{latitude}/{longitude}``
- 每日预报：``GET {api_host}/weather/v1/daily/{latitude}/{longitude}``
- 实时预警：``GET {api_host}/weatheralert/v1/current/{latitude}/{longitude}``

说明：

- 自 2026 年起，旧版公共域名（``api.qweather.com`` / ``devapi.qweather.com`` /
  ``geoapi.qweather.com``）已陆续停止服务，请求必须使用控制台分配的专属 API Host；
  该 Host 同时承载 GeoAPI 与 Weather API。
- 旧版 WebAPI v7 中的 ``/v7/warning/now`` 已于 2026-10-01 停服，
  ``/v7/weather/now``、``/v7/weather/{days}`` 也已进入弃用周期（2027-06-01 停服），
  因此本客户端统一改用 v1 接口。
"""

from __future__ import annotations

import time
from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx

from .models import (
    LocationInfo,
    WeatherAlert,
    WeatherDaily,
    WeatherNow,
    WeatherReport,
)
from .utils import normalize_api_host

GEO_LOOKUP_PATH = "/geo/v2/city/lookup"
WEATHER_CURRENT_PATH = "/weather/v1/current"
WEATHER_DAILY_PATH = "/weather/v1/daily"
WEATHER_ALERT_PATH = "/weatheralert/v1/current"

# 文档中简体中文的 API 代码为 zh-hans 或 zh，统一使用 zh。
DEFAULT_LANG = "zh"

_GEO_CACHE_TTL_SECONDS = 24 * 60 * 60
_STATUS_ERROR_HINTS: dict[str, str] = {
    "400": "请求参数有误，请检查省市地区或配置格式。",
    "401": "API Key 认证失败，请检查和风天气 api_key 是否正确。",
    "402": "和风天气账户余额不足或已超过免费额度限制。",
    "403": "无访问权限，请检查凭据的安全限制、API 限制以及 api_host 是否与控制台一致。",
    "404": "接口路径或地区不存在，请检查 API Host 与省市名称。",
    "429": "和风天气请求频率超限（QPM），请稍后再试。",
    "500": "和风天气服务端异常，请稍后重试。",
}

# 新版接口在 error.type（https://dev.qweather.com/...#<anchor>）中给出精确错误类型，
# 相比 HTTP 状态码能给出更可操作的排查建议。
_SECURITY_RESTRICTION_HINT = (
    "该凭据在控制台启用了安全限制，当前请求被拒绝（SECURITY RESTRICTION）。"
    "请打开 https://console.qweather.com/project → 项目 → 凭据："
    "① 在「应用限制」中清空「网址限制」，或改用「IP 限制」并加入运行 AstrBot 的机器公网 IP"
    "（Python 后端请求不带 Referer，开启网址限制会全部被拒）；"
    "② 在「API 限制」中确认已勾选 GeoAPI、天气预报、天气预警，或直接关闭该限制。"
)
_ERROR_TYPE_HINTS: dict[str, str] = {
    "invalid-parameters": "请求参数有误，请检查省市地区或配置格式。",
    "missing-parameter": "请求缺少必选参数，请检查和风天气接口版本与配置。",
    "no-such-location": "未找到该地区，请检查省市名称是否正确。",
    "data-not-available": "该地点暂无此数据，请更换地区后重试。",
    "unauthorized": "API Key 认证失败，请检查和风天气 api_key 是否正确、是否与 api_host 属于同一项目。",
    "no-credit": "和风天气账户额度不足，请前往控制台充值或购买额度。",
    "overdue": "和风天气账户存在逾期账单，请先完成支付。",
    "security-restriction": _SECURITY_RESTRICTION_HINT,
    "invalid-host": "api_host 与控制台分配的专属 API Host 不一致，请到控制台-设置重新复制。",
    "account-suspension": "和风天气账号已被冻结，请联系和风天气支持。",
    "deprecated": "该接口已弃用，请升级插件到最新版本。",
    "forbidden": "当前凭据无权请求该接口，请检查「API 限制」是否允许该 API。",
    "not-found": "接口路径不存在，请检查插件版本与 api_host。",
    "method-not-allowed": "请求方法不被允许（仅支持 GET）。",
    "too-many-requests": "和风天气请求频率超限（QPM），请稍后再试。",
    "over-monthly-limit": "本月请求量已超过套餐限额，请在下月重试或升级套餐。",
    "unknown-error": "和风天气服务端异常，请稍后重试。",
}

# 16 方位代码 -> 中文风向（v1 接口返回英文 compass 代码）。
_COMPASS_LABELS: dict[str, str] = {
    "n": "北风",
    "nne": "东北风",
    "ne": "东北风",
    "ene": "东北风",
    "e": "东风",
    "ese": "东南风",
    "se": "东南风",
    "sse": "东南风",
    "s": "南风",
    "ssw": "西南风",
    "sw": "西南风",
    "wsw": "西南风",
    "w": "西风",
    "wnw": "西北风",
    "nw": "西北风",
    "nnw": "西北风",
    "none": "无持续风向",
    "vrb": "风向不定",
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


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _fmt_num(value: Any, digits: int = 1) -> str:
    """把接口返回的数值格式化为紧凑字符串（去掉无意义的尾随 0）。"""
    if value is None or isinstance(value, bool):
        return ""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return str(value).strip()
    text = f"{number:.{digits}f}"
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def _fmt_percent(value: Any) -> str:
    """v1 接口的湿度/云量为 0~1 小数，转换为百分比文本。"""
    if value is None or isinstance(value, bool):
        return ""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return str(value).strip()
    percent = number * 100 if 0.0 <= number <= 1.0 else number
    return _fmt_num(percent, 0)


def _fmt_km(value: Any) -> str:
    """v1 接口能见度单位为米，统一转换为公里。"""
    if value is None or isinstance(value, bool):
        return ""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return str(value).strip()
    return _fmt_num(number / 1000.0, 1)


def _to_local(raw: Any, tz_name: str) -> datetime | None:
    """解析接口返回的 ISO 时间并转换为查询地点所在时区。"""
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        try:
            parsed = parsed.replace(tzinfo=ZoneInfo(tz_name))
        except (ZoneInfoNotFoundError, ValueError):
            return parsed
    if tz_name:
        try:
            return parsed.astimezone(ZoneInfo(tz_name))
        except (ZoneInfoNotFoundError, ValueError):
            return parsed
    return parsed.astimezone(timezone.utc)


def _fmt_local_datetime(raw: Any, tz_name: str) -> str:
    parsed = _to_local(raw, tz_name)
    if parsed is None:
        return str(raw or "").strip()
    return parsed.strftime("%Y-%m-%d %H:%M")


def _fmt_local_hm(raw: Any, tz_name: str) -> str:
    parsed = _to_local(raw, tz_name)
    if parsed is None:
        return str(raw or "").strip()
    return parsed.strftime("%H:%M")


def _fmt_local_date(raw: Any, tz_name: str) -> str:
    parsed = _to_local(raw, tz_name)
    if parsed is None:
        return str(raw or "").strip()[:10]
    return parsed.strftime("%Y-%m-%d")


def _wind_dir(wind: dict[str, Any]) -> str:
    direction = _as_dict(wind.get("direction"))
    compass = str(direction.get("compass") or "").strip().lower()
    if compass:
        return _COMPASS_LABELS.get(compass, compass)
    degree = direction.get("degree")
    if degree is None:
        return ""
    try:
        angle = float(degree) % 360
    except (TypeError, ValueError):
        return str(degree).strip()
    labels = ("北风", "东北风", "东风", "东南风", "南风", "西南风", "西风", "西北风")
    return labels[int((angle + 22.5) // 45) % 8]


def _wind_scale(wind: dict[str, Any]) -> str:
    return _fmt_num(wind.get("scale"), 0)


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
        self._alert_cache: dict[str, tuple[float, list[WeatherAlert]]] = {}

    @property
    def configured(self) -> bool:
        """仅当 API Key 与专属 API Host 均已配置时才可发起请求。"""
        return bool(self.api_key and self.api_host)

    @property
    def weather_host(self) -> str:
        return self.api_host

    @property
    def geo_host(self) -> str:
        # 专属 Host 同时承载 GeoAPI 与 Weather API。
        return self.api_host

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
            raise QWeatherError("尚未配置和风天气 API Key。")
        if not host:
            raise QWeatherError(
                "尚未配置和风天气专属 API Host（形如 xxxxxx.qweatherapi.com），"
                "旧版公共域名已停止服务，请在控制台-设置中获取并填写 api_host。"
            )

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
            title = ""
            error_type = ""
            if payload:
                error_obj = payload.get("error")
                if isinstance(error_obj, dict):
                    # v1 接口错误体：application/problem+json
                    detail = str(
                        error_obj.get("detail") or error_obj.get("title") or ""
                    ).strip()
                    title = str(error_obj.get("title") or "").strip()
                    error_type = str(error_obj.get("type") or "").strip()
                    if error_obj.get("status"):
                        err_code = str(error_obj.get("status"))
                elif payload.get("code"):
                    err_code = str(payload.get("code"))
            anchor = (
                error_type.rsplit("#", 1)[-1].strip().lower()
                if "#" in error_type
                else ""
            )
            hint = (
                _ERROR_TYPE_HINTS.get(anchor)
                or _STATUS_ERROR_HINTS.get(err_code)
                or _STATUS_ERROR_HINTS.get(str(response.status_code))
                or ""
            )
            message = hint or detail or title or f"HTTP {response.status_code}"
            extras = [
                item
                for item in (title, detail)
                if item and item not in message
            ]
            if extras:
                message = f"{message}（{'；'.join(dict.fromkeys(extras))}）"
            message = (
                f"{message} [接口: {host}{path}, status={response.status_code}]"
            )
            raise QWeatherError(
                message,
                code=err_code,
                status_code=response.status_code,
            )

        if payload is None:
            raise QWeatherError(f"和风天气返回了非 JSON 响应 [接口: {host}{path}]。")

        # v1 接口以 HTTP 状态码 + metadata 表达结果，不含顶层 code；
        # 旧接口返回 "code": "200"，此处保留兼容处理。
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
                "lang": DEFAULT_LANG,
                "number": 10 if not adm_arg and prov else 5,
            }
            if adm_arg:
                params["adm"] = adm_arg
            if self._contains_cjk(f"{adm_arg}{loc_arg}"):
                params["range"] = "cn"

            try:
                data = await self._request_json(
                    self.geo_host, GEO_LOOKUP_PATH, params=params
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
                # adm/地区名称可能让接口返回 400 或 404，继续尝试其余写法。
                if exc.code not in {"400", "404"} or idx == len(attempts) - 1:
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

    @staticmethod
    def _format_coord(raw: str) -> str:
        """v1 接口的经纬度路径参数最多支持 2 位小数。"""
        text = (raw or "").strip()
        if not text:
            return ""
        try:
            return f"{float(text):.2f}"
        except ValueError:
            return text

    def _require_coords(self, location: LocationInfo) -> tuple[str, str]:
        lat = self._format_coord(location.lat)
        lon = self._format_coord(location.lon)
        if not lat or not lon:
            raise QWeatherError(
                "和风天气地区信息缺少经纬度，无法调用 v1 天气接口，请重新查询该地区。"
            )
        return lat, lon

    def _coords_path(self, base: str, location: LocationInfo) -> str:
        lat, lon = self._require_coords(location)
        return f"{base}/{lat}/{lon}"

    async def get_weather_now(
        self, location: LocationInfo, *, use_cache: bool = True
    ) -> WeatherNow:
        """获取实时天气（/weather/v1/current/{lat}/{lon}），支持短期缓存。"""
        cache_key = location.id or f"{location.lat},{location.lon}"
        now_ts = time.monotonic()
        if use_cache and self.cache_ttl_seconds > 0:
            cached = self._now_cache.get(cache_key)
            if cached and cached[0] > now_ts:
                return cached[1]

        data = await self._request_json(
            self.weather_host,
            self._coords_path(WEATHER_CURRENT_PATH, location),
            params={"localTime": "true", "lang": DEFAULT_LANG},
        )
        result = self._parse_current(data, location.tz)
        if self.cache_ttl_seconds > 0:
            self._now_cache[cache_key] = (
                now_ts + self.cache_ttl_seconds,
                result,
            )
        return result

    async def get_weather_3d(
        self, location: LocationInfo, *, use_cache: bool = True
    ) -> list[WeatherDaily]:
        """获取未来 3 天逐日天气预报（/weather/v1/daily/{lat}/{lon}），支持短期缓存。"""
        cache_key = location.id or f"{location.lat},{location.lon}"
        now_ts = time.monotonic()
        if use_cache and self.cache_ttl_seconds > 0:
            cached = self._daily_cache.get(cache_key)
            if cached and cached[0] > now_ts:
                return list(cached[1])

        data = await self._request_json(
            self.weather_host,
            self._coords_path(WEATHER_DAILY_PATH, location),
            params={
                "days": 3,
                "localTime": "true",
                "lang": DEFAULT_LANG,
            },
        )
        items = self._parse_daily(data, location.tz)
        if self.cache_ttl_seconds > 0:
            self._daily_cache[cache_key] = (
                now_ts + self.cache_ttl_seconds,
                list(items),
            )
        return items

    @classmethod
    def _parse_current(cls, payload: dict[str, Any], tz_name: str) -> WeatherNow:
        if "temperature" not in payload and "condition" not in payload:
            raise QWeatherError("实况天气响应格式异常。")
        condition = _as_dict(payload.get("condition"))
        temperature = _as_dict(payload.get("temperature"))
        feels_like = _as_dict(payload.get("feelsLike"))
        wind = _as_dict(payload.get("wind"))
        speed = _as_dict(wind.get("speed"))
        precipitation = _as_dict(payload.get("precipitation"))
        amount = _as_dict(precipitation.get("amount"))
        visibility = _as_dict(payload.get("visibility"))
        return WeatherNow(
            obs_time=_fmt_local_datetime(payload.get("validTime"), tz_name),
            temp=_fmt_num(temperature.get("value")),
            feels_like=_fmt_num(feels_like.get("value")),
            icon=str(condition.get("code") or "").strip(),
            text=str(condition.get("text") or "").strip(),
            wind_dir=_wind_dir(wind),
            wind_scale=_wind_scale(wind),
            wind_speed=_fmt_num(speed.get("value")),
            humidity=_fmt_percent(payload.get("humidity")),
            precip=_fmt_num(amount.get("value")),
            vis=_fmt_km(visibility.get("value")),
            cloud=_fmt_percent(payload.get("cloudCover")),
        )

    @classmethod
    def _parse_daily(
        cls, payload: dict[str, Any], tz_name: str
    ) -> list[WeatherDaily]:
        raw_days = payload.get("days")
        if not isinstance(raw_days, list):
            raise QWeatherError("逐日天气预报响应格式异常。")
        items: list[WeatherDaily] = []
        for entry in raw_days:
            if not isinstance(entry, dict):
                continue
            daytime = _as_dict(entry.get("daytime"))
            nighttime = _as_dict(entry.get("nighttime"))
            astro = _as_dict(entry.get("astro"))
            day_condition = _as_dict(daytime.get("condition"))
            night_condition = _as_dict(nighttime.get("condition"))
            day_wind = _as_dict(daytime.get("wind"))
            night_wind = _as_dict(nighttime.get("wind"))
            day_precip = _as_dict(_as_dict(daytime.get("precipitation")).get("amount"))
            temp_max = _as_dict(entry.get("temperatureMax")) or _as_dict(
                daytime.get("temperatureMax")
            )
            temp_min = _as_dict(entry.get("temperatureMin")) or _as_dict(
                daytime.get("temperatureMin")
            )
            items.append(
                WeatherDaily(
                    fx_date=_fmt_local_date(entry.get("forecastStartTime"), tz_name),
                    temp_max=_fmt_num(temp_max.get("value")),
                    temp_min=_fmt_num(temp_min.get("value")),
                    icon_day=str(day_condition.get("code") or "").strip(),
                    text_day=str(day_condition.get("text") or "").strip(),
                    icon_night=str(night_condition.get("code") or "").strip(),
                    text_night=str(night_condition.get("text") or "").strip(),
                    wind_dir_day=_wind_dir(day_wind),
                    wind_scale_day=_wind_scale(day_wind),
                    wind_dir_night=_wind_dir(night_wind),
                    wind_scale_night=_wind_scale(night_wind),
                    humidity=_fmt_percent(daytime.get("humidity")),
                    precip=_fmt_num(day_precip.get("value")),
                    # v1 每日预报不再返回能见度，留空由格式化层跳过。
                    vis="",
                    uv_index=_fmt_num(entry.get("uvIndexMax"), 0),
                    sunrise=_fmt_local_hm(astro.get("sunrise"), tz_name),
                    sunset=_fmt_local_hm(astro.get("sunset"), tz_name),
                )
            )
        return items

    async def get_alerts(
        self,
        location: LocationInfo,
        *,
        mode: str = "v1",
        use_cache: bool = True,
    ) -> list[WeatherAlert]:
        """获取官方天气预警（Weather Alert v1）。

        ``mode`` 仅为兼容旧配置保留：旧版 ``/v7/warning/now`` 已于 2026-10-01 停服，
        无论传入何种模式都只会调用 v1 接口。
        """
        cache_key = location.id or f"{location.lat},{location.lon}"
        now_ts = time.monotonic()
        if use_cache and self.cache_ttl_seconds > 0:
            cached = self._alert_cache.get(cache_key)
            if cached and cached[0] > now_ts:
                return list(cached[1])

        data = await self._request_json(
            self.weather_host,
            self._coords_path(WEATHER_ALERT_PATH, location),
            params={"localTime": "true", "lang": DEFAULT_LANG},
        )
        alerts = self._parse_alerts(data)

        if self.cache_ttl_seconds > 0:
            self._alert_cache[cache_key] = (
                now_ts + self.cache_ttl_seconds,
                list(alerts),
            )
        return alerts

    @classmethod
    def _parse_alerts(cls, payload: dict[str, Any]) -> list[WeatherAlert]:
        raw_alerts = payload.get("alerts")
        if not isinstance(raw_alerts, list):
            return []
        alerts: list[WeatherAlert] = []
        seen_ids: set[str] = set()
        for entry in raw_alerts:
            if not isinstance(entry, dict):
                continue
            message_type = _as_dict(entry.get("messageType"))
            # cancel 表示“取消此前预警”，不属于需要展示/推送的生效预警。
            if str(message_type.get("code") or "").strip().lower() == "cancel":
                continue
            event_type_obj = _as_dict(entry.get("eventType"))
            color_obj = _as_dict(entry.get("color"))
            alert_id = str(entry.get("id") or "").strip()
            if alert_id:
                if alert_id in seen_ids:
                    continue
                seen_ids.add(alert_id)
            alerts.append(
                WeatherAlert(
                    alert_id=alert_id,
                    title=str(entry.get("headline") or "").strip(),
                    sender=str(entry.get("senderName") or "").strip(),
                    event_type=str(event_type_obj.get("name") or "").strip(),
                    severity=str(entry.get("severity") or "").strip(),
                    color=str(color_obj.get("code") or "").strip(),
                    issued_time=str(entry.get("issuedTime") or "").strip(),
                    effective_time=str(entry.get("effectiveTime") or "").strip(),
                    expire_time=str(entry.get("expireTime") or "").strip(),
                    description=str(entry.get("description") or "").strip(),
                    instruction=str(entry.get("instruction") or "").strip(),
                )
            )
        return alerts

    async def fetch_weather_report(
        self,
        province: str = "",
        city: str = "",
        *,
        alert_mode: str = "v1",
        include_alerts: bool = True,
    ) -> WeatherReport:
        """获取指定地区的完整天气报告（位置解析 + 实时 + 3日预报 + 预警）。"""
        import asyncio

        location = await self.lookup_city(province, city)
        now_task = self.get_weather_now(location)
        daily_task = self.get_weather_3d(location)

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

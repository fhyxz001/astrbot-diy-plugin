"""高德天气数据结构定义。"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class LocationInfo:
    """高德行政区/地理编码返回的地区信息。"""

    id: str
    name: str
    adm1: str = ""
    adm2: str = ""
    country: str = ""
    lat: str = ""
    lon: str = ""
    tz: str = ""

    @property
    def display_name(self) -> str:
        """拼接易读的省市区名称，自动去重直辖市重复项。"""
        parts: list[str] = []
        for part in (self.adm1, self.adm2, self.name):
            cleaned = (part or "").strip()
            if cleaned and cleaned not in parts:
                parts.append(cleaned)
        return " ".join(parts) or self.id


@dataclass(frozen=True)
class WeatherNow:
    """实时天气数据（高德 lives 字段）。"""

    obs_time: str
    text: str
    temp: str
    feels_like: str = ""
    icon: str = ""
    wind_dir: str = ""
    wind_scale: str = ""
    wind_speed: str = ""
    humidity: str = ""
    precip: str = ""
    vis: str = ""
    cloud: str = ""


@dataclass(frozen=True)
class WeatherDaily:
    """单日天气预报数据（高德 casts 字段）。"""

    fx_date: str
    temp_max: str
    temp_min: str
    text_day: str
    text_night: str
    icon_day: str = ""
    icon_night: str = ""
    wind_dir_day: str = ""
    wind_scale_day: str = ""
    wind_dir_night: str = ""
    wind_scale_night: str = ""
    humidity: str = ""
    precip: str = ""
    vis: str = ""
    uv_index: str = ""
    sunrise: str = ""
    sunset: str = ""


@dataclass(frozen=True)
class WeatherReport:
    """某地区的完整天气汇总。"""

    location: LocationInfo
    now: WeatherNow | None
    daily: list[WeatherDaily] = field(default_factory=list)


@dataclass(frozen=True)
class PushTarget:
    """主动私聊推送目标。"""

    key: str
    province: str
    city: str
    bind_umo: str
    source: str = "default"

    @property
    def region_label(self) -> str:
        parts = [p for p in (self.province.strip(), self.city.strip()) if p]
        return " ".join(parts) or "未配置地区"

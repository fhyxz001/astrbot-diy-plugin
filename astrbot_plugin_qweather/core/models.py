"""和风天气数据结构定义。"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class LocationInfo:
    """和风天气城市/地区信息。"""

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
    """实时天气数据。"""

    obs_time: str
    temp: str
    feels_like: str
    icon: str
    text: str
    wind_dir: str
    wind_scale: str
    wind_speed: str
    humidity: str
    precip: str
    vis: str
    cloud: str = ""


@dataclass(frozen=True)
class WeatherDaily:
    """单日天气预报数据。"""

    fx_date: str
    temp_max: str
    temp_min: str
    icon_day: str
    text_day: str
    icon_night: str
    text_night: str
    wind_dir_day: str
    wind_scale_day: str
    wind_dir_night: str
    wind_scale_night: str
    humidity: str
    precip: str
    vis: str
    uv_index: str = ""
    sunrise: str = ""
    sunset: str = ""


@dataclass(frozen=True)
class WeatherAlert:
    """官方气象灾害预警信息。"""

    alert_id: str
    title: str
    sender: str = ""
    event_type: str = ""
    severity: str = ""
    color: str = ""
    issued_time: str = ""
    effective_time: str = ""
    expire_time: str = ""
    description: str = ""
    instruction: str = ""

    @property
    def dedup_key(self) -> str:
        """用于预警去重的稳定标识。"""
        base = self.alert_id.strip()
        if base:
            return base
        title_part = self.title.strip() or self.event_type.strip() or "alert"
        eff = (self.effective_time or self.issued_time)[:10].strip()
        return f"{title_part}:{self.color.lower()}:{eff}"

    @property
    def dedup_keys(self) -> tuple[str, ...]:
        """返回用于严格去重的多个标识（ID + 内容指纹），防止同一预警改时间或跨接口重复推送。"""
        keys: list[str] = []
        primary = self.dedup_key
        if primary:
            keys.append(primary)
        eff_day = (self.effective_time or self.issued_time)[:10].strip()
        fingerprint = "|".join(
            [
                (self.title or "").strip(),
                (self.event_type or "").strip(),
                (self.color or "").strip().lower(),
                (self.severity or "").strip().lower(),
                eff_day,
            ]
        )
        if fingerprint.strip("|") and fingerprint not in keys:
            keys.append(f"fp:{fingerprint}")
        return tuple(keys)


@dataclass(frozen=True)
class WeatherReport:
    """某地区的完整天气与预警汇总。"""

    location: LocationInfo
    now: WeatherNow | None
    daily: list[WeatherDaily] = field(default_factory=list)
    alerts: list[WeatherAlert] = field(default_factory=list)
    alert_error: str = ""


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

"""配置解析、地区解析与时间工具函数。"""

from __future__ import annotations

import re
from datetime import timedelta, timezone, tzinfo
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

# 高德 Web 服务固定域名（可被配置覆盖，便于自建代理）。
DEFAULT_AMAP_HOST = "restapi.amap.com"

# 常见省级行政区前缀，用于拆分如“广东省深圳市”“浙江杭州”“北京市朝阳区”等连写输入。
PROVINCE_PREFIXES: tuple[str, ...] = (
    "内蒙古自治区",
    "黑龙江省",
    "新疆维吾尔自治区",
    "广西壮族自治区",
    "宁夏回族自治区",
    "西藏自治区",
    "香港特别行政区",
    "澳门特别行政区",
    "北京市",
    "天津市",
    "上海市",
    "重庆市",
    "河北省",
    "山西省",
    "辽宁省",
    "吉林省",
    "江苏省",
    "浙江省",
    "安徽省",
    "福建省",
    "江西省",
    "山东省",
    "河南省",
    "湖北省",
    "湖南省",
    "广东省",
    "海南省",
    "四川省",
    "贵州省",
    "云南省",
    "陕西省",
    "甘肃省",
    "青海省",
    "台湾省",
    "内蒙古",
    "黑龙江",
    "北京",
    "天津",
    "上海",
    "重庆",
    "河北",
    "山西",
    "辽宁",
    "吉林",
    "江苏",
    "浙江",
    "安徽",
    "福建",
    "江西",
    "山东",
    "河南",
    "湖北",
    "湖南",
    "广东",
    "广西",
    "海南",
    "四川",
    "贵州",
    "云南",
    "西藏",
    "陕西",
    "甘肃",
    "青海",
    "宁夏",
    "新疆",
    "台湾",
    "香港",
    "澳门",
)

_UTC8_TIMEZONES = {
    "asia/shanghai",
    "asia/chongqing",
    "asia/harbin",
    "asia/urumqi",
    "asia/hong_kong",
    "asia/taipei",
    "asia/macau",
    "prc",
}


def as_text(value: Any) -> str:
    """整理文本并折叠多余空白。"""
    if value is None:
        return ""
    return " ".join(str(value).split()).strip()


def as_bool(value: Any, default: bool) -> bool:
    """宽松解析布尔配置。"""
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "on", "是", "开", "启用"}:
        return True
    if text in {"0", "false", "no", "off", "否", "关", "禁用", ""}:
        return False
    return default


def as_int(value: Any, default: int, minimum: int, maximum: int) -> int:
    """解析整数配置并钳位到合法范围。"""
    if isinstance(value, bool):
        return default
    try:
        num = int(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return max(minimum, min(maximum, num))


def parse_keywords(value: Any, default: tuple[str, ...]) -> tuple[str, ...]:
    """解析关键词列表，兼容 list 与逗号/换行分隔的字符串。"""
    if value is None:
        return default
    if isinstance(value, str):
        candidates = value.replace("，", ",").replace(",", "\n").splitlines()
    elif isinstance(value, (list, tuple, set)):
        candidates = [str(item) for item in value]
    else:
        return default
    cleaned = tuple(item.strip() for item in candidates if item.strip())
    return cleaned


def normalize_wind_dir(raw: Any) -> str:
    """把高德返回的风向（如“南”“东南”“无持续风向”）格式化为中文风向。"""
    text = as_text(raw)
    if not text:
        return ""
    # 高德个别城市会用风力值占位（如“≤3”），此时不展示风向。
    if any(ch.isdigit() for ch in text):
        return ""
    if text in {"无持续风向", "无风", "微风", "静风"}:
        return text
    if text.endswith("风"):
        return text
    if text in {
        "东",
        "南",
        "西",
        "北",
        "东南",
        "东北",
        "西南",
        "西北",
        "东偏南",
        "东偏北",
        "南偏东",
        "南偏西",
        "西偏南",
        "西偏北",
        "北偏东",
        "北偏西",
    }:
        return f"{text}风"
    return text


def is_valid_umo(umo: str) -> bool:
    """校验 AstrBot UMO 格式：平台ID:消息类型:会话ID。"""
    parts = (umo or "").strip().split(":", 2)
    return len(parts) == 3 and all(part.strip() for part in parts)


def parse_push_time(raw: str, default: tuple[int, int] = (7, 0)) -> tuple[int, int]:
    """解析 HH:MM 格式时间，非法值回退默认值。"""
    text = (raw or "").strip().replace("：", ":")
    match = re.fullmatch(r"(\d{1,2}):(\d{1,2})", text)
    if not match:
        return default
    hour, minute = int(match.group(1)), int(match.group(2))
    if 0 <= hour <= 23 and 0 <= minute <= 59:
        return hour, minute
    return default


def is_valid_push_time(raw: str) -> bool:
    """判断配置时间是否为有效的 24 小时制 HH:MM。"""
    text = (raw or "").strip().replace("：", ":")
    match = re.fullmatch(r"(\d{1,2}):(\d{1,2})", text)
    if not match:
        return False
    hour, minute = int(match.group(1)), int(match.group(2))
    return 0 <= hour <= 23 and 0 <= minute <= 59


def is_time_in_window(
    current_minutes: int,
    start_hm: tuple[int, int],
    end_hm: tuple[int, int],
) -> bool:
    """判断当前分钟数是否落在半开区间 [start, end) 内（支持跨午夜区间）。"""
    start_min = start_hm[0] * 60 + start_hm[1]
    end_min = end_hm[0] * 60 + end_hm[1]
    if start_min == end_min:
        return False
    if start_min < end_min:
        return start_min <= current_minutes < end_min
    return current_minutes >= start_min or current_minutes < end_min


def resolve_timezone(tz_name: str) -> tzinfo:
    """解析 IANA 时区名称，Windows 缺少 tzdata 时对国内时区回退 UTC+8。"""
    cleaned = (tz_name or "").strip() or "Asia/Shanghai"
    try:
        return ZoneInfo(cleaned)
    except (ZoneInfoNotFoundError, KeyError, ValueError):
        if cleaned.lower() in _UTC8_TIMEZONES:
            return timezone(timedelta(hours=8), name="Asia/Shanghai")
        return timezone(timedelta(hours=8), name="UTC+8")


def parse_region_query(
    query: str,
    default_province: str = "",
    default_city: str = "",
) -> tuple[str, str]:
    """解析用户输入的地区字符串为 (省/上级行政区, 城市/区县)。

    规则：
    - 空字符串：使用配置的默认 (default_province, default_city)；
    - 包含空格或斜杠/逗号（如“广东省 深圳市”“北京 朝阳”）：前段为省，后段为市；
    - 单个连写字符串（如“广东省深圳市”“浙江杭州”“北京市朝阳区”）：按常见省级前缀拆分；
    - 仅城市名（如“深圳”“朝阳区”）：返回 ("", city)。
    """
    cleaned = " ".join(
        re.split(r"[\s,/，、]+", (query or "").strip())
    ).strip()
    if not cleaned:
        return (default_province or "").strip(), (default_city or "").strip()

    tokens = cleaned.split(" ")
    if len(tokens) >= 2:
        province = tokens[0].strip()
        city = " ".join(tokens[1:]).strip()
        return province, city

    single = tokens[0]
    for prefix in PROVINCE_PREFIXES:
        if single.startswith(prefix) and len(single) > len(prefix):
            remainder = single[len(prefix) :].strip()
            if remainder:
                return prefix, remainder
    return "", single


def max_wind_scale(scale_text: str) -> int:
    """从风力文本（如 '3-4'、'5级'、'1-3'）中提取最大风力等级。"""
    numbers = re.findall(r"\d+", str(scale_text or ""))
    if not numbers:
        return 0
    return max(int(item) for item in numbers)


def extract_command_arg(message_str: str, commands: tuple[str, ...]) -> str:
    """从消息文本中剥离指令前缀，返回剩余参数。"""
    text = (message_str or "").strip()
    if not text:
        return ""

    stripped = text.lstrip("/!！.。")
    lowered = stripped.lower()
    for cmd in sorted(commands, key=len, reverse=True):
        cmd_lower = cmd.lower()
        if lowered == cmd_lower:
            return ""
        if lowered.startswith(cmd_lower):
            rest = stripped[len(cmd) :]
            if not rest or rest[0].isspace():
                return rest.strip()
    return text

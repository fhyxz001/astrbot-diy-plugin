"""通勤天气判定与消息格式化。"""

from __future__ import annotations

from dataclasses import dataclass, field

from .models import LocationInfo, WeatherAlert, WeatherDaily, WeatherReport
from .utils import max_wind_scale

DEFAULT_COMMUTE_KEYWORDS: tuple[str, ...] = (
    "雨",
    "雪",
    "雹",
    "雾",
    "霾",
    "沙",
    "尘",
    "雷",
    "暴风",
    "台风",
    "飓风",
    "龙卷",
    "冰粒",
    "冻",
)

_SEVERITY_LABELS: dict[str, str] = {
    "extreme": "极端",
    "severe": "严重",
    "moderate": "较重",
    "minor": "一般",
    "unknown": "未知",
}

_COLOR_LABELS: dict[str, str] = {
    "red": "红色",
    "orange": "橙色",
    "yellow": "黄色",
    "blue": "蓝色",
    "white": "白色",
}


@dataclass(frozen=True)
class CommuteAssessment:
    """每日通勤天气评估结果。"""

    should_push: bool
    reasons: list[str] = field(default_factory=list)
    summary_tip: str = ""


def _matches_adverse_weather(
    text: str, icon_code: str, keywords: tuple[str, ...]
) -> bool:
    """判断天气现象文本或图标码是否属于影响通勤的天气。"""
    cleaned_text = (text or "").strip()
    if cleaned_text and keywords:
        if any(kw in cleaned_text for kw in keywords):
            return True
    # 仅在缺少可读天气文本时回退和风图标码区间（300-499 雨雪、500-515 雾霾沙尘）。
    if not cleaned_text and icon_code.isdigit():
        code = int(icon_code)
        if 300 <= code <= 515:
            return True
    return False


def _build_commute_tip(
    reasons: list[str], *, has_adverse: bool
) -> str:
    """根据影响通勤的原因生成简短实用的出行建议。"""
    if not has_adverse:
        return "今日天气平稳，祝出行通勤顺利。"

    joined = " ".join(reasons)
    tips: list[str] = []
    if any(k in joined for k in ("雹", "雷", "台风", "飓风", "龙卷", "暴风")):
        tips.append("存在强对流或极端天气，请尽量避开积水与广告牌等危险区域")
    if any(k in joined for k in ("雨", "冻")):
        tips.append("出门请携带雨具，注意路面湿滑并预留通勤时间")
    if any(k in joined for k in ("雪", "冰")):
        tips.append("注意防寒保暖与路面结冰，步行或驾车请减速慢行")
    if any(k in joined for k in ("雾", "霾", "沙", "尘")):
        tips.append("能见度或空气质量可能下降，请注意交通安全并做好防护")
    if "风力" in joined:
        tips.append("风力较大，注意防风并留意高空坠物")
    if "预警" in joined:
        tips.append("请留意最新气象预警信息并关注交通动态")

    if not tips:
        return "今日天气可能影响通勤，请注意出行安全并适当预留时间。"
    return "；".join(dict.fromkeys(tips)) + "。"


def assess_commute_weather(
    report: WeatherReport,
    *,
    filter_enabled: bool = True,
    keywords: tuple[str, ...] = DEFAULT_COMMUTE_KEYWORDS,
    wind_threshold: int = 6,
) -> CommuteAssessment:
    """评估今日天气是否需要主动私聊提醒。

    当 ``filter_enabled`` 为 True 时：
    - 仅晴天、阴天、多云等平稳天气不触发推送；
    - 当实况、今日白天/夜间预报命中雨/雪/雹/雾等关键词，或风力达到阈值，
      或存在生效中的气象预警时，才判定为需要推送。
    """
    reasons: list[str] = []
    today: WeatherDaily | None = report.daily[0] if report.daily else None

    if report.now and _matches_adverse_weather(
        report.now.text, report.now.icon, keywords
    ):
        reasons.append(f"当前实况 {report.now.text}")

    if today is not None:
        if _matches_adverse_weather(today.text_day, today.icon_day, keywords):
            reasons.append(f"今日白天 {today.text_day}")
        if _matches_adverse_weather(
            today.text_night, today.icon_night, keywords
        ):
            reasons.append(f"今日夜间 {today.text_night}")

    if wind_threshold > 0:
        wind_candidates: list[int] = []
        if report.now:
            wind_candidates.append(max_wind_scale(report.now.wind_scale))
        if today is not None:
            wind_candidates.append(max_wind_scale(today.wind_scale_day))
            wind_candidates.append(max_wind_scale(today.wind_scale_night))
        peak_wind = max(wind_candidates, default=0)
        if peak_wind >= wind_threshold:
            reasons.append(f"风力较大（最高 {peak_wind} 级）")

    if report.alerts:
        alert_names = "、".join(
            a.event_type or a.title for a in report.alerts[:2] if (a.event_type or a.title)
        )
        suffix = f"：{alert_names}" if alert_names else ""
        reasons.append(f"生效气象预警 {len(report.alerts)} 条{suffix}")

    has_adverse = bool(reasons)
    should_push = True if not filter_enabled else has_adverse
    tip = _build_commute_tip(reasons, has_adverse=has_adverse)
    return CommuteAssessment(
        should_push=should_push,
        reasons=reasons,
        summary_tip=tip,
    )


def _format_metrics(parts: list[str]) -> str:
    """拼接非空的指标片段，避免 v1 接口缺少字段时出现 “km/级” 等残句。"""
    return " | ".join(part for part in parts if part)


def _format_wind(direction: str, scale: str) -> str:
    direction = (direction or "").strip()
    scale = (scale or "").strip()
    if direction and scale:
        return f"{direction} {scale}级"
    return direction or (f"{scale}级" if scale else "")


def _format_alert_badge(alert: WeatherAlert) -> str:
    color = _COLOR_LABELS.get(alert.color.lower(), alert.color)
    severity = _SEVERITY_LABELS.get(alert.severity.lower(), alert.severity)
    tags = [part for part in (color, severity) if part]
    return f"[{' / '.join(tags)}] " if tags else ""


def _format_day_weather(day: WeatherDaily) -> str:
    if day.text_day == day.text_night or not day.text_night:
        weather_desc = day.text_day or day.text_night or "未知"
    else:
        weather_desc = f"{day.text_day}转{day.text_night}"
    temps = (
        f"{day.temp_min}~{day.temp_max}°C"
        if day.temp_min and day.temp_max
        else ""
    )
    details = [
        part
        for part in (temps, _format_wind(day.wind_dir_day, day.wind_scale_day))
        if part
    ]
    suffix = f"，{'，'.join(details)}" if details else ""
    return f"• {day.fx_date}：{weather_desc}{suffix}"


def format_weather_query(report: WeatherReport) -> str:
    """格式化手动查询的天气详情文本。"""
    lines: list[str] = [f"🌤️ {report.location.display_name} 天气"]

    if report.now is not None:
        now = report.now
        lines.append(
            f"当前实况：{now.text} {now.temp}°C（体感 {now.feels_like}°C）"
        )
        wind = _format_wind(now.wind_dir, now.wind_scale)
        metrics = [
            f"风向风力：{wind}" if wind else "",
            f"湿度：{now.humidity}%" if now.humidity else "",
            f"能见度：{now.vis}km" if now.vis else "",
        ]
        metrics_line = _format_metrics(metrics)
        if metrics_line:
            lines.append(metrics_line)
        if now.obs_time:
            lines.append(f"观测时间：{now.obs_time}")

    if report.daily:
        lines.append("")
        lines.append("📅 未来 3 天预报：")
        for day in report.daily[:3]:
            lines.append(_format_day_weather(day))

    if report.alerts:
        lines.append("")
        lines.append(f"⚠️ 当前生效预警（{len(report.alerts)} 条）：")
        for alert in report.alerts[:5]:
            badge = _format_alert_badge(alert)
            title = alert.title or alert.event_type or "气象预警"
            lines.append(f"• {badge}{title}")
            if alert.description:
                desc = alert.description.strip()
                if len(desc) > 140:
                    desc = desc[:137].rstrip() + "..."
                lines.append(f"  {desc}")
    elif report.alert_error:
        lines.append("")
        lines.append(f"ℹ️ 预警查询暂不可用：{report.alert_error}")

    return "\n".join(lines)


def format_alerts_message(
    location: LocationInfo,
    alerts: list[WeatherAlert],
    *,
    is_push: bool = False,
) -> str:
    """格式化天气预警查询或主动预警推送文案。"""
    if not alerts:
        return f"✅ {location.display_name} 当前没有生效中的气象预警。"

    header = (
        f"⚠️ {location.display_name} 气象预警提醒（{len(alerts)} 条）"
        if is_push
        else f"⚠️ {location.display_name} 当前气象预警（{len(alerts)} 条）"
    )
    lines: list[str] = [header]
    for idx, alert in enumerate(alerts[:5], start=1):
        badge = _format_alert_badge(alert)
        title = alert.title or alert.event_type or "气象预警"
        lines.append(f"\n{idx}. {badge}{title}")
        if alert.sender:
            lines.append(f"发布机构：{alert.sender}")
        if alert.issued_time:
            lines.append(f"发布时间：{alert.issued_time}")
        if alert.expire_time:
            lines.append(f"预计结束：{alert.expire_time}")
        if alert.description:
            lines.append(f"预警详情：{alert.description.strip()}")
        if alert.instruction:
            lines.append(f"防御指引：{alert.instruction.strip()}")

    if len(alerts) > 5:
        lines.append(f"\n（其余 {len(alerts) - 5} 条预警未展开）")

    return "\n".join(lines)


def format_daily_commute_push(
    report: WeatherReport, assessment: CommuteAssessment
) -> str:
    """格式化早间定时通勤天气私聊提醒文案。"""
    today: WeatherDaily | None = report.daily[0] if report.daily else None
    title_prefix = "☔ 今日通勤天气提醒" if assessment.reasons else "🌤️ 今日天气早报"
    lines: list[str] = [f"{title_prefix}｜{report.location.display_name}"]

    if assessment.reasons:
        lines.append(f"提醒原因：{'、'.join(assessment.reasons)}")

    if today is not None:
        if today.text_day == today.text_night or not today.text_night:
            cond = today.text_day or today.text_night or "未知"
        else:
            cond = f"{today.text_day}转{today.text_night}"
        temps = (
            f"，气温 {today.temp_min}~{today.temp_max}°C"
            if today.temp_min and today.temp_max
            else ""
        )
        lines.append(f"今日预报：{cond}{temps}")
        wind = _format_wind(today.wind_dir_day, today.wind_scale_day)
        metrics = [
            f"风力湿度：{wind}" if wind else "",
            f"湿度 {today.humidity}%" if today.humidity else "",
            f"降水量 {today.precip}mm" if today.precip else "",
            f"能见度 {today.vis}km" if today.vis else "",
        ]
        metrics_line = _format_metrics(metrics)
        if metrics_line:
            lines.append(metrics_line)

    if report.now is not None:
        now = report.now
        wind = _format_wind(now.wind_dir, now.wind_scale)
        extra = f"，{wind}" if wind else ""
        lines.append(
            f"当前实况：{now.text} {now.temp}°C（体感 {now.feels_like}°C{extra}）"
        )

    if report.alerts:
        lines.append("")
        lines.append(f"⚠️ 生效预警（{len(report.alerts)} 条）：")
        for alert in report.alerts[:3]:
            badge = _format_alert_badge(alert)
            lines.append(f"• {badge}{alert.title or alert.event_type}")

    if assessment.summary_tip:
        lines.append("")
        lines.append(f"💡 出行建议：{assessment.summary_tip}")

    return "\n".join(lines)


def format_evening_next_day_push(
    location: LocationInfo,
    target_day: WeatherDaily,
    assessment: CommuteAssessment,
) -> str:
    """格式化晚间次日通勤恶劣天气提前预警文案。"""
    if target_day.text_day == target_day.text_night or not target_day.text_night:
        cond = target_day.text_day or target_day.text_night or "未知"
    else:
        cond = f"{target_day.text_day}转{target_day.text_night}"

    # 把评估原因中的“今日”替换为“明日”，语义更贴合晚间提前预警。
    reasons = [
        r.replace("今日", "明日") for r in assessment.reasons
    ]
    lines: list[str] = [
        f"🌙 明日通勤天气提前预警｜{location.display_name}",
        f"预警日期：{target_day.fx_date}（明天）",
    ]
    if reasons:
        lines.append(f"关注原因：{'、'.join(reasons)}")
    temps = (
        f"，气温 {target_day.temp_min}~{target_day.temp_max}°C"
        if target_day.temp_min and target_day.temp_max
        else ""
    )
    lines.append(f"明日预报：{cond}{temps}")
    wind = _format_wind(target_day.wind_dir_day, target_day.wind_scale_day)
    metrics = [
        f"风力湿度：{wind}" if wind else "",
        f"湿度 {target_day.humidity}%" if target_day.humidity else "",
        f"降水量 {target_day.precip}mm" if target_day.precip else "",
        f"能见度 {target_day.vis}km" if target_day.vis else "",
    ]
    metrics_line = _format_metrics(metrics)
    if metrics_line:
        lines.append(metrics_line)
    if assessment.summary_tip:
        lines.append("")
        lines.append(f"💡 提前准备：{assessment.summary_tip}")

    return "\n".join(lines)

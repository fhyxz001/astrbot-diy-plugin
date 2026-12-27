"""天气文案 AI 润色（结合 AstrBot 当前人格）。

调用 AstrBot v4.5.7+ 推荐的插件侧 LLM 接口 ``context.llm_generate``：
- 人格提示词由本模块显式解析并拼入 ``system_prompt``；
- 不创建对话、不写入用户聊天历史、不污染正常聊天上下文；
- 模型缺失、超时、人格读取失败或事实校验不通过时抛出
  ``WeatherPolishError``，由调用方回退为原始模板文案。
"""

from __future__ import annotations

import asyncio
import re
from typing import Any

DEFAULT_TIMEOUT_SECONDS = 30

#: 润色场景 -> 附加要求说明（均要求多行分段输出，便于聊天窗口阅读）。
SCENE_REQUIREMENTS: dict[str, str] = {
    "query": (
        "场景：用户手动查询天气后收到的回复。请将原文改写为多行分段的天气播报：\n"
        "- 第 1 行：称呼 + 地点 + 当前实况（天气、气温、风力）；\n"
        "- 随后每个预报日单独一行（如“12月10日：多云转晴，-5~5°C”）；\n"
        "- 最后一行：一句贴合人格的建议。\n"
        "整体不超过 200 字。"
    ),
    "daily": (
        "场景：早晨定时主动私聊发送的通勤天气提醒。请将原文改写为多行分段的"
        "早间提醒：\n"
        "- 第 1 行：称呼 + 地点 + 今日天气概况；\n"
        "- 第 2 行：关键数值要点（气温区间、风力、湿度等）；\n"
        "- 最后一行：贴合人格的出行建议。\n"
        "整体不超过 160 字。"
    ),
    "evening": (
        "场景：晚间定时主动私聊发送的次日通勤天气提前提醒。请将原文改写为"
        "多行分段的睡前提醒，明确提及是明天的天气：\n"
        "- 第 1 行：称呼 + 地点 + 明日天气概况；\n"
        "- 第 2 行：关键数值要点（气温区间、风力等）与关注原因；\n"
        "- 最后一行：贴合人格的提前准备建议。\n"
        "整体不超过 160 字。"
    ),
}

_COMMON_CONSTRAINTS = (
    "硬性要求：\n"
    "1. 输出必须是多行纯文本（至少 3 行），一个信息点一行，每行不超过约 25 "
    "个字；行首可用 emoji 或简洁符号点缀，但禁止 markdown 标题、加粗、列表"
    "序号和代码块；\n"
    "2. 严格保留原文中全部天气数据数值（气温、体感温度、风力级数、湿度、"
    "降水量、能见度、日期等），不得更改或遗漏关键数值；\n"
    "3. 不得编造或新增原文没有的天气事实，不得省略天气现象（如雨、雪、雾）；\n"
    "4. 语气、称呼与口头禅符合人格设定，但不要在结尾询问或等待用户回复；\n"
    "5. 直接输出润色后的正文，不要解释，不要用引号包裹整段文字。"
)


class WeatherPolishError(Exception):
    """AI 润色失败（模型不可用、超时、输出无效或事实校验不通过）。"""


def _scene_label(scene: str) -> str:
    return SCENE_REQUIREMENTS.get(scene, SCENE_REQUIREMENTS["query"])


def build_polish_system_prompt(
    persona_prompt: str, persona_name: str, scene: str = "query"
) -> str:
    """将人格提示词与润色任务约束组合成 system prompt。"""
    if persona_prompt:
        header = (
            f"【人格设定：{persona_name}】"
            if persona_name
            else "【人格设定】"
        )
        persona_section = f"{header}\n{persona_prompt}"
    else:
        persona_section = (
            "【人格设定】\n你是天气播报助手，语气自然、友好、简洁。"
        )
    return (
        f"{persona_section}\n\n"
        f"【任务】\n{_scene_label(scene)}\n{_COMMON_CONSTRAINTS}"
    )


async def resolve_persona(
    context: Any, umo: str, persona_id: str = ""
) -> tuple[str, str]:
    """解析人格提示词：显式配置 > 当前对话人格 > 默认人格。

    返回 ``(prompt, name)``；无法解析时返回 ``("", "")``。
    """
    manager = getattr(context, "persona_manager", None)
    if manager is None:
        return "", ""

    persona: Any = None
    get_by_id = getattr(manager, "get_persona_v3_by_id", None)

    if persona_id and callable(get_by_id):
        try:
            persona = get_by_id(persona_id)
        except Exception:  # noqa: BLE001 - 指定人格读取失败时继续回退
            persona = None

    conversation_manager = getattr(context, "conversation_manager", None)
    if persona is None and conversation_manager is not None and callable(get_by_id):
        try:
            conversation_id = (
                await conversation_manager.get_curr_conversation_id(umo)
            )
            if conversation_id:
                conversation = await conversation_manager.get_conversation(
                    umo, conversation_id
                )
                conv_persona_id = (
                    getattr(conversation, "persona_id", None)
                    if conversation
                    else None
                )
                if conv_persona_id and conv_persona_id != "[%None]":
                    persona = get_by_id(conv_persona_id)
        except Exception:  # noqa: BLE001 - 对话人格查询失败不阻断润色
            persona = None

    if persona is None:
        get_default = getattr(manager, "get_default_persona_v3", None)
        if callable(get_default):
            try:
                persona = await get_default(umo)
            except Exception:  # noqa: BLE001 - 默认人格读取失败仍可润色
                persona = None

    if not persona:
        return "", ""

    prompt = str(persona.get("prompt") or "").strip()
    name = str(persona.get("name") or "").strip()
    return prompt, name


async def _resolve_provider_id(context: Any, umo: str, provider_id: str) -> str:
    """解析润色使用的聊天模型 ID：显式配置 > 目标会话当前模型。"""
    if provider_id:
        return provider_id
    getter = getattr(context, "get_current_chat_provider_id", None)
    if not callable(getter):
        return ""
    try:
        return str(await getter(umo=umo) or "")
    except TypeError:
        try:
            return str(await getter(umo) or "")
        except Exception:  # noqa: BLE001
            return ""
    except Exception:  # noqa: BLE001 - 模型解析失败由调用方回退
        return ""


_CRITICAL_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(-?\d+(?:\.\d+)?)(?:~(-?\d+(?:\.\d+)?))?°C"),
    re.compile(r"(\d+)\s*级"),
    re.compile(r"(\d+(?:\.\d+)?)\s*%"),
    re.compile(r"(\d+(?:\.\d+)?)\s*mm"),
    re.compile(r"(\d+(?:\.\d+)?)\s*km"),
)


def _extract_critical_values(text: str) -> list[float]:
    """提取必须保留的关键数值（温度、风力、湿度、降水、能见度）。"""
    values: list[float] = []
    for pattern in _CRITICAL_PATTERNS:
        for match in pattern.finditer(text):
            for group in match.groups():
                if group:
                    values.append(abs(float(group)))
    return values


def verify_polished_text(base_text: str, polished: str) -> bool:
    """校验润色文本是否保留了原文全部关键数值。"""
    critical = _extract_critical_values(base_text)
    if not critical:
        return True
    tokens = {
        abs(float(tok))
        for tok in re.findall(r"\d+(?:\.\d+)?", polished)
    }
    return all(value in tokens for value in critical)


def verify_polished_layout(polished: str) -> bool:
    """校验润色文本为多行分段结构（避免单行长文本难以阅读）。"""
    lines = [line for line in polished.splitlines() if line.strip()]
    return len(lines) >= 2


def clean_ai_text(text: str) -> str:
    """清理模型偶尔附带的代码围栏与整段引号。"""
    cleaned = text.strip()
    if cleaned.startswith("```"):
        body = cleaned[3:]
        first_line, separator, rest = body.partition("\n")
        if separator and (
            not first_line.strip()
            or first_line.strip().lower()
            in {"text", "plain", "plaintext", "markdown", "md"}
        ):
            cleaned = rest.strip()
            if cleaned.endswith("```"):
                cleaned = cleaned[:-3].strip()
        elif cleaned.endswith("```"):
            cleaned = cleaned[3:-3].strip()

    quote_pairs = {'"': '"', "'": "'", "“": "”", "「": "」", "『": "』"}
    for opening, closing in quote_pairs.items():
        if (
            len(cleaned) >= 2
            and cleaned.startswith(opening)
            and cleaned.endswith(closing)
        ):
            cleaned = cleaned[1:-1].strip()
    return cleaned


async def polish_weather_text(
    context: Any,
    *,
    umo: str,
    base_text: str,
    provider_id: str = "",
    persona_id: str = "",
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    scene: str = "query",
) -> str:
    """结合人格润色天气文案；失败时抛出 ``WeatherPolishError``。

    Args:
        context: AstrBot 插件的 ``self.context``。
        umo: 目标会话 UMO（用于跟随该会话的模型与人格）。
        base_text: 原始模板文案（由 commute.py 格式化函数生成）。
        provider_id: 显式指定聊天模型 ID，留空跟随目标会话当前模型。
        persona_id: 显式指定人格 ID，留空按当前对话人格 > 默认人格解析。
        timeout: LLM 调用超时秒数。
        scene: 润色场景（query / daily / evening）。
    """
    if not base_text.strip():
        raise WeatherPolishError("原始文案为空，无需润色。")

    llm_generate = getattr(context, "llm_generate", None)
    if not callable(llm_generate):
        raise WeatherPolishError(
            "当前 AstrBot 版本缺少 llm_generate 接口（需 v4.5.7+）。"
        )

    resolved_provider = await _resolve_provider_id(context, umo, provider_id)
    if not resolved_provider:
        raise WeatherPolishError("未找到可用的聊天模型，请先在 WebUI 配置模型提供商。")

    persona_prompt, persona_name = await resolve_persona(context, umo, persona_id)
    system_prompt = build_polish_system_prompt(
        persona_prompt, persona_name, scene=scene
    )
    prompt = (
        "以下是待润色的天气文案（数据来自高德天气 API）：\n\n"
        f"{base_text}\n\n"
        "请现在输出润色后的最终文案正文。"
    )

    try:
        response = await asyncio.wait_for(
            llm_generate(
                chat_provider_id=resolved_provider,
                prompt=prompt,
                system_prompt=system_prompt,
            ),
            timeout=timeout,
        )
    except asyncio.TimeoutError as exc:
        raise WeatherPolishError(f"AI 润色超时（{timeout} 秒）。") from exc
    except WeatherPolishError:
        raise
    except Exception as exc:  # noqa: BLE001 - 上层统一回退
        raise WeatherPolishError(f"AI 润色调用失败：{exc}") from exc

    polished = clean_ai_text(str(getattr(response, "completion_text", "") or ""))
    if not polished:
        raise WeatherPolishError("AI 润色返回空文本。")

    if not verify_polished_text(base_text, polished):
        raise WeatherPolishError(
            "AI 润色丢失了原文关键数值，为保数据准确回退原始文案。"
        )
    if not verify_polished_layout(polished):
        raise WeatherPolishError(
            "AI 润色输出为单行长文本，为便于阅读回退多行原始文案。"
        )
    return polished

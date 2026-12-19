"""独立请求 AstrBot 的聊天 Provider，不使用人格、会话历史或工具。"""

from __future__ import annotations

import asyncio
import json
import re
import time
from collections import OrderedDict
from typing import Any

from .errors import ConfigError
from .prompt_templates import TAG_STRATEGIES, system_prompt


def _integer(value: Any, default: int, minimum: int, maximum: int) -> int:
    try:
        return max(minimum, min(maximum, int(value)))
    except (TypeError, ValueError, OverflowError):
        return default


def _clean(text: str, tags: bool) -> str:
    """清掉常见模型包装，拒收错误响应；逐个标签的验证留给标签处理器。"""
    if not isinstance(text, str) or len(text) > 32_000:
        raise ConfigError("AI 转换返回格式异常。")
    text = re.sub(r"^\s*<think>.*?</think>", "", text, flags=re.I | re.S).strip()
    if text.startswith("```") and text.endswith("```"):
        # 去掉任意语言标记（如 ```json）的围栏，只认换行后的正文，避免吞掉单行内容。
        text = re.sub(r"^```[^\r\n]*\r?\n", "", text[:-3]).strip()
    text = re.sub(r"^(?:positive prompt|prompt|tags?|正面提示词|提示词|标签)\s*[:：]\s*", "", text, flags=re.I)
    text = re.split(r"(?:^|[\n,，])\s*(?:negative(?: prompt)?|负面提示词)\s*[:：]", text, flags=re.I)[0].strip()
    if not text or len(text) > 4000 or re.search(
        r"^(?:error\b|api error\b|sorry\b|i (?:cannot|can't|am unable)\b|抱歉|对不起|无法完成|出错|请求失败|[{\[])|<\w+|```",
        text, re.I,
    ):
        raise ConfigError("AI 未返回可用的绘图提示词。")
    if tags:
        text = text.strip('"“”').replace("，", ",").strip()
        # 允许模型在逗号处折行，但不把说明段落拼进绘图请求。
        text = re.sub(r",\s*", ", ", text).strip(", ")
        if (not re.search(r"[a-z]", text, re.I)
                or re.search(r"[\n\r\u3400-\u9fff]|[.!?]\s*$|(?:^|, )here (?:is|are)\b", text, re.I)):
            raise ConfigError("AI 没有返回英文标签。")
    return text


class Converter:
    """每个插件实例一份短期转换缓存，不写入磁盘或对话。"""

    def __init__(self, context: Any, config: Any):
        self.context = context
        self.config = config
        self._cache: OrderedDict[tuple, tuple[float, str]] = OrderedDict()

    async def convert(
        self, umo: str, description: str, strategy: str, level: int,
        hints: str = "", cache_key: str = "",
    ) -> str:
        description = description.strip()
        if not description or len(description) > 4000:
            raise ConfigError("请提供 1～4000 字符的绘图描述。")
        level = _integer(level, 2, 0, 3)
        if level == 0:
            return description
        try:
            system = system_prompt(strategy, level, self.config)
        except KeyError as exc:
            raise ConfigError("未知的提示词转换策略。") from exc
        prompt = json.dumps({"description": description, "hints": hints}, ensure_ascii=False)
        tags = strategy in TAG_STRATEGIES
        try:
            return await self._request(umo, prompt, system, tags, cache_key)
        except ConfigError:
            if not tags:
                return description
            raise

    async def _request(
        self, umo: str, prompt: str, system: str, tags: bool, cache_key: str,
    ) -> str:
        cfg = self.config
        timeout = _integer(cfg.get("convert_timeout"), 30, 1, 180)
        retries = _integer(cfg.get("convert_retries"), 1, 0, 2)
        provider = str(cfg.get("converter_provider") or "").strip()
        generate = getattr(self.context, "llm_generate", None)
        if not callable(generate):
            raise ConfigError("当前 AstrBot 缺少 llm_generate 接口。")
        if not provider:
            try:
                provider = await asyncio.wait_for(
                    self.context.get_current_chat_provider_id(umo=umo), timeout=timeout,
                )
            except Exception:
                provider = None
            if not provider:
                raise ConfigError("未找到聊天模型，请配置转换模型或使用英文标签。")

        # system 包含策略、等级及自定义模板；prompt 包含角色词典提示。
        key = (umo, cache_key, provider, system, prompt)
        cache = str(cfg.get("convert_cache", True)).lower() not in {"false", "0", "off", "no"}
        if cache:
            hit = self._cache.get(key)
            if hit and hit[0] > time.monotonic():
                self._cache.move_to_end(key)
                return hit[1]
        else:
            self._cache.clear()

        for attempt in range(retries + 1):
            try:
                # 不传 contexts、tools、人格或其他聊天参数。
                response = await asyncio.wait_for(
                    generate(chat_provider_id=provider, prompt=prompt, system_prompt=system),
                    timeout=timeout,
                )
                content = response.completion_text
            except asyncio.TimeoutError:
                reason = "转换超时"
            except Exception:
                # 不向会话暴露上游请求地址、秘钥或响应体。
                reason = "聊天模型调用失败"
            else:
                try:
                    result = _clean(content, tags)
                except ConfigError as exc:
                    reason = str(exc).rstrip("。")
                else:
                    if cache:
                        self._cache[key] = (time.monotonic() + 1800, result)
                        self._cache.move_to_end(key)
                        if len(self._cache) > 128:
                            self._cache.popitem(last=False)
                    return result
            if attempt < retries:
                await asyncio.sleep(0.25 * (attempt + 1))
        raise ConfigError(f"提示词转换失败：{reason}。请重试或直接输入英文标签。")

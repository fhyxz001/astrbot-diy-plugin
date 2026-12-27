"""core.polisher 单元测试（无需 AstrBot 运行环境）。"""

from __future__ import annotations

import asyncio
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.polisher import (  # noqa: E402
    WeatherPolishError,
    build_polish_system_prompt,
    clean_ai_text,
    polish_weather_text,
    resolve_persona,
    verify_polished_text,
)


class PersonaResolutionTests(unittest.IsolatedAsyncioTestCase):
    async def test_priority_explicit_over_conversation_over_default(self) -> None:
        class Manager:
            def get_persona_v3_by_id(self, persona_id):
                return {"name": "显式人格", "prompt": "显式提示词"}

        class Conversation:
            persona_id = "conv-persona"

        class ConversationManager:
            async def get_curr_conversation_id(self, umo):
                return "cid"

            async def get_conversation(self, umo, cid):
                return Conversation()

        class DefaultManager(Manager):
            async def get_default_persona_v3(self, umo):
                return {"name": "默认人格", "prompt": "默认提示词"}

        class Context:
            persona_manager = DefaultManager()
            conversation_manager = ConversationManager()

        ctx = Context()

        # 1. 显式指定人格 ID 优先
        prompt, name = await resolve_persona(ctx, "umo", "explicit-id")
        self.assertEqual((prompt, name), ("显式提示词", "显式人格"))

        # 2. 未指定时使用当前对话人格
        prompt, name = await resolve_persona(ctx, "umo", "")
        self.assertEqual((prompt, name), ("显式提示词", "显式人格"))

        # 3. 无当前对话时回退默认人格
        class NoConvContext(Context):
            conversation_manager = None

        prompt, name = await resolve_persona(NoConvContext(), "umo", "")
        self.assertEqual((prompt, name), ("默认提示词", "默认人格"))

    async def test_missing_manager_returns_empty(self) -> None:
        prompt, name = await resolve_persona(object(), "umo", "")
        self.assertEqual((prompt, name), ("", ""))

    async def test_none_persona_id_marker_ignored(self) -> None:
        """对话 persona_id 为 [%None] 时应回退默认人格。"""

        class Manager:
            def get_persona_v3_by_id(self, persona_id):
                return {"name": "默认人格", "prompt": "默认提示词"}

            async def get_default_persona_v3(self, umo):
                return {"name": "默认人格", "prompt": "默认提示词"}

        class Conversation:
            persona_id = "[%None]"

        class ConversationManager:
            async def get_curr_conversation_id(self, umo):
                return "cid"

            async def get_conversation(self, umo, cid):
                return Conversation()

        class Context:
            persona_manager = Manager()
            conversation_manager = ConversationManager()

        prompt, name = await resolve_persona(Context(), "umo", "")
        self.assertEqual((prompt, name), ("默认提示词", "默认人格"))


class PolishHelperTests(unittest.TestCase):
    def test_system_prompt_contains_persona_and_constraints(self) -> None:
        sp = build_polish_system_prompt("你是一只猫娘。", "小晴", scene="daily")
        self.assertIn("人格设定：小晴", sp)
        self.assertIn("你是一只猫娘。", sp)
        self.assertIn("早间提醒", sp)
        self.assertIn("不得编造", sp)

    def test_system_prompt_without_persona_has_fallback(self) -> None:
        sp = build_polish_system_prompt("", "", scene="query")
        self.assertIn("天气播报助手", sp)

    def test_verify_polished_text_pass_and_fail(self) -> None:
        base = "气温 16~23°C，东风 3级，湿度 70%，实况 19°C，降水量 5mm"
        good = "今天16到23度、东风3级，湿度70%，实况19度，降水5mm，带伞喵"
        bad = "今天有雨，出门带伞喵～"
        self.assertTrue(verify_polished_text(base, good))
        self.assertFalse(verify_polished_text(base, bad))

    def test_verify_negative_temperature(self) -> None:
        base = "气温 -1~5°C"
        # 数值按绝对值比较：原文 -1 可由 “零下1度 / 1度” 等表达保留。
        self.assertTrue(verify_polished_text(base, "最低零下1度最高5度"))
        self.assertTrue(verify_polished_text(base, "最低1度最高5度"))
        self.assertFalse(verify_polished_text(base, "最低2度最高5度"))

    def test_verify_polished_layout(self) -> None:
        from core.polisher import verify_polished_layout

        self.assertTrue(verify_polished_layout("第一行\n第二行"))
        self.assertTrue(verify_polished_layout("第一行\n\n\n第二行\n第三行"))
        self.assertFalse(verify_polished_layout("只有一整行长文本"))
        self.assertFalse(verify_polished_layout(""))

    def test_clean_ai_text(self) -> None:
        self.assertEqual(clean_ai_text("```text\n正文\n```"), "正文")
        self.assertEqual(clean_ai_text("```\n正文\n```"), "正文")
        self.assertEqual(clean_ai_text("“正文”"), "正文")
        self.assertEqual(clean_ai_text("「正文」"), "正文")
        self.assertEqual(clean_ai_text("普通正文"), "普通正文")


class PolishFlowTests(unittest.IsolatedAsyncioTestCase):
    def _make_context(self, completion_text: str, personas=None, delay: float = 0):
        class Manager:
            def get_persona_v3_by_id(self, persona_id):
                return None

            async def get_default_persona_v3(self, umo):
                return {"name": "默认", "prompt": "默认提示词"}

        class Context:
            persona_manager = Manager()

            async def get_current_chat_provider_id(self, umo=None):
                return "prov-1"

            async def llm_generate(self, *, chat_provider_id, prompt, system_prompt):
                if delay:
                    await asyncio.sleep(delay)
                return type("R", (), {"completion_text": completion_text})()

        ctx = Context()
        ctx.persona_manager = (
            Manager() if personas is None else ctx.persona_manager
        )
        return ctx

    async def test_polish_success(self) -> None:
        base = "气温 16~23°C"
        ctx = self._make_context("今天16到23度，天凉了喵\n记得加衣喵")
        result = await polish_weather_text(
            ctx, umo="umo", base_text=base, scene="query"
        )
        self.assertEqual(result, "今天16到23度，天凉了喵\n记得加衣喵")

    async def test_polish_single_line_output_raises(self) -> None:
        """模型输出单行长文本时视为格式不合格，回退原始文案。"""
        ctx = self._make_context("今天16到23度，天凉了喵记得加衣喵")
        with self.assertRaises(WeatherPolishError):
            await polish_weather_text(
                ctx, umo="umo", base_text="16~23°C", scene="query"
            )

    async def test_polish_timeout_raises(self) -> None:
        ctx = self._make_context("今天16到23度", delay=0.5)
        with self.assertRaises(WeatherPolishError):
            await polish_weather_text(
                ctx, umo="umo", base_text="16~23°C", timeout=0.05
            )

    async def test_polish_no_provider_raises(self) -> None:
        class Context:
            async def llm_generate(self, **kwargs):  # pragma: no cover
                raise AssertionError("不应调用")

        with self.assertRaises(WeatherPolishError):
            await polish_weather_text(
                Context(), umo="umo", base_text="16~23°C"
            )

    async def test_polish_empty_output_raises(self) -> None:
        ctx = self._make_context("   ")
        with self.assertRaises(WeatherPolishError):
            await polish_weather_text(ctx, umo="umo", base_text="16~23°C")


if __name__ == "__main__":
    unittest.main()

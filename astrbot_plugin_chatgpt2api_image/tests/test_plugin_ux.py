from __future__ import annotations

import logging
import sys
import tempfile
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _ensure_stubs() -> None:
    if "httpx" not in sys.modules:
        httpx_mod = types.ModuleType("httpx")

        class _Timeout:
            def __init__(self, *args, **kwargs):
                pass

        class _AsyncClient:
            def __init__(self, *args, **kwargs):
                pass

            async def aclose(self) -> None:
                return None

        class _HTTPError(Exception):
            pass

        class _TimeoutException(_HTTPError):
            pass

        class _AsyncBaseTransport:
            pass

        class _Response:
            pass

        httpx_mod.Timeout = _Timeout
        httpx_mod.AsyncClient = _AsyncClient
        httpx_mod.HTTPError = _HTTPError
        httpx_mod.TimeoutException = _TimeoutException
        httpx_mod.AsyncBaseTransport = _AsyncBaseTransport
        httpx_mod.Response = _Response
        sys.modules["httpx"] = httpx_mod

    if "astrbot" not in sys.modules:
        astrbot_mod = types.ModuleType("astrbot")
        api_mod = types.ModuleType("astrbot.api")
        event_mod = types.ModuleType("astrbot.api.event")
        comp_mod = types.ModuleType("astrbot.api.message_components")
        star_mod = types.ModuleType("astrbot.api.star")
        core_mod = types.ModuleType("astrbot.core")
        core_utils_mod = types.ModuleType("astrbot.core.utils")
        astrbot_path_mod = types.ModuleType("astrbot.core.utils.astrbot_path")

        class AstrBotConfig(dict):
            pass

        class AstrMessageEvent:
            pass

        class _Filter:
            class EventMessageType:
                ALL = 7

            @staticmethod
            def command(*args, **kwargs):
                return lambda fn: fn

            @staticmethod
            def event_message_type(*args, **kwargs):
                return lambda fn: fn

            @staticmethod
            def llm_tool(*args, **kwargs):
                return lambda fn: fn

        class Plain:
            def __init__(self, text: str = ""):
                self.text = text

        class Image:
            def __init__(self, path: str = ""):
                self.path = path
                self.file = path

            @classmethod
            def fromFileSystem(cls, path: str):
                return cls(path)

            async def convert_to_file_path(self) -> str:
                return self.path

        class Reply:
            def __init__(self, chain=None):
                self.chain = list(chain or [])

        class Context:
            pass

        class Star:
            def __init__(self, context=None, config=None):
                self.context = context
                self.config = config

        def register(*args, **kwargs):
            return lambda cls: cls

        temp_data_root = tempfile.mkdtemp(prefix="chatgpt2api_test_data_")

        api_mod.AstrBotConfig = AstrBotConfig
        api_mod.logger = logging.getLogger("astrbot.test")
        event_mod.AstrMessageEvent = AstrMessageEvent
        event_mod.filter = _Filter()
        comp_mod.Image = Image
        comp_mod.Plain = Plain
        comp_mod.Reply = Reply
        star_mod.Context = Context
        star_mod.Star = Star
        star_mod.register = register
        astrbot_path_mod.get_astrbot_plugin_data_path = lambda: temp_data_root

        sys.modules["astrbot"] = astrbot_mod
        sys.modules["astrbot.api"] = api_mod
        sys.modules["astrbot.api.event"] = event_mod
        sys.modules["astrbot.api.message_components"] = comp_mod
        sys.modules["astrbot.api.star"] = star_mod
        sys.modules["astrbot.core"] = core_mod
        sys.modules["astrbot.core.utils"] = core_utils_mod
        sys.modules["astrbot.core.utils.astrbot_path"] = astrbot_path_mod


_ensure_stubs()
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from astrbot.api.message_components import Image as StubImage, Plain as StubPlain  # noqa: E402
from core.client import GeneratedImage  # noqa: E402
from core.errors import ApiError  # noqa: E402
from main import ChatGpt2ApiImagePlugin  # noqa: E402

PNG_BYTES = (
    b"\x89PNG\r\n\x1a\n"
    b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89"
)


class FakeMessageObj:
    def __init__(self, components=None):
        self.message = list(components or [])


class FakeEvent:
    def __init__(
        self,
        text: str = "",
        *,
        components=None,
        umo: str = "aiocqhttp:PrivateMessage:1",
        sender_id: str = "u1",
        group_id: str = "",
    ):
        self.message_str = text
        self.message_obj = FakeMessageObj(components)
        self.unified_msg_origin = umo
        self._sender_id = sender_id
        self._group_id = group_id
        self.stopped = False
        self.llm_called: bool | None = None

    def get_sender_id(self) -> str:
        return self._sender_id

    def get_group_id(self) -> str:
        return self._group_id

    def plain_result(self, text: str):
        return ("text", text)

    def image_result(self, path: str):
        return ("image", path)

    def chain_result(self, chain):
        return ("chain", list(chain))

    def stop_event(self) -> None:
        self.stopped = True

    def should_call_llm(self, val: bool) -> None:
        self.llm_called = val


class FakeClient:
    def __init__(self):
        self.base_url = "http://api.local:4444"
        self.api_key = "secret"
        self.model = "gpt-image-2.6"
        self.configured = True
        self.calls: list[tuple] = []
        self.fail_next = False

    async def generate(self, prompt: str, n: int = 1, size: str | None = None, quality: str | None = None):
        self.calls.append(("generate", prompt, n, size, quality))
        if self.fail_next:
            self.fail_next = False
            raise ApiError("模拟上游超时")
        return [
            GeneratedImage(
                data=PNG_BYTES,
                mime_type="image/png",
                revised_prompt=f"polished:{prompt}",
            )
            for _ in range(n)
        ]

    async def edit(self, prompt: str, image: bytes, *, n: int = 1, size: str | None = None, quality: str | None = None):
        self.calls.append(("edit", prompt, len(image), n, size, quality))
        return [GeneratedImage(data=PNG_BYTES, mime_type="image/png")]

    async def check_connection(self):
        return True, "连通正常（HTTP 200）"

    async def close(self):
        return None


async def _collect(agen):
    items = []
    async for item in agen:
        items.append(item)
    return items


class PluginUxTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.config = {
            "base_url": "http://api.local:4444",
            "api_key": "secret",
            "model": "gpt-image-2.6",
            "cooldown_seconds": 30,
            "show_progress_hint": True,
            "merge_multi_images": True,
            "show_revised_prompt": True,
            "enable_llm_tool": True,
        }
        self.plugin = ChatGpt2ApiImagePlugin(object(), self.config)
        self.fake = FakeClient()
        self.plugin.client = self.fake

    async def test_inline_options_merge_and_revised_prompt(self) -> None:
        ev = FakeEvent("/st 一只橘猫 --ar 16:9 --n 2 --q high")
        results = await _collect(self.plugin.generate_image(ev))
        self.assertEqual(
            self.fake.calls[-1],
            ("generate", "一只橘猫", 2, "1536x1024", "high"),
        )
        chain_items = [val for kind, val in results if kind == "chain"]
        self.assertEqual(len(chain_items), 1)
        self.assertIsInstance(chain_items[0][0], StubPlain)
        self.assertIn("polished:一只橘猫", chain_items[0][0].text)
        images = [c for c in chain_items[0] if isinstance(c, StubImage)]
        self.assertEqual(len(images), 2)

    async def test_continue_edit_and_two_step_cancel_or_last_image(self) -> None:
        self.config["cooldown_seconds"] = 0
        # 先生成一张图
        await _collect(self.plugin.generate_image(FakeEvent("/st 蓝天白云", sender_id="u2")))
        # 直接 /微调 使用上一张
        res = await _collect(self.plugin.continue_edit_image(FakeEvent("/微调 加上彩虹", sender_id="u2")))
        self.assertEqual(self.fake.calls[-1][0], "edit")
        self.assertEqual(self.fake.calls[-1][1], "加上彩虹")
        self.assertTrue(any(kind in {"image", "chain"} for kind, _ in res))

        # /改图 无图进入等待，再回复“用上一张”
        wait_last = await _collect(self.plugin.edit_image(FakeEvent("/改图 改成日落", sender_id="u2")))
        self.assertIn("用上一张", wait_last[0][1])
        use_last_ev = FakeEvent("用上一张", sender_id="u2")
        use_last_res = await _collect(self.plugin.handle_pending_edit_image(use_last_ev))
        self.assertTrue(use_last_ev.stopped)
        self.assertEqual(self.fake.calls[-1][0], "edit")
        self.assertEqual(self.fake.calls[-1][1], "改成日落")
        self.assertTrue(any(kind in {"image", "chain"} for kind, _ in use_last_res))

        # /改图 无图进入等待，再回复“取消”
        wait_res = await _collect(self.plugin.edit_image(FakeEvent("/改图 换成夜晚", sender_id="u2")))
        self.assertIn("用上一张", wait_res[0][1])
        cancel_ev = FakeEvent("取消", sender_id="u2")
        cancel_res = await _collect(self.plugin.handle_pending_edit_image(cancel_ev))
        self.assertTrue(cancel_ev.stopped)
        self.assertEqual(cancel_ev.llm_called, False)
        self.assertIn("已取消", cancel_res[0][1])

        # 再发图不该被之前的取消状态误触发
        img_path = Path(self.temp.name) / "photo.png"
        img_path.write_bytes(PNG_BYTES)
        calls_before = len(self.fake.calls)
        await _collect(
            self.plugin.handle_pending_edit_image(
                FakeEvent("", components=[StubImage(str(img_path))], sender_id="u2")
            )
        )
        self.assertEqual(len(self.fake.calls), calls_before)

        # 反向两步：刚才 u2 发了图，紧接着直接发 /改图 提示词即可自动关联！
        rev_res = await _collect(self.plugin.edit_image(FakeEvent("/改图 改成油画", sender_id="u2")))
        self.assertEqual(self.fake.calls[-1][0], "edit")
        self.assertEqual(self.fake.calls[-1][1], "改成油画")
        self.assertIn("自动使用你刚才发送的图片", rev_res[0][1])

    async def test_cooldown_rollback_on_failure(self) -> None:
        self.fake.fail_next = True
        fail_res = await _collect(self.plugin.generate_image(FakeEvent("/st 失败测试", sender_id="u3")))
        self.assertIn("生成失败", fail_res[-1][1])

        # 冷却应该已回滚，立刻重试可以直接成功
        ok_res = await _collect(self.plugin.generate_image(FakeEvent("/st 成功重试", sender_id="u3")))
        self.assertFalse(any("冷却中" in str(val) for _, val in ok_res))
        self.assertEqual(self.fake.calls[-1][1], "成功重试")

    async def test_status_hot_reload_and_llm_tool(self) -> None:
        status_res = await _collect(self.plugin.generate_image(FakeEvent("/st 状态")))
        self.assertIn("连通正常", status_res[0][1])
        self.assertIn("gpt-image-2.6", status_res[0][1])

        # 热修改配置后重建 client
        self.config["model"] = "gpt-image-3"
        await self.plugin._sync_settings()
        self.assertEqual(self.plugin.client.model, "gpt-image-3")

        # 重新注入 fake 验证 LLM Tool
        self.plugin.client = self.fake
        llm_res = await _collect(
            self.plugin.llm_generate_image(FakeEvent("", sender_id="u4"), "赛博朋克猫", size="1536x1024", count=2)
        )
        self.assertEqual(self.fake.calls[-1], ("generate", "赛博朋克猫", 2, "1536x1024", None))
        self.assertEqual(llm_res[0][0], "chain")


if __name__ == "__main__":
    unittest.main()

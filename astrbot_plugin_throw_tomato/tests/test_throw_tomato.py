from __future__ import annotations

import asyncio
import importlib
import logging
import random
import sys
import tempfile
import types
import unittest
from io import BytesIO
from pathlib import Path

from PIL import Image as PILImage

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))


def _ensure_astrbot_stubs() -> None:
    if "astrbot" in sys.modules:
        return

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

    temp_data_root = tempfile.mkdtemp(prefix="throw_tomato_test_data_")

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


_ensure_astrbot_stubs()
main_mod = importlib.import_module("main")
processor_mod = importlib.import_module("processor")
StubImage = sys.modules["astrbot.api.message_components"].Image
StubReply = sys.modules["astrbot.api.message_components"].Reply


class _FakeEvent:
    def __init__(
        self,
        text: str = "",
        *,
        sender_id: str = "user_1",
        origin: str = "qq:private:user_1",
        group_id: str = "",
        components=None,
    ) -> None:
        self.message_str = text
        self._sender_id = sender_id
        self.unified_msg_origin = origin
        self._group_id = group_id
        self.message_obj = types.SimpleNamespace(message=list(components or []))
        self.stopped = False
        self.llm_called: bool | None = None

    def get_message_str(self) -> str:
        return self.message_str

    def get_sender_id(self) -> str:
        return self._sender_id

    def get_group_id(self) -> str:
        return self._group_id

    def stop_event(self) -> None:
        self.stopped = True

    def should_call_llm(self, flag: bool) -> None:
        self.llm_called = flag

    @staticmethod
    def plain_result(text: str):
        return ("plain", text)

    @staticmethod
    def image_result(path: str):
        return ("image", path)


def _make_sample_png(width: int = 600, height: int = 400, color=(40, 120, 220, 255)) -> bytes:
    buf = BytesIO()
    PILImage.new("RGBA", (width, height), color).save(buf, format="PNG")
    return buf.getvalue()


def _make_sample_gif(width: int = 240, height: int = 180) -> bytes:
    frames = [
        PILImage.new("RGB", (width, height), (30, 30, 30)),
        PILImage.new("RGB", (width, height), (80, 80, 120)),
    ]
    buf = BytesIO()
    frames[0].save(
        buf,
        format="GIF",
        save_all=True,
        append_images=frames[1:],
        duration=80,
        loop=0,
    )
    return buf.getvalue()


class ProcessorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tomato_path = PLUGIN_ROOT / "assets" / "tomato.png"

    def test_static_image_tomato_placed_near_center_and_inside_bounds(self) -> None:
        src = _make_sample_png(640, 480, (20, 100, 200, 255))
        res = processor_mod.throw_tomato_on_image(
            src,
            self.tomato_path,
            rng=random.Random(42),
        )
        self.assertEqual(res.width, 640)
        self.assertEqual(res.height, 480)
        x1, y1, x2, y2 = res.tomato_box
        self.assertGreaterEqual(x1, 0)
        self.assertGreaterEqual(y1, 0)
        self.assertLessEqual(x2, 640)
        self.assertLessEqual(y2, 480)
        self.assertGreater(x2 - x1, 50)
        self.assertGreater(y2 - y1, 50)

        with PILImage.open(BytesIO(res.data)) as out:
            self.assertEqual(out.size, (640, 480))
            # 番茄落点中心区域像素颜色应当与原纯蓝背景不同
            center_px = out.convert("RGB").getpixel(((x1 + x2) // 2, (y1 + y2) // 2))
            self.assertNotEqual(center_px, (20, 100, 200))

    def test_random_positions_vary_around_center(self) -> None:
        src = _make_sample_png(800, 600)
        boxes = {
            processor_mod.throw_tomato_on_image(
                src,
                self.tomato_path,
                rng=random.Random(seed),
            ).tomato_box
            for seed in range(10)
        }
        self.assertGreater(len(boxes), 3)

    def test_small_image_does_not_overflow(self) -> None:
        src = _make_sample_png(64, 64)
        res = processor_mod.throw_tomato_on_image(
            src,
            self.tomato_path,
            rng=random.Random(7),
        )
        x1, y1, x2, y2 = res.tomato_box
        self.assertGreaterEqual(x1, 0)
        self.assertGreaterEqual(y1, 0)
        self.assertLessEqual(x2, 64)
        self.assertLessEqual(y2, 64)

    def test_animated_gif_preserved(self) -> None:
        src = _make_sample_gif(240, 180)
        res = processor_mod.throw_tomato_on_image(
            src,
            self.tomato_path,
            rng=random.Random(1),
        )
        self.assertEqual(res.extension, "gif")
        with PILImage.open(BytesIO(res.data)) as out:
            self.assertTrue(getattr(out, "is_animated", False))
            self.assertEqual(out.n_frames, 2)


class PluginInteractionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.plugin = main_mod.ThrowTomatoPlugin(context=object(), config={})
        self.temp_dir = tempfile.TemporaryDirectory()

    async def asyncTearDown(self) -> None:
        self.temp_dir.cleanup()

    async def _collect(self, gen):
        items = []
        async for item in gen:
            items.append(item)
        return items

    async def test_two_step_throw_tomato_flow(self) -> None:
        # 1. 用户说：扔番茄 -> 机器人回复：上图！
        ev1 = _FakeEvent("扔番茄")
        res1 = await self._collect(self.plugin.on_message(ev1))
        self.assertEqual(res1, [("plain", "上图！")])
        self.assertTrue(ev1.stopped)
        self.assertFalse(ev1.llm_called)

        # 中间插一句无关文字不应吞掉消息也不应取消等待
        ev_chat = _FakeEvent("等我找一下图")
        res_chat = await self._collect(self.plugin.on_message(ev_chat))
        self.assertEqual(res_chat, [])
        self.assertFalse(ev_chat.stopped)

        # 2. 用户发一张图 -> 后台合成并返回图片
        img_file = Path(self.temp_dir.name) / "input.png"
        img_file.write_bytes(_make_sample_png(500, 500))
        ev2 = _FakeEvent("", components=[StubImage(str(img_file))])
        res2 = await self._collect(self.plugin.on_message(ev2))

        self.assertEqual(len(res2), 1)
        kind, out_path = res2[0]
        self.assertEqual(kind, "image")
        self.assertTrue(Path(out_path).is_file())
        self.assertTrue(ev2.stopped)
        self.assertFalse(ev2.llm_called)

        # 3. 之后再发普通图片不应再误触发扔番茄
        ev3 = _FakeEvent("", components=[StubImage(str(img_file))])
        res3 = await self._collect(self.plugin.on_message(ev3))
        self.assertEqual(res3, [])
        self.assertFalse(ev3.stopped)

    async def test_group_pending_is_isolated_per_user(self) -> None:
        ev_a = _FakeEvent("扔番茄", sender_id="alice", origin="qq:group:100", group_id="100")
        res_a = await self._collect(self.plugin.on_message(ev_a))
        self.assertEqual(res_a, [("plain", "上图！")])

        img_file = Path(self.temp_dir.name) / "bob.png"
        img_file.write_bytes(_make_sample_png(300, 300))

        # 其他群友发图不会误触发 Alice 的等待
        ev_b = _FakeEvent("", sender_id="bob", origin="qq:group:100", group_id="100", components=[StubImage(str(img_file))])
        res_b = await self._collect(self.plugin.on_message(ev_b))
        self.assertEqual(res_b, [])

        # Alice 自己发图才触发
        ev_a2 = _FakeEvent("", sender_id="alice", origin="qq:group:100", group_id="100", components=[StubImage(str(img_file))])
        res_a2 = await self._collect(self.plugin.on_message(ev_a2))
        self.assertEqual(len(res_a2), 1)
        self.assertEqual(res_a2[0][0], "image")

    async def test_command_and_all_handler_do_not_double_trigger(self) -> None:
        ev = _FakeEvent("/扔番茄")
        res_cmd = await self._collect(self.plugin.cmd_throw_tomato(ev))
        res_all = await self._collect(self.plugin.on_message(ev))
        self.assertEqual(res_cmd, [("plain", "上图！")])
        self.assertEqual(res_all, [])

    async def test_cancel_while_waiting(self) -> None:
        ev1 = _FakeEvent("扔番茄")
        await self._collect(self.plugin.on_message(ev1))

        ev_cancel = _FakeEvent("取消")
        res_cancel = await self._collect(self.plugin.on_message(ev_cancel))
        self.assertEqual(res_cancel, [("plain", "已取消扔番茄。")])
        self.assertTrue(ev_cancel.stopped)


if __name__ == "__main__":
    unittest.main()

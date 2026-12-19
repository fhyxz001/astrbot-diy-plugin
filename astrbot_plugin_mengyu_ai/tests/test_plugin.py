from __future__ import annotations

import logging
import sys
import tempfile
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _ensure_stubs() -> None:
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
            def __init__(self, path: str = "", url: str = ""):
                self.path = path
                self.file = path
                self.url = url

            @classmethod
            def fromFileSystem(cls, path: str):
                return cls(path=path)

            async def convert_to_file_path(self) -> str:
                return self.path

        class Reply:
            def __init__(self, chain=None):
                self.chain = list(chain or [])

        class MessageChain:
            def __init__(self, chain=None):
                self.chain = list(chain or [])
                self.type = None

        class Context:
            pass

        class Star:
            def __init__(self, context=None, config=None):
                self.context = context
                self.config = config

        def register(*args, **kwargs):
            return lambda cls: cls

        temp_data_root = tempfile.mkdtemp(prefix="mengyu_test_data_")

        api_mod.AstrBotConfig = AstrBotConfig
        api_mod.logger = logging.getLogger("astrbot.test")
        event_mod.AstrMessageEvent = AstrMessageEvent
        event_mod.filter = _Filter()
        event_mod.MessageChain = MessageChain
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

from astrbot.api.message_components import Image as StubImage, Plain as StubPlain, Reply as StubReply  # noqa: E402
from core.client import GeneratedImage  # noqa: E402
from core.errors import ApiError  # noqa: E402
from main import MengyuAiPlugin  # noqa: E402
from unittest.mock import patch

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
        self.base_url = "https://sd.exacg.cc"
        self.endpoint = "https://sd.exacg.cc/api/v1/generate_image"
        self.api_key = "secret"
        self.configured = True
        self.calls: list[dict] = []
        self.fail_next = False
        self.return_url = "https://cdn.example.com/generated.png"

    async def generate(self, prompt: str, **kwargs):
        self.calls.append({"prompt": prompt, **kwargs})
        if self.fail_next:
            self.fail_next = False
            raise ApiError("模拟上游超时")
        return [
            GeneratedImage(
                data=PNG_BYTES,
                mime_type="image/png",
                source=self.return_url,
                seed=777,
            )
        ]

    async def check_connection(self):
        return True, "服务可达（HTTP 200，密钥已配置）"

    async def close(self):
        return None


class FakeContext:
    """记录 context.send_message 主动发送的消息。"""

    def __init__(self):
        self.sent: list[tuple[str, object]] = []

    async def send_message(self, session, chain):
        self.sent.append((session, chain))
        return True


async def _collect(agen):
    items = []
    async for item in agen:
        items.append(item)
    return items


async def _collect_first_then_close(agen):
    """模拟 AstrBot 管道：事件已 stop_event() 时，首个 yield 后生成器会被关闭。"""
    items = []
    async for item in agen:
        items.append(item)
        break
    await agen.aclose()
    return items


def _sent_texts(context: FakeContext) -> list[str]:
    return [
        comp.text
        for _, chain in context.sent
        for comp in chain.chain
        if isinstance(comp, StubPlain)
    ]


def _sent_images(context: FakeContext) -> list:
    return [
        comp
        for _, chain in context.sent
        for comp in chain.chain
        if isinstance(comp, StubImage)
    ]


class MengyuPluginTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        probe = patch('main.source_size', return_value=(1152, 768))
        self.probe = probe.start()
        self.addCleanup(probe.stop)
        self.config = {
            "base_url": "https://sd.exacg.cc",
            "api_key": "secret",
            "default_negative_prompt": "low quality",
            "width": 512,
            "height": 512,
            "steps": 20,
            "z_image_auto_steps": True,
            "cfg": 7.0,
            "seed": -1,
            "cooldown_seconds": 30,
            "show_progress_hint": True,
            "merge_multi_images": True,
            "show_generation_info": True,
            "enable_llm_tool": True,
        }
        # 构造插件时避免 httpx 读取本机异常代理环境变量
        orig_build = MengyuAiPlugin._build_client
        self.addCleanup(setattr, MengyuAiPlugin, "_build_client", orig_build)
        MengyuAiPlugin._build_client = staticmethod(lambda settings: FakeClient())
        self.context = FakeContext()
        self.plugin = MengyuAiPlugin(self.context, self.config)
        self.fake: FakeClient = self.plugin.client  # type: ignore[assignment]

    async def test_model_presets(self) -> None:
        tags = {2: 'pixel art', 3: 'masterpiece, best quality, newest, absurdres',
                4: 'pencil drawing, sketch, watercolor'}
        for idx, cfg in enumerate([5, 4.5, 6, 5.5, 5, 5.5, 5.5, 4.5, 5, 5, 5, 5.5, 5.5, 5, 7]):
            with self.subTest(idx=idx):
                self.plugin._cooldowns.clear()
                await _collect(self.plugin.generate_image(FakeEvent(f'/梦羽 cat --m {idx}')))
                call = self.fake.calls[-1]
                self.assertEqual(call['model_index'], idx)
                size = (1024, 1024) if idx >= 13 else (512, 512) if idx == 2 else (832, 1216)
                self.assertEqual((call['width'], call['height']), size)
                self.assertEqual(call['steps'], {2: 25, 13: 30, 14: 8}.get(idx, 28))
                self.assertEqual(call['cfg'], cfg)
                self.assertEqual(call['prompt'], tags[idx] + ', cat' if idx in tags else 'cat')

    async def test_presets_override_and_disable(self) -> None:
        await _collect(self.plugin.generate_image(FakeEvent(
            '/梦羽 Pixel Art, cat --m pixel --size 768x768 --steps 21 --cfg 4.2')))
        keys = ('prompt', 'width', 'height', 'steps', 'cfg')
        self.assertEqual(tuple(self.fake.calls[-1][k] for k in keys), ('Pixel Art, cat', 768, 768, 21, 4.2))
        self.plugin._cooldowns.clear()
        self.config['use_model_presets'] = False
        await _collect(self.plugin.generate_image(FakeEvent('/梦羽 cat --m noob')))
        self.assertEqual(tuple(self.fake.calls[-1][k] for k in keys), ('cat', 512, 512, 20, 7))

    async def test_z_image_auto_steps_and_multi_count(self) -> None:
        ev = FakeEvent("/梦羽 可爱的猫娘 --m 14 --n 2 --ar 16:9")
        results = await _collect(self.plugin.generate_image(ev))
        self.assertEqual(len(self.fake.calls), 2)
        self.assertEqual(self.fake.calls[0]["model_index"], 14)
        self.assertEqual(self.fake.calls[0]["steps"], 8)
        self.assertEqual(self.fake.calls[0]["width"], 1280)
        self.assertEqual(self.fake.calls[0]["height"], 720)
        self.assertEqual(self.fake.calls[0]["negative_prompt"], "low quality")
        # 进度提示通过 context.send_message 主动发送，不再占用 yield
        hints = [t for t in _sent_texts(self.context) if "正在使用" in t]
        self.assertEqual(len(hints), 1)
        self.assertIn("[14]", hints[0])
        # 第一个（也是唯一的）yield 就是最终结果
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0][0], "chain")
        chain = results[0][1]
        self.assertIsInstance(chain[0], StubPlain)
        self.assertEqual(len([x for x in chain if isinstance(x, StubImage)]), 2)

    async def test_guide_prompt_overrides_preset(self) -> None:
        await _collect(self.plugin.generate_image(FakeEvent('/梦羽')))
        for text in ('二次元', '生图', 'dogma', 'cat --cfg 4 --steps 30'):
            await _collect(self.plugin.handle_pending_edit_image(FakeEvent(text)))
        call = self.fake.calls[-1]
        self.assertEqual((call['prompt'], call['cfg'], call['steps'], call['height']),
                         ('cat', 4, 30, 1216))

    async def test_edit_with_reply_url_and_continue_edit(self) -> None:
        reply_img = StubImage(url="https://example.com/origin.jpg")
        ev = FakeEvent(
            "/梦羽改图 把背景换成夜景",
            components=[StubReply([reply_img])],
        )
        results = await _collect(self.plugin.edit_image(ev))
        self.probe.assert_awaited_once_with('https://example.com/origin.jpg')
        self.assertEqual(tuple(self.fake.calls[-1][k] for k in ('width', 'height', 'steps', 'cfg')),
                         (1152, 768, 25, 4.5))
        self.assertEqual(self.fake.calls[-1]["model_index"], 15)
        self.assertEqual(
            self.fake.calls[-1]["image_source"], "https://example.com/origin.jpg"
        )
        self.assertEqual(results[-1][0], "chain")

        # 清除冷却后测试 /梦羽微调 自动继承上一张生成图的 URL
        self.plugin._cooldowns.clear()
        ev2 = FakeEvent("/梦羽微调 加上太阳镜")
        await _collect(self.plugin.continue_edit_image(ev2))
        self.assertEqual(self.fake.calls[-1]["model_index"], 15)
        self.assertEqual(
            self.fake.calls[-1]["image_source"],
            "https://cdn.example.com/generated.png",
        )

    async def test_pending_edit_cancel_and_url_followup(self) -> None:
        ev1 = FakeEvent("/梦羽改图 变成赛博朋克")
        res1 = await _collect(self.plugin.edit_image(ev1))
        self.assertIn("请在 5 分钟内发送要编辑的图片", res1[0][1])

        ev_cancel = FakeEvent("取消")
        res_cancel = await _collect(self.plugin.handle_pending_edit_image(ev_cancel))
        self.assertIn("已取消", res_cancel[0][1])
        self.assertTrue(ev_cancel.stopped)

        ev2 = FakeEvent("/梦羽改图 变成水彩画")
        await _collect(self.plugin.edit_image(ev2))
        ev_url = FakeEvent("https://example.com/pic.png")
        res_url = await _collect(self.plugin.handle_pending_edit_image(ev_url))
        self.assertEqual(
            self.fake.calls[-1]["image_source"], "https://example.com/pic.png"
        )
        self.assertEqual(res_url[-1][0], "chain")

    async def test_local_only_image_rejected_clearly(self) -> None:
        local_img = StubImage(path="/tmp/local.png", url="http://127.0.0.1:8080/local.png")
        ev = FakeEvent("/梦羽改图 修图", components=[local_img])
        res = await _collect(self.plugin.edit_image(ev))
        self.assertIn("公网", res[0][1])
        self.assertEqual(len(self.fake.calls), 0)

    async def test_cooldown_rollback_and_subcommands(self) -> None:
        self.fake.fail_next = True
        ev_fail = FakeEvent("/梦羽 测试失败 --m 11")
        res_fail = await _collect(self.plugin.generate_image(ev_fail))
        self.assertIn("生成失败", res_fail[-1][1])

        # 失败后冷却已回滚，应能立刻再次请求
        ev_ok = FakeEvent("/梦羽 测试成功 --m 11")
        await _collect(self.plugin.generate_image(ev_ok))
        self.assertEqual(len(self.fake.calls), 2)

        # 状态与模型列表
        res_status = await _collect(self.plugin.generate_image(FakeEvent("/梦羽 状态")))
        self.assertIn("梦羽 AI Studio 状态", res_status[0][1])
        res_models = await _collect(self.plugin.generate_image(FakeEvent("/梦羽 模型")))
        self.assertIn("Qwen Image Edit2511版", res_models[0][1])

    async def test_creation_wizard_anime_with_prompt(self) -> None:
        res0 = await _collect(self.plugin.generate_image(FakeEvent("/梦羽 一只猫")))
        self.assertIn("二次元/插画系", res0[0][1])
        self.assertEqual(len(self.fake.calls), 0)

        ev_cat = FakeEvent("二次元")
        res1 = await _collect(self.plugin.handle_pending_edit_image(ev_cat))
        self.assertIn("生图", res1[0][1])
        self.assertTrue(ev_cat.stopped)
        self.assertIs(ev_cat.llm_called, False)

        res2 = await _collect(
            self.plugin.handle_pending_edit_image(FakeEvent("生图"))
        )
        self.assertIn("选模型", res2[0][1])
        self.assertIn("Harem 1.75", res2[0][1])
        self.assertIn("RealSkin Anima", res2[0][1])

        res3 = await _collect(
            self.plugin.handle_pending_edit_image(FakeEvent("11"))
        )
        self.assertEqual(self.fake.calls[-1]["prompt"], "一只猫")
        self.assertEqual(self.fake.calls[-1]["model_index"], 11)
        self.assertEqual(res3[-1][0], "chain")

    async def test_wizard_without_prompt_and_default_model(self) -> None:
        res0 = await _collect(self.plugin.generate_image(FakeEvent("/梦羽")))
        self.assertIn("梦羽创作向导", res0[0][1])
        await _collect(self.plugin.handle_pending_edit_image(FakeEvent("写实")))
        res2 = await _collect(
            self.plugin.handle_pending_edit_image(FakeEvent("生图"))
        )
        self.assertIn("Moss Image", res2[0][1])
        self.assertIn("Z-Image", res2[0][1])
        res3 = await _collect(
            self.plugin.handle_pending_edit_image(FakeEvent("默认"))
        )
        self.assertIn("请发送提示词", res3[0][1])
        self.assertEqual(len(self.fake.calls), 0)

        await _collect(
            self.plugin.handle_pending_edit_image(FakeEvent("一只橘猫"))
        )
        self.assertEqual(self.fake.calls[-1]["prompt"], "一只橘猫")
        self.assertEqual(self.fake.calls[-1]["model_index"], 13)

    async def test_wizard_edit_with_attached_image(self) -> None:
        reply_img = StubImage(url="https://example.com/origin.jpg")
        ev = FakeEvent(
            "/梦羽 把背景换成夜景",
            components=[StubReply([reply_img])],
        )
        res0 = await _collect(self.plugin.generate_image(ev))
        self.assertIn("二次元/插画系", res0[0][1])
        await _collect(
            self.plugin.handle_pending_edit_image(FakeEvent("二次元"))
        )
        await _collect(
            self.plugin.handle_pending_edit_image(FakeEvent("改图"))
        )
        self.assertEqual(self.fake.calls[-1]["model_index"], 15)
        self.assertEqual(
            self.fake.calls[-1]["image_source"],
            "https://example.com/origin.jpg",
        )

    async def test_wizard_cancel_video_and_bare_trigger(self) -> None:
        bare = FakeEvent("梦羽")
        res = await _collect(self.plugin.handle_pending_edit_image(bare))
        self.assertIn("梦羽创作向导", res[0][1])
        self.assertTrue(bare.stopped)

        res_cancel = await _collect(
            self.plugin.handle_pending_edit_image(FakeEvent("取消"))
        )
        self.assertIn("已取消", res_cancel[0][1])

        await _collect(self.plugin.generate_image(FakeEvent("/梦羽")))
        res_video = await _collect(
            self.plugin.handle_pending_edit_image(FakeEvent("视频"))
        )
        self.assertIn("rpwan2.2-14B-fast", res_video[0][1])
        self.assertIn("开发者 API", res_video[0][1])
        self.assertEqual(len(self.fake.calls), 0)

    async def test_llm_tool_without_model_starts_guide(self) -> None:
        res = await _collect(
            self.plugin.llm_generate_image(FakeEvent("用梦羽画一只猫"), "一只猫")
        )
        self.assertIn("梦羽创作向导", res[0][1])
        self.assertEqual(len(self.fake.calls), 0)

    async def test_wizard_log_scenario_survives_stop_event(self) -> None:
        # 复现日志：梦羽 -> 1 -> 3 -> 1girl，全消息监听器会先 stop_event()
        await _collect(self.plugin.handle_pending_edit_image(FakeEvent("梦羽")))
        await _collect(self.plugin.handle_pending_edit_image(FakeEvent("1")))
        await _collect(self.plugin.handle_pending_edit_image(FakeEvent("3")))
        ev = FakeEvent("1girl")
        results = await _collect_first_then_close(
            self.plugin.handle_pending_edit_image(ev)
        )
        # 首个 yield 之后生成器即使被框架关闭，也必须已经真正调用接口并产出图片
        self.assertEqual(len(self.fake.calls), 1)
        self.assertEqual(self.fake.calls[0]["prompt"], "masterpiece, best quality, newest, absurdres, 1girl")
        self.assertEqual(self.fake.calls[0]["model_index"], 3)
        self.assertTrue(ev.stopped)
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0][0], "chain")
        self.assertTrue(
            any("正在使用 [3]" in text for text in _sent_texts(self.context))
        )

    async def test_split_delivery_when_merge_disabled(self) -> None:
        self.config["merge_multi_images"] = False
        self.config["show_generation_info"] = True
        ev = FakeEvent("/梦羽 一只猫 --m 11 --n 2")
        results = await _collect_first_then_close(self.plugin.generate_image(ev))
        self.assertEqual(len(self.fake.calls), 2)
        # 首个（唯一）yield 是最后一张图，其余消息已主动发送
        self.assertEqual(results[0][0], "chain")
        self.assertEqual(
            len([x for x in results[0][1] if isinstance(x, StubImage)]), 1
        )
        sent_texts = _sent_texts(self.context)
        self.assertTrue(any("已生成 2 张图片" in t for t in sent_texts))
        self.assertEqual(len(_sent_images(self.context)), 1)

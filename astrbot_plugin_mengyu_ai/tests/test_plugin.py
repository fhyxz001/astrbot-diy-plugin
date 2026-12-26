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
from unittest.mock import AsyncMock, patch
from types import SimpleNamespace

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
        admin: bool = True,
    ):
        self.message_str = text
        self.message_obj = FakeMessageObj(components)
        self.unified_msg_origin = umo
        self._sender_id = sender_id
        self._group_id = group_id
        self._admin = admin
        self.stopped = False
        self.llm_called: bool | None = None

    def is_admin(self) -> bool:
        return self._admin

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
            "width": 832,
            "height": 1216,
            "steps": 28,
            "z_image_auto_steps": False,
            "cfg": 7.0,
            "seed": 0,
            "cooldown_seconds": 30,
            "show_progress_hint": True,
            "merge_multi_images": True,
            "show_generation_info": True,
            "enable_llm_tool": True,
            "enable_conversion": False,
        }
        # 构造插件时避免 httpx 读取本机异常代理环境变量
        orig_build = MengyuAiPlugin._build_client
        self.addCleanup(setattr, MengyuAiPlugin, "_build_client", orig_build)
        MengyuAiPlugin._build_client = staticmethod(lambda settings: FakeClient())
        self.context = FakeContext()
        self.plugin = MengyuAiPlugin(self.context, self.config)
        self.fake: FakeClient = self.plugin.client  # type: ignore[assignment]

    async def test_model_presets(self) -> None:
        tags = {**{i: 'masterpiece, best quality' for i in (0, 1, 5, 6, 7, 11, 12)},
                2: 'pixel art', 3: 'masterpiece, best quality, newest, absurdres',
                4: 'pencil drawing, sketch, watercolor'}
        for idx in range(15):
            with self.subTest(idx=idx):
                self.plugin._cooldowns.clear()
                await _collect(self.plugin.generate_image(FakeEvent(f'/梦羽 cat --m {idx}')))
                call = self.fake.calls[-1]
                self.assertEqual(call['model_index'], idx)
                self.assertEqual((call['width'], call['height']), (832, 1216))
                self.assertEqual(call['steps'], 28)
                self.assertEqual(call['cfg'], 7.0)
                self.assertEqual(call['seed'], 0)
                self.assertEqual(call['prompt'], tags[idx] + ', cat' if idx in tags else 'cat')

    async def test_presets_override_and_disable(self) -> None:
        await _collect(self.plugin.generate_image(FakeEvent(
            '/梦羽 Pixel Art, cat --m pixel --size 768x768 --steps 21 --cfg 4.2')))
        keys = ('prompt', 'width', 'height', 'steps', 'cfg')
        self.assertEqual(tuple(self.fake.calls[-1][k] for k in keys), ('Pixel Art, cat', 768, 768, 21, 4.2))
        self.plugin._cooldowns.clear()
        self.config['use_model_presets'] = False
        await _collect(self.plugin.generate_image(FakeEvent('/梦羽 cat --m noob')))
        self.assertEqual(tuple(self.fake.calls[-1][k] for k in keys), ('cat', 832, 1216, 28, 7.0))

    async def test_z_image_auto_steps_and_multi_count(self) -> None:
        self.config["z_image_auto_steps"] = True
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
        await _collect(self.plugin.generate_image(FakeEvent('/梦羽 向导')))
        for text in ('二次元', '生图', 'dogma', 'cat --cfg 4 --steps 30'):
            await _collect(self.plugin.handle_pending_edit_image(FakeEvent(text)))
        call = self.fake.calls[-1]
        self.assertEqual((call['prompt'], call['cfg'], call['steps'], call['height']),
                         ('masterpiece, best quality, cat', 4, 30, 1216))

    async def test_edit_with_reply_url_and_continue_edit(self) -> None:
        reply_img = StubImage(url="https://example.com/origin.jpg")
        ev = FakeEvent(
            "/梦羽改图 把背景换成夜景",
            components=[StubReply([reply_img])],
        )
        results = await _collect(self.plugin.edit_image(ev))
        self.probe.assert_awaited_once_with('https://example.com/origin.jpg')
        self.assertEqual(tuple(self.fake.calls[-1][k] for k in ('width', 'height', 'steps', 'cfg')),
                         (1152, 768, 28, 7.0))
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
        res0 = await _collect(self.plugin.generate_image(FakeEvent("/梦羽 向导 一只猫")))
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
        self.assertEqual(self.fake.calls[-1]["prompt"], "masterpiece, best quality, 一只猫")
        self.assertEqual(self.fake.calls[-1]["model_index"], 11)
        self.assertEqual(res3[-1][0], "chain")

    async def test_wizard_without_prompt_and_default_model(self) -> None:
        res0 = await _collect(self.plugin.generate_image(FakeEvent("/梦羽 向导")))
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
            "/梦羽 向导 把背景换成夜景",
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
        self.assertIn("🎨 梦羽（当前：", res[0][1])
        self.assertTrue(bare.stopped)

        res_cancel = await _collect(
            self.plugin.handle_pending_edit_image(FakeEvent("取消"))
        )
        self.assertIn("已取消", res_cancel[0][1])

        await _collect(self.plugin.generate_image(FakeEvent("/梦羽 向导")))
        res_video = await _collect(
            self.plugin.handle_pending_edit_image(FakeEvent("视频"))
        )
        self.assertIn("rpwan2.2-14B-fast", res_video[0][1])
        self.assertIn("开发者 API", res_video[0][1])
        self.assertEqual(len(self.fake.calls), 0)

    async def test_wizard_subcommand_without_prompt_opens_guide(self) -> None:
        res = await _collect(self.plugin.generate_image(FakeEvent("/梦羽 向导")))
        self.assertIn("二次元/插画系", res[0][1])
        self.assertEqual(len(self.fake.calls), 0)

    async def test_llm_tool_without_model_starts_guide(self) -> None:
        self.config['auto_route'] = False
        res = await _collect(
            self.plugin.llm_generate_image(FakeEvent("用梦羽画一只猫"), "一只猫")
        )
        self.assertIn("🎨 梦羽（当前：", res[0][1])
        self.assertEqual(len(self.fake.calls), 0)

    def enable_ai(self):
        self.config.update(enable_conversion=True, cooldown_seconds=0, convert_retries=0)
        self.context.get_current_chat_provider_id = AsyncMock(return_value='test-provider')
        self.context.llm_generate = AsyncMock(return_value=SimpleNamespace(
            completion_text='maid, 1girl, solo, standing, maid, best quality, bad anatomy'))

    async def test_one_shot_tool_and_edit(self):
        self.enable_ai()
        self.config['persona_character'] = '丛雨'
        event = FakeEvent('画一张你穿女仆装的电脑壁纸')
        result = await _collect(self.plugin.llm_generate_image(event, event.message_str, count=2))
        self.assertEqual(result[0][0], 'chain')
        self.assertEqual(len(self.fake.calls), 2)
        self.context.llm_generate.assert_awaited_once()
        call = self.fake.calls[0]
        self.assertEqual((call['model_index'], call['width'], call['height']), (11, 1344, 768))
        self.assertIn('murasame (senren)', call['prompt'])
        self.assertEqual(call['prompt'].count('best quality'), 1)
        self.assertNotIn('bad anatomy', call['prompt'])
        self.assertIn('bad anatomy', call['negative_prompt'])
        await _collect(self.plugin.llm_generate_image(event, event.message_str, count=2))
        self.assertEqual(len(self.fake.calls), 2)
        self.context.llm_generate.return_value.completion_text = '把背景换成咖啡馆，其余不变。'
        await _collect(self.plugin.llm_generate_image(FakeEvent('换背景'), '把背景换成咖啡馆', action='edit'))
        self.assertEqual(self.fake.calls[-1]['image_source'], self.fake.return_url)
        self.assertEqual(self.fake.calls[-1]['model_index'], 15)
        self.assertIn('丛雨', self.plugin._previous(self.plugin._pending_key(event)).scene)

    async def test_preview_memory_and_replay(self):
        self.enable_ai()
        async def command(text, sender='u1'):
            return await _collect(self.plugin.generate_image(FakeEvent('/梦羽 ' + text, sender_id=sender)))
        result = await command('转换 女仆 --level 1 --neg "blur"')
        self.assertIn('提示词预览', result[0][1])
        self.assertFalse(self.fake.calls)
        self.assertFalse(await _collect(self.plugin.handle_pending_edit_image(FakeEvent('生成', sender_id='u2'))))
        await _collect(self.plugin.handle_pending_edit_image(FakeEvent('扩写')))
        self.assertEqual(self.context.llm_generate.await_count, 2)
        await _collect(self.plugin.handle_pending_edit_image(FakeEvent('生成')))
        self.assertEqual(self.fake.calls[0]['negative_prompt'], 'blur')
        self.assertIn('暂无', (await command('原文', 'u2'))[0][1])
        self.assertEqual((await command('原文'))[0][1], '女仆')
        await command('复现')
        self.assertEqual(self.fake.calls[-1]['seed'], 777)
        await command('重画')
        self.assertEqual(self.fake.calls[-1]['seed'], -1)
        self.assertEqual(self.context.llm_generate.await_count, 2)
        await command('换模型 4')
        self.assertEqual(self.fake.calls[-1]['model_index'], 4)
        self.assertIn('pencil drawing', self.fake.calls[-1]['prompt'])
        await command('清除')
        self.assertIn('暂无', (await command('参数'))[0][1])

    async def test_conversion_failure_and_raw(self):
        self.config.update(enable_conversion=True)
        result = await _collect(self.plugin.generate_image(FakeEvent('/梦羽 小猫')))
        self.assertIn('失败', result[0][1])
        self.assertFalse(self.fake.calls)
        await _collect(self.plugin.generate_image(FakeEvent('/梦羽 小猫 --raw')))
        self.assertIn('小猫', self.fake.calls[0]['prompt'])

    async def test_confirm_before_charge(self):
        self.enable_ai()
        self.config['confirm_generation'] = True
        await _collect(self.plugin.generate_image(FakeEvent('/梦羽 小猫 --m 3')))
        self.assertFalse(self.fake.calls)
        await _collect(self.plugin.handle_pending_edit_image(FakeEvent('生成')))
        self.assertEqual(len(self.fake.calls), 1)
        self.context.llm_generate.assert_awaited_once()

    async def test_edit_commands_reject_non_edit_model(self):
        ev = FakeEvent(
            '/梦羽改图 把背景换成夜景 --m 11',
            components=[StubImage(url='https://example.com/a.jpg')],
        )
        res = await _collect(self.plugin.edit_image(ev))
        self.assertIn('Qwen Image Edit', res[0][1])
        self.assertFalse(self.fake.calls)

        ev2 = FakeEvent(
            '把背景换成夜景', components=[StubImage(url='https://example.com/a.jpg')]
        )
        res2 = await _collect(
            self.plugin.llm_generate_image(ev2, '把背景换成夜景', model_index=11)
        )
        self.assertIn('不支持图片输入', res2[0][1])
        self.assertFalse(self.fake.calls)

        # 显式选择 15 仍可正常改图
        ev3 = FakeEvent(
            '/梦羽改图 把背景换成夜景 --m 15',
            components=[StubImage(url='https://example.com/a.jpg')],
        )
        await _collect(self.plugin.edit_image(ev3))
        self.assertEqual(self.fake.calls[-1]['model_index'], 15)
        self.assertEqual(self.fake.calls[-1]['image_source'], 'https://example.com/a.jpg')

    async def test_tool_tolerates_null_and_string_numbers(self):
        ev = FakeEvent('生成一张写实风格的小猫')
        res = await _collect(self.plugin.llm_generate_image(
            ev, '写实风格的小猫', model_index='11', width='1024', height=None,
            steps=None, cfg=None, negative_prompt='  ', seed=None,
            enhancement=None, count=None, action=None, style=None, aspect_ratio=None,
        ))
        self.assertEqual(res[0][0], 'chain')
        call = self.fake.calls[-1]
        self.assertEqual(call['model_index'], 11)
        self.assertEqual((call['width'], call['height']), (1024, 1216))
        self.assertIn('low quality', call['negative_prompt'])

    async def test_preview_reply_accepts_punctuation(self):
        self.enable_ai()
        await _collect(self.plugin.generate_image(FakeEvent('/梦羽 转换 一只猫')))
        self.assertFalse(self.fake.calls)
        ev = FakeEvent('生成。')
        self.assertTrue(self.plugin.has_pending_guide(ev))
        await _collect(self.plugin.handle_pending_edit_image(ev))
        self.assertTrue(ev.stopped)
        self.assertEqual(len(self.fake.calls), 1)

    async def test_empty_generation_restores_cooldown(self):
        async def empty(*args, **kwargs):
            self.fake.calls.append({"empty": True})
            return []

        self.fake.generate = empty
        res = await _collect(self.plugin.generate_image(FakeEvent('/梦羽 小猫')))
        self.assertIn('没有返回图片', res[0][1])
        res2 = await _collect(self.plugin.generate_image(FakeEvent('/梦羽 小狗')))
        self.assertIn('没有返回图片', res2[0][1])
        self.assertEqual(len(self.fake.calls), 2)

    async def test_tool_preview_detects_edit_and_uses_previous(self):
        self.enable_ai()
        await _collect(self.plugin.llm_generate_image(FakeEvent('画一只猫'), '一只猫'))
        self.assertEqual(self.fake.calls[-1]['model_index'], 11)
        made = len(self.fake.calls)
        ev = FakeEvent('只预览把背景换成夜景')
        res = await _collect(
            self.plugin.llm_generate_image(ev, '把背景换成夜景', action='preview')
        )
        self.assertIn('提示词预览', res[0][1])
        self.assertEqual(len(self.fake.calls), made)
        draft = self.plugin._previews.get(self.plugin._pending_key(ev))
        self.assertIsNotNone(draft)
        self.assertEqual(
            (draft.model, draft.source),
            (15, 'https://cdn.example.com/generated.png'),
        )
        await _collect(self.plugin.handle_pending_edit_image(FakeEvent('生成')))
        self.assertEqual(
            (self.fake.calls[-1]['model_index'], self.fake.calls[-1]['image_source']),
            (15, 'https://cdn.example.com/generated.png'),
        )

    async def test_wizard_log_scenario_survives_stop_event(self) -> None:
        # 复现完整向导日志：梦羽 向导 -> 1(二次元) -> 1(生图) -> 3(NoobAI) -> 1girl，全消息监听器会先 stop_event()
        await _collect(self.plugin.generate_image(FakeEvent("/梦羽 向导")))
        res_op = await _collect(self.plugin.handle_pending_edit_image(FakeEvent("1")))
        self.assertIn("1. 生图", res_op[0][1])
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

    async def test_wizard_numeric_realistic_category_and_english_my_prompt(self) -> None:
        await _collect(self.plugin.generate_image(FakeEvent("/梦羽 向导")))
        res_op = await _collect(self.plugin.handle_pending_edit_image(FakeEvent("2")))
        self.assertIn("写实/通用系", res_op[0][1])
        self.assertIn("1. 生图", res_op[0][1])
        res_model = await _collect(self.plugin.handle_pending_edit_image(FakeEvent("1")))
        self.assertIn("Moss Image", res_model[0][1])
        res_prompt = await _collect(self.plugin.handle_pending_edit_image(FakeEvent("13")))
        self.assertIn("请发送提示词", res_prompt[0][1])
        res_img = await _collect(self.plugin.handle_pending_edit_image(FakeEvent("my cat on sofa")))
        self.assertEqual(res_img[-1][0], "chain")
        self.assertEqual(self.fake.calls[-1]["model_index"], 13)
        self.assertEqual(self.fake.calls[-1]["prompt"], "my cat on sofa")

    async def test_wizard_edit_inline_url_and_bare_url_followup(self) -> None:
        await _collect(self.plugin.generate_image(FakeEvent("/梦羽 向导")))
        await _collect(self.plugin.handle_pending_edit_image(FakeEvent("1")))
        await _collect(self.plugin.handle_pending_edit_image(FakeEvent("2")))
        res1 = await _collect(
            self.plugin.handle_pending_edit_image(FakeEvent("https://example.com/a.jpg"))
        )
        self.assertIn("已收到图片链接", res1[0][1])
        self.assertFalse(self.fake.calls)
        res2 = await _collect(
            self.plugin.handle_pending_edit_image(FakeEvent("把背景换成夜景"))
        )
        self.assertEqual(res2[-1][0], "chain")
        self.assertEqual(self.fake.calls[-1]["image_source"], "https://example.com/a.jpg")
        self.assertEqual(self.fake.calls[-1]["prompt"], "把背景换成夜景")

        self.plugin._cooldowns.clear()
        await _collect(self.plugin.generate_image(FakeEvent("/梦羽 向导")))
        await _collect(self.plugin.handle_pending_edit_image(FakeEvent("2")))
        await _collect(self.plugin.handle_pending_edit_image(FakeEvent("2")))
        res3 = await _collect(
            self.plugin.handle_pending_edit_image(FakeEvent("换成雨天 https://example.com/b.jpg"))
        )
        self.assertEqual(res3[-1][0], "chain")
        self.assertEqual(self.fake.calls[-1]["image_source"], "https://example.com/b.jpg")
        self.assertEqual(self.fake.calls[-1]["prompt"], "换成雨天")

    async def test_wizard_preserves_initial_inline_options(self) -> None:
        await _collect(self.plugin.generate_image(FakeEvent("/梦羽 向导 --ar 16:9")))
        await _collect(self.plugin.handle_pending_edit_image(FakeEvent("写实")))
        await _collect(self.plugin.handle_pending_edit_image(FakeEvent("生图")))
        await _collect(self.plugin.handle_pending_edit_image(FakeEvent("14")))
        await _collect(self.plugin.handle_pending_edit_image(FakeEvent("夕阳海滩")))
        call = self.fake.calls[-1]
        self.assertEqual((call["model_index"], call["width"], call["height"]), (14, 1280, 720))

    async def test_last_image_ttl_and_inline_img_ssrf_guard(self) -> None:
        self.config["cooldown_seconds"] = 0
        self.config["enable_memory"] = False
        await _collect(self.plugin.generate_image(FakeEvent("/梦羽 猫 --m 11")))
        res_edit = await _collect(
            self.plugin.llm_generate_image(FakeEvent("把背景换成雪地"), "把背景换成雪地")
        )
        self.assertEqual(res_edit[-1][0], "chain")
        self.assertEqual(self.fake.calls[-1]["image_source"], self.fake.return_url)

        key = self.plugin._pending_key(FakeEvent(""))
        # 即使开启记忆且历史未过期，last_image_ttl 过期后也不再用旧图链改图
        self.config["enable_memory"] = True
        await _collect(self.plugin.generate_image(FakeEvent("/梦羽 猫 --m 11")))
        self.assertIsNotNone(self.plugin._previous(key))
        self.plugin._last_generated[key].expires_at = 0
        res_expired = await _collect(
            self.plugin.llm_generate_image(FakeEvent("把背景换成雪地"), "把背景换成雪地", action="edit")
        )
        self.assertIn("发送要编辑的图片", res_expired[0][1])

        res_url = await _collect(
            self.plugin.llm_generate_image(
                FakeEvent("把衣服换成红色 https://example.com/input.jpg"),
                "把衣服换成红色",
                action="edit",
            )
        )
        self.assertEqual(res_url[-1][0], "chain")
        self.assertEqual(self.fake.calls[-1]["image_source"], "https://example.com/input.jpg")

        res_ssrf = await _collect(
            self.plugin.edit_image(FakeEvent("/梦羽改图 修图 --img http://127.0.0.1:8080/secret.png"))
        )
        self.assertIn("公网", res_ssrf[0][1])

    async def test_preview_expand_failure_preserves_draft(self) -> None:
        self.enable_ai()
        await _collect(self.plugin.generate_image(FakeEvent("/梦羽 转换 小猫")))
        self.context.llm_generate.side_effect = RuntimeError("fail")
        res_fail = await _collect(self.plugin.handle_pending_edit_image(FakeEvent("扩写")))
        self.assertIn("失败", res_fail[0][1])
        self.context.llm_generate.side_effect = None
        res_ok = await _collect(self.plugin.handle_pending_edit_image(FakeEvent("生成")))
        self.assertEqual(res_ok[-1][0], "chain")
        self.assertEqual(len(self.fake.calls), 1)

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

    async def test_proxy_check_and_live_probe_commands(self) -> None:
        from core.client import ProbeItem, ProxyCheckReport

        ok_report = ProxyCheckReport(
            api_ok=True,
            hf_ok=True,
            trust_env=True,
            proxy_env="HTTPS_PROXY=http://127.0.0.1:7890",
            api_probe=ProbeItem(True, "可达且未被 Cloudflare 拦截（HTTP 400）", 42, cf_ray="123-SJC"),
            hf_probe=ProbeItem(True, "可达（HTTP 200）", 85),
        )
        self.fake.check_proxy = AsyncMock(return_value=ok_report)

        res_free = await _collect(self.plugin.generate_image(FakeEvent("/梦羽 代理")))
        self.assertEqual(len(self.fake.calls), 0)
        self.assertIn("SJC", res_free[0][1])
        self.assertIn("代理通道可用", res_free[0][1])

        res_status = await _collect(self.plugin.generate_image(FakeEvent("/梦羽 状态")))
        self.assertIn("SJC", res_status[0][1])
        self.assertIn("127.0.0.1:7890", res_status[0][1])

        res_group_non_admin = await _collect(
            self.plugin.generate_image(FakeEvent("/梦羽 代理 实测", group_id="g1", admin=False))
        )
        self.assertIn("仅管理员", res_group_non_admin[0][1])
        self.assertEqual(len(self.fake.calls), 0)

        res_live = await _collect(self.plugin.generate_image(FakeEvent("/梦羽 代理 实测 14")))
        self.assertEqual(len(self.fake.calls), 1)
        self.assertEqual(
            (self.fake.calls[0]["model_index"], self.fake.calls[0]["width"], self.fake.calls[0]["steps"]),
            (14, 512, 8),
        )
        self.assertEqual(res_live[-1][0], "chain")

        blocked_report = ProxyCheckReport(
            api_ok=False,
            hf_ok=True,
            trust_env=True,
            proxy_env="",
            api_probe=ProbeItem(False, "被 Cloudflare 人机验证拦截（HTTP 403）", 30, cf_ray="456-NRT", cf_blocked=True),
            hf_probe=ProbeItem(True, "可达（HTTP 200）", 50),
        )
        self.fake.check_proxy = AsyncMock(return_value=blocked_report)
        res_blocked = await _collect(self.plugin.generate_image(FakeEvent("/梦羽 代理 实测")))
        self.assertEqual(len(self.fake.calls), 1)
        self.assertIn("Cloudflare", res_blocked[0][1])
        self.assertIn("NRT", res_blocked[0][1])

    async def test_proxy_settings_trigger_client_hot_reload(self) -> None:
        built = []
        original_build = MengyuAiPlugin._build_client

        def capture(settings):
            built.append((settings.proxy_url, settings.proxy_follow_env))
            return FakeClient()

        MengyuAiPlugin._build_client = staticmethod(capture)
        try:
            self.config["proxy_url"] = "http://192.168.1.13:7890"
            self.config["proxy_follow_env"] = False
            await self.plugin._sync_settings()
            self.assertEqual(built[-1], ("http://192.168.1.13:7890", False))

            self.config["proxy_url"] = ""
            await self.plugin._sync_settings()
            self.assertEqual(built[-1], ("", False))
        finally:
            MengyuAiPlugin._build_client = original_build

    async def test_generate_prompt_tool_and_command(self) -> None:
        self.enable_ai()
        self.context.llm_generate.return_value = SimpleNamespace(
            completion_text="1girl, solo, murasame (senren), green hair, kimono, holding lantern, night"
        )
        res_tool = await self.plugin.llm_generate_prompt(
            FakeEvent("帮我生成穿和服的丛雨英文提示词"),
            "穿和服的丛雨在夜晚提着灯笼",
        )
        self.assertEqual(len(self.fake.calls), 0)
        self.assertIn("masterpiece, best quality", res_tool)
        self.assertIn("murasame (senren)", res_tool)
        self.assertIn("负面：", res_tool)

        self.context.llm_generate.return_value = SimpleNamespace(
            completion_text="A glowing cyberpunk feather emblem logo in neon blue and purple, minimalist geometric vector style"
        )
        res_natural = await self.plugin.llm_generate_prompt(
            FakeEvent("帮我生成插件 logo 英文提示词"),
            "赛博朋克羽毛徽章 logo",
            prompt_format="natural",
        )
        self.assertEqual(len(self.fake.calls), 0)
        self.assertIn("english_natural", res_natural)
        self.assertIn("cyberpunk feather emblem logo", res_natural)

        self.context.llm_generate.return_value = SimpleNamespace(
            completion_text="1girl, solo, blue eyes, smiling, cherry blossoms"
        )
        res_cmd = await _collect(
            self.plugin.generate_image(FakeEvent("/梦羽 生成提示词 樱花树下的蓝眼少女 --m 3"))
        )
        self.assertEqual(len(self.fake.calls), 0)
        self.assertIn("NoobAIXL V1.1", res_cmd[0][1])
        self.assertIn("absurdres", res_cmd[0][1])
        self.assertIsNone(self.plugin._previews.get(self.plugin._pending_key(FakeEvent(""))))

    async def test_wizard_option_4_prompt_optimization_flow(self) -> None:
        self.enable_ai()
        menu = await _collect(self.plugin.generate_image(FakeEvent("/梦羽 向导")))
        self.assertIn("4. 提示词优化", menu[0][1])

        entered = await _collect(self.plugin.handle_pending_edit_image(FakeEvent("4")))
        self.assertIn("提示词优化", entered[0][1])
        self.assertEqual(len(self.fake.calls), 0)

        self.context.llm_generate.return_value = SimpleNamespace(
            completion_text="1girl, solo, murasame (senren), kimono, eating, warm lighting"
        )
        first = await _collect(self.plugin.handle_pending_edit_image(FakeEvent("穿和服的丛雨在吃饭")))
        self.assertEqual(len(self.fake.calls), 0)
        self.assertIn("murasame (senren)", first[0][1])
        self.assertIn("回复「生成」", first[0][1])

        self.context.llm_generate.return_value = SimpleNamespace(
            completion_text="1girl, solo, murasame (senren), kimono, cherry blossoms, night, lantern"
        )
        tweaked = await _collect(self.plugin.handle_pending_edit_image(FakeEvent("加上樱花，换成夜晚")))
        self.assertEqual(len(self.fake.calls), 0)
        self.assertIn("cherry blossoms", tweaked[0][1])

        self.context.llm_generate.return_value = SimpleNamespace(
            completion_text="A serene anime illustration of Murasame under cherry blossoms at night"
        )
        natural = await _collect(self.plugin.handle_pending_edit_image(FakeEvent("自然语言")))
        self.assertEqual(len(self.fake.calls), 0)
        self.assertIn("english_natural", natural[0][1])

        drawn = await _collect(self.plugin.handle_pending_edit_image(FakeEvent("生成")))
        self.assertEqual(len(self.fake.calls), 1)
        self.assertEqual(drawn[-1][0], "chain")
        self.assertNotIn(self.plugin._pending_key(FakeEvent("")), self.plugin._guides)

        # 测试联动开启时「GPT画」直接把优化后的英文提示词交给 bridge.draw_with_gpt
        gpt_calls = []

        async def fake_draw_gpt(ev, prompt, *, original):
            self.assertTrue(original)
            gpt_calls.append(prompt)
            yield ev.plain_result("gpt-drawn")

        self.plugin._image_bridge = SimpleNamespace(
            can_draw_with_gpt=lambda: True,
            draw_with_gpt=fake_draw_gpt,
        )
        await _collect(self.plugin.generate_image(FakeEvent("/梦羽 向导")))
        await _collect(self.plugin.handle_pending_edit_image(FakeEvent("4")))
        self.context.llm_generate.return_value = SimpleNamespace(
            completion_text="1girl, solo, blue dress, sunset"
        )
        opt = await _collect(self.plugin.handle_pending_edit_image(FakeEvent("蓝裙少女在夕阳下")))
        self.assertIn("GPT画", opt[0][1])
        gpt_res = await _collect(self.plugin.handle_pending_edit_image(FakeEvent("GPT画")))
        self.assertEqual(gpt_res[0][1], "gpt-drawn")
        self.assertEqual(len(gpt_calls), 1)
        self.assertIn("blue dress", gpt_calls[0])

    async def test_quick_menu_one_step_and_last_model_memory(self) -> None:
        self.config["cooldown_seconds"] = 0
        self.config["disabled_models"] = "3"
        menu = await _collect(self.plugin.handle_pending_edit_image(FakeEvent("梦羽")))
        self.assertIn("🎨 梦羽（当前：[11] MiaoMiao Harem 1.75）", menu[0][1])
        self.assertIn("换模型 / 改图 / 提示词 / 取消", menu[0][1])

        # 交互式切换模型：展示全部 0~15 全称（跳过 disabled_models 中的 3）
        switch_menu = await _collect(self.plugin.handle_pending_edit_image(FakeEvent("换模型")))
        self.assertIn("切换模型", switch_menu[0][1])
        self.assertIn("11. MiaoMiao Harem 1.75 ⭐当前", switch_menu[0][1])
        self.assertIn(" 0. MiaoMiao RealSkin Anima v1.1", switch_menu[0][1])
        self.assertIn("15. Qwen Image Edit2511版（改图）", switch_menu[0][1])
        self.assertNotIn(" 3. NoobAIXL V1.1", switch_menu[0][1])

        # 选中模型 0 后立即记住，下次直接默认使用 [0] 全称
        picked = await _collect(self.plugin.handle_pending_edit_image(FakeEvent("0")))
        self.assertIn("已选模型 [0] MiaoMiao RealSkin Anima v1.1", picked[0][1])
        self.assertEqual(len(self.fake.calls), 0)
        res1 = await _collect(self.plugin.handle_pending_edit_image(FakeEvent("坂田银时吃火锅")))
        self.assertEqual(res1[-1][0], "chain")
        self.assertEqual(self.fake.calls[-1]["model_index"], 0)
        self.assertIn("坂田银时吃火锅", self.fake.calls[-1]["prompt"])

        # 下次打开快速菜单，默认已切换为上次选择的 [0] 全称
        menu2 = await _collect(self.plugin.handle_pending_edit_image(FakeEvent("梦羽")))
        self.assertIn("当前：[0] MiaoMiao RealSkin Anima v1.1", menu2[0][1])
        # 直接发描述即用 [0] 出图
        res2 = await _collect(self.plugin.handle_pending_edit_image(FakeEvent("小猫")))
        self.assertEqual(res2[-1][0], "chain")
        self.assertEqual(self.fake.calls[-1]["model_index"], 0)

        # 别名一步出图也仍可用
        await _collect(self.plugin.handle_pending_edit_image(FakeEvent("梦羽")))
        res3 = await _collect(self.plugin.handle_pending_edit_image(FakeEvent("moss 森林")))
        self.assertEqual(res3[-1][0], "chain")
        self.assertEqual(self.fake.calls[-1]["model_index"], 13)

    async def test_leading_model_shorthand_and_measure_word_guard(self) -> None:
        self.config["cooldown_seconds"] = 0
        res1 = await _collect(self.plugin.generate_image(FakeEvent("/梦羽 0 坂田银时吃火锅")))
        self.assertEqual(res1[-1][0], "chain")
        self.assertEqual(self.fake.calls[-1]["model_index"], 0)
        self.assertIn("坂田银时吃火锅", self.fake.calls[-1]["prompt"])

        # 「2 只猫」应视为描述而非模型 2
        res2 = await _collect(self.plugin.generate_image(FakeEvent("/梦羽 2 只猫")))
        self.assertEqual(res2[-1][0], "chain")
        self.assertNotEqual(self.fake.calls[-1]["model_index"], 2)
        self.assertIn("2 只猫", self.fake.calls[-1]["prompt"])

    async def test_500_retry_switch_and_has_pending_guide(self) -> None:
        from core.errors import ApiError

        self.config["cooldown_seconds"] = 0
        self.config["disabled_models"] = "3"
        self.enable_ai()

        orig_generate = self.fake.generate

        async def fail_on_3(*args, **kwargs):
            if kwargs.get("model_index") == 3:
                raise ApiError("生图服务异常（HTTP 500）：图像生成失败: 生成图片失败", status_code=500)
            return await orig_generate(*args, **kwargs)

        self.fake.generate = fail_on_3
        res_fail = await _collect(self.plugin.generate_image(FakeEvent("/梦羽 小猫 --m 3")))
        self.assertIn("生成失败", res_fail[0][1])
        self.assertIn("「换 0」", res_fail[0][1])
        self.assertFalse(self.plugin.has_pending_guide(FakeEvent("普通聊天")))
        self.assertTrue(self.plugin.has_pending_guide(FakeEvent("换 0")))

        calls_before = self.context.llm_generate.await_count
        ev_retry = FakeEvent("换 0")
        res_ok = await _collect(self.plugin.handle_pending_edit_image(ev_retry))
        self.assertTrue(ev_retry.stopped)
        self.assertEqual(res_ok[-1][0], "chain")
        self.assertEqual(self.fake.calls[-1]["model_index"], 0)
        # 重试复用已转换提示词，不额外调用聊天模型
        self.assertEqual(self.context.llm_generate.await_count, calls_before)

    async def test_disabled_models_routing_and_auto_fallback_on_500(self) -> None:
        from core.errors import ApiError

        self.config["cooldown_seconds"] = 0
        self.config["disabled_models"] = "3"
        self.config["fallback_models"] = "0,11"
        # 多人/复杂场景原本会路由到 3，禁用后应跳过
        self.assertNotEqual(self.plugin.engine.route("两个女孩合照"), 3)

        orig_generate = self.fake.generate

        async def fail_on_3(*args, **kwargs):
            if kwargs.get("model_index") == 3:
                raise ApiError("生图服务异常（HTTP 500）：图像生成失败: 生成图片失败", status_code=500)
            return await orig_generate(*args, **kwargs)

        self.fake.generate = fail_on_3
        res = await _collect(self.plugin.generate_image(FakeEvent("/梦羽 小猫 --m 3")))
        self.assertEqual(res[-1][0], "chain")
        self.assertEqual(self.fake.calls[-1]["model_index"], 0)
        caption = res[-1][1][0].text
        self.assertIn("已自动改用", caption)
        self.assertIn("[3]", caption)

        # ZeroGPU 配额错误不应触发自动回退
        async def fail_zerogpu(*args, **kwargs):
            raise ApiError("生图服务异常（HTTP 500）：ZeroGPU runs limit", status_code=500)

        self.fake.generate = fail_zerogpu
        res_zg = await _collect(self.plugin.generate_image(FakeEvent("/梦羽 小猫 --m 3")))
        self.assertIn("生成失败", res_zg[0][1])
        self.assertNotIn("已自动改用", res_zg[0][1])
        self.assertNotIn(self.plugin._pending_key(FakeEvent("")), self.plugin._guides)

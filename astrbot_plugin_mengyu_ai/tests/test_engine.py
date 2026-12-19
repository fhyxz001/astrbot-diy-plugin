from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.errors import ConfigError
from core.model_router import infer_size
from core.models import MODELS_BY_INDEX
from core.prompt_engine import PromptEngine, looks_like_tags
from core.prompt_profiles import PROFILES, apply_profile


class EngineTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.cfg = {'convert_retries': 0}
        self.llm = AsyncMock(return_value=SimpleNamespace(completion_text='1girl, solo, maid, smile'))
        context = SimpleNamespace(llm_generate=self.llm,
                                  get_current_chat_provider_id=AsyncMock(return_value='chat'))
        self.engine = PromptEngine(context, self.cfg, Path(directory.name))

    def test_routes(self):
        self.assertEqual(set(PROFILES), set(MODELS_BY_INDEX))
        for description, index in [('女仆', 11), ('丛雨穿女仆装', 11), ('宣传海报', 14),
                                   ('日系街拍', 13), ('唯美插画', 5), ('水彩画', 4),
                                   ('二次元双人合照', 3), ('高对比度二次元', 1),
                                   ('真实皮肤质感', 0), ('像素游戏', 2), ('Wainsfw', 8)]:
            self.assertEqual(self.engine.route(description), index, description)
        self.assertEqual(self.engine.route('丛雨', 'pixel'), 2)
        self.assertEqual(self.engine.route('画水彩森林，不要像素风'), 4)
        self.assertEqual(self.engine.route('8bit游戏地图'), 2)
        self.assertEqual(self.engine.route('画一张1024像素的插画'), 11)
        self.assertEqual(self.engine.route('wainsfw v15'), 10)
        self.assertEqual(self.engine.route('v16 风格'), 9)
        self.cfg.update(anime_model=0, realistic_model=14, custom_routes='{"森林":4,"森林风景":2}')
        self.assertEqual(self.engine.route('森林风景'), 2)
        self.assertEqual(self.engine.route('猫咪摄影'), 14)
        self.assertEqual(self.engine.route('猫咪'), 0)
        self.cfg['custom_routes'] = '{"改图":15}'
        with self.assertRaises(ConfigError):
            self.engine.route('改图')
        self.cfg['auto_route'] = False
        self.assertEqual(self.engine.route('猫咪摄影'), 0)
        self.cfg['auto_route'] = True
        self.cfg.pop('custom_routes', None)
        self.cfg.pop('realistic_model', None)
        self.cfg.pop('anime_model', None)
        self.assertEqual(self.engine.route('画水彩森林，不要像素画'), 4)
        self.assertEqual(self.engine.route('水彩画风格。新要求优先：换成写实照片'), 13)

    def test_aspect(self):
        self.assertEqual(infer_size('画一张电脑壁纸', 11), (1344, 768))
        self.assertEqual(infer_size('山川风景手机壁纸', 14), (768, 1344))
        self.assertEqual(infer_size('全身立绘', 13), (832, 1216))
        self.assertEqual(infer_size('情侣头像', 11), (1024, 1024))
        self.assertEqual(infer_size('电脑壁纸。新要求优先：改成手机壁纸', 11), (768, 1344))
        for text in ('时间 11:1', '比例 19:16', '尺寸 16:90'):
            self.assertIsNone(infer_size(text, 11), text)
        for index in [2, 15, 16, 17]:
            self.assertIsNone(infer_size('电脑壁纸', index))

    async def test_character_tags_and_cache_scope(self):
        desc = '丛雨穿女仆装，电脑壁纸'
        self.cfg['default_negative_prompt'] = 'low quality, logo'
        p = await self.engine.prepare('session', desc, 11)
        self.assertEqual((p.size, p.strategy, p.level), ((1344, 768), 'danbooru', 2))
        self.assertTrue(p.prompt.startswith('masterpiece, best quality, 1girl, solo'))
        self.assertIn('murasame', p.prompt)
        self.assertIn('maid', p.prompt)
        self.assertIn('logo', p.negative)
        self.assertEqual(p.negative.count('low quality'), 1)
        hints = json.loads(json.loads(self.llm.await_args.kwargs['prompt'])['hints'])
        self.assertEqual(hints['characters'][0]['name'], '丛雨')
        self.assertEqual(hints['max_tags'], 45)
        self.assertEqual(await self.engine.prepare('session', desc, 11), p)
        self.llm.assert_awaited_once()
        await self.engine.prepare('session', desc, 12)
        self.assertEqual(self.llm.await_count, 2)

    async def test_preformatted_and_raw(self):
        self.assertTrue(looks_like_tags('1girl, solo, maid'))
        self.assertFalse(looks_like_tags('A cat, a table and a cup'))
        self.assertFalse(looks_like_tags('1girl，穿女仆装'))
        result = await self.engine.prepare('s', '1girl, solo, maid, maid', 3)
        self.assertEqual(result.prompt.count('maid'), 1)
        self.assertTrue(result.prompt.startswith('masterpiece, best quality, newest, absurdres, '))
        result = await self.engine.prepare('s', 'Pixel_Art, cat', 2, level=0, negative='')
        self.assertEqual((result.prompt, result.negative), ('Pixel_Art, cat', ''))
        self.cfg.update(enable_conversion=False, use_model_presets=False, auto_aspect=False)
        result = await self.engine.prepare('s', '一个头像', 11)
        self.assertEqual((result.prompt, result.negative, result.level, result.size), ('一个头像', '', 0, None))
        self.llm.assert_not_awaited()

    async def test_errors_and_fallback(self):
        self.llm.side_effect = RuntimeError('fail')
        with self.assertRaises(ConfigError):
            await self.engine.prepare('s', '橘猫', 11)
        for index in (13, 14, 15):
            result = await self.engine.prepare('s', '原始文字', index)
            self.assertEqual((result.prompt, result.negative), ('原始文字', ''))

    async def test_model_switch_and_stripping_quality(self):
        self.llm.return_value.completion_text = 'masterpiece, 1girl, solo, red dress, bad hands, newest'
        for index in (8, 9, 10):
            p = await self.engine.prepare('s', '红裙女孩', index, negative='stamp')
            self.assertEqual((p.prompt, p.negative), ('1girl, solo, red dress', 'stamp'))
        p = await self.engine.prepare('s', '红裙女孩', 4)
        self.assertTrue(p.prompt.startswith('pencil drawing, sketch, watercolor, 1girl'))
        self.cfg.update(auto_style=False, auto_negative=False)
        p = await self.engine.prepare('s', '红裙女孩', 2)
        self.assertEqual((p.prompt, p.negative), ('1girl, solo, red dress', ''))

    def test_custom_profiles(self):
        self.cfg.update(custom_profiles='{"11":{"quality":"newest", "style":["ink"], '
                                        '"negative":["text","blurry","logo"]}}')
        result = apply_profile(11, 'ink, cat', '文字海报，浅景深', None, self.cfg)
        self.assertEqual(result, ('newest, ink, cat', 'logo'))
        self.cfg.update(auto_quality=False, auto_negative=False, auto_style=False)
        self.assertEqual(apply_profile(11, 'cat', '', None, self.cfg), ('cat', ''))
        self.cfg['custom_profiles'] = 'bad json'
        with self.assertRaises(ConfigError):
            apply_profile(11, 'cat', '', None, self.cfg)
        self.cfg['custom_profiles'] = '   '
        self.assertEqual(apply_profile(11, 'cat', '', None, self.cfg), ('cat', ''))

    def test_negative_conflict_respects_negated_intent(self):
        cfg: dict = {}
        self.assertNotIn('blurry', apply_profile(11, 'cat', '浅景深人像', None, cfg)[1])
        self.assertIn('blurry', apply_profile(11, 'cat', '不要模糊', None, cfg)[1])
        cfg['custom_profiles'] = '{"11":{"negative":["text","blurry"]}}'
        self.assertEqual(apply_profile(11, 'cat', '不要文字', None, cfg)[1], 'text, blurry')
        self.assertEqual(apply_profile(11, 'cat', '文字海报', None, cfg)[1], 'blurry')
        self.assertEqual(apply_profile(11, 'cat', 'no text, bokeh', None, cfg)[1], 'text')

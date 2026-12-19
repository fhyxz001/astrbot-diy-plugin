from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.character_manager import CharacterManager
from core.tag_processor import TagProcessor
from core.tag_validator import _cache, catalog


class TestTags(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.directory = Path(work.name)
        self.config = {}
        self.roles = CharacterManager(self.config, self.directory)
        self.processor = TagProcessor(self.config)

    async def process(self, content, description='', limit=50):
        result = await self.processor.process(content, description, self.roles.match(description), limit)
        return result.split(', ') if result else []

    def test_all_builtin_character_tags_verified(self):
        categories, aliases = catalog()
        self.assertGreater(len(categories), 80000)
        self.assertGreater(len(aliases), 17000)
        for role in self.roles._characters().values():
            self.assertEqual(categories[role['character_tag']], 'characters')
            self.assertEqual(categories[role['copyright_tag']], 'copyright')
            for key in ('appearance_tags', 'signature_tags', 'default_outfit_tags'):
                self.assertTrue(all(categories[tag] == 'tags' for tag in role[key]))

    async def test_character_details_and_custom_override(self):
        self.assertIn('丛雨', self.roles.command('角色列表'))
        self.assertIn('murasame (senren)', self.roles.command('角色详情 丛雨'))
        self.assertIn('murasame (senren)', self.roles.command('角色详情\u3000丛雨'))
        self.assertIn('已保存', self.roles.command('添加角色 云雀 | fictional bird | short hair, blue eyes'))
        other = CharacterManager({}, self.directory)
        self.assertEqual(other.match('画一张云雀')[0]['appearance_tags'], ['short hair', 'blue eyes'])
        self.assertIn('已删除', other.command('删除角色 云雀'))
        self.assertEqual(self.roles.match('云雀'), [])
        self.config['custom_characters'] = '{"丛雨":{"character_tag":"custom hero","preferred_model":0},"空":{"character_tag":"___"},"坏别名":{"character_tag":"valid_tag","aliases":["___"]}}'
        self.assertEqual(self.roles.match('丛雨')[0]['preferred_model'], 0)
        self.assertEqual(self.roles.match('画一只猫'), [])
        self.config['use_characters'] = False
        self.assertFalse(self.roles.match('丛雨'))

    async def test_murasame_maid(self):
        result = await self.process(
            'cafe, smile, 1girl, solo, maid, standing, kimono, blue eyes, silver hair, murasame (senren banka)',
            '画一张丛雨穿女仆装',
        )
        self.assertEqual(result[:4], ['1girl', 'solo', 'murasame (senren)', 'senren banka'])
        self.assertEqual(result[-4:], ['maid', 'standing', 'smile', 'cafe'])
        self.assertTrue({'green hair', 'red eyes'} <= set(result))
        self.assertFalse({'blue eyes', 'silver hair', 'kimono'} & set(result))

    async def test_single_conflict_and_overrides(self):
        result = await self.process(
            'front view, looking at viewer, from behind, sitting, standing, glasses, red hair, blue hair, suit, miko',
            '蓝发的八重神子穿西装，坐着，背影，不要眼镜',
        )
        self.assertTrue({'suit', 'blue hair', 'sitting', 'from behind'} <= set(result))
        self.assertFalse({'red hair', 'pink hair', 'standing', 'looking at viewer', 'front view', 'glasses', 'miko'} & set(result))

    async def test_multi_character(self):
        result = await self.process('solo, 2girls, standing, sitting', '蕾姆与初音未来在公园合影')
        self.assertTrue({'2girls', 'standing', 'sitting', 'blue eyes', 'aqua eyes'} <= set(result))
        self.assertNotIn('solo', result)

    async def test_noise_alias_and_order(self):
        result = await self.process('Positive Prompt: standing, long_hair, Long Hair, smile, maid, 1girls, solo, '
                                    '(masterpiece:1.2), best quality, bad hands, 8k, score_9, highres, '
                                    'she is sitting under the tree.\nNegative prompt: sky, tree')
        self.assertEqual(result, ['1girl', 'solo', 'long hair', 'maid', 'standing', 'smile'])
        self.config.update(tag_normalize=False, tag_dedup=False, tag_conflicts=False)
        self.assertEqual(await self.process('Long_Hair, long hair, sitting, standing'),
                         ['Long_Hair', 'long hair', 'sitting', 'standing'])

    async def test_strict_and_whitelist(self):
        self.config.update(tag_validation='strict', tag_whitelist='custom_trigger')
        self.assertEqual(await self.process('qwertyfantasytag, custom trigger, solo, 1girl'),
                         ['1girl', 'solo', 'custom trigger'])
        self.assertEqual(await self.process('indoors, solo, 1girl', limit=2), ['1girl', 'solo'])

    async def test_negated_and_continue_conflicts(self):
        result = await self.process('long hair, short hair, standing, sitting', '不是长发，是短发，不要站着，坐着')
        self.assertTrue({'short hair', 'sitting'} <= set(result))
        self.assertFalse({'long hair', 'standing'} & set(result))
        result2 = await self.process('standing, sitting, day, night', '站着，白天。新要求优先：坐着，晚上')
        self.assertTrue({'sitting', 'night'} <= set(result2))
        self.assertFalse({'standing', 'day'} & set(result2))

    async def test_whitelist_none_and_custom_a_tag(self):
        self.config['tag_whitelist'] = None
        self.assertEqual(await self.process('1girl, none'), ['1girl', 'none'])
        self.config['tag_validation'] = 'strict'
        self.assertEqual(await self.process('1girl, none'), ['1girl'])
        self.config['custom_characters'] = '{"测试":{"character_tag":"a_custom_girl"}}'
        self.assertIn('a custom girl', await self.process('1girl', '画测试'))

    async def test_online_check_is_batched_and_cached(self):
        _cache.clear()
        self.addCleanup(_cache.clear)
        self.config.update(tag_validation='strict', online_tag_check=True)
        response = httpx.Response(200, json=[{'name': 'external_tag', 'category': 0, 'post_count': 10}],
                                  request=httpx.Request('GET', 'https://example.com'))
        with patch('httpx.AsyncClient.get', return_value=response) as get:
            for _ in range(2):
                self.assertEqual(await self.process('1girl, external tag, fakeunknown'), ['1girl', 'external tag'])
            get.assert_awaited_once()
            self.assertEqual(get.await_args.kwargs['params']['search[name_comma]'], 'external_tag,fakeunknown')

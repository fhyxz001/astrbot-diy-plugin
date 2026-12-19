"""Offline integration: real ZIP adapters, no live searches or downloads."""
import asyncio
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from check_modules import Event, host


def message(text, private=True):
    e = Event(text)
    e.is_private_chat = lambda: private
    e.should_call_llm = lambda value: None
    return e


async def run(root):
    host(root)
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'dist' / '丛雨工具箱.zip'))
    from astrbot_plugin_murasame.main import Murasame
    from astrbot_plugin_murasame.modules.azusa.main import AzusaPlugin
    from astrbot_plugin_murasame.modules.copy.main import CopyMangaPlugin
    bot = Murasame(MagicMock(), {'linkage': {'enabled': True}})
    assert hasattr(bot, 'search_manga')
    a = object.__new__(AzusaPlugin)
    c = object.__new__(CopyMangaPlugin)
    a._search_contexts, a._pending, c._search_cache = {}, {}, {}
    a._tool_guard = lambda e: None
    a._per_page = lambda: 10
    a._call_api = AsyncMock(return_value={'items':[{'id':5,'title':'星空'}]})
    c._sync_settings = AsyncMock()
    c.client = SimpleNamespace(search=AsyncMock(return_value={'list':[{'name':'星空','path_word':'sky'}]}))
    local = SimpleNamespace(_cfg_bool=lambda *args: True, _is_private=lambda e: True,
        _fetch_folders=AsyncMock(return_value={'folders':[{'name':'星空 01'}]}))
    bot.active.update(azusa=a, copy=c, library=local)
    e = message('/搜漫画 星空')
    async def route(text):
        return '\n'.join([x async for x in bot.route_message(message(text))])
    first = '\n'.join([x async for x in bot.search_manga(e)])
    assert '梓喵' in first and '星空 01' in first and e.stopped, first
    c.client.search.assert_not_awaited()
    assert a._search_contexts[e.unified_msg_origin].torrent_ids == [5]
    assert '拷贝' in await route('换个源')
    assert c._search_cache[c._session_key(e)].results[0]['path_word'] == 'sky'
    assert '没有更多' in await route('换源')
    assert not await route('/cp 搜索 星空')
    c._catalog_cache = {}
    async def detail(event, index):
        yield 'copy-detail-' + index
    c._do_detail = detail
    assert await route('详情1') == 'copy-detail-1'
    assert '没有更多' in await route('换源')
    bot.manga_router.current(e).expires = 0
    assert not await route('换个源')
    started, finish = asyncio.Event(), asyncio.Event()
    async def race(method, params):
        if params['query'] == '旧书':
            started.set()
            await finish.wait()
            return {'items':[{'id':9}]}
        return {'items':[{'id':10}]}
    a._call_api.side_effect = race
    slow = asyncio.create_task(bot.smart_manga(e,'旧书'))
    await asyncio.wait_for(started.wait(), 1)
    await bot.smart_manga(e,'新书')
    finish.set()
    assert '忽略' in await slow
    assert a._search_contexts[e.unified_msg_origin].torrent_ids == [10]
    a._call_api.side_effect = None
    a._call_api.return_value = {'items':[]}
    assert '拷贝' in await route('帮我搜漫画《星空》')
    a._call_api.side_effect = TimeoutError()
    assert '拷贝' in await bot.smart_manga(e,'星空')
    a._call_api.reset_mock()
    assert '拷贝' in await bot.smart_manga(e,'星空','serial')
    a._tool_guard = lambda e: 'denied'
    assert '拷贝' in await bot.smart_manga(e,'星空')
    a._call_api.assert_not_awaited()
    count = c.client.search.await_count
    assert '私聊' in await bot.smart_manga(message('',False),'星空')
    assert c.client.search.await_count == count
    bot._focus(e,'rank')
    assert not await route('换源')
    c.client.search.return_value = {'list':[]}
    assert '未找到' in await bot.smart_manga(e,'星空')
    assert not await route('下载1')
    bot.settings['linkage']['pan_fallback'] = True
    pan_client = SimpleNamespace(search=AsyncMock(return_value=[SimpleNamespace(title='星空',url='https://example.org',password='')]))
    bot.active['pan'] = SimpleNamespace(config={}, _get_pansou_client=AsyncMock(return_value=pan_client),
                                        _get_int_config=lambda *args, **kw: 10)
    assert '仅展示链接' in await bot.smart_manga(e,'星空')
    from astrbot_plugin_murasame.linkage import SEARCH, DOWNLOAD, COMIC
    assert SEARCH.fullmatch('帮我搜 星空') and SEARCH.fullmatch('帮我搜漫画《星空》')
    assert not SEARCH.fullmatch('帮我搜图 星空')
    assert DOWNLOAD.fullmatch('帮我下 星空') and DOWNLOAD.fullmatch('帮我下载 星空')
    assert not DOWNLOAD.fullmatch('下载1') and not DOWNLOAD.fullmatch('帮我下')
    assert COMIC.fullmatch('漫画 星空') and COMIC.fullmatch('/漫画 星空')
    assert not COMIC.fullmatch('漫画阅读 搜索 星空')
    for phrase in ('漫画 星空', '/漫画 星空', '帮我搜 星空', '帮我下 星空', '帮我下载 星空'):
        assert '仅展示链接' in await route(phrase), phrase
    bot.settings['linkage']['enabled'] = False
    assert not await route('搜漫画 星空')
    # A reader confirmation always searches Azusa first, even if copy_first is on.
    bot.settings['linkage']['enabled'] = True
    bot.settings['linkage']['copy_first'] = True
    bot.settings['linkage']['pan_fallback'] = False
    bot.active.pop('pan', None)
    a._tool_guard = lambda e: None
    a._call_api = AsyncMock(return_value={'items': [{'id': 5, 'title': '星空'}]})
    c.client.search = AsyncMock(return_value={'list': [{'name': '星空', 'path_word': 'sky'}]})
    e3 = message('确认')
    out = await bot.manga_router.search(e3, '星空', first='azusa')
    assert '梓喵' in out, out
    assert a._call_api.await_count == 1
    c.client.search.assert_not_awaited()
    a._call_api = AsyncMock(return_value={'items': []})
    e4 = message('确认')
    out = await bot.manga_router.search(e4, '星空', first='azusa')
    assert '拷贝' in out and a._call_api.await_count == 1, out
    assert c.client.search.await_count == 1
    print('Hybrid manga integration OK')


if __name__ == '__main__':
    with tempfile.TemporaryDirectory() as d:
        asyncio.run(run(Path(d)))

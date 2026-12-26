"""Cross-module conversations against the generated plugin, with no network access."""
import asyncio
import json
from pathlib import Path
import sys
import tempfile
from unittest.mock import AsyncMock, MagicMock, patch
from zipfile import ZipFile

from check_linkage import message
from check_modules import host


def event(text='', private=True):
    e = message(text, private)
    e.get_group_id = lambda: '' if private else 'group'
    e.is_admin = lambda: False
    return e


async def collect(stream):
    return '\n'.join([result async for result in stream])


async def check(bot):
    opts = bot.settings['linkage']
    az, cp, lib, su = (bot.active[k] for k in ('azusa', 'copy', 'library', 'suread'))
    e = event()
    session = bot._session(e)
    az._tool_guard = lambda _: None
    az._is_authorized_session = lambda _: True
    az._call_api = AsyncMock(return_value={'items': [{'id': 17, 'title': '星空'}]})
    cp._sync_settings = AsyncMock()
    cp.client.search = AsyncMock(return_value={'list': [{'name': '星空', 'path_word': 'sky'}]})
    lib._fetch_folders = AsyncMock(return_value={'folders': [{'name': '星空 01'}, {'name': '星空 02'}]})

    def owner():
        return bot.contexts.get(session, 'focus')

    async def route(text):
        return await collect(bot.route_message(event(text)))

    for text in ('帮我找个餐厅', '搜索图片 春风', '帮我下载', '搜漫画', '我要看电影', '我想看天气',
                 '帮我找《星空》', '查一下明天北京天气', '查天气', '我要看一下', '帮我搜图 星空'):
        for private in (True, False):
            msg = event(text, private)
            assert not await collect(bot.route_message(msg)) and not msg.stopped, text
    assert not await route('用盘搜找 星空')  # separate regex handler
    az._call_api.assert_not_awaited()
    assert '星空 01' in await route('搜本地漫画库 星空') and owner() == 'library'
    assert lib._views[e.unified_msg_origin].keyword == '星空'
    assert '梓喵' in await route('帮我找《星空》')
    opts['natural_mode'] = '严格'
    assert not await route('帮我找《星空》') and not await route('我要看《星空》')
    assert '梓喵' in await route('帮我搜漫画《星空》')
    opts['natural_mode'] = '智能'
    weather = MagicMock()
    weather._sync_settings = AsyncMock()

    async def query(ev, region, settings):
        yield '天气:' + region

    weather._handle_weather_query = query
    with patch.dict(bot.active, weather=weather):
        assert await route('查一下明天北京天气') == '天气:北京'
        assert not await collect(bot.route_message(event('查一下北京天气', False)))
        assert owner() == 'azusa'

    # A failed switch keeps both the previous numbers and the original deadline.
    original = bot.manga_router.current(e)
    expires = original.expires
    cp.client.search.return_value = {'list': []}
    assert '已保留' in await route('换源')
    cp.client.search.side_effect = TimeoutError
    assert '已保留' in await route('换个源')
    assert bot.manga_router.current(e) is original and original.expires == expires
    assert '[17]' in await route('详情1')
    cp.client.search.side_effect = None
    cp.client.search.return_value = {'list': [{'name': '星空', 'path_word': 'sky'}]}
    assert '拷贝' in await route('换源') and owner() == 'copy'

    # Only a tool that installed fresh actionable state can take focus.
    await bot.azusa_lt_detail(e, 17)
    assert owner() == 'copy'
    az._call_api.return_value = {'items': []}
    await bot.azusa_lt_search(e, '无结果')
    assert owner() == 'copy' and bot.manga_router.current(e)
    with patch.object(cp.client, 'search', AsyncMock(return_value={'list': []})):
        assert '未找到' in await bot.smart_manga(e, '无结果')
        assert owner() == 'copy' and bot.manga_router.current(e) is not None
    az._call_api.return_value = {'items': [{'id': 42, 'title': '新书'}]}
    assert '详情1' in await bot.azusa_lt_search(e, '新书')
    assert owner() == 'azusa' and not bot.manga_router.current(e)
    assert '[42]' in await route('详情1')
    await route('下载1')
    az._call_api.assert_awaited_with('torrent.download', params={'id': 42})
    await bot.library_llm_query_manga(e, '找不到')
    assert owner() == 'azusa'
    await bot.library_llm_query_manga(e, '星空')
    assert owner() == 'library' and '星空 02' in await route('下一页')

    # Force late completions without timing sleeps, both across and within modules.
    started, release = asyncio.Event(), asyncio.Event()

    async def slow(action, params):
        started.set()
        await release.wait()
        return {'items': [{'id': 99, 'title': '过时'}]}

    await bot.smart_manga(e, '新书')
    az._call_api.side_effect = slow
    task = asyncio.create_task(route('下一页'))
    await asyncio.wait_for(started.wait(), 2)
    await bot.smart_manga(e, '星空', 'serial')
    release.set()
    assert not await task and owner() == 'copy'
    assert bot.manga_router.current(e).keyword == '星空'
    assert az._search_contexts[e.unified_msg_origin].torrent_ids == [42]
    started.clear()
    release.clear()
    task = asyncio.create_task(bot.azusa_lt_search(e, '过时'))
    await asyncio.wait_for(started.wait(), 2)
    az._call_api.side_effect = None
    await bot.azusa_lt_search(e, '新书')
    release.set()
    assert '忽略' in await task and '[42]' in await route('详情1')

    # A late switch must not restore the previous owner over a newer command.
    await bot.smart_manga(e, '星空', 'serial')
    started.clear()
    release.clear()
    az._call_api.side_effect = slow
    task = asyncio.create_task(route('换源'))
    await asyncio.wait_for(started.wait(), 2)
    await bot.library_llm_query_manga(e, '星空')
    release.set()
    assert '忽略' in await task and owner() == 'library' and bot.manga_router.current(e) is None
    az._call_api.side_effect = None

    # Late detail text must not be delivered after a switch to another module.
    await bot.smart_manga(e, '星空')
    started.clear()
    release.clear()
    az._call_api.side_effect = slow
    task = asyncio.create_task(route('详情1'))
    await asyncio.wait_for(started.wait(), 2)
    await collect(bot.copy_search(event('/cp 搜索 星空')))
    release.set()
    assert not await task and owner() == 'copy'
    az._call_api.side_effect = None

    # A tool that requests confirmation is interactive, unlike a detail lookup.
    with patch.object(az, '_get_qb', AsyncMock(return_value=MagicMock(savepath=''))), \
            patch.object(az, '_confirm_before_push', return_value=True):
        await bot.azusa_lt_push_qb(e, 42)
        assert owner() == 'azusa' and e.unified_msg_origin in az._pending
        assert '取消' in await route('取消') and e.unified_msg_origin not in az._pending

    # An older generator cannot publish its image even when the same event is reused.
    gpt = bot.active['gpt']
    started.clear()
    release.clear()

    async def draw(ev, prompt, **kwargs):
        if prompt == '旧图':
            started.set()
            await release.wait()
        gpt._remember_last_generated(gpt._pending_key(ev), Path(prompt), 600)
        bot.images.generated(ev, prompt, '', 600)
        yield prompt

    with patch.object(gpt, '_handle_request', draw):
        task = asyncio.create_task(collect(bot.gpt_llm_generate_image(e, '旧图')))
        await asyncio.wait_for(started.wait(), 2)
        assert await collect(bot.gpt_llm_generate_image(e, '新图')) == '新图'
        release.set()
        assert not await task and bot.images.previous(e).source == Path('新图')
        assert owner() == 'gpt' and gpt._last_generated[gpt._pending_key(e)].path == Path('新图')

    # Use the real reader, preview and cursor; mock only the upstream and image delivery.
    su.client.search = AsyncMock(return_value=[{'id': 1, 'title': '星空'}])
    su.client.chapters = AsyncMock(return_value=[{'id': 10, 'name': '第一话', 'chapterNumber': '1'}])
    su.client.pages = AsyncMock(return_value=['p1', 'p2'])
    su.client.image = AsyncMock(return_value=b'offline')
    su.reader._send_image_bytes = AsyncMock(return_value=True)
    opts['enabled'] = False
    reply = await route('我要看漫画 星空')
    assert '继续' in reply and '下载' not in reply and not su.reader.pending_title(e), reply
    assert not await route('要') and not await route('我要看个笑话')
    opts.update(enabled=True, copy_first=True, local_check=True)
    reply = await route('我要看《星空》')
    assert '查找下载' in reply and '查看本地' in reply and '先梓喵' not in reply
    opts['natural_mode'] = '宽松'
    assert '星空 01' in await route('查看本地') and owner() == 'suread'
    az._call_api.reset_mock()
    assert '拷贝' in await route('查找下载') and owner() == 'copy'
    az._call_api.assert_not_awaited()
    assert '第 2–2/2 页' in await route('继续') and owner() == 'suread'
    assert not bot.manga_router.current(e)
    assert '已退出阅读' in await route('退出阅读') and not owner()

    opts.update(pan_transfer=True, publish_image=True, natural_mode='智能')
    with patch.dict(bot.active, {'suread': su}, clear=True):
        assert bot.manga_router.reader_options(e) == (False, False)
    with patch.dict(bot.active, {'suread': su, 'copy': cp}, clear=True):
        assert bot.manga_router.reader_options(e) == (True, False)

    status = await collect(bot.status(e))
    assert '✅ 图像联动' not in status and '未启用梦羽' in status and '未启用搜图' in status
    assert '缺完整的 115 凭据' in status and '未联网探测' in status and '拷贝漫画请求成功' in status
    print('Packaged intent, tool focus, switch rollback, stale requests, reading and diagnostics OK')


async def run(root, scenario=check, extra_modules=()):
    host(root)
    archive = Path(__file__).resolve().parents[1] / 'dist' / '丛雨工具箱.zip'
    sys.path.insert(0, str(archive))
    with ZipFile(archive) as zf:
        schema = json.loads(zf.read('astrbot_plugin_murasame/_conf_schema.json'))
    from astrbot_plugin_murasame.main import Murasame
    config = {key: {k: v['default'] for k, v in group['items'].items()} for key, group in schema.items()}
    for key in ('azusa', 'copy', 'library', 'suread', 'gpt', 'pan', *extra_modules):
        config[key]['enabled'] = True
    config['linkage'].update(enabled=True, image_bridge=True)
    config['library']['per_page'] = config['suread']['preview_pages'] = 1
    bot = Murasame(MagicMock(), config)
    try:
        await bot.initialize()
        assert not bot.failed, bot.failed
        await scenario(bot)
    finally:
        await bot.terminate()


if __name__ == '__main__':
    with tempfile.TemporaryDirectory() as tmp, asyncio.Runner() as runner:
        with patch('socket.socket.connect', side_effect=AssertionError('offline')):
            runner.run(run(Path(tmp)))

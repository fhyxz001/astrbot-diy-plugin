"""v1.6 conversations against the built ZIP. All upstream services are offline doubles."""
import asyncio
from pathlib import Path
import tempfile
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from check_routing import run, collect, event


async def check(bot):
    from astrbot_plugin_murasame.modules.rank.main import SessionState
    from astrbot_plugin_murasame.modules.pan.main import PanSouResource
    az, cp, lib, su, pan, rank = (bot.active[k] for k in ('azusa', 'copy', 'library', 'suread', 'pan', 'rank'))
    opts = bot.settings['linkage']
    e = event()
    session = bot._session(e)
    owner = lambda: bot.contexts.get(session, 'focus')
    saved = lambda: bot.manga_router.saved(e)

    async def route(text, sender='test', private=True):
        msg = event(text, private)
        msg.get_sender_id = lambda: sender
        return await collect(bot.route_message(msg))

    async def command(text):
        return await collect(bot.search_manga(event(text)))

    async def torrents(action, params):
        if action == 'torrent.download':
            return {'url': 'https://example.org/demo'}
        if action == 'torrent.detail':
            return {'id': params['id'], 'name': '星海'}
        return {'items': [{'id': 100 + params['page'], 'name': '【汉化】《星海》 第01-12卷'},
                          {'id': 202, 'name': '星空 单行本'}]}

    async def copies(query, page=1):
        return {'list': [{'name': '星空', 'path_word': f'sky-{page}'}], 'total': 70}

    async def books(query):
        return [{'id': 1, 'title': query}]

    az._tool_guard = lambda _: None
    az._is_authorized_session = lambda _: True
    az._call_api = AsyncMock(side_effect=torrents)
    cp._sync_settings = AsyncMock()
    cp.client.search = AsyncMock(side_effect=copies)
    lib._fetch_folders = AsyncMock(return_value={'folders': [{'name': '星空 01'}, {'name': '星空 02'}]})
    su.client.search = AsyncMock(side_effect=books)
    su.client.chapters = AsyncMock(return_value=[{'id': 10, 'name': '第一话', 'chapterNumber': '1'}])
    su.client.pages = AsyncMock(return_value=['p1', 'p2', 'p3'])
    su.client.image = AsyncMock(return_value=b'offline')
    su.reader._send_image_bytes = AsyncMock(return_value=True)
    su.config['pages_per_batch'] = 1
    share = PanSouResource(1, '星空网盘', 'https://115.com/s/abcd', share_code='abcd')
    pan_search = AsyncMock(return_value=[share])
    pan._get_pansou_client = AsyncMock(return_value=SimpleNamespace(search=pan_search))
    pan._transfer_selected = AsyncMock(return_value=[])

    # Local-first is a real stop, with real native pagination and absolute numbering.
    opts.update(local_first=True, pan_fallback=True)
    reply = await command('/搜漫画 星空')
    assert '继续搜索' in reply and '星空 01' in reply and owner() == 'library', reply
    assert '星空 02' in await route('下一页')
    assert '本页编号' in await route('试读1')
    assert '返回搜索' in await route('试读2') and owner() == 'suread'
    su.client.search.assert_awaited_once_with('星空')
    assert '星空 02' in await route('返回搜索')
    az._call_api.assert_not_awaited()
    cp.client.search.assert_not_awaited()
    pan_search.assert_not_awaited()
    assert '梓喵' in await route('继续搜索')
    assert '[102]' in await route('下一页')
    assert '拷贝' in await route('换源')
    assert '第 2/' in await route('下一页')
    assert '盘搜' in await route('换源')
    counts = az._call_api.await_count, cp.client.search.await_count, pan_search.await_count
    assert '第 2 页' in await route('上一个源') and owner() == 'copy'
    assert '第 2 页' in await route('上一个源') and owner() == 'azusa'
    assert '星空 02' in await route('查看本地') and owner() == 'library'
    assert '星海' in await route('返回梓喵')
    assert counts == (az._call_api.await_count, cp.client.search.await_count, pan_search.await_count)

    # From a chosen result, preview the selected title, not the keyword or literal index.
    assert '星海' in await route('试读1') and owner() == 'suread'
    su.client.search.assert_awaited_with('星海')
    assert '阅读《星海》' in await route('我的任务')
    assert '下载链接' in await route('下载1') and owner() == 'azusa'
    az._call_api.assert_awaited_with('torrent.download', params={'id': 102})
    assert '第 2–2/3 页' in await route('继续阅读')
    assert '拷贝' in await route('返回拷贝')
    assert '星空' in await route('试读1')
    with patch.object(cp, '_run_download', AsyncMock()) as download:
        assert '创建下载任务' in await route('下载1')
        await asyncio.sleep(0)
        assert download.await_args.kwargs['selected_path'] == 'sky-2'
    assert '第 2–2/3 页' in await route('继续看')
    assert '第 2 页' in await route('返回搜索')
    with patch.object(su, '_allowed', return_value=False):
        assert '阅读权限' in await route('试读1') and owner() == 'copy'
    with patch.object(su.client, 'search', AsyncMock(return_value=[])):
        assert '没有找到' in await route('试读1') and owner() == 'copy'
    with patch.object(su.client, 'chapters', AsyncMock(return_value=[])):
        assert '暂无章节' in await route('试读1') and owner() == 'copy'
    assert '第 3–3/3 页' in await route('继续阅读')
    assert '已退出' in await route('退出阅读')
    assert '拷贝' in await route('返回搜索')
    assert '没有可恢复' in await route('返回搜索', sender='other')
    assert not await route('试读1', sender='other')
    assert not await route('我的任务', private=False)
    assert not await route('返回梓喵', private=False)

    # A barrier proves all four fetches really overlap. Overview never arms a download.
    started, release = set(), asyncio.Event()
    original = bot.manga_router.fetch

    async def together(source, *args):
        started.add(source)
        if len(started) == 4:
            release.set()
        await release.wait()
        return await original(source, *args)

    with patch.object(bot.manga_router, 'fetch', together):
        reply = await asyncio.wait_for(command('/搜漫画 综合 星空'), 2)
    assert all(s in reply for s in ('梓喵', '拷贝', '本地书架', '盘搜')), reply
    assert owner() == 'manga_overview' and '先选择来源' in await route('试读1')
    az._call_api.reset_mock()
    assert '先选择来源' in await route('下载1') and not cp._tasks
    az._call_api.assert_not_awaited()
    assert '星空' in await route('返回拷贝')
    assert '返回梓喵' in await route('查看所有来源')
    assert '星空网盘' in await route('返回盘搜')
    assert '星空 01' in await route('查看本地')
    assert '梓喵' in await route('返回梓喵') and owner() == 'azusa'
    az._call_api.assert_not_awaited()
    with patch.object(az, '_tool_guard', return_value='denied'):
        assert '无权' in await route('返回梓喵')
        assert '星海' not in await route('查看所有来源')
    pan._transfer_selected.assert_not_awaited()

    # Explicit standalone module searches and LLM tools also get previewable snapshots.
    opts.update(local_first=False, pan_fallback=False)
    await collect(bot.copy_search(event('/cp 搜索 星空')))
    assert '返回搜索' in await route('试读1')
    await bot.azusa_lt_search(e, '星')
    assert '下载2' in await route('试读2')
    su.client.search.assert_awaited_with('星空')
    await bot.library_llm_query_manga(e, '星空')
    assert '返回搜索' in await route('试读')
    su.client.search.assert_awaited_with('星空')
    assert '星空 01' in await route('返回搜索')

    async def show(ev, kind, page, settings):
        rank._states[rank._state_key(ev)] = SessionState(kind, page, '日榜', {1: 'fixture'})
        yield '榜单'

    with patch.object(rank, '_show_rank', show):
        await bot.azusa_lt_search(e, '星空')
        assert '榜单' in await route('日榜')
        assert '返回排行榜' in await route('任务列表') and '返回搜索' in await route('任务列表')
        with patch.object(rank, '_start_download', side_effect=AssertionError('ambiguous submission')):
            assert '都有这个编号' in await route('下载1')
        assert '梓喵' in await route('返回搜索')
        assert '下载链接' in await route('下载1')
        assert '已返回' in await route('返回排行榜') and owner() == 'rank'
        assert '已结束' in await route('取消')
        assert '梓喵' in await route('返回搜索')

    batch = bot.images.begin(e)
    bot.images.sent(batch, 3, b'fixture', '')

    async def edit(ev, prompt, **kwargs):
        assert prompt == '改成夜景' and kwargs['images'] == [b'fixture']
        yield 'edited'

    with patch.object(bot.active['gpt'], '_handle_request', edit):
        assert not await route('刚才第3张图改成夜景', sender='other')
        assert await route('刚才第3张图改成夜景') == 'edited' and owner() == 'gpt'
        assert '梓喵' in await route('返回搜索')

    opts.update(search_mode='智能', copy_first=False)
    az._call_api.reset_mock()
    assert '拷贝' in await route('搜漫画 星空 最新章节')
    cp.client.search.assert_awaited_with('星空', page=1)
    az._call_api.assert_not_awaited()
    assert '梓喵' in await bot.smart_manga(e, '星空 单行本')
    assert saved().keyword == '星空'
    opts.update(search_mode='综合', local_first=True)
    with patch.object(cp.client, 'search', AsyncMock(side_effect=TimeoutError)), \
            patch.object(lib, '_cfg_bool', return_value=False):
        lib._fetch_folders.reset_mock()
        reply = await bot.smart_manga(e, '星空')
        assert '综合搜索' in reply and '梓喵' in reply and '暂不可用' in reply
        lib._fetch_folders.assert_not_awaited()
    with patch.object(lib, '_fetch_folders', AsyncMock(side_effect=TimeoutError)):
        assert '梓喵' in await command('/搜漫画 快速 星空')

    # Late aggregate completion cannot write native indices, resurrect a task or steal focus.
    started, release = asyncio.Event(), asyncio.Event()

    async def slow(action, params):
        started.set()
        await release.wait()
        return {'items': [{'id': 999, 'name': '迟到'}]}

    with patch.object(az, '_call_api', slow):
        job = asyncio.create_task(bot.smart_manga(e, '过时', 'all'))
        await asyncio.wait_for(started.wait(), 2)
        await command('/搜漫画 快速 星空')
        assert owner() == 'library'
        release.set()
        assert '忽略' in await job and saved().keyword == '星空'
        assert 999 not in az._search_contexts[e.unified_msg_origin].torrent_ids
    saved().expires = 0
    assert '过期' in await route('返回搜索') and not saved()
    assert not await route('试读1') and not await route('下载1')
    print('Manga tasks, source snapshots, parallel search, local-first, reader round trips and isolation OK')


if __name__ == '__main__':
    with tempfile.TemporaryDirectory() as tmp, asyncio.Runner() as runner:
        with patch('socket.socket.connect', side_effect=AssertionError('offline')):
            runner.run(run(Path(tmp), check, ('rank',)))

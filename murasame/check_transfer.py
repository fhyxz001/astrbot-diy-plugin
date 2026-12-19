"""Offline test for packaged manga transfers and focused native PanSou selections."""
import asyncio
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from check_modules import Event, host


def message(text, sender='test', private=True, admin=True):
    event = Event(text)
    event.get_sender_id = lambda: sender
    event.is_private_chat = lambda: private
    event.is_admin = lambda: admin
    return event


async def collect(results):
    return '\n'.join([reply async for reply in results])


async def run(root):
    host(root)
    archive = Path(__file__).resolve().parents[1] / 'dist' / '丛雨工具箱.zip'
    sys.path.insert(0, str(sys.argv[1] if len(sys.argv) > 1 else archive))
    from astrbot_plugin_murasame.main import Murasame
    from astrbot_plugin_murasame.modules.pan.main import PanSouResource
    options = dict(enabled=True, pan_fallback=True)
    bot = Murasame(MagicMock(), {'linkage': options, 'pan': {'enabled': True}})
    await bot.initialize()
    pan = bot.active['pan']
    assert pan.use_routed_selection
    share = PanSouResource(1, '卷一', 'https://115.com/s/abcd', share_code='abcd')
    other = PanSouResource(2, '其他', 'https://example.org')
    search = AsyncMock(return_value=[share, other])
    pan._get_pansou_client = AsyncMock(return_value=SimpleNamespace(search=search))
    pan._transfer_selected = AsyncMock(return_value=[])
    event = message('/搜漫画 星空')

    async def route(text, **kwargs):
        return await collect(bot.route_message(message(text, **kwargs)))

    async def native():
        return await collect(bot.pan_on_command_search(message('/盘搜 星空')))

    try:
        assert '仅展示链接' in await collect(bot.search_manga(event))
        options['pan_transfer'] = True
        assert '没有有效' in await route('转存1')
        pan.config['target_dirs'] = ['甲|/a', '乙|/b']
        assert '转存1' in await collect(bot.search_manga(event))
        assert '管理员' in await route('转存1', admin=False)
        assert '私聊' in await route('转存1', private=False)
        assert '没有有效' in await route('转存1', sender='other')
        assert '超出范围' in await route('转存0')
        assert '仅支持' in await route('转存2')
        assert '转存目录2' in await route('转存1')
        assert not await route('2') and not await route('/st 画图')
        assert '取消' in await route('取消转存')
        assert '失效' in await route('转存目录1')
        await route('转存1')
        with patch.object(bot.contexts, '_clock', return_value=1e30):
            assert '没有有效' in await route('转存目录1')
        await collect(bot.search_manga(event))
        await route('转存1')
        pan._transfer_selected.assert_not_awaited()
        assert '乙' in await route('转存目录2')
        assert search.await_count == 3
        pan._transfer_selected.assert_awaited_once_with([share], '/b')
        assert '没有有效' in await route('转存目录2')
        pan.config['target_dirs'] = ['/a']
        await collect(bot.search_manga(event))
        results = await asyncio.gather(route('转存1'), route('转存1'))
        assert sum('处理结果' in x for x in results) == 1
        assert pan._transfer_selected.await_count == 2
        pan._transfer_selected.reset_mock()
        pan.config['target_dirs'] = ['/a', '/b']
        assert '卷一' in await native()
        assert '自定义路径' in await route('1')
        assert not await route('/st 画图') and not await route('/unknown')
        assert not await route('1', sender='other')
        assert '取消' in await route('取消')
        assert not await route('2')
        await native()
        bot._focus(event, 'copy')
        assert not await route('1') and not pan._selections
        await native()
        pan._selections[bot._session(event)].expires = 1
        assert '过期' in await route('1')
        pan._transfer_selected.assert_not_awaited()
        await native()
        await route('1')
        assert '/custom' in await route('目录 /custom')
        pan._transfer_selected.assert_awaited_once_with([share], '/custom')
        pan._create_115_client = MagicMock(return_value=SimpleNamespace(close=AsyncMock()))
        pan._submit_offline_links = AsyncMock(return_value=SimpleNamespace(tasks=[], target_cid='1'))
        bot._focus(event, 'pan')
        assert '自定义路径' in await collect(pan._handle_offline_upload(event, ['magnet:?fixture']))
        assert not await route('/st 星空')
        assert '/b' in await route('2')
        pan._submit_offline_links.assert_awaited_once_with(['magnet:?fixture'], '/b')
        print('Manga transfer, expiry, private/admin isolation, replay and native focused routing OK')
    finally:
        await bot.terminate()


if __name__ == '__main__':
    with tempfile.TemporaryDirectory() as d, asyncio.Runner() as runner:
        with patch('socket.socket.connect', side_effect=AssertionError('offline')):
            runner.run(run(Path(d)))

"""Offline source integration: no ZIP, network, credentials or real downloads."""
import asyncio
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock, patch

from check_modules import host


async def run(root):
    host(root)
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from astrbot_plugin_copymanga import main as cp
    from astrbot_plugin_mangalib.main import MangaPlugin
    from library_bridge import LibraryBridge

    library = MangaPlugin(MagicMock(), {'baseurl': 'http://localhost'})
    bot = NS(settings={'linkage': {}}, active={'library': library})
    bridge = LibraryBridge(bot)
    plugin = object.__new__(cp.CopyMangaPlugin)
    plugin._resolve_target = AsyncMock(return_value=('sky', ''))
    plugin._load_comic = AsyncMock(return_value=('sky', {}))
    plugin._task_progress = {}
    plugin.max_chapters_per_task = plugin.chapter_delay_ms = 0
    plugin.download_root = root
    plugin.downloader = NS(pack_zip=False, is_chapter_downloaded=AsyncMock(return_value=None))

    async def download(*results):
        plugin._get_chapters = AsyncMock(return_value=[NS(title='章') for _ in results])
        plugin._download_one = AsyncMock(side_effect=results)
        plugin._send = AsyncMock()
        comic = NS(title='星空', default_group='default')
        with patch.object(cp, 'normalize_comic', return_value=comic), patch.object(
            cp, 'parse_chapter_selector', return_value=range(1, len(results)+1)
        ):
            await plugin._run_download('private', 'test', 'sky', 'all')
        assert not plugin._task_progress
        return '\n'.join(call.args[1] for call in plugin._send.await_args_list)

    saved, existing = NS(existed=False), NS(existed=True)
    with patch.object(library, '_fetch_folders', new_callable=AsyncMock) as fetch:
        assert not await download(saved)  # standalone
        bridge.bind('copy', plugin)
        assert not await download(saved)  # disabled
        bot.settings['linkage']['refresh_library'] = True
        bot.active.clear()
        assert not await download(saved)
        bot.active['library'] = library
        await download(existing, ValueError('failed'))
        fetch.assert_not_awaited()
        fetch.return_value = {'folders': [{'name': '星空 01'}]}
        msg = await download(saved, saved, ValueError('failed'))
        assert '失败 1 章' in msg and '不代表章节完整' in msg, msg
        fetch.assert_awaited_once_with(force_refresh=True)
        fetch.return_value = {'folders': []}
        assert '暂未找到' in await download(saved)
        library._cache = object()
        fetch.side_effect = TimeoutError('private')
        msg = await download(saved)
        assert '刷新失败' in msg and 'private' not in msg and library._cache is None

    # A slow pre-download query must not overwrite the refreshed snapshot.
    started, resume = asyncio.Event(), asyncio.Event()
    async def slow():
        started.set()
        await resume.wait()
        return '{"ok":true,"folders":[]}'
    old, new = MagicMock(status=200), MagicMock(status=200)
    old.text = slow
    new.text = AsyncMock(return_value='{"ok":true,"folders":[{"name":"星空"}]}')
    with patch.object(library, '_ensure_session') as session:
        session.return_value.get.return_value.__aenter__.side_effect = [old, new]
        task = asyncio.create_task(library._fetch_folders())
        await asyncio.wait_for(started.wait(), 1)
        assert await library.refresh_after_download('星空') == 1
        resume.set()
        await task
        assert (await library._fetch_folders())['folders'][0]['name'] == '星空'
        assert session.return_value.get.call_count == 2


if __name__ == '__main__':
    with tempfile.TemporaryDirectory() as tmp:
        asyncio.run(run(Path(tmp)))
    print('library bridge OK')

"""Phase 4 (v1.8.0) offline verification: EventBus, DownloadCenter, dedup, watcher & library linkage."""
import asyncio
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from check_routing import collect, event, run


async def check(bot):
    from astrbot_plugin_murasame.downloads import offline_id
    from astrbot_plugin_murasame.modules.copy.main import TaskProgress
    from astrbot_plugin_murasame.modules.pan.main import PanSouResource, TargetDirEntry

    e = event()
    e.get_self_id = lambda: 'bot'
    other = event()
    other.get_sender_id = lambda: 'other'
    other.get_self_id = lambda: 'bot'
    group = event(private=False)
    opts = bot.settings['linkage']
    opts.update(download_center=True, download_notify=True, refresh_library=True, quiet_hours='')
    bot.context.send_message = AsyncMock(return_value=True)

    # 1. EventBus: dedup & subscriber failure isolation
    seen = []
    async def bad(_payload):
        raise RuntimeError('boom')
    async def good(payload):
        seen.append(payload)
    bot.events.subscribe('demo', bad)
    bot.events.subscribe('demo', good)
    assert await bot.events.emit('demo', 1, dedup_key='k1') == 1
    assert await bot.events.emit('demo', 2, dedup_key='k1') == 0
    assert seen == [1]

    # 2. Private-only gate & offline_id normalization
    assert offline_id('magnet:?xt=urn:btih:ABCDEF0123456789ABCDEF0123456789ABCDEF01&dn=x') == 'urn:btih:abcdef0123456789abcdef0123456789abcdef01'
    assert offline_id('ed2k://|file|a.zip|123|0123456789ABCDEF0123456789ABCDEF|/') == 'ed2k:0123456789abcdef0123456789abcdef'
    assert '私聊' in await collect(bot.download_tasks(event('/下载任务', private=False)))

    # 3. CopyManga download registration, progress, duplicate guard, cancel, retry & similar warning
    cp = bot.active['copy']
    cp.config.update(download_dir=str(bot.active['copy'].download_root))
    started, release = asyncio.Event(), asyncio.Event()

    async def fake_run(umo, key, target, selector, *, group_override='', selected_path=None, job=None):
        prog = TaskProgress(comic_title='星空测试', total=5, done=2, downloaded=2)
        if job:
            job.title = prog.comic_title
            job.state = '下载中'
            job.progress = prog
        started.set()
        try:
            await release.wait()
            bot.downloads.finish(job, '已完成', note='共 5 章', notify=True, manga_title='星空测试')
        except asyncio.CancelledError:
            bot.downloads.finish(job, '已取消', note='用户已取消')
            raise

    with patch.object(cp, '_run_download', side_effect=fake_run):
        res = await collect(cp._start_download_command(e, 'sky 1-5'))
        assert '已创建下载任务' in res
        await asyncio.wait_for(started.wait(), 2)
        busy = await collect(cp._start_download_command(e, 'sky 1-5'))
        assert '已有下载任务' in busy
        listing = await collect(bot.route_message(event('/下载任务')))
        assert '星空测试' in listing and '2/5' in listing, listing
        # Ensure sender isolation
        other_list = await bot.downloads.reply(other, '/下载任务')
        assert '暂无' in other_list
        job_num = next(iter(bot.downloads.records))
        prog_reply = await collect(bot.route_message(event(f'下载进度{job_num}')))
        assert '已处理 2/5' in prog_reply, prog_reply
        cancel_reply = await collect(bot.route_message(event(f'取消任务{job_num}')))
        assert '正在取消' in cancel_reply
        await asyncio.sleep(0.05)
        assert bot.downloads.records[job_num].state == '已取消'
        # Retry cancelled job
        release.set()
        retry_reply = await collect(bot.route_message(event(f'重试任务{job_num}')))
        assert '已重试' in retry_reply
        await asyncio.sleep(0.05)
        assert any(j.state == '已完成' for j in bot.downloads.records.values())
        # Duplicate guard after completion (exact same resource ID)
        dup = await collect(cp._start_download_command(e, 'sky 1-5'))
        assert '重复任务' in dup, dup

    # 4. Azusa PT submission (honest state = 已提交) & dedup
    az = bot.active['azusa']
    az._is_authorized_session = lambda _: True
    az._call_api = AsyncMock(return_value={'url': 'https://example.org/t.torrent'})
    fake_qb = SimpleNamespace(savepath='/downloads', add_url=AsyncMock())
    az._get_qb = AsyncMock(return_value=fake_qb)
    from astrbot_plugin_murasame.modules.azusa.main import SearchContext
    az._search_contexts[e.unified_msg_origin] = SearchContext('星空', 1, [77], titles=('星空全集',))
    out = await az._exec_push_tids([77], event=e)
    assert '已推送到 qBittorrent' in out[0]
    dup_out = await az._exec_push_tids([77], event=e)
    assert '重复任务' in dup_out[0]
    az_job = next(j for j in bot.downloads.records.values() if j.source == 'azusa')
    assert az_job.state == '已提交'

    # 5. PanSou 115 offline dedup by btih
    pan = bot.active['pan']
    r1 = PanSouResource(1, '资源A', 'magnet:?xt=urn:btih:1111111111111111111111111111111111111111')
    r2 = PanSouResource(2, '资源A重复', 'magnet:?xt=urn:btih:1111111111111111111111111111111111111111&dn=alias')
    pan._transfer_selected = AsyncMock(return_value=[
        SimpleNamespace(item=r1, share_result=None, offline_result=SimpleNamespace(success=True, name='资源A', error=''), skipped_reason='', error='', target_cid='0'),
    ])
    await pan.run_transfer([r1], TargetDirEntry('默认', '/'), event=e)
    _, dup_msg = bot.downloads.record_submitted(e, 'pan', ('offline', r2.url), r2.title)
    assert '重复任务' in dup_msg

    # 6. Rank polling updates state & guards server URL change
    rank = bot.active['rank']
    rank.config['server_url'] = 'https://rank.example.org'
    rurl = rank._settings().server_url
    rjob, _ = bot.downloads.record_submitted(
        e, 'rank', ('rank', 'https://v.example/1'), '日榜 #1',
        state='排队中', remote_id='tid-1', server=rurl,
    )
    with patch('astrbot_plugin_murasame.modules.rank.core.open_download.OpenDownloadClient.get_status',
               AsyncMock(return_value={'status': 'success'})):
        reply = await collect(bot.route_message(event(f'下载进度{rjob.number}')))
        assert '已完成' in reply, reply
    rjob2, _ = bot.downloads.record_submitted(
        e, 'rank', ('rank', 'https://v.example/2'), '日榜 #2',
        state='排队中', remote_id='tid-2', server='https://other.example.org',
    )
    await bot.downloads._check_rank(rjob2)
    assert '已变更' in rjob2.note and rjob2.state == '排队中'

    # 7. GoFile permission, tracking, cancel & retry
    gf = bot.active['gofile']
    gf.config.update(allowed_users=['test'], download_dir=str(Path(cp.download_root)))
    assert gf.can_download(e) and not gf.can_download(other)
    with patch('astrbot_plugin_murasame.modules.gofile.main.Transfer.run', AsyncMock(return_value=None)):
        await gf.on_request(SimpleNamespace(
            get_sender_id=lambda: 'test', get_self_id=lambda: 'bot', is_admin=lambda: False,
            is_private_chat=lambda: True, unified_msg_origin=e.unified_msg_origin,
            message_str='https://gofile.io/d/ABCD1234',
        ), None)
        await asyncio.sleep(0.05)
    assert any(j.source == 'gofile' and j.state == '已完成' for j in bot.downloads.records.values())

    # 8. folder_watcher linkage: auxiliary match, library refresh, combined notification suppression
    bot.active['library'].refresh_after_download = AsyncMock(return_value=1)
    bot.context.send_message.reset_mock()
    watch_item = SimpleNamespace(bind_umo=e.unified_msg_origin, description='下载目录')
    suppressed = await bot.downloads.files_added(watch_item, {'星空全集_01.zip'})
    assert suppressed is True
    assert az_job.detected is True and az_job.state == '已提交'
    bot.active['library'].refresh_after_download.assert_awaited_once()
    assert bot.context.send_message.await_count >= 1
    assert bot.downloads.recent_files(e.unified_msg_origin)[0] == 1

    # Diagnostics reports download center & watcher linkage
    status = await collect(bot.status(e))
    assert '资源下载中心' in status and '下载中心：' in status, status
    print('Phase 4: EventBus, DownloadCenter, dedup, cancel/retry, rank polling, GoFile & watcher linkage OK')


if __name__ == '__main__':
    with tempfile.TemporaryDirectory() as tmp, asyncio.Runner() as runner:
        with patch('socket.socket.connect', side_effect=AssertionError('offline')):
            runner.run(run(Path(tmp), check, ('gofile', 'rank', 'watch')))

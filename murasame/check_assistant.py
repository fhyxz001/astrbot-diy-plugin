"""Phase 5 (v2.0.0) offline verification: notifications, manga updates, forum actions & daily briefing."""
import asyncio
import tempfile
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from check_routing import collect, event, run


async def check(bot):
    from astrbot_plugin_murasame.notifications import in_quiet_window, parse_quiet_window

    e = event()
    group = event(private=False)
    group.is_admin = lambda: True
    opts = bot.settings['linkage']
    opts.update(
        forum_expand=True,
        manga_updates=True,
        daily_briefing=True,
        briefing_time='08:00',
        quiet_hours='02:00-07:00',
        notify_polish=False,
        download_center=True,
    )
    bot.context.send_message = AsyncMock(return_value=True)
    bot.context.get_current_chat_provider_id = AsyncMock(return_value='demo-llm')
    bot.context.llm_generate = AsyncMock(return_value=SimpleNamespace(completion_text='这里是总结要点。'))

    # 1. NotificationService: quiet hours, dedup, rate limit, retry & group blocking
    w = parse_quiet_window('02:00-07:00')
    assert in_quiet_window(w, datetime(2026, 12, 26, 3, 30))
    assert not in_quiet_window(w, datetime(2026, 12, 26, 8, 0))
    assert not await bot.notifier.send(e.unified_msg_origin, 'quiet', now_dt=datetime(2026, 12, 26, 3, 0))
    assert not await bot.notifier.send('qq:GroupMessage:123', 'secret', category='download', force=True)
    assert await bot.notifier.send(e.unified_msg_origin, 'hello', dedup_key='d1', now_dt=datetime(2026, 12, 26, 9, 0))
    assert not await bot.notifier.send(e.unified_msg_origin, 'hello', dedup_key='d1', now_dt=datetime(2026, 12, 26, 9, 0))
    bot.context.send_message = AsyncMock(side_effect=[False, True])
    assert await bot.notifier.send(e.unified_msg_origin, 'retry-me', now_dt=datetime(2026, 12, 26, 9, 0))
    assert bot.context.send_message.await_count == 2
    bot.context.send_message = AsyncMock(return_value=True)

    # 2. MangaUpdates: subscribe, list, persist, check update, unsubscribe
    cp = bot.active['copy']
    cp._sync_settings = AsyncMock()
    cp.client.search = AsyncMock(return_value={'list': [{'name': '芙莉莲', 'path_word': 'frieren'}]})
    chapters_v1 = [SimpleNamespace(order=1.0, title='第1话'), SimpleNamespace(order=2.0, title='第2话')]
    chapters_v2 = chapters_v1 + [SimpleNamespace(order=3.0, title='第3话')]
    cp.client.get_comic = AsyncMock(return_value={'comic': {'name': '芙莉莲', 'path_word': 'frieren', 'groups': {'default': {'name': '默认'}}}})
    cp._get_chapters = AsyncMock(return_value=chapters_v1)
    bot.updates.state_path = Path(tempfile.gettempdir()) / f'murasame_upd_{id(bot)}.json'
    bot.updates.state_path.unlink(missing_ok=True)
    try:
        bot.updates._loaded = False
        bot.updates.subs.clear()
        assert '私聊' in await collect(bot.manga_updates(event('/追更 芙莉莲', private=False)))
        sub_reply = await collect(bot.route_message(event('追更 芙莉莲')))
        assert '已加入追更' in sub_reply and '第2话' in sub_reply, sub_reply
        lst = await collect(bot.route_message(event('追更列表')))
        assert '芙莉莲' in lst and '共 2 章' in lst, lst
        # Reload from disk
        bot.updates._loaded = False
        bot.updates.subs.clear()
        assert len(bot.updates.owner_subs(bot._session(e))) == 1
        # Simulate new chapter
        cp._get_chapters = AsyncMock(return_value=chapters_v2)
        upd_reply = await collect(bot.route_message(event('检查更新')))
        assert '第3话' in upd_reply and '+1 章' in upd_reply, upd_reply
        assert '暂未检测到' in await collect(bot.route_message(event('检查更新')))
        # Trigger background update detection (without marking seen so briefing sees it)
        bot.updates.subs[0].last_order = 2.0
        bot.updates.subs[0].chapter_count = 2
        found, _ = await bot.updates.check_owner(bot._session(e), notify=False, mark_seen=False)
        assert found and bot.updates.summary_for_owner(bot._session(e))[0] == 1
        unsub = await collect(bot.route_message(event('取消追更 1')))
        assert '已取消追更' in unsub
    finally:
        bot.updates.state_path.unlink(missing_ok=True)

    # 3. ForumBridge: historical batches, 上一批, 总结, 原帖, 收藏 & image bridge
    forum = bot.active['forum']
    nga = bot.active['nga']
    forum.state.bound_umos.append(e.unified_msg_origin)
    bot.forum_bridge._remember(e.unified_msg_origin, ('https://bbs.nga.cn/read.php?tid=101',), label='批次A')
    bot.forum_bridge._remember(e.unified_msg_origin, ('https://bbs.nga.cn/read.php?tid=202',), label='批次B')
    batches = await collect(bot.route_message(event('查看最近推送')))
    assert '批次B' in batches and '批次A' in batches, batches
    assert 'tid=202' in await collect(bot.route_message(event('查看原帖1')))
    assert 'tid=101' in await collect(bot.route_message(event('上一批查看原帖1')))
    assert '已收藏' in await collect(bot.route_message(event('收藏帖子1')))
    assert '#202' in await collect(bot.route_message(event('我的帖子收藏')))
    fake_topic = SimpleNamespace(title='测试帖', author='楼主', body='正文内容', images=['https://img.nga.cn/a.png'])
    with patch.object(bot.forum_bridge, '_fetch_topic_data', AsyncMock(return_value=(fake_topic, {}, '2楼：好帖', ''))):
        summary = await collect(bot.route_message(event('总结1')))
        assert '这里是总结要点' in summary and '测试帖' in summary, summary
        hot = await collect(bot.route_message(event('看热评1')))
        assert '2楼：好帖' in hot, hot
    with patch.object(bot.forum_bridge, '_fetch_images', AsyncMock(return_value=(fake_topic, [('https://img.nga.cn/a.png', b'pngdata')], ''))):
        saved_msg = await collect(bot.route_message(event('保存帖子1的图片')))
        assert '1 张图片' in saved_msg, saved_msg
        assert bot.contexts.get(bot._session(e), 'image_search') is not None
    # Non-admin group denied
    ng = event('总结1', private=False)
    ng.is_admin = lambda: False
    forum.state.bound_umos.append(ng.unified_msg_origin)
    assert '管理员' in await collect(bot.route_message(ng))

    # 4. DailyBriefing: opt-in, private-only, compose & due window
    bot.briefing.state_path = Path(tempfile.gettempdir()) / f'murasame_brief_{id(bot)}.json'
    bot.briefing.state_path.unlink(missing_ok=True)
    try:
        bot.briefing._loaded = False
        bot.briefing._subscribers.clear()
        assert '私聊' in await collect(bot.daily_briefing(event('/简报', private=False)))
        sub_b = await collect(bot.route_message(event('订阅简报')))
        assert '已订阅' in sub_b and '08:00' in sub_b, sub_b
        bot.downloads.record_submitted(e, 'azusa', ('azusa', 9), '简报漫画', state='已提交')
        brief = await collect(bot.route_message(event('今日简报')))
        assert '丛雨的每日简报' in brief and '下载情况' in brief and '论坛热帖' in brief, brief
        # Outside window -> 0 sent; inside window -> 1 sent; repeat same day -> 0 sent
        assert await bot.briefing.run_due(now_dt=datetime(2026, 12, 26, 7, 0)) == 0
        assert await bot.briefing.run_due(now_dt=datetime(2026, 12, 26, 8, 5)) == 1
        assert await bot.briefing.run_due(now_dt=datetime(2026, 12, 26, 8, 10)) == 0
        assert '已取消' in await collect(bot.route_message(event('取消简报')))
    finally:
        bot.briefing.state_path.unlink(missing_ok=True)

    # 5. Task list & diagnostics include new features
    tasks = await collect(bot.route_message(event('我的任务')))
    assert '/下载任务' in tasks and 'NGA 推送' in tasks, tasks
    status = await collect(bot.status(e))
    assert '漫画追更' in status and '每日综合简报' in status and 'NGA 帖子展开与总结' in status, status
    print('Phase 5: NotificationService, MangaUpdates, ForumBridge history/summary/image & DailyBriefing OK')


if __name__ == '__main__':
    with tempfile.TemporaryDirectory() as tmp, asyncio.Runner() as runner:
        with patch('socket.socket.connect', side_effect=AssertionError('offline')):
            runner.run(run(Path(tmp), check, ('forum', 'nga', 'weather', 'watch')))

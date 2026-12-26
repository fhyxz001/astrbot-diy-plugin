"""Smoke-test the generated ZIP with real dependencies and a minimal AstrBot host."""
import asyncio
import importlib
import json
import logging
import sys
import tempfile
import types
import zipfile
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from check_rank import Event, Star, register


def host(root):
    def stub(name, **values):
        mod = types.ModuleType(name)
        vars(mod).update(values)
        sys.modules[name] = mod
    stub('astrbot')
    stub('astrbot.api', logger=logging.getLogger('modules'), AstrBotConfig=dict)
    stub('astrbot.api.star', Star=Star, Context=object, register=register,
         StarTools=types.SimpleNamespace(get_data_dir=lambda key: root / key))
    filters = types.SimpleNamespace(command=register, command_group=register, regex=register,
        llm_tool=register, event_message_type=register, on_llm_request=register,
        EventMessageType=types.SimpleNamespace(ALL=1))
    class StubChain(list):
        def message(self, text):
            self.append(text)
            return self
    stub('astrbot.api.event', AstrMessageEvent=Event, MessageChain=StubChain, filter=filters)
    stub('astrbot.api.provider', ProviderRequest=object)
    stub('astrbot.api.message_components', **{k: type(k, (), {}) for k in ('Image','Reply','Plain','Node','Nodes')})
    stub('astrbot.core.message.message_event_result', MessageChain=list)
    stub('astrbot.core.utils.session_waiter', SessionController=object, session_waiter=register)
    stub('astrbot.core.utils.astrbot_path', get_astrbot_root=lambda: str(root),
         get_astrbot_plugin_data_path=lambda: str(root))


async def check_routes(bot):
    from astrbot_plugin_murasame.modules.rank.main import SessionState
    rank = bot.active['rank']
    async def show(event, kind, page, settings):
        rank._states[rank._state_key(event)] = SessionState(kind, page, kind, {1: 'fixture'})
        yield kind
    rank._show_rank = show
    async def dispatch(text, sender='test'):
        event = Event(text)
        event.get_sender_id = lambda: sender
        return [r async for r in bot.route_message(event)]
    disabled = type(bot)(bot.context, {})
    event = Event('/rankcheck')
    assert '未启用' in [x async for x in disabled.rank_rankcheck(event)][0] and event.stopped
    disabled.failed.add('rank')
    event = Event('/日榜')
    assert '启动失败' in [x async for x in disabled.route_message(event)][0] and event.stopped
    for command in ['/st 设计日榜海报', '/搜图 月榜', '/cp 搜索 周榜', '/梦羽改图 海报', '/rankcheck', '/other 日榜', '/']:
        assert not await dispatch(command), command
    assert await dispatch('/日榜') == ['day']
    assert not await dispatch('下一页', 'other')
    assert await dispatch('下一页') == ['day']
    for key, method in [('copy','handle_private_followup'), ('library','handle_private_chat'), ('azusa','handle_private_followup')]:
        async def follow(event, label=key):
            yield label
        setattr(bot.active[key], method, follow)
        bot._focus(Event(''), key)
        assert await dispatch('下一页') == [key]
        assert await dispatch('下载1') == [key]
    assert await dispatch('/周榜') == ['week']
    assert '已结束' in (await dispatch('取消'))[0]
    for key in ('gpt','mengyu'):
        target = bot.active[key]
        target._pending_edits[target._pending_key(Event(''))] = object()
    bot._focus(Event(''), 'mengyu')
    assert not bot.active['gpt']._pending_edits and bot.active['mengyu']._pending_edits
    mengyu = bot.active['mengyu']
    reset = Event('')
    guide_key = mengyu._pending_key(reset)
    mengyu._guides[guide_key] = object()
    bot._focus(reset, 'mengyu')
    assert guide_key in mengyu._guides
    bot._focus(reset, 'gpt')
    assert guide_key not in mengyu._guides

    async def guide_reply(event):
        event.stop_event()
        yield 'guide-reply'

    guide_event = Event('1')
    with patch.object(mengyu, 'has_pending_guide', return_value=True), \
            patch.object(mengyu, 'handle_pending_edit_image', guide_reply):
        assert [r async for r in bot.route_message(guide_event)] == ['guide-reply']
        assert guide_event.stopped

    async def guide_start(event):
        yield 'guide-start'

    bare = Event('梦羽')
    with patch.object(mengyu, 'start_guide', guide_start):
        assert [r async for r in bot.route_message(bare)] == ['guide-start']
        assert bare.stopped

    my_prompt = Event('my favorite cat')
    with patch.object(mengyu, 'has_pending_guide', return_value=True), \
            patch.object(mengyu, 'handle_pending_edit_image', guide_reply):
        assert [r async for r in bot.route_message(my_prompt)] == ['guide-reply']
        assert my_prompt.stopped

    # 梦羽向导等待期间，高确定性显式意图（搜漫画 / 阅读 / 天气）应清掉旧向导并放行到对应模块
    escape_search = Event('搜漫画 葬送的芙莉莲')
    escape_search.is_private_chat = lambda: True
    with patch.dict(bot.settings['linkage'], {'enabled': True}), \
            patch.object(mengyu, 'has_pending_guide', return_value=True), \
            patch.object(mengyu, 'clear_guide') as cleared, \
            patch.object(bot.manga_router, 'search', AsyncMock(return_value='漫画结果')) as search_mock:
        assert [r async for r in bot.route_message(escape_search)] == ['漫画结果']
        assert escape_search.stopped
        cleared.assert_called_once_with(escape_search)
        search_mock.assert_awaited_once()

    status_out = [r async for r in bot.status(Event('/丛雨'))]
    assert status_out and '联动状态：' in status_out[0], status_out
    group = Event('')
    group.unified_msg_origin = 'weixin:GroupMessage:fixture'
    a = rank._state_key(group)
    group.get_sender_id = lambda: 'second'
    assert rank._state_key(group) != a
    print('Explicit commands, follow-ups, image prompts and group separation OK')


async def check_contexts(bot):
    from astrbot_plugin_murasame.contexts import ContextStore
    from astrbot_plugin_murasame.modules.sharemoe.main import RangPicClient
    from io import BytesIO
    from PIL import Image

    now = 0
    store = ContextStore(2, lambda: now)
    store.put('u', 'image', 1, ttl=1)
    store.put('u', 'forum', 2)
    assert store.get('u', 'image') == 1
    store.put('v', 'image', 3)
    assert store.get('u', 'forum') is None
    now = 1
    assert store.get('u', 'image') is None and store.get('v', 'image') == 3

    e = Event('1')
    e.is_private_chat = lambda: True
    e.is_admin = lambda: True
    session = bot._session(e)
    forum = bot.active['forum']
    nga = bot.active['nga']
    assert bot.active['copy'].on_chapters_saved == bot.library_bridge.refresh
    assert bot.active['sharemoe']._image_bridge is bot.images
    bot._focus(e, 'rank')
    async def subscribe(event):
        yield 'subscribed'
    with patch.object(forum, 'author_subscribe_reply', subscribe):
        assert not [r async for r in bot.forum_author_subscribe_reply(e)]
        assert [r async for r in bot.forum_author_subscribe_reply(Event('关注作者1'))] == ['subscribed']
    with patch.object(nga, 'preview_tid', AsyncMock()) as preview:
        forum.state.bound_umos.append(e.unified_msg_origin)
        forum.on_nga_list(e.unified_msg_origin, ('https://bbs.nga.cn/read.php?tid=123',))
        e.text = e.message_str = '展开1'
        assert not [r async for r in bot.route_message(e)] and e.stopped
        preview.assert_awaited_once_with(e, '123')
        assert bot.contexts.get(session, 'focus') == 'rank'

    buf = BytesIO()
    Image.new('RGB', (1, 1)).save(buf, 'PNG')
    data = buf.getvalue()
    batch = bot.images.begin(e)
    bot.images.sent(batch, 2, data, '')
    bot._focus(e, 'copy')
    async def request(event, prompt, **kw):
        assert not kw['settings'].show_progress_hint
        assert kw['images'] == [data] and prompt == '夜景'
        yield 'edited'
    with patch.object(bot.active['gpt'], '_handle_request', request):
        assert [r async for r in bot.route_message(Event('改图2 夜景'))] == ['edited']
    source = bot.active['sharemoe']
    with patch.object(source, '_settings') as settings, patch.object(RangPicClient, 'upload_bytes', return_value='https://example.org/a.png') as upload:
        settings.return_value.allowed_user_ids = []
        settings.return_value.rangpic_use_proxy = False
        assert not await bot.publish_image(e, data)
        bot.settings['linkage']['publish_image'] = True
        e.is_admin = lambda: False
        assert not await bot.publish_image(e, data)
        upload.assert_not_called()
        e.is_admin = lambda: True
        assert await bot.publish_image(e, data) == 'https://example.org/a.png'
        assert upload.call_count == 1 and upload.call_args.kwargs['expires_hours'] == 1
    print('Packaged context isolation, numeric dispatch, bridge binding and opt-in uploads OK')


async def check_suread(bot):
    sure = bot.active['suread']
    assert sure.reader is not None and sure.client is not None
    assert sure.config['preview_pages'] == 10
    event = Event('/漫画阅读 帮助')
    event.is_private_chat = lambda: True
    previous = bot.contexts.get(bot._session(event), 'focus')
    out = [r async for r in bot.suread_read_manga(event)]
    assert out and '用法' in out[0] and event.stopped, out
    assert bot.contexts.get(bot._session(event), 'focus') == previous  # help has no follow-up
    follow = Event('继续')
    follow.is_private_chat = lambda: True
    bot._focus(follow, 'suread')
    with patch.object(sure.reader, 'handle', AsyncMock(return_value='继续阅读测试')):
        routed = [r async for r in bot.route_message(follow)]
    assert routed == ['继续阅读测试'] and follow.stopped, routed
    want = Event('我要看《测试》')
    want.is_private_chat = lambda: True
    with patch.object(sure.reader, 'handle', AsyncMock(return_value='自然触发阅读')):
        routed = [r async for r in bot.route_message(want)]
    assert routed == ['自然触发阅读'] and want.stopped, routed
    assert bot.contexts.get(bot._session(want), 'focus') == 'suread'
    plain = Event('漫画 测试')
    plain.is_private_chat = lambda: True
    with patch.object(sure.reader, 'handle', AsyncMock(return_value='不应触发')) as handle:
        routed = [r async for r in bot.route_message(plain)]
    assert not routed and not plain.stopped, routed
    handle.assert_not_awaited()
    bot.settings['linkage'].update(enabled=True, copy_first=True)
    confirm = Event('要')
    confirm.is_private_chat = lambda: True
    bot._focus(confirm, 'suread')
    with patch.object(sure.reader, 'pending_title', return_value='测试漫画'), \
            patch.object(sure.reader, 'clear_pending') as clear, \
            patch.object(bot.manga_router, 'search', AsyncMock(return_value='搜索下载结果')) as search:
        routed = [r async for r in bot.route_message(confirm)]
    assert routed == ['搜索下载结果'] and confirm.stopped, routed
    assert search.await_count == 1
    args, kwargs = search.call_args
    assert args[0] is confirm and args[1] == '测试漫画' and kwargs == {'resume_reader': True}
    clear.assert_called_once()
    negative = Event('不用')
    negative.is_private_chat = lambda: True
    bot._focus(negative, 'suread')
    with patch.object(sure.reader, 'pending_title', return_value='测试漫画'), \
            patch.object(sure.reader, 'clear_pending') as clear, \
            patch.object(bot.manga_router, 'search', AsyncMock()) as search:
        routed = [r async for r in bot.route_message(negative)]
    assert routed and '继续' in routed[0] and negative.stopped, routed
    search.assert_not_awaited()
    clear.assert_called_once()
    print('Packaged Suwayomi command registration, focus and reader follow-up OK')


async def run(root):
    archive = Path(__file__).resolve().parents[1] / 'dist' / '丛雨工具箱.zip'
    sys.path.insert(0, str(archive))
    with zipfile.ZipFile(archive) as zf:
        schema = json.loads(zf.read('astrbot_plugin_murasame/_conf_schema.json'))
    host(root)
    from astrbot_plugin_murasame.main import MODULES, Murasame
    settings = {k: {name: item['default'] for name, item in schema[k]['items'].items()} for k in MODULES}
    for key in MODULES:
        importlib.import_module(f'astrbot_plugin_murasame.modules.{key}.main')
        settings[key]['enabled'] = True
    settings['forum']['watch_dir'] = str(root)
    settings['watch']['watch_items'] = []
    settings['weather']['daily_push_enabled'] = False
    settings['weather']['evening_forecast_enabled'] = False
    settings['linkage'] = dict(image_bridge=True, forum_expand=True, refresh_library=True)
    bot = Murasame(MagicMock(), settings)
    try:
        await bot.initialize()
        assert set(bot.active) == set(MODULES) and len(bot.active) == 14, bot.failed
        for instance in bot.active.values():
            assert instance.context is bot.context and instance.logger
        await check_routes(bot)
        await check_contexts(bot)
        await check_suread(bot)
    finally:
        await bot.terminate()
    assert not bot.active
    print('14 packaged modules: import, initialize and terminate OK')


if __name__ == '__main__':
    with tempfile.TemporaryDirectory() as temp, asyncio.Runner() as runner:
        with patch('socket.socket.connect', side_effect=AssertionError('offline')):
            runner.run(run(Path(temp)))

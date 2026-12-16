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
from unittest.mock import MagicMock, patch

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
    stub('astrbot.api.event', AstrMessageEvent=Event, MessageChain=list, filter=filters)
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
    group = Event('')
    group.unified_msg_origin = 'weixin:GroupMessage:fixture'
    a = rank._state_key(group)
    group.get_sender_id = lambda: 'second'
    assert rank._state_key(group) != a
    print('Explicit commands, follow-ups, image prompts and group separation OK')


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
    bot = Murasame(MagicMock(), settings)
    try:
        await bot.initialize()
        assert set(bot.active) == set(MODULES) and len(bot.active) == 13, bot.failed
        for instance in bot.active.values():
            assert instance.context is bot.context and instance.logger
        await check_routes(bot)
    finally:
        await bot.terminate()
    assert not bot.active
    print('13 packaged modules: import, initialize and terminate OK')


if __name__ == '__main__':
    with tempfile.TemporaryDirectory() as temp, asyncio.Runner() as runner:
        with patch('socket.socket.connect', side_effect=AssertionError('offline')):
            runner.run(run(Path(temp)))

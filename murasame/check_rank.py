"""Offline integration check against the packaged entry and rank module."""
import asyncio
import json
import logging
import sys
import types
import zipfile
from pathlib import Path
from unittest.mock import MagicMock


def register(*args, **kwargs):
    def decorate(fn):
        fn.command = register
        return fn
    return decorate


class Star:
    def __init__(self, context):
        self.context = context


class Event:
    unified_msg_origin = 'weixin:FriendMessage:fixture'

    def __init__(self, text):
        self.text = self.message_str = text
        self.stopped = False
        self.message_obj = types.SimpleNamespace(message=[])

    def get_message_str(self):
        return self.text

    def get_sender_id(self):
        return 'test'

    def stop_event(self):
        self.stopped = True

    def plain_result(self, text):
        return text


async def check():
    archive = Path(__file__).resolve().parents[1] / 'dist' / '丛雨工具箱.zip'
    with zipfile.ZipFile(archive) as zf:
        schema = json.loads(zf.read('astrbot_plugin_murasame/_conf_schema.json'))
    config = {k: v['default'] for k, v in schema['rank']['items'].items()}
    config['enabled'] = True
    sys.path.insert(0, str(archive))
    for name in ('astrbot', 'astrbot.api', 'astrbot.api.event', 'astrbot.api.star', 'astrbot.api.provider'):
        sys.modules[name] = types.ModuleType(name)
    api = sys.modules['astrbot.api']
    api.logger, api.AstrBotConfig = logging.getLogger('test'), dict
    events = sys.modules['astrbot.api.event']
    events.AstrMessageEvent, events.filter = Event, types.SimpleNamespace(
        command=register, command_group=register, regex=register, llm_tool=register,
        event_message_type=register, on_llm_request=register, EventMessageType=types.SimpleNamespace(ALL=1))
    sys.modules['astrbot.api.provider'].ProviderRequest = object
    stars = sys.modules['astrbot.api.star']
    stars.Context, stars.Star, stars.register = object, Star, register
    sys.modules['aiohttp'] = MagicMock()
    from astrbot_plugin_murasame.main import Murasame
    from astrbot_plugin_murasame.modules.rank.main import SessionState
    bot = Murasame(object(), {'rank': config})
    await bot.initialize()
    assert not bot.failed and 'rank' in bot.active, bot.failed
    rank = bot.active['rank']
    async def show(event, kind, page, settings):
        rank._states[event.unified_msg_origin] = SessionState(kind, page, kind, {1: 'fixture'})
        yield kind
    rank._show_rank = show
    try:
        for text, expected in [('/日榜', 'day'), ('取消', '已结束'), ('/日榜', 'day'), ('周榜', 'week'),
                               ('/月榜', 'month'), ('/总榜', 'year'), ('取消', '已结束'), ('你好', None)]:
            event = Event(text)
            output = [r async for r in bot.route_message(event)]
            assert event.stopped == bool(expected), text
            assert (len(output) == 1 and expected in output[0]) if expected else not output, text
        assert not rank._states
    finally:
        await bot.terminate()
    print('Packaged rank routing OK')


if __name__ == '__main__':
    asyncio.run(check())

"""Offline source integration: actual forum delivery, NGA parser and permission checks."""
import asyncio
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from forum_bridge import ForumBridge

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
# Installs the AstrBot test stubs before importing NGA.
from astrbot_plugin_forum_poster.tests.test_forum_poster import FakeContext, main, put
from astrbot_plugin_nga_preview.main import NgaPreview


class Contexts:
    def __init__(self):
        self.values = {}

    def put(self, session, kind, value, ttl):
        assert ttl == 1800
        self.values[session, kind] = value

    def get(self, session, kind):
        return self.values.get((session, kind))


async def run(root):
    watch = root / 'watch'
    watch.mkdir()
    context = FakeContext()
    forum = main.ForumPosterPlugin(context, {'watch_dir': str(watch)}, data_dir=root / 'data')
    nga = NgaPreview(context, {})
    bot = SimpleNamespace(active={'forum': forum, 'nga': nga}, settings={'linkage': {}}, contexts=Contexts())
    bridge = ForumBridge(bot)
    bridge.bind('forum', forum)
    assert not bridge.matches('展开2')
    bot.settings['linkage']['forum_expand'] = True
    assert bridge.matches('/展开2') and bridge.matches('展开 2')
    assert not any(bridge.matches(s) for s in ('2', '关注作者1 3', '展开2a', '展开'))
    await forum.poll_once()
    forum.state.bound_umos.extend(['A', 'B'])
    send = context.send_message

    async def deliver(umo, chain):
        return umo != 'B' and await send(umo, chain)

    context.send_message = deliver
    put(watch, 'forum_nga_20261215_1151.txt', (
        '5. 缺链\n8. 可读\nhttps://bbs.nga.cn/read.php?tid=321\n'
        '9. 外站\nhttps://example.com/read.php?tid=99\n').encode())
    await forum.poll_once()
    assert [dest for dest, _ in context.sent] == ['A']
    event = SimpleNamespace(stop_event=lambda: None, plain_result=str, send=AsyncMock())

    async def expand(text, umo='A', private=True, admin=False):
        event.unified_msg_origin = umo
        event.is_private_chat = lambda: private
        event.is_admin = lambda: admin
        return ''.join([x async for x in bridge.handle(event, text)])

    assert '30 分钟' in await expand('展开2', 'B')
    assert '未绑定' in await expand('展开2', 'C')
    assert '管理员' in await expand('展开2', private=False)
    assert '没有有效' in await expand('展开1')
    assert '没有有效' in await expand('展开3')
    assert '编号' in await expand('展开0')
    assert not await expand('展开2')
    assert 'Cookie' in event.send.await_args.args[0]
    nga.preview_tid = AsyncMock()
    assert not await expand('展开 2', private=False, admin=True)
    nga.preview_tid.assert_awaited_once_with(event, '321')
    assert [x async for x in forum.unbind(event)]
    forum.state.bound_umos.append('A')
    assert '30 分钟' in await expand('展开2')
    print('ForumBridge OK')


if __name__ == '__main__':
    with tempfile.TemporaryDirectory() as tmp:
        asyncio.run(run(Path(tmp)))

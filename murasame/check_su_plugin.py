"""Standalone Suwayomi plugin command and permission checks (offline)."""
import asyncio
import sys
import tempfile
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from check_modules import host

host(Path(tempfile.gettempdir()))
from astrbot_plugin_suwayomi_reader.main import SuwayomiReader


class Event:
    unified_msg_origin = 'weixin:FriendMessage:fixture'

    def __init__(self, text='', sender='test', private=True):
        self.message_str = self.text = text
        self.sender = sender
        self.private = private
        self.stopped = False
        self.sent = []

    def get_message_str(self):
        return self.message_str

    def get_sender_id(self):
        return self.sender

    def is_private_chat(self):
        return self.private

    def stop_event(self):
        self.stopped = True

    def plain_result(self, text):
        return ('text', text)

    def chain_result(self, chain):
        return ('chain', chain)

    async def send(self, result):
        self.sent.append(result)
        return None


async def main():
    cfg = {'server_url': 'http://example.test:4567', 'auth_mode': 'none',
           'username': '', 'password': '', 'allowed_user_ids': '',
           'library_only': False, 'source_ids': [], 'langs': ['zh'],
           'max_sources': 2, 'timeout': 5, 'search_limit': 10,
           'preview_pages': 2, 'pages_per_batch': 2, 'show_cover': False}
    plugin = SuwayomiReader(None, cfg)
    try:
        event = Event('/漫画阅读 帮助')
        out = [item async for item in plugin.read_manga(event)]
        assert out and '用法' in out[0][1] and event.stopped
        event = Event('/suwayomi 搜索 测试')
        with patch.object(plugin.reader, 'handle', AsyncMock(return_value='搜索完成')) as handle:
            out = [item async for item in plugin.read_manga(event)]
        assert out == [('text', '搜索完成')] and event.stopped
        handle.assert_awaited_once_with(event, '搜索 测试')

        event = Event('继续')
        with patch.object(plugin.reader, 'has_session', return_value=True), \
                patch.object(plugin.reader, 'handle', AsyncMock(return_value='继续完成')):
            await plugin.follow_up(event)
        assert event.sent == [('text', '继续完成')] and event.stopped

        event = Event('我要看 星空')
        with patch.object(plugin.reader, 'handle', AsyncMock(return_value='自然阅读')):
            await plugin.follow_up(event)
        assert event.sent == [('text', '自然阅读')] and event.stopped

        event = Event('要')
        with patch.object(plugin.reader, 'pending_title', return_value='星空'), \
                patch.object(plugin.reader, 'clear_pending') as clear:
            await plugin.follow_up(event)
        assert event.stopped and event.sent and '星空' in event.sent[0][1]
        assert '工具箱' in event.sent[0][1]
        clear.assert_called_once()

        event = Event('不用')
        with patch.object(plugin.reader, 'pending_title', return_value='星空'), \
                patch.object(plugin.reader, 'clear_pending') as clear:
            await plugin.follow_up(event)
        assert event.stopped and event.sent and '继续' in event.sent[0][1]
        clear.assert_called_once()

        event = Event('我要看 星空', private=False)
        await plugin.follow_up(event)
        assert not event.sent and not event.stopped

        event = Event('/漫画阅读 源')
        with patch.object(plugin.client, 'sources', AsyncMock(return_value=[
                {'id': '1', 'name': 'src', 'lang': 'zh', 'displayName': '中文源'}])):
            out = [item async for item in plugin.read_manga(event)]
        assert out and '中文源' in out[0][1] and '1' in out[0][1]

        event = Event('/漫画阅读 搜索 测试', sender='other', private=False)
        out = [item async for item in plugin.read_manga(event)]
        assert '私聊' in out[0][1]

        cfg['allowed_user_ids'] = 'allowed'
        cfg2 = dict(cfg)
        plugin2 = SuwayomiReader(None, cfg2)
        event = Event('/漫画阅读 帮助', sender='other')
        out = [item async for item in plugin2.read_manga(event)]
        assert '主人' in out[0][1]
        event = Event('我要看 星空', sender='other')
        await plugin2.follow_up(event)
        assert not event.sent and not event.stopped
        event = Event('/漫画阅读 帮助', sender='allowed')
        out = [item async for item in plugin2.read_manga(event)]
        assert '用法' in out[0][1]
        await plugin2.terminate()
    finally:
        await plugin.terminate()
    print('Standalone Suwayomi plugin commands, permissions and follow-up checks OK')


if __name__ == '__main__':
    asyncio.run(main())

"""Run directly: exercise GPT ImageBridge & materials without an API or ZIP build."""
import asyncio
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from check_modules import Event, host
from contexts import ContextStore
from images import ImageBridge, MAX_IMAGES


async def run(root):
    host(root)
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from astrbot_plugin_chatgpt2api_image.main import ChatGpt2ApiImagePlugin

    now = 0
    bot = SimpleNamespace(settings={'linkage': {}}, contexts=ContextStore(clock=lambda: now), active={},
                          _session=lambda e: (e.unified_msg_origin, e.get_sender_id()),
                          _focus=Mock())
    bridge = ImageBridge(bot)
    assert not bridge.matches('改图3 背景')
    bot.settings['linkage']['image_bridge'] = True
    assert bridge.matches('/改图3 背景') and not bridge.matches('梦羽改图2 黑白')
    assert not any(bridge.matches(s) for s in ('/改图 3D', '3', '改图3D'))
    gpt = object.__new__(ChatGpt2ApiImagePlugin)
    gpt._pending_edits = {}
    gpt._sync_settings = AsyncMock(return_value=SimpleNamespace(allow_group=False))
    bot.active['gpt'] = gpt
    bridge.bind('gpt', gpt)

    async def echo(event, prompt, **kwargs):
        assert kwargs['require_image']
        yield kwargs

    gpt._handle_request = echo
    event = Event('/微调 修改')
    event.get_group_id = lambda: ''
    batch = bridge.begin(event)
    bridge.sent(batch, 3, b'img', 'https://example.org/image.png')

    async def one(gen):
        result, = [x async for x in gen]
        return result

    assert (await one(bridge.handle(event, '改图3 换色')))['images'] == [b'img']
    assert event.stopped
    assert '没有可用' in await one(bridge.handle(event, '改图2 换色'))
    other = Event('')
    other.get_sender_id = lambda: 'other'
    assert '没有可用' in await one(bridge.handle(other, '改图3 换色'))

    path = root / 'sample.png'
    path.write_bytes(b'generated')
    bridge.generated(event, path, 'base64', 600)
    assert bridge.previous(other) is None
    assert (await one(gpt.continue_edit_image(event)))['images'] == [b'generated']
    new = bridge.begin(event)
    bridge.sent(batch, 1, b'stale', '')
    assert not bridge.cache
    for i in range(1, MAX_IMAGES + 1):
        bridge.sent(new, i, b'123', '')
    bridge.sent(bridge.begin(other), 1, b'123', '')
    assert len(bridge.cache) == MAX_IMAGES + 1 and bridge.size == 3 * (MAX_IMAGES + 1)
    assert (await one(bridge.handle(event, '改图1 换色')))['images'] == [b'123']
    now += 1801
    assert not bridge.previous(event)
    assert '没有可用' in await one(bridge.handle(other, '改图1 换色'))

    gpt_prompts = []

    async def echo_draw(event, prompt, **kwargs):
        assert not kwargs['require_image'] and kwargs['images'] == []
        gpt_prompts.append(prompt)
        yield 'gpt-ok'

    gpt._handle_request = echo_draw
    assert bridge.can_draw_with_gpt()
    assert await one(bridge.draw_with_gpt(event, '1girl, solo, sunset')) == 'gpt-ok'
    assert gpt_prompts == ['1girl, solo, sunset']

    # Restoring a work must not extend its own TTL or shorten a sibling's.
    bridge.generated(event, path, '', 300, original='old')
    bridge.generated(event, path, '', 600, original='new')
    assert '回到作品2' in await one(bridge.handle(event, '回到作品2'))
    now += 301
    assert not bridge.previous(event) and '已过期' in await one(bridge.handle(event, '回到作品2'))
    assert 'new' in await one(bridge.handle(event, '创作历史'))
    for i in range(MAX_IMAGES):
        bridge.generated(event, path, '', 600, original=f'work-{i}')
    assert len(bridge._works(bot._session(event))) == MAX_IMAGES
    assert '已过期' in await one(bridge.handle(event, '查看提示词3'))
    await bridge.close()
    assert not bridge.cache and not bridge.timer and not bridge.previous(event)
    print('GPT image routing, history, materials and isolation OK')


if __name__ == '__main__':
    with tempfile.TemporaryDirectory() as folder:
        asyncio.run(run(Path(folder)))

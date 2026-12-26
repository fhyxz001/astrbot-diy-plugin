"""End-to-end conversations against the ZIP; only providers and delivery are stubbed."""
import asyncio
from io import BytesIO
from pathlib import Path
import tempfile
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from PIL import Image

from check_routing import event, run


def message(text, sender='test', private=True):
    e = event(text, private)
    e.get_sender_id = lambda: sender
    e.chain_result = lambda items: SimpleNamespace(chain=items)
    e.plain_result = lambda value: e.chain_result([value])
    e.image_result = lambda path: e.chain_result([Path(path)])
    return e


async def output(stream):
    responses = [r async for r in stream]
    assert len(responses) <= 1, responses  # stopped events get a single final yield
    return responses[0].chain if responses else []


async def check(bot):
    from astrbot.api import message_components as components
    from astrbot_plugin_murasame.modules.gpt import main as gpt_module
    from astrbot_plugin_murasame.modules.mengyu import main as my_module
    from astrbot_plugin_murasame.modules.gpt.core.client import GeneratedImage as GPTImage
    from astrbot_plugin_murasame.modules.mengyu.core.client import GeneratedImage as MYImage
    from astrbot_plugin_murasame.modules.sharemoe.main import RangPicClient

    components.Plain = my_module.Plain = gpt_module.Plain = str
    components.Image.fromFileSystem = staticmethod(Path)
    gpt, my, share = (bot.active[k] for k in ('gpt', 'mengyu', 'sharemoe'))
    for engine in (gpt, my):
        engine.config.update(cooldown_seconds=0, image_count=1, show_progress_hint=False,
                             show_generation_info=False, show_revised_prompt=False,
                             merge_multi_images=True, use_model_presets=False,
                             show_prompt=False, confirm_generation=False, allow_group=False,
                             base_url='https://example.org', api_key='fixture')
        await engine._sync_settings()
    my.engine.prepare = AsyncMock(return_value=SimpleNamespace(prompt='white cat', negative='blur',
        size=None, strategy='tags', level=2))
    url = 'https://example.org/cat.png'
    gpt.client.generate = AsyncMock(return_value=[GPTImage(b'gpt', source=url, revised_prompt='polished cat')])
    gpt.client.edit = AsyncMock(return_value=[GPTImage(b'edit', source=url)])
    my.client.generate = AsyncMock(return_value=[MYImage(b'my', source=url)])
    bridge = bot.images
    e = message('')
    session = bot._session(e)
    now = bot.contexts.now()
    bot.contexts._clock = lambda: now

    async def route(text, *args, **kwargs):
        return await output(bot.route_message(message(text, *args, **kwargs)))

    async def reply(text, *args, **kwargs):
        return '\n'.join(map(str, await route(text, *args, **kwargs)))

    assert not await route('/微调 黑色') and not await route('微调3D')
    first, = await output(bot.gpt_generate_image(message('/st 白猫')))
    assert first.read_bytes() == b'gpt'
    assert '原文：白猫' in await reply('查看提示词1') and 'polished cat' in await reply('查看提示词1')
    assert '不存在' in await reply('回到作品1', 'another')
    second, = await output(bot.gpt_continue_edit_image(message('/微调 黑色')))
    assert second.read_bytes() == b'edit' and gpt.client.edit.await_args.args[1] == b'gpt'
    assert '基于作品1' in await reply('创作历史')
    await output(bot.mengyu_continue_edit_image(message('/梦羽微调 蝴蝶结')))
    assert my.client.generate.await_args.kwargs['image_source'] == url
    assert '基于作品2' in await reply('创作历史') and '负面：blur' in await reply('查看提示词3')
    assert '回到作品1' in await reply('回到作品1') and bridge.previous(e).source == first
    assert await route('查看作品2') == [second]
    await route('微调2 戴帽子')
    assert gpt.client.edit.await_args.args[1] == b'edit' and bridge._works(session)[-1].parent == 2
    await route('梦羽重画1')
    assert bridge._works(session)[-1].parent == 1 and my.engine.prepare.await_args.args[1] == 'polished cat'
    assert '私聊' in await reply('微调1 戴帽子', private=False)
    assert len(bridge._works(session)) == 5

    async def optimize():
        await route('梦羽')
        await route('提示词')
        tip = await reply('白猫')
        assert '两个都画' in tip, tip

    assert '请先' in await reply('两个都画')
    await optimize()
    my.config['image_count'] = gpt.config['image_count'] = 3
    pair = await route('两个都画')
    assert [x.read_bytes() for x in pair if isinstance(x, Path)] == [b'my', b'gpt'], pair
    assert '梦羽 · 作品6' in pair[0] and 'GPT · 作品7' in pair[2], pair
    assert gpt.client.generate.await_args.args == my.client.generate.await_args.args == ('white cat',)
    assert gpt.client.generate.await_args.kwargs['n'] == 1
    assert bridge._works(session)[-1].original == '白猫'
    my.config['image_count'] = gpt.config['image_count'] = 1
    await route('用第一张的风格重新画')
    assert gpt.client.edit.await_args.args[1] == b'my' and bridge._works(session)[-1].parent == 6
    my.client.generate.side_effect = my_module.ImageGenerationError('模拟上游不可用')
    await optimize()
    pair = await route('两个都画')
    assert '用GPT继续生成' in pair[1] and pair[-1].read_bytes() == b'gpt', pair
    assert '已保留' in await reply('保留提示词')
    assert '暂无' in await reply('用GPT继续生成', 'other')
    assert '取消' in await reply('取消接力')
    count = gpt.client.generate.await_count
    failure = await output(bot.mengyu_generate_image(message('/梦羽 白猫')))
    assert '用GPT继续生成' in failure[0] and gpt.client.generate.await_count == count
    my.client.generate.side_effect = None
    await route('使用 GPT 继续生成')
    assert gpt.client.generate.await_count == count + 1 and gpt.client.generate.await_args.args == ('white cat',)
    assert '暂无' in await reply('重试绘图')
    gpt.client.generate.side_effect = gpt_module.ImageGenerationError('模拟超时')
    failure = await output(bot.gpt_generate_image(message('/st 另一只猫')))
    assert '用梦羽继续生成' in failure[0]
    await route('用梦羽继续生成')
    assert my.engine.prepare.await_args.args[1] == '另一只猫'
    gpt.client.generate.side_effect = None
    # The first engine can finish after a newer selection. It must not publish
    # that result or start a second billable request.
    started, release = asyncio.Event(), asyncio.Event()

    async def delayed(*args, **kwargs):
        started.set()
        await release.wait()
        return [MYImage(b'stale', source=url)]

    my.client.generate.side_effect = delayed
    await optimize()
    count = gpt.client.generate.await_count
    old = asyncio.create_task(route('两个都画'))
    await asyncio.wait_for(started.wait(), 3)
    await route('回到作品1')
    release.set()
    assert not await old and bridge.previous(e).source == first
    assert gpt.client.generate.await_count == count
    my.client.generate.side_effect = None

    # Previews keep the parent across a subsequent confirmation; multiple
    # outputs get separate numbers but /微调 still defaults to the first.
    my.config['confirm_generation'] = True
    preview = await reply('梦羽微调1 夜景')
    assert '预览' in preview and bridge.previous(e).source == first
    await route('生成')
    assert bridge._works(session)[-1].parent == 1
    my.config['confirm_generation'] = False
    gpt.client.generate.return_value = [GPTImage(b'one'), GPTImage(b'two')]
    await output(bot.gpt_generate_image(message('/st 多张 --n 2')))
    last_two = bridge._works(session)[-2:]
    assert last_two[0].number + 1 == last_two[1].number and bridge.previous(e) == last_two[0].image
    gpt.client.generate.return_value = [GPTImage(b'gpt', source=url)]
    print('ZIP: original and revised prompts, parentage, restore, comparison and explicit relay OK')

    buf = BytesIO()
    Image.new('RGB', (8, 8)).save(buf, format='PNG')
    data = buf.getvalue()
    batch = bridge.begin(e)
    bridge.sent(batch, 3, data, url, '城市夜景')
    assert '素材1' in await reply('收藏第3张') and '素材1' in await reply('收藏第3张')
    assert '为空' in await reply('素材库', 'other')
    await route('参考第3张画一张下雨的街道')
    assert gpt.client.edit.await_args.args[1] == data
    bridge.begin(e)
    assert '没有可用' in await reply('改图3 夜景') and '城市夜景' in await reply('素材库')
    assert '视觉模型' in await reply('提取素材1的画面描述')
    bot.settings['linkage']['vision_provider'] = 'test-vision'
    bot.context.llm_generate = AsyncMock(return_value=SimpleNamespace(completion_text='蓝灰色街道'))
    assert '蓝灰色' in await reply('提取素材1的画面描述')
    args = bot.context.llm_generate.await_args.kwargs
    assert args['chat_provider_id'] == 'test-vision' and args['image_urls'][0].startswith('base64://')
    await route('用素材1的配色重新生成')
    assert '蓝灰色' in gpt.client.generate.await_args.args[0]
    share.config['allowed_user_ids'] = ['other']
    assert '无搜图权限' in await reply('改图素材1 变亮')
    share.config['allowed_user_ids'] = []
    gpt.client.edit.side_effect = gpt_module.ImageGenerationError('模拟失败')
    assert '用梦羽继续生成' in await reply('改图素材1 调色')
    await route('用梦羽继续生成')
    assert my.client.generate.await_args.kwargs['image_source'] == url
    assert '用梦羽继续生成' in await reply('改图素材1 调色')
    await route('删除素材1')
    assert '原图已过期' in await reply('用梦羽继续生成')
    assert '为空' in await reply('素材库')
    bot.settings['linkage']['image_cache_mib'] = 1
    bridge.sent(bridge.begin(e), 2, b'x' * 600000, url)
    bridge.sent(bridge.begin(message('', 'other')), 1, b'y' * 600000, url)
    assert bridge.size == 600000 and '没有可用' in await reply('收藏第2张')
    now += 4000
    assert not bridge.previous(e) and '暂无' in await reply('创作历史')
    assert '暂无' in await reply('重试绘图')
    print('ZIP: material IDs, vision opt-in, allowlist, edited-image relay and expiry OK')

    cfg = bot.settings['rangpic']
    cfg.update(enabled=True, base_url='https://img.example.org', token='fixture', timeout=12,
               proxy_url='http://localhost:9090', expires_hours=6)
    host = bot.rangpic
    assert host.configured() and host.shared('rank') and host.shared('forum')
    assert host.shared('sharemoe') and host.shared('mengyu')
    share.config['rangpic_base_url'] = 'https://independent.example.org'
    assert not host.shared('sharemoe') and not host.shared('mengyu')
    assert not share._settings().rangpic_configured  # no mixed endpoint and credentials
    cfg['sharemoe'] = '公共'
    host.bind('sharemoe', share)
    assert share._settings().rangpic_configured and not share._settings().proxy_url
    assert host.client().proxy.port == 9090 and host.client().timeout == 12
    assert host.client().expires_hours == 6
    client = host.client()
    with patch.object(client, '_request', return_value=b'{"links":{"direct":"/i/test.png"}}') as post:
        assert client.upload_bytes(data, 'test.png') == 'https://img.example.org/i/test.png'
        request = post.call_args.args[0]
        assert request.get_header('Authorization') == 'Bearer fixture'
        assert b'expires_hours"\r\n\r\n6' in request.data
    from astrbot_plugin_murasame.modules.forum.main import Settings as Forum
    forum = host.forum_settings(Forum(image_host_privacy='private', image_host_expires_hours=42))
    assert forum.image_host_privacy == 'private' and forum.image_host_expires_hours == 42
    assert host.forum_client(forum).timeout == 12
    bot.settings['rank']['image_host_password'] = 'private'
    assert not host.shared('rank')
    cfg['rank'] = '公共'
    assert host.shared('rank')
    bot.settings['linkage']['publish_image'] = True
    with patch.object(RangPicClient, 'upload_bytes', return_value=url) as upload:
        assert not await bot.publish_image(e, data)
        e.is_admin = lambda: True
        e.is_private_chat = lambda: False
        assert not await bot.publish_image(e, data)
        e.is_private_chat = lambda: True
        share.config['allowed_user_ids'] = ['other']
        assert not await bot.publish_image(e, data)
        upload.assert_not_called()
        with patch.dict(bot.active, {'mengyu': my}, clear=True):
            assert await bot.publish_image(e, data) == url
            assert upload.call_args.kwargs['expires_hours'] == 1
        assert (await host.poster(data, 'demo.jpg', 4)).url == url
        assert upload.call_args.kwargs['expires_hours'] == 4
    cfg['base_url'] = 'file:///invalid'
    assert not host.configured()
    print('ZIP: shared RangPic, independent overrides, proxy, expiry and admin privacy OK')


if __name__ == '__main__':
    with tempfile.TemporaryDirectory() as tmp, asyncio.Runner() as runner:
        with patch('socket.socket.connect', side_effect=AssertionError('offline')):
            runner.run(run(Path(tmp), check, ('mengyu', 'sharemoe')))

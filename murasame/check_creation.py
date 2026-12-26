"""End-to-end GPT creation center, PromptStudio -> GPT画, ShareMoe materials & RangPic checks."""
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
    assert len(responses) <= 1, responses
    return responses[0].chain if responses else []


async def check(bot):
    from astrbot.api import message_components as components
    from astrbot_plugin_murasame.modules.gpt import main as gpt_module
    from astrbot_plugin_murasame.modules.gpt.core.client import GeneratedImage as GPTImage
    from astrbot_plugin_murasame.modules.sharemoe.main import RangPicClient

    components.Plain = gpt_module.Plain = str
    components.Image.fromFileSystem = staticmethod(Path)
    gpt, share = (bot.active[k] for k in ('gpt', 'sharemoe'))
    gpt.config.update(cooldown_seconds=0, image_count=1, show_progress_hint=False,
                      show_generation_info=False, show_revised_prompt=False,
                      merge_multi_images=True, base_url='https://example.org', api_key='fixture',
                      allow_group=False)
    await gpt._sync_settings()
    url = 'https://example.org/cat.png'
    gpt.client.generate = AsyncMock(return_value=[GPTImage(b'gpt', source=url, revised_prompt='polished cat')])
    gpt.client.edit = AsyncMock(return_value=[GPTImage(b'edit', source=url)])
    bridge = bot.images
    e = message('')
    session = bot._session(e)
    now = bot.contexts.now()
    bot.contexts._clock = lambda: now

    async def route(text, *args, **kwargs):
        return await output(bot.route_message(message(text, *args, **kwargs)))

    async def reply(text, *args, **kwargs):
        return '\n'.join(map(str, await route(text, *args, **kwargs)))

    assert 'mengyu' not in bot.active
    assert not await route('/微调 黑色') and not await route('微调3D')
    first, = await output(bot.gpt_generate_image(message('/st 白猫')))
    assert first.read_bytes() == b'gpt'
    assert '原文：白猫' in await reply('查看提示词1') and 'polished cat' in await reply('查看提示词1')
    assert '不存在' in await reply('回到作品1', 'another')
    second, = await output(bot.gpt_continue_edit_image(message('/微调 黑色')))
    assert second.read_bytes() == b'edit' and gpt.client.edit.await_args.args[1] == b'gpt'
    assert '基于作品1' in await reply('创作历史')
    assert '回到作品1' in await reply('回到作品1') and bridge.previous(e).source == first
    assert await route('查看作品2') == [second]
    await route('微调2 戴帽子')
    assert gpt.client.edit.await_args.args[1] == b'edit' and bridge._works(session)[-1].parent == 2
    await route('重画1')
    assert bridge._works(session)[-1].parent == 1
    assert '私聊' in await reply('微调1 戴帽子', private=False)
    assert len(bridge._works(session)) == 4

    # PromptStudio: prompt optimization -> GPT画 (using bundled prompt_core dictionaries)
    bot.context.get_current_chat_provider_id = AsyncMock(return_value='demo-llm')
    bot.context.llm_generate = AsyncMock(return_value=SimpleNamespace(
        completion_text='A serene white cat sitting under blooming cherry blossoms at dusk.'
    ))
    assert '请先发送' in await reply('GPT画')
    gen = (await output(bot.generate_prompt(message('/生成提示词 樱花树下的白猫'))))[0]
    assert 'white cat' in gen and 'GPT画' in gen, gen
    drawn = await route('GPT画')
    assert [x.read_bytes() for x in drawn if isinstance(x, Path)] == [b'gpt']
    assert 'white cat' in gpt.client.generate.await_args.args[0]

    # Retry / keep flow after GPT failure
    gpt.client.generate.side_effect = gpt_module.ImageGenerationError('模拟超时')
    failure = await output(bot.gpt_generate_image(message('/st 另一只猫')))
    assert '重试绘图' in failure[0] and '梦羽' not in failure[0], failure[0]
    assert '已保留' in await reply('保留提示词')
    gpt.client.generate.side_effect = None
    assert (await route('重试绘图'))[0].read_bytes() == b'gpt'
    assert '暂无' in await reply('重试绘图')

    # Check character dictionary bundled inside prompt_core
    char_list = (await output(bot.generate_prompt(message('/生成提示词 角色列表'))))[0]
    assert '可用角色' in char_list, char_list
    print('ZIP: GPT history, parentage, PromptStudio -> GPT画, character dict, and retry OK')

    # ShareMoe materials & vision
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
    await route('删除素材1')
    assert '为空' in await reply('素材库')
    print('ZIP: ShareMoe material IDs, vision opt-in and allowlist OK')

    # Shared RangPic (sharemoe / forum / rank only; no mengyu)
    cfg = bot.settings['rangpic']
    cfg.update(enabled=True, base_url='https://img.example.org', token='fixture', timeout=12,
               proxy_url='http://localhost:9090', expires_hours=6)
    host = bot.rangpic
    assert host.configured() and host.shared('rank') and host.shared('forum') and host.shared('sharemoe')
    share.config['rangpic_base_url'] = 'https://independent.example.org'
    assert not host.shared('sharemoe')
    cfg['sharemoe'] = '公共'
    host.bind('sharemoe', share)
    assert share._settings().rangpic_configured and not share._settings().proxy_url
    with patch.object(RangPicClient, 'upload_bytes', return_value=url) as upload:
        assert (await host.poster(data, 'demo.jpg', 4)).url == url
        assert upload.call_args.kwargs['expires_hours'] == 4
    cfg['base_url'] = 'file:///invalid'
    assert not host.configured()
    print('ZIP: shared RangPic for sharemoe/forum/rank OK')


if __name__ == '__main__':
    with tempfile.TemporaryDirectory() as tmp, asyncio.Runner() as runner:
        with patch('socket.socket.connect', side_effect=AssertionError('offline')):
            runner.run(run(Path(tmp), check, ('sharemoe',)))

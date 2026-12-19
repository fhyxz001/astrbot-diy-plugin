import asyncio
import re

import aiohttp
from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.message_components import Image
from astrbot.api.star import Context, Star, register

from . import nga
from .card import render
from .photos import send_photos


@register('astrbot_plugin_nga_preview', 'hexbkyoma', 'NGA 帖子预览', '1.0.4')
class NgaPreview(Star):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.config = config
        self.slots = asyncio.Semaphore(3)

    @filter.regex(r'(?is)^.*?' + nga.LINK.removeprefix('(?i)'))
    async def preview(self, event: AstrMessageEvent):
        """收到 NGA 链接后直接预览第一个主题。"""
        tid = nga.extract_tid(event.message_str)
        if not tid:
            return
        event.stop_event()
        await self.preview_tid(event, tid)

    @staticmethod
    def topic_id(url):
        if re.fullmatch(nga.LINK, url):
            return nga.extract_tid(url)
        return None

    async def preview_tid(self, event, tid):
        """原始链接与清单编号共用相同的凭证检查、限流和发送逻辑。"""
        if not re.fullmatch(r'[1-9][0-9]{0,14}', tid):
            return
        cookie = re.sub(r'^cookie:\s*', '', str(self.config.get('cookie') or '').strip(), flags=re.I)
        if not cookie or '=' not in cookie or '\n' in cookie or '\r' in cookie:
            await self.send_text(event, '请先在 NGA 帖子预览的插件设置中填写单行 Cookie。')
            return
        headers = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36'}
        stage = '请求首页'
        try:
            async with self.slots, aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=15), headers=headers,
                cookie_jar=aiohttp.DummyCookieJar(),
            ) as session:
                first = await nga.page_data(session, tid, cookie, 1)
                stage = '解析主楼'
                topic = nga.main_post(first)
                stage = '发送卡片'
                await self.send_card(event, topic, tid)
                stage = '发送配图'
                failed = await send_photos(event, session, topic.images)
                stage = '读取热评'
                comments = await nga.hot_comments(
                    session, tid, cookie, topic, first,
                    max(1, min(30, nga.number(self.config.get('pages'), 5))),
                    max(1, min(15, nga.number(self.config.get('hot_count'), 5))),
                )
                stage = '发送热评'
                if failed:
                    comments += f'\n（{failed} 张配图未送达，请查看原帖）'
                await self.send_text(event, comments)
        except nga.ReadError as exc:
            logger.warning('NGA tid=%s stage=%s reason=%s', tid, stage, exc)
            await self.send_text(event, str(exc))
        except (aiohttp.ClientError, asyncio.TimeoutError):
            await self.send_text(event, 'NGA 网络请求失败，请稍后重试。')
        except Exception as exc:
            trace = exc.__traceback__
            frames = []
            while trace:
                frames.append(f'{trace.tb_frame.f_code.co_name}:{trace.tb_lineno}')
                trace = trace.tb_next
            logger.warning('NGA 预览失败 tid=%s stage=%s error=%s trace=%s',
                           tid, stage, type(exc).__name__, ' > '.join(frames))
            await self.send_text(event, '帖子预览未完成，请检查 Cookie、帖子权限或消息平台状态。')

    async def send_card(self, event, topic, tid):
        try:
            png = await asyncio.to_thread(render, topic, tid, self.config.get('font_path'))
            await event.send(event.chain_result([Image.fromBytes(png)]))
        except Exception as exc:
            logger.warning('NGA 卡片发送失败，请检查中文字体及平台图片支持 (%s)', type(exc).__name__)
            text = f'【NGA · 主楼】{topic.title}\n{topic.author} | #{tid}\n\n{topic.body}'
            await self.send_text(event, text)

    async def send_text(self, event, text):
        try:
            await event.send(event.plain_result(text))
        except Exception as exc:
            # 平台拒收时不要再给同一会话补发错误消息。
            logger.warning('NGA 文字发送失败 error=%s', type(exc).__name__)

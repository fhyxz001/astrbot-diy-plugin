"""Standalone Suwayomi reader plugin; the murasame build reuses this class."""
import re

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, register

from .client import ReaderError, SuwayomiClient
from .reader import Reader


COMMAND = re.compile(r'^[/!！]?\s*(?:漫画阅读|suwayomi)(?:\s+|$)', re.I)
HELP = (
    '用法（仅私聊）：\n'
    '直接发送「我要看 书名」「我想看 书名」「看一下 书名 漫画」即可搜索并试读；\n'
    '多本结果按书号选择；已有阅读时可用「我要看下一话」。\n'
    '/漫画阅读 搜索 书名（或 /suwayomi 搜索 书名）\n'
    '/漫画阅读 试读 书名 · 预览1 · 阅读1 3 · 继续 · 下一页 · 上一页\n'
    '试读会把前 preview_pages 页拼成一张长图；看后回复「要」会在丛雨工具箱中自动搜索下载。\n'
    '/漫画阅读 看第3话 · 看#3 · 看ID:章节ID\n'
    '/漫画阅读 目录1 · 目录下一页 · 目录第2页 · 下一话 · 上一话 · 跳页5 · 退出阅读\n'
    '先搜索，再用书号选择作品；重名章节会列出各版本。'
)


@register('astrbot_plugin_suwayomi_reader', 'hexbkyoma', 'Suwayomi 漫画阅读', '1.0.3')
class SuwayomiReader(Star):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.config = config
        self.client = SuwayomiClient(config)
        self.reader = Reader(self.client, config)

    async def terminate(self):
        await self.reader.close()
        await self.client.close()

    def _allowed(self, event):
        if not event.is_private_chat():
            return False
        raw = str(self.config.get('allowed_user_ids') or '')
        allowed = {item.strip() for item in re.split(r'[,，\s]+', raw) if item.strip()}
        if allowed and str(event.get_sender_id()) not in allowed:
            return False
        return True

    async def _run(self, event, text):
        if not event.is_private_chat():
            return '漫画阅读仅支持私聊。'
        if not self._allowed(event):
            return '这个功能只对主人开放哦。'
        sub = text.strip()
        if not sub or sub.lower() in ('帮助', 'help'):
            return HELP
        if sub in ('退出阅读', '退出', '取消阅读'):
            self.reader.forget(event)
            return '已退出阅读并清除本次记录。'
        if sub in ('源', '漫画源', 'sources'):
            try:
                sources = await self.client.sources()
            except ReaderError as exc:
                return str(exc)
            if not sources:
                return 'Suwayomi 当前没有可用的漫画源。'
            lines = ['可用漫画源：']
            for item in sources:
                name = item.get('displayName') or item.get('name') or item['id']
                lines.append(f'{name} [{item.get("lang") or "?"}] · ID:{item["id"]}')
            return '\n'.join(lines)
        try:
            return await self.reader.handle(event, sub)
        except ReaderError as exc:
            return str(exc)
        except Exception as exc:
            logger.warning('Suwayomi 阅读处理失败：%s', type(exc).__name__)
            return '漫画阅读请求失败，请稍后重试或检查 Suwayomi 配置。'

    @filter.command('漫画阅读', alias={'suwayomi'})
    async def read_manga(self, event: AstrMessageEvent):
        """漫画阅读：/漫画阅读 搜索 书名、预览1、阅读1 3、继续。"""
        raw = (event.get_message_str() or '').strip()
        match = COMMAND.match(raw)
        sub = raw[match.end():].strip() if match else raw.lstrip('/!！').strip()
        event.stop_event()
        reply = await self._run(event, sub)
        yield event.plain_result(reply)

    @filter.event_message_type(filter.EventMessageType.ALL)
    async def follow_up(self, event: AstrMessageEvent):
        """自然语言「我要看 书名」和阅读会话中的快捷回复。"""
        text = (event.get_message_str() or '').strip()
        if not text or not self._allowed(event):
            return
        pending = self.reader.pending_title(event)
        choice = self.reader.confirm_choice(text) if pending else ''
        if choice:
            event.stop_event()
            self.reader.clear_pending(event)
            if choice == 'yes':
                reply = (f'已记下《{pending}》。自动下载搜索需要在丛雨工具箱中启用；'
                         f'也可以发送「/搜漫画 {pending}」。')
            else:
                reply = '好的，继续看可回复「继续」或「下一话」。'
            await event.send(event.plain_result(reply))
            return
        if not Reader.wants(text) and not (Reader.matches(text) and self.reader.has_session(event)):
            return
        event.stop_event()
        reply = await self._run(event, text)
        await event.send(event.plain_result(reply))

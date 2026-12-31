"""Optional CopyManga → local library refresh for private downloads."""
import asyncio

from astrbot.api import logger


class LibraryBridge:
    def __init__(self, bot):
        self.bot = bot

    def bind(self, key, instance):
        if key == 'copy':
            instance.on_chapters_saved = self.refresh

    async def refresh(self, title):
        options = self.bot.settings.get('linkage') or {}
        library = self.bot.active.get('library')
        if not options.get('refresh_library', False) or not library:
            return ''
        try:
            async with asyncio.timeout(5):
                count = await library.refresh_after_download(title)
        except Exception as exc:
            logger.warning('丛雨下载后刷新本地库失败：%s', type(exc).__name__)
            return '本地库刷新失败，不影响下载结果，可稍后发送 /manga 刷新。'
        if getattr(library, '_last_scan_triggered', False):
            note = '（已触发 MangaPilot 增量扫描）'
        elif getattr(library, '_use_mangapilot', lambda: False)():
            note = '（MangaPilot 扫描触发失败，已刷新索引）'
        else:
            note = ''
        if count:
            return f'已刷新本地库{note}，发现 {count} 个相似目录，不代表章节完整。'
        return f'已刷新本地库{note}，暂未找到相似目录，请稍后核对索引及下载目录。'

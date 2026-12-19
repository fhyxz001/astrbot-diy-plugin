"""Private, read-only manga discovery. Only the winning source owns follow-ups."""
import asyncio
import re
import time
from collections import OrderedDict
from dataclasses import dataclass

from astrbot.api import logger

SEARCH = re.compile(r'^(?:请)?(?:帮我|给我)?(?:搜(?:索)?|找|查)(?:一下)?漫画[：: ]*(.+)$')
SWITCH = {'换源', '换个源', '下一个源', '换个来源'}
LABEL = {'azusa': '梓喵 Azusa', 'copy': '拷贝漫画', 'pan': '盘搜'}
TTL = 600


@dataclass
class Search:
    keyword: str
    remaining: tuple
    owner: str = 'searching'
    expires: float = 0


class MangaRouter:
    def __init__(self, bot):
        self.bot = bot
        self.sessions = OrderedDict()

    @property
    def options(self):
        return self.bot.settings.get('linkage') or {}

    def forget(self, event):
        self.sessions.pop(self.bot._session(event), None)

    def current(self, event):
        key = self.bot._session(event)
        s = self.sessions.get(key)
        if s and s.expires > time.monotonic() and self.bot._owners.get(key, (None,))[0] == s.owner:
            return s
        self.sessions.pop(key, None)

    async def local_hint(self, event, query, tool):
        library = self.bot.active.get('library')
        if not library or not self.options.get('local_check', True) or not library._is_private(event):
            return ''
        if tool and not library._cfg_bool('enable_llm_tool', True):
            return ''
        from .modules.library.main import search_folders
        async with asyncio.timeout(4):
            data = await library._fetch_folders()
        hits = search_folders(data.get('folders') or [], query)
        if hits:
            names = '、'.join(str(x.get('name', ''))[:80] for x in hits[:3])
            return f'本地有 {len(hits)} 个相似目录：{names}\n'
        return ''

    async def fetch(self, source, module, event, query):
        if source == 'azusa':
            if module._tool_guard(event):
                raise PermissionError
            return await module._call_api('torrent.search', params={
                'query': query, 'page': 1, 'per_page': module._per_page()})
        if source == 'copy':
            if not module._is_private(event):
                raise PermissionError
            await module._sync_settings()
            return await module.client.search(query, page=1)
        from .modules.pan.main import get_configured_cloud_types
        client = await module._get_pansou_client()
        return await client.search(query, max_results=module._get_int_config('max_results', 10, minimum=1),
                                   cloud_types=get_configured_cloud_types(module.config) or None)

    @staticmethod
    def present(source, module, event, query, data):
        if source == 'copy':
            return module.present_search(event, query, 1, data)
        if source == 'azusa':
            from .modules.azusa.main import _fmt_torrent_line, _fmt_pagination
            items = [x for x in data.get('items') or [] if str(x.get('id', '')).isdigit()]
            if not items:
                return ''
            lines = [f'「{query}」搜索结果：']
            lines.extend(_fmt_torrent_line(i, item) for i, item in enumerate(items, 1))
            lines.extend([_fmt_pagination(data), '回复：详情1 / 推送1 / 下载1 / 下一页'])
            module._remember_search(event.unified_msg_origin, query, 1, items)
            return '\n'.join(filter(None, lines))
        if not data:
            return ''
        lines = [f'{i}. {item.title}\n{item.url}' + (f' 提取码：{item.password}' if item.password else '')
                 for i, item in enumerate(data, 1)]
        return '\n'.join(lines + [f'仅展示链接。需要转存请发送 /盘搜 {query}'])

    async def search(self, event, keyword='', preference='auto', *, tool=False, switch=False):
        if not self.options.get('enabled'):
            return '请先在漫画书架中启用智能联动。'
        if not event.is_private_chat():
            return '漫画联动仅支持私聊。'
        key = self.bot._session(event)
        if switch:
            old = self.current(event)
            if not old or old.owner == 'searching':
                return '请先完成一次漫画搜索。'
            if not old.remaining:
                return '没有更多可用来源，仍可操作上次结果。'
            query, order = old.keyword, old.remaining
        else:
            query = str(keyword or '').strip()
            if query.startswith('《') and query.endswith('》'):
                query = query[1:-1].strip()
            if not query or len(query) > 120 or '\n' in query:
                return '用法：/搜漫画 书名（单行，最多 120 字）'
            serial = preference == 'serial' or (preference == 'auto' and self.options.get('copy_first'))
            order = ('copy', 'azusa') if serial else ('azusa', 'copy')
            if self.options.get('pan_fallback'):
                order += ('pan',)
        order = tuple(k for k in order if k in self.bot.active)
        self.bot._focus(event, 'searching')
        state = Search(query, order, expires=time.monotonic() + TTL)
        self.sessions[key] = state
        if len(self.sessions) > 1024:
            self.sessions.popitem(last=False)
        hint = ''
        if not switch:
            try:
                hint = await self.local_hint(event, query, tool)
            except Exception as exc:
                logger.warning('丛雨本地查重失败：%s', type(exc).__name__)
                hint = '本地库暂未核对。\n'
        unavailable = []
        for i, source in enumerate(order):
            if self.current(event) is not state:
                return '已切换任务，忽略旧搜索。'
            module = self.bot.active[source]
            try:
                async with asyncio.timeout(12):
                    data = await self.fetch(source, module, event, query)
                # Do not let a slow response replace newer numbering.
                if self.current(event) is not state:
                    return '已切换任务，忽略旧搜索。'
                text = self.present(source, module, event, query, data)
            except Exception as exc:
                unavailable.append(LABEL[source])
                logger.warning('丛雨漫画搜索 %s 跳过：%s', source, type(exc).__name__)
                continue
            if not text:
                continue
            state.remaining = order[i+1:]
            state.owner = source if source != 'pan' else 'pan_preview'
            state.expires = time.monotonic() + TTL
            self.bot._focus(event, state.owner, keep_search=True)
            tip = '\n回复「换个源」继续找。' if state.remaining else ''
            return f'{hint}【{LABEL[source]}】{text}{tip}'
        if self.current(event) is not state:
            return '已切换任务，忽略旧搜索。'
        self.forget(event)
        self.bot._owners.pop(key, None)
        if not order:
            return hint + '没有启用的漫画搜索源，请开启梓喵或拷贝漫画。'
        reason = '；暂不可用或未授权：' + '、'.join(unavailable) if unavailable else ''
        if len(unavailable) == len(order):
            return hint + '本次搜索未完成' + reason
        return hint + f'未找到「{query}」的匹配结果' + reason

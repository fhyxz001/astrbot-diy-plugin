"""Private manga discovery. Transfers require explicit, focused admin replies."""
import asyncio
import re
import time

from astrbot.api import logger

from .diagnostics import http_configured, library_configured
from .manga_tasks import LABEL, RESTORE, RESUME, TTL, Page, Search, reading_title

# Consume the whole verb before extracting the title. An empty title must not
# make the regex backtrack from “下载” to “下” or “搜索” to “搜”.
REQUEST = re.compile(
    r'^(?:请)?(?:(?:帮我|给我)?(?:去|来)?\s*(?:搜索|搜|找|查找|查)|'
    r'(?:帮我|给我)(?:去|来)?\s*(?:下载|下))(?:一下)?[：:\s]*(.*)$')
COMIC = re.compile(r'^[/!！]?漫画(?:[：:\s]+(.*))?$')
OTHER = re.compile(r'^(?:图片|图像|图|照片|视频|电影|电视剧|新闻|天气|盘搜)|天气[？?。]?$')
WEATHER = re.compile(r'^(?:请)?(?:帮我|给我)?(?:查找|查询|查|搜)(?:一下)?\s*'
                     r'(?:今天|明天|后天)?\s*([\u4e00-\u9fff]{0,12}?)(?:今天|明天|后天)?的?天气[？?。]?$')
SWITCH = {'换源', '换个源', '下一个源', '换个来源', '找其他版本', '继续搜索'}
TRANSFER = re.compile(r'/?(?:转存(目录)?[ ]*([0-9]{1,6})|取消转存)')


class MangaRouter:
    def __init__(self, bot):
        self.bot = bot

    @property
    def options(self):
        return self.bot.settings.get('linkage') or {}

    def sources(self, preference='auto'):
        serial = preference == 'serial' or (preference == 'auto' and self.options.get('copy_first'))
        order = ('copy', 'azusa') if serial else ('azusa', 'copy')
        if self.options.get('pan_fallback'):
            order += ('pan',)
        return tuple(k for k in order if k in self.bot.active)

    def reader_options(self, event):
        if not event.is_private_chat() or not self.options.get('enabled'):
            return False, False
        active = self.bot.active
        available = ('copy' in active
                     or ('azusa' in active and not active['azusa']._tool_guard(event))
                     or (self.options.get('pan_fallback') and 'pan' in active
                         and http_configured(active['pan'].config.get('pansou_url'))))
        local = (available and self.options.get('local_check', True) and 'library' in active
                 and library_configured(active['library']))
        return bool(available), bool(local)

    def natural(self, text, owner, *, reading=False):
        """Return a title, or None to leave ordinary conversation untouched."""
        if text in ('查看本地', '查找下载', '找其他版本', '查看所有来源', '查看全部来源', '查看任务'):
            return None
        if reading:
            from .modules.suread.reader import WANT
            match = WANT.fullmatch(text)
        else:
            comic = COMIC.fullmatch(text)
            if comic:
                return (comic[1] or '').strip() or None
            match = REQUEST.fullmatch(text)
        if not match:
            return None
        title = match[1].strip()
        if not title or title == '一下':
            return None
        if title.startswith(('本地漫画', '漫画库', '漫画列表')):
            return None
        if title.startswith('漫画'):
            return title[2:].lstrip('：: ') or None
        if OTHER.search(title):
            return None
        if title.endswith('漫画'):
            return title[:-2].rstrip() or None
        mode = self.options.get('natural_mode', '智能')
        if mode in ('宽松', 'loose'):
            return title
        if mode in ('严格', 'strict'):
            return None
        quoted = title.startswith('《') and title.endswith('》') and bool(title[1:-1].strip())
        if reading:
            from .modules.suread.reader import CHOICE, Reader
            navigation = owner == 'suread' and (Reader.matches(title) or re.fullmatch(CHOICE, title))
            return title if quoted or navigation else None
        if quoted and owner in ('azusa', 'copy', 'library', 'pan_preview', 'manga_overview', 'suread'):
            return title
        return None

    def suspend(self, event):
        # A source page may be resumed. A pending 115 directory choice may not.
        key = self.bot._session(event)
        self.bot.contexts.drop(key, 'pan_preview')
        self.bot.contexts.drop(key, 'pan_directory')

    def forget(self, event):
        self.suspend(event)
        self.bot.contexts.drop(self.bot._session(event), 'manga')

    def saved(self, event):
        key = self.bot._session(event)
        state = self.bot.contexts.get(key, 'manga')
        if state and state.expires <= time.monotonic():
            self.forget(event)
            if self.bot.contexts.get(key, 'focus') == state.owner:
                self.bot.contexts.drop(key, 'focus')
            return None
        return state

    def focused(self, event):
        state = self.saved(event)
        if state and self.bot.contexts.get(self.bot._session(event), 'focus') == state.owner:
            return state

    def current(self, event):
        """Only a focused multi-source query accepts the implicit switch command."""
        state = self.focused(event)
        if state and state.linked:
            return state

    def capture(self, event, source, native, *, follow=False):
        """Native commands and pagination must use the same page as numbered previews."""
        if not self.options.get('enabled') or not event.is_private_chat() or not native:
            return
        page = Page(source, native)
        if not page.titles:
            return
        state = self.focused(event) if follow else None
        if state and state.source == source:
            state.pages[source] = page
        else:
            query = native.keyword if source == 'library' else native.query
            state = Search(query or '本地漫画库', source=source, pages={source: page}, linked=False)
            self.bot.contexts.put(self.bot._session(event), 'manga', state, ttl=TTL)

    def matches_transfer(self, text):
        return self.options.get('pan_transfer', False) and TRANSFER.fullmatch(text.strip()) is not None

    def _can_transfer(self, event):
        return (all(self.options.get(k, False) is True for k in ('enabled', 'pan_fallback', 'pan_transfer'))
                and event.is_private_chat() and event.is_admin() and 'pan' in self.bot.active)

    async def transfer(self, event, text):
        match = TRANSFER.fullmatch(text.strip())
        if not match:
            return
        event.stop_event()
        if not self._can_transfer(event):
            yield event.plain_result('转存需在「智能联动」开启网盘搜漫画与存进 115（仅管理员私聊可用）。')
            return
        key = self.bot._session(event)
        state = self.current(event)
        items = self.bot.contexts.get(key, 'pan_preview')
        if not state or state.owner != 'pan_preview' or not items:
            yield event.plain_result('没有有效的盘搜结果，可能已过期或切换任务，请重新搜漫画。')
            return
        if not match[2]:
            self.bot.contexts.drop(key, 'pan_directory')
            yield event.plain_result('已取消本次转存。')
            return
        from .modules.pan.main import get_configured_dirs, format_dir_prompt
        module = self.bot.active['pan']
        dirs = get_configured_dirs(module.config)
        index = int(match[2])
        if match[1]:
            pending = self.bot.contexts.get(key, 'pan_directory')
            if not pending or pending[1] != dirs:
                yield event.plain_result('目录选择已失效，请重新回复「转存序号」。')
                return
            if not 1 <= index <= len(dirs):
                yield event.plain_result(f'请回复「转存目录1」至「转存目录{len(dirs)}」。')
                return
            item, directory = pending[0], dirs[index - 1]
        else:
            self.bot.contexts.drop(key, 'pan_directory')
            if not 1 <= index <= len(items):
                yield event.plain_result('资源序号超出范围。')
                return
            item = items[index - 1]
            if not item.is_115_transferable:
                yield event.plain_result('仅支持 115 分享或 magnet/ed2k 离线链接。')
                return
            if len(dirs) > 1:
                timeout = min(module._get_int_config('select_timeout', 60, minimum=10),
                              max(1, int(state.expires - time.monotonic())))
                self.bot.contexts.put(key, 'pan_directory', (item, dirs), ttl=timeout)
                yield event.plain_result(format_dir_prompt(1, dirs, timeout,
                    header=f'已选第 {index} 项：{item.title}，请选择 115 目录：',
                    instruction=f'请在 {timeout} 秒内回复「转存目录2」等，或「取消转存」。'))
                return
            directory = dirs[0]
        # Consume the snapshot before yielding control; duplicate messages cannot replay it.
        self.suspend(event)
        state.pages.pop('pan')
        state.history = [s for s in state.history if s != 'pan']
        state.source = ''
        if not state.pages:
            self.forget(event)
        self.bot.contexts.drop(key, 'focus')
        yield event.plain_result(await module.run_transfer([item], directory, event=event))

    def allowed(self, event, source, tool=False, *, linked=True):
        module = self.bot.active.get(source)
        if not module or not event.is_private_chat():
            return False
        if source == 'library':
            return ((not linked or self.options.get('local_check', True)) and module._is_private(event)
                    and (not tool or module._cfg_bool('enable_llm_tool', True)))
        if source == 'azusa':
            return not module._tool_guard(event)
        if source == 'copy':
            return module._is_private(event)
        return source == 'pan' and self.options.get('pan_fallback', False)

    async def local_matches(self, event, query, tool):
        if not self.allowed(event, 'library', tool):
            return []
        from .modules.library.main import search_folders
        async with asyncio.timeout(4):
            data = await self.bot.active['library']._fetch_folders()
        return search_folders(data.get('folders') or [], query)

    @staticmethod
    def hint(hits):
        if not hits:
            return ''
        names = '、'.join(str(x.get('name', ''))[:80] for x in hits[:3])
        return f'本地有 {len(hits)} 个相似目录：{names}\n'

    async def local_hint(self, event, query, tool):
        return self.hint(await self.local_matches(event, query, tool))

    async def fetch(self, source, event, query, tool):
        """No native state writes here: parallel and superseded requests are speculative."""
        module = self.bot.active[source]
        if source == 'library':
            from .modules.library.main import folder_page
            hits = await self.local_matches(event, query, tool)
            if hits:
                size = module._cfg_int('per_page', 20, 1, 50) if hasattr(module, '_cfg_int') else 20
                text, view = folder_page(hits, query, 1, size)
                return Page(source, view, text), self.hint(hits)
        elif not self.allowed(event, source, tool):
            raise PermissionError
        elif source == 'azusa':
            from .modules.azusa.main import SearchContext, _fmt_torrent_line, _fmt_pagination
            data = await module._call_api('torrent.search', params={
                'query': query, 'page': 1, 'per_page': module._per_page()})
            items = [x for x in data.get('items') or [] if str(x.get('id', '')).isdigit()]
            if items:
                lines = [f'「{query}」搜索结果：']
                lines.extend(_fmt_torrent_line(i, item) for i, item in enumerate(items, 1))
                lines.extend([_fmt_pagination(data), '回复：详情1 / 推送1 / 下载1 / 下一页'])
                return Page(source, SearchContext.from_items(query, 1, items), '\n'.join(filter(None, lines))), ''
        elif source == 'copy':
            await module._sync_settings()
            data = await module.client.search(query, page=1)
            text, search = module.prepare_search(query, 1, data)
            if search:
                return Page(source, search, text), ''
        else:
            from .modules.pan.main import get_configured_cloud_types
            client = await module._get_pansou_client()
            data = await client.search(query, max_results=module._get_int_config('max_results', 10, minimum=1),
                                       cloud_types=get_configured_cloud_types(module.config) or None)
            if data:
                lines = [f'{i}. {item.title}\n{item.url}' + (f' 提取码：{item.password}' if item.password else '')
                         for i, item in enumerate(data, 1)]
                return Page(source, tuple(data), '\n'.join(lines), self._can_transfer(event)), ''
        return None, ''

    async def request(self, source, event, query, tool):
        try:
            async with asyncio.timeout(12):
                page, hint = await self.fetch(source, event, query, tool)
            return page, hint, False
        except Exception as exc:
            logger.warning('丛雨漫画搜索 %s 跳过：%s', source, type(exc).__name__)
            return None, '本地库暂未核对。\n' if source == 'library' else '', True

    def activate(self, event, state, source, revision, *, tool=False, back=False):
        key = self.bot._session(event)
        valid = [s for s in state.pages if self.allowed(event, s, tool, linked=state.linked)]
        if not valid or (source and source not in valid):
            return '该来源没有可恢复的结果，或当前无权查看。'
        remaining = state.expires - time.monotonic()
        if remaining <= 0 or not revision.current():
            return '搜索已过期或已切换任务，请重新搜索。'
        self.suspend(event)
        state.select(source, back=back)
        self.bot.contexts.put(key, 'manga', state, ttl=remaining)
        self.bot._focus(event, state.owner, keep_search=True, revision=revision)
        if not source:
            return state.overview(valid)
        page = state.page
        page.install(self.bot.active[source], event)
        lines = [f'【{LABEL[source]}】' + (page.text or f'《{state.keyword}》第 {page.number} 页\n{page.listing()}')]
        if source == 'pan':
            if page.transferable and self._can_transfer(event):
                first = next((i for i, item in enumerate(page.native, 1) if item.is_115_transferable), None)
                if first:
                    self.bot.contexts.put(key, 'pan_preview', page.native, ttl=remaining)
                    lines.append(f'回复「转存{first}」等转存至 115（仅配置一个目录时直接执行）。')
                else:
                    lines.append('本次没有可转存至 115 的资源。')
            else:
                lines.append(f'仅展示链接。需要转存请发送 /盘搜 {state.keyword}')
        else:
            su = self.bot.active.get('suread')
            if su and su._allowed(event):
                lines.append(f'回复「试读{page.first}」在线预览。')
        if state.remaining:
            if source == 'library':
                lines.append('本地命中相似目录，不代表章节完整。回复「查看本地」重看，或「继续搜索」找其他版本。')
            else:
                lines.append('回复「换个源」继续找。')
        if len(valid) > 1:
            lines.append('回复「查看所有来源」切换已找到的结果。')
        if state.resume_reader:
            lines.append('回复「继续」可返回刚才的阅读。')
        return '\n'.join(lines)

    def restore(self, event, text):
        state = self.saved(event)
        if not state:
            return '没有可恢复的漫画搜索，可能已过期，请重新搜索。'
        if text in RESUME:
            source = state.source
        elif text == '上一个源':
            source = next((s for s in reversed(state.history) if s != state.source), None)
            if not source:
                return '没有更早的来源，可回复「查看所有来源」。'
        elif text in RESTORE:
            source = RESTORE[text]
        else:
            source = ''
        session = self.bot._session(event)
        reply = self.activate(event, state, source, self.bot.contexts.begin(session), back=text == '上一个源')
        if source and state.source == source and self.focused(event) is state:
            self.bot.contexts.put(session, 'numbered_choice', state.page, ttl=TTL)
        return reply

    def trial(self, event, number):
        state = self.focused(event)
        if not state or not state.page:
            return '', '请先选择来源，再回复「试读1」。'
        page = state.page
        if page.source == 'pan' or not self.allowed(event, page.source, linked=state.linked):
            return '', '该来源不支持在线试读，请切换到梓喵、拷贝或本地书架。'
        index = int(number) if number else page.first
        if not page.first <= index < page.first + len(page.titles):
            return '', f'请按本页编号试读：{page.first}–{page.first + len(page.titles) - 1}。'
        return reading_title(page.titles[index - page.first], state.keyword), ''

    def origin(self, event):
        """A preview may borrow one exact search page, not any later search for the same title."""
        key = self.bot._session(event)
        state = self.saved(event)
        origin = self.bot.contexts.get(key, 'reader_origin')
        su = self.bot.active.get('suread')
        if not (state and origin and state.page is origin[0] and su and su.reader.has_session(event)):
            return None
        if (su.reader.sessions[key].books is origin[1]
                and self.allowed(event, state.source, linked=state.linked)):
            return state

    def plan(self, keyword, preference):
        mode = self.options.get('search_mode', '快速')
        if preference == 'auto':
            preference = {'综合': 'all', '智能': 'smart'}.get(mode, 'quick')
        query = str(keyword or '').strip()
        if preference == 'smart':
            match = re.fullmatch(r'(.+?)\s*(最新章节|最新话|连载版|有没有更新|单行本|全集)[？?]?', query)
            if match:
                query = match[1].strip()
                preference = 'volume' if match[2] in ('单行本', '全集') else 'serial'
        if query.startswith('《') and query.endswith('》'):
            query = query[1:-1].strip()
        order = self.sources(preference if preference in ('volume', 'serial') else 'auto')
        return query, order, preference in ('all', 'combined')

    async def search(self, event, keyword='', preference='auto', *, tool=False,
                     switch=False, resume_reader=False):
        if not self.options.get('enabled'):
            return '请先在「智能联动」打开私聊自动多源搜漫画。'
        if not event.is_private_chat():
            return '漫画联动仅支持私聊。'
        key = self.bot._session(event)
        old = self.current(event) if switch else None
        if switch:
            if not old:
                return '请先完成一次漫画搜索。'
            if not old.remaining:
                return '没有更多可用来源，仍可操作上次结果。'
            query, order, combined = old.keyword, old.remaining, False
        else:
            query, order, combined = self.plan(keyword, preference)
            if not query or len(query) > 120 or '\n' in query or '\r' in query:
                return '用法：/搜漫画 [快速|综合|智能] 书名（单行，最多 120 字）'
        revision = self.bot.contexts.begin(key)
        # Keep every page inside its native cache lifetime, including faster
        # responses that wait for a slow source during a combined search.
        deadline = time.monotonic() + TTL
        if not switch and not tool:
            self.bot._focus(event, 'searching', revision=revision)
        if not switch and self.allowed(event, 'library', tool):
            order = ('library',) + order

        def current():
            return revision.current() and (not switch or self.current(event) is old)

        stale = '已切换任务，忽略旧搜索。'
        responses = {}
        if combined:
            # Preserve configured order, not completion order. Each source has its own timeout.
            results = await asyncio.gather(*(self.request(s, event, query, tool) for s in order))
            responses = dict(zip(order, results))
        pages, unavailable, hint = {}, [], ''
        for i, source in enumerate(order):
            if not current():
                return stale
            if old and source in old.pages:
                return self.activate(event, old, source, revision, tool=tool)
            if not combined:
                responses[source] = await self.request(source, event, query, tool)
            if not current():
                return stale
            page, note, failed = responses[source]
            hint += note
            status = '失败或未授权' if failed else '请求成功'
            self.bot.contexts.put(key, 'source_status', LABEL[source] + status, ttl=300)
            if failed:
                unavailable.append(LABEL[source])
            if not page or not self.allowed(event, source, tool):
                continue
            pages[source] = page
            if combined or (source == 'library' and not self.options.get('local_first')):
                continue
            state = old or Search(query, expires=deadline, resume_reader=resume_reader)
            state.pages.update(pages)
            state.remaining = order[i+1:]
            reply = self.activate(event, state, source, revision, tool=tool)
            return (hint if source != 'library' else '') + reply
        if not current():
            return stale
        if switch:
            label = LABEL.get(old.source, '综合')
            return f'其他来源暂时没有可用结果。已保留之前的{label}搜索结果，仍可操作原编号。'
        reason = '；暂不可用或未授权：' + '、'.join(unavailable) if unavailable else ''
        if combined and pages:
            state = Search(query, tuple(pages), pages=pages, expires=deadline, resume_reader=resume_reader)
            source = next(iter(pages)) if len(pages) == 1 else ''
            reply = self.activate(event, state, source, revision, tool=tool)
            return '【综合搜索】' + reply + reason
        if 'library' in pages and not tool:
            state = Search(query, pages=pages, expires=deadline, resume_reader=resume_reader)
            reply = self.activate(event, state, 'library', revision)
            return f'没有其他可用结果{reason}\n{reply}'
        if resume_reader:
            self.bot._focus(event, 'suread', revision=revision)
            hint += '可回复「继续」返回阅读。\n'
        elif not tool:
            self.bot.contexts.drop(key, 'focus')
        if not order or order == ('library',):
            return hint + '没有启用的漫画搜索源，请开启梓喵或拷贝漫画。'
        if len(unavailable) == len(order):
            return hint + '本次搜索未完成' + reason
        return hint + f'未找到「{query}」的匹配结果' + reason

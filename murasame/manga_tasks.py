"""Numbered manga pages. Only an explicitly selected page owns native replies."""
from dataclasses import dataclass, field
import re
import time


TTL = 600
LABEL = {'azusa': '梓喵 Azusa', 'copy': '拷贝漫画', 'pan': '盘搜', 'library': '本地书架'}
SELECT = {'azusa': '返回梓喵', 'copy': '返回拷贝', 'pan': '返回盘搜', 'library': '查看本地'}
RESTORE = {text: key for key, text in SELECT.items()}
RESTORE.update({'返回本地': 'library', '返回拷贝漫画': 'copy', '返回梓喵搜索': 'azusa'})
RESUME = {'返回搜索', '返回漫画搜索', '返回搜索结果'}
TRIAL = re.compile(r'试读\s*([0-9]{1,6})?')
NUMBERED = re.compile(r'(?:下载|详情|推送|目录)\s*#?[0-9]{1,6}')


def reading_title(name, fallback):
    """Strip common release/volume suffixes, not numbers that are part of a title."""
    name = ' '.join(str(name or '').split())
    quoted = re.search(r'《([^《》]+)》', name)
    if quoted:
        return quoted[1][:120]
    name = re.sub(r'^(?:\[[^\]]+\]|【[^】]+】)\s*', '', name)
    name = re.sub(r'\s*(?:第\s*\d+(?:\s*[-~～至]\s*\d+)?\s*[卷话册章]|'
                  r'\s+(?:vol\.?\s*\d+|\d+\s*[-~～至]\s*\d+\s*卷?|全集|单行本|连载版|番外篇)|'
                  r'\s+0\d{1,2}$).*$', '', name, flags=re.I).strip()
    return (name or fallback)[:120]


@dataclass
class Page:
    source: str
    native: object
    text: str = ''
    transferable: bool = False

    @property
    def titles(self):
        if self.source == 'copy':
            return tuple(item['name'] for item in self.native.results)
        if self.source == 'pan':
            return tuple(item.title for item in self.native)
        return self.native.titles

    @property
    def first(self):
        return getattr(self.native, 'first', 1)

    @property
    def number(self):
        return getattr(self.native, 'page', 1)

    def listing(self, limit=None):
        titles = self.titles[:limit]
        lines = [f'{i}. {title}' for i, title in enumerate(titles, self.first)]
        if limit and len(titles) < len(self.titles):
            lines.append(f'… 本页共 {len(self.titles)} 项')
        return '\n'.join(lines)

    def install(self, module, event):
        """Restore exactly these IDs, never confirmations or an unrelated catalog."""
        umo = event.unified_msg_origin
        if self.source == 'azusa':
            module.install_search(umo, self.native)
        elif self.source == 'copy':
            key = module._session_key(event)
            module._search_cache[key] = self.native
            getattr(module, '_catalog_cache', {}).pop(key, None)
        elif self.source == 'library':
            module._remember_view(umo, self.native)


@dataclass
class Search:
    keyword: str
    remaining: tuple = ()
    source: str = ''  # an empty source is the non-actionable combined overview
    pages: dict[str, Page] = field(default_factory=dict)
    history: list[str] = field(default_factory=list)
    expires: float = field(default_factory=lambda: time.monotonic() + TTL)
    resume_reader: bool = False
    linked: bool = True

    @property
    def owner(self):
        if self.source == 'pan':
            return 'pan_preview'
        return self.source or 'manga_overview'

    @property
    def page(self):
        return self.pages.get(self.source)

    def select(self, source, *, back=False):
        if back:
            self.history = self.history[:self.history.index(source)]
        elif source != self.source and self.source:
            self.history = [s for s in self.history if s != self.source] + [self.source]
        self.source = source
        self.remaining = tuple(s for s in self.remaining if s != source)

    def overview(self, sources):
        lines = [f'《{self.keyword}》可用来源（各自独立编号）：']
        for key in sources:
            page = self.pages[key]
            lines.append(f'【{LABEL[key]} · 第 {page.number} 页】回复「{SELECT[key]}」')
            lines.append(page.listing(3))
        lines.append('请先选择来源，再按该来源的编号操作。')
        return '\n'.join(lines)

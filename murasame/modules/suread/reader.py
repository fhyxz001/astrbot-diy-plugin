"""Private, on-demand reader. The caller owns the client and authorization."""
import asyncio
import re
import time
from collections import OrderedDict
from dataclasses import dataclass, replace
from decimal import Decimal, InvalidOperation
from io import BytesIO

from astrbot.api.message_components import Image


TTL = 30 * 60
CONFIRM_TTL = 10 * 60
MAX_SESSIONS = 128
CATALOG_SIZE = 12
PREVIEW_PAGE_WIDTH = 720
PREVIEW_PAGE_HEIGHT = 3000
PREVIEW_IMAGE_HEIGHT = 8000
PREVIEW_GAP = 12
NUMBER = r'[0-9]{1,9}(?:\.[0-9]{1,6})?'
CHOICE = rf'(?:#[0-9]{{1,9}}|ID[:：](?:local:)?[0-9]{{1,20}}|(?:第)?{NUMBER}(?:话|章)?)'
BOOK = re.compile(r'(章节|目录|预览)\s*([0-9]{1,4})')
READ = re.compile(rf'阅读\s*([0-9]{{1,4}})\s+({CHOICE})', re.I)
LOOK = re.compile(rf'看\s*({CHOICE})', re.I)
CATALOG = re.compile(r'目录(?:下一页|上一页|第([0-9]{1,6})页)?')
JUMP = re.compile(r'跳页\s*([0-9]{1,6})')
TRIAL = re.compile(r'试读\s*(.+)', re.S)
WANT = re.compile(r'^(?:我)?(?:(?:要|想)看(?:一下)?|看一下)[：:\s]*(.+)$', re.S)
NAV = {'继续', '继续阅读', '下一页', '上一页', '下一话', '上一话', '退出阅读'}
NEED_SEARCH = '没有有效的搜索记录，请先发送「搜索 书名」。'
YES_WORDS = frozenset({
    '查找下载', '要', '要的', '要啊', '要吧', '要呀', '要下载', '要下', '下载', '下载吧',
    '下吧', '下', '好', '好的', '好吧', '可以', '可以的', '行', '行的', '嗯',
    '嗯嗯', '是', '是的', '对', '对的', '同意', '需要', '来吧', '走起', '确认',
    'yes', 'yep', 'y', 'ok', 'okay', 'sure', 'download', 'dl',
})
NO_WORDS = frozenset({
    '不', '不要', '不要了', '不用', '不用了', '不需要', '不了', '不下载', '不想',
    '不想看', '算了', '先不', '暂时不', '别', '否', '不要下载', '不看了', '不看',
    'no', 'n', 'nope', 'cancel', 'stop',
})
PUNCT = re.compile(r'[\s,，。.!！~～?？、]+')


def _text(value, limit=72):
    return ' '.join(str(value or '').split())[:limit]


def _number(chapter):
    try:
        value = Decimal(str(chapter.get('chapterNumber')))
        return value if value.is_finite() and value >= 0 else None
    except InvalidOperation:
        return None


def _chapter_line(index, chapter):
    number = _number(chapter)
    name = _text(chapter.get('name')) or '未命名'
    group = _text(chapter.get('scanlator'), 40)
    parts = [f'#{index + 1}']
    if number is not None:
        parts.append(f'第{number}话')
    parts.append(name)
    if group:
        parts.append(f'[{group}]')
    parts.append(f'ID:{chapter["id"]}')
    return ' '.join(parts)


def _stitch_images(data_list):
    """Stitch preview pages into one image, using a 2-column grid when too tall."""
    from PIL import Image as PILImage

    resample = getattr(PILImage, 'Resampling', PILImage).LANCZOS
    frames = []
    for data in data_list:
        with PILImage.open(BytesIO(data)) as opened:
            opened.load()
            if opened.mode in ('RGBA', 'LA') or (
                    opened.mode == 'P' and 'transparency' in opened.info):
                rgba = opened.convert('RGBA')
                frame = PILImage.new('RGB', rgba.size, 'white')
                frame.paste(rgba, mask=rgba.getchannel('A'))
            else:
                frame = opened.convert('RGB')
        width, height = frame.size
        if width <= 0 or height <= 0:
            raise ValueError('empty page')
        scale = min(1.0, PREVIEW_PAGE_WIDTH / width, PREVIEW_PAGE_HEIGHT / height)
        if scale < 1.0:
            frame = frame.resize(
                (max(1, round(width * scale)), max(1, round(height * scale))),
                resample,
            )
        frames.append(frame)
    if not frames:
        raise ValueError('no pages')

    cell_width = max(frame.width for frame in frames)

    def layout(columns):
        rows = (len(frames) + columns - 1) // columns
        row_heights = []
        for row in range(rows):
            row_frames = frames[row * columns:(row + 1) * columns]
            row_heights.append(max(frame.height for frame in row_frames))
        width = cell_width * columns + PREVIEW_GAP * (columns - 1)
        height = sum(row_heights) + PREVIEW_GAP * (rows - 1)
        return rows, row_heights, width, height

    columns = 1
    rows, row_heights, width, height = layout(columns)
    if height > PREVIEW_IMAGE_HEIGHT and len(frames) > 1:
        columns = 2
        rows, row_heights, width, height = layout(columns)
    canvas = PILImage.new('RGB', (width, height), 'white')
    y = 0
    for row in range(rows):
        for col in range(columns):
            index = row * columns + col
            if index >= len(frames):
                break
            frame = frames[index]
            x = col * (cell_width + PREVIEW_GAP) + (cell_width - frame.width) // 2
            canvas.paste(frame, (x, y))
        y += row_heights[row] + PREVIEW_GAP
    if height > PREVIEW_IMAGE_HEIGHT:
        ratio = PREVIEW_IMAGE_HEIGHT / height
        canvas = canvas.resize(
            (max(1, round(width * ratio)), PREVIEW_IMAGE_HEIGHT), resample)
    output = BytesIO()
    canvas.save(output, 'JPEG', quality=82, optimize=True)
    return output.getvalue()


@dataclass
class Session:
    books: list
    expires: float = 0
    book: int = 0                  # one-based search index; 0 = no open book
    chapters: tuple = ()
    catalog_page: int = 1
    browsing: bool = False
    chapter: int = -1              # zero-based chapter index
    pages: tuple = ()
    start: int = 0                 # beginning of last displayed batch
    cursor: int = 0                # next unacknowledged page
    pending: str = ''              # title awaiting a download confirmation
    pending_until: float = 0


class Reader:
    interaction_current = staticmethod(lambda: True)
    preview_options = None  # optional host callback: (can_search_downloads, can_check_local)

    def __init__(self, client, config):
        self.client = client
        self.config = config
        self.sessions = OrderedDict()
        self.busy = set()
        self.closed = False

    @staticmethod
    def matches(text):
        text = text.strip()
        return text in NAV or any(p.fullmatch(text) for p in (BOOK, READ, LOOK, CATALOG, JUMP, TRIAL))

    @staticmethod
    def wants(text):
        """Natural trigger: 「我要看 书名」 / 「我想看 书名」."""
        return WANT.fullmatch((text or '').strip()) is not None

    @staticmethod
    def confirm_choice(text):
        compact = PUNCT.sub('', (text or '').strip()).lower()
        if compact in YES_WORDS:
            return 'yes'
        if compact in NO_WORDS:
            return 'no'
        return ''

    def pending_title(self, event):
        key = self._key(event)
        state = self._current(key) if key else None
        if state and state.pending and state.pending_until > time.monotonic():
            return state.pending
        return ''

    def clear_pending(self, event):
        key = self._key(event)
        state = self._current(key) if key else None
        if state:
            state.pending = ''
            state.pending_until = 0

    def has_session(self, event):
        key = self._key(event)
        return bool(key and self._current(key))

    def _limit(self, name, default, maximum):
        try:
            value = int(self.config.get(name, default))
        except (TypeError, ValueError, OverflowError):
            value = default
        return min(maximum, max(1, value))

    @staticmethod
    def _key(event):
        if not event.is_private_chat():
            return None
        sender = event.get_sender_id()
        if sender is None or not str(sender) or not event.unified_msg_origin:
            return None
        return event.unified_msg_origin, str(sender)

    def _current(self, key):
        state = self.sessions.get(key)
        if state and state.expires <= time.monotonic() and key not in self.busy:
            del self.sessions[key]
            return None
        return state

    def title(self, event, index: int) -> str:
        key = self._key(event)
        state = self._current(key)
        if key not in self.busy and state and 1 <= index <= len(state.books):
            return _text(state.books[index - 1].get('title'), 120)
        return ''

    def forget(self, event):
        key = self._key(event)
        if key:
            self.sessions.pop(key, None)

    async def close(self):
        self.closed = True
        self.sessions.clear()

    async def handle(self, event, text) -> str:
        key = self._key(event)
        if not key:
            return '在线阅读仅限私聊。'
        if self.closed:
            return '阅读器已关闭。'
        if key in self.busy:
            return '上一次阅读请求还在处理，请稍后再试。'
        text = text.strip()
        if text == '试读':
            return '用法：试读 书名（单行，最多 120 字）。'
        if text == '退出阅读':
            self.sessions.pop(key, None)
            return '已退出阅读并清除本次记录。'
        # Work on a private cursor. Only publish a revision that is still active.
        original = self._current(key)
        state = replace(original, pending='', pending_until=0) if original else None
        if len(self.busy) >= MAX_SESSIONS:
            return '阅读器繁忙，请稍后再试。'
        self.busy.add(key)
        try:
            want = WANT.fullmatch(text)
            if want:
                raw = want[1].strip()
                if raw.startswith('《') and raw.endswith('》'):
                    query = raw[1:-1].strip()
                else:
                    query = raw
                    if query.endswith('漫画'):
                        query = query[:-2].rstrip()
                if not query or len(query) > 120 or '\n' in query:
                    return '用法：我要看 书名（单行，最多 120 字）。'
                if state and self.matches(query):
                    text = query
                elif state and re.fullmatch(CHOICE, query):
                    text = '看' + query
                else:
                    text = '试读 ' + query
            trial = TRIAL.fullmatch(text)
            if trial:
                query = trial[1].strip()
                if not query or len(query) > 120 or '\n' in query:
                    return '用法：试读 书名（单行，最多 120 字）。'
                books = await self.client.search(query)
                if not books or self.closed or not self.interaction_current():
                    return '没有找到匹配的漫画。'
                books = books[:self._limit('search_limit', 10, 20)]
                candidate = Session(books)
                if len(books) > 1:
                    listing = await self._results(event, candidate)
                    state = candidate
                    return listing + '\n找到多本漫画，请先用「预览1」选择要试读的作品。'
                # A failed lookup (e.g. a book without chapters) must not
                # discard the previous book's cursor or claim its focus.
                reply = await self._dispatch(event, candidate, '预览1')
                if candidate.pages:
                    state = candidate
                return reply
            if not self.matches(text):
                query = re.sub(r'^搜索(?:[：:\s]+|$)', '', text).strip()
                if not query or len(query) > 120 or '\n' in query:
                    return '用法：搜索 书名（单行，最多 120 字）。'
                state = None
                books = await self.client.search(query)
                if not books or self.closed or not self.interaction_current():
                    return '没有找到匹配的漫画。'
                state = Session(books[:self._limit('search_limit', 10, 20)])
                return await self._results(event, state)
            if not state:
                return NEED_SEARCH
            return await self._dispatch(event, state, text)
        finally:
            self.busy.discard(key)
            if (not self.closed and self.interaction_current()
                    and self.sessions.get(key) is original):
                if state is None:
                    self.sessions.pop(key, None)
                else:
                    state.expires = time.monotonic() + TTL
                    self.sessions[key] = state
                    self.sessions.move_to_end(key)
                    while len(self.sessions) > MAX_SESSIONS:
                        victim = next(k for k in self.sessions if k not in self.busy)
                        del self.sessions[victim]

    async def _send_image_bytes(self, event, data):
        if not data or self.closed or not self.interaction_current():
            return False
        try:
            result = await event.send(event.chain_result([Image.fromBytes(data)]))
            return result is not False
        except Exception:
            # Do not expose signed paths, API errors or credentials in chat.
            return False

    async def _image(self, event, path):
        if not path or self.closed:
            return False
        try:
            data = await self.client.image(path)
        except Exception:
            return False
        return await self._send_image_bytes(event, data)

    async def _details(self, event, book):
        lines = []
        if book.get('author'):
            lines.append('作者：' + _text(book['author']))
        if book.get('description'):
            lines.append('简介：' + _text(book['description'], 240))
        if self.config.get('show_cover', True) and book.get('thumbnailUrl'):
            if not await self._image(event, book['thumbnailUrl']):
                lines.append('封面暂不可用。')
        return lines

    async def _results(self, event, state):
        lines = ['搜索结果（按书号选择）：']
        for i, book in enumerate(state.books, 1):
            source = _text(book.get('sourceName'), 40) or '未知来源'
            lines.append(f'{i}. {_text(book.get("title"))} [{source}]')
        details = await self._details(event, state.books[0])
        if details:
            lines.extend(['第 1 本：', *details])
        lines.append('章节1 查看目录 · 预览1 试读 · 阅读1 3 看第 1 本第 3 话')
        return '\n'.join(lines)

    async def _dispatch(self, event, state, text):
        book = BOOK.fullmatch(text)
        read = READ.fullmatch(text)
        look = LOOK.fullmatch(text)
        if book or read or (not state.book and (look or text == '目录')):
            index = int(book[2]) if book else int(read[1]) if read else 1
            if not 1 <= index <= len(state.books):
                return f'请输入搜索结果中的书号 1–{len(state.books)}。'
            if index != state.book:
                chapters = await self.client.chapters(state.books[index - 1]['id'])
                if not chapters:
                    return '这本漫画暂无章节。'
                state.book, state.chapters = index, tuple(chapters)
                state.chapter, state.pages = -1, ()
                state.start = state.cursor = 0
                state.catalog_page, state.browsing = 1, False
            if book and book[1] != '预览':
                details = await self._details(event, state.books[index - 1])
                return '\n'.join([*details, self._catalog(state, 1)])
        catalog = CATALOG.fullmatch(text)
        if catalog or (state.browsing and text in ('下一页', '上一页')):
            if not state.book:
                return '请先用「章节1」选择漫画。'
            page = state.catalog_page
            if catalog and catalog[1]:
                page = int(catalog[1])
            elif text.endswith('下一页'):
                page += 1
            elif text.endswith('上一页'):
                page -= 1
            return self._catalog(state, page)
        if book:
            return await self._open(event, state, 0, preview=True)
        if read or look:
            return await self._select(event, state, read[2] if read else look[1])
        if state.chapter < 0:
            return '尚未开始阅读。请用「预览1」或「阅读1 3」。'
        if text in ('下一话', '上一话'):
            step = 1 if text == '下一话' else -1
            current = _number(state.chapters[state.chapter])
            candidates = []
            for i, chapter in enumerate(state.chapters):
                number = _number(chapter)
                if number is None or current is None or number == current:
                    continue
                if (step > 0 and number > current) or (step < 0 and number < current):
                    candidates.append((number, i))
            if current is None:
                # Fall back to source order when a chapter has no numeric index.
                i = state.chapter + step
                if 0 <= i < len(state.chapters):
                    return await self._open(event, state, i)
                return f'没有{text}了。'
            if not candidates:
                return f'没有{text}了。'
            target = min(candidates)[0] if step > 0 else max(candidates)[0]
            return await self._select(event, state, str(target))
        jump = JUMP.fullmatch(text)
        count = self._limit('pages_per_batch', 3, 8)
        if jump:
            start = int(jump[1]) - 1
            if not 0 <= start < len(state.pages):
                return f'页码范围：1–{len(state.pages)}。'
        elif text == '上一页':
            if not state.start:
                return '已在开头，可发送「跳页1」重看。'
            count = min(count, state.start)
            start = state.start - count
        else:
            start = state.cursor
        return await self._batch(event, state, start, count)

    @staticmethod
    def _catalog(state, page):
        total = (len(state.chapters) + CATALOG_SIZE - 1) // CATALOG_SIZE
        if not 1 <= page <= total:
            return f'目录页码范围：1–{total}。'
        state.catalog_page, state.browsing = page, True
        start = (page - 1) * CATALOG_SIZE
        lines = [f'书号{state.book}《{_text(state.books[state.book - 1]["title"])}》目录 {page}/{total}']
        for i in range(start, min(start + CATALOG_SIZE, len(state.chapters))):
            lines.append(_chapter_line(i, state.chapters[i]))
        lines.append('看第3话 · 看#目录序号 · 看ID:章节ID · 目录下一页 / 目录上一页 / 目录第2页')
        return '\n'.join(lines)

    async def _select(self, event, state, choice):
        if choice.startswith('#'):
            index = int(choice[1:]) - 1
            matches = [index] if 0 <= index < len(state.chapters) else []
        elif choice.upper().startswith('ID'):
            matches = [i for i, c in enumerate(state.chapters) if str(c['id']) == choice[3:]]
        else:
            number = Decimal(choice.strip('第话章'))
            matches = [i for i, c in enumerate(state.chapters) if _number(c) == number]
        if not matches:
            return '找不到该章节，请查看「目录」，再用「看#序号」选择。'
        if len(matches) > 1:
            lines = [f'找到 {len(matches)} 个版本，请按目录序号或 ID 选择：']
            lines.extend(_chapter_line(i, state.chapters[i]) for i in matches[:CATALOG_SIZE])
            if len(matches) > CATALOG_SIZE:
                lines.append('其余版本请查看目录。')
            lines.append(f'例如：看#{matches[0] + 1} 或 看ID:{state.chapters[matches[0]]["id"]}')
            return '\n'.join(lines)
        return await self._open(event, state, matches[0])

    async def _open(self, event, state, index, preview=False):
        pages = await self.client.pages(state.chapters[index]['id'])
        if not pages:
            return '该章节暂无可读页面。'
        state.chapter, state.pages = index, tuple(pages)
        state.start = state.cursor = 0
        state.catalog_page = index // CATALOG_SIZE + 1
        if preview:
            return await self._preview(event, state, self._limit('preview_pages', 10, 20))
        count = self._limit('pages_per_batch', 3, 8)
        return await self._batch(event, state, 0, count)

    async def _preview(self, event, state, count):
        state.browsing = False
        total = len(state.pages)
        wanted = min(count, total)
        title = _text(state.books[state.book - 1]['title'], 120)
        header = f'《{title}》{_chapter_line(state.chapter, state.chapters[state.chapter])}'
        datas = []
        for i in range(wanted):
            if self.closed:
                break
            try:
                data = await self.client.image(state.pages[i])
            except Exception:
                data = None
            if not data:
                break
            datas.append(data)
        if not datas:
            return f'{header}\n第 1/{total} 页发送失败，回复「继续」从本页重试。'
        stitched_sent = False
        try:
            stitched = await asyncio.to_thread(_stitch_images, datas)
            stitched_sent = await self._send_image_bytes(event, stitched)
        except Exception:
            stitched_sent = False
        if stitched_sent:
            shown = len(datas)
        else:
            shown = 0
            for data in datas:
                if not await self._send_image_bytes(event, data):
                    break
                shown += 1
            if not shown:
                return f'{header}\n第 1/{total} 页发送失败，回复「继续」从本页重试。'
        state.start = 0
        state.cursor = shown
        note = ''
        if shown < len(datas):
            note = f'第 {shown + 1}/{total} 页发送失败，回复「继续」从该页重试。'
        elif len(datas) < wanted:
            note = f'第 {len(datas) + 1}/{total} 页暂未取到，回复「继续」从该页重试。'
        is_local = bool(state.books[state.book - 1].get('local'))
        if is_local:
            sync = getattr(self.client, 'sync_local_progress', None)
            if sync:
                await sync(state.chapters[state.chapter]['id'], state.cursor, finished=(state.cursor >= total))
        download, local = self.preview_options(event) if self.preview_options else (True, False)
        if is_local:
            download = False
        if download:
            state.pending = title
            state.pending_until = time.monotonic() + CONFIRM_TTL
        if stitched_sent:
            delivery = f'第 1–{shown}/{total} 页已拼接为一张预览图。'
        else:
            delivery = f'第 1–{shown}/{total} 页预览已逐页发送。'
        lines = [header, delivery]
        if note:
            lines.append(note)
        lines.append('回复「继续」「下一话」或「退出阅读」。')
        if download:
            lines.append('怎么样，要下载吗？')
            lines.append('回复「要」或「查找下载」搜索下载资源，回复「不用」继续阅读。')
            if local:
                lines.append('也可回复「查看本地」核对本地书架。')
        return '\n'.join(lines)

    async def _batch(self, event, state, start, count):
        state.browsing = False
        total = len(state.pages)
        if start >= total:
            return '本话已读完，发送「下一话」继续，或「上一页」回看。'
        state.start = state.cursor = start
        title = _text(state.books[state.book - 1]['title'])
        header = f'《{title}》{_chapter_line(state.chapter, state.chapters[state.chapter])}'
        for i in range(start, min(start + count, total)):
            if not await self._image(event, state.pages[i]):
                return f'{header}\n第 {i + 1}/{total} 页发送失败，回复「继续」从本页重试。'
            state.cursor = i + 1
        if state.books[state.book - 1].get('local'):
            sync = getattr(self.client, 'sync_local_progress', None)
            if sync:
                await sync(state.chapters[state.chapter]['id'], state.cursor, finished=(state.cursor >= total))
        tip = '本话已读完，回复「下一话」。' if state.cursor == total else '回复「继续」或「下一页」。'
        return f'{header}\n第 {start + 1}–{state.cursor}/{total} 页。{tip}也可发「上一页」「跳页1」「退出阅读」。'

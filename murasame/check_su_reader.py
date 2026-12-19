"""Offline reader checks: search, catalog, preview stitching and isolation."""
import asyncio
import sys
from io import BytesIO
from pathlib import Path

from PIL import Image as PILImage

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from check_modules import host

host(Path(__file__).resolve().parent)
import astrbot.api.message_components as components


class FakeImage:
    @staticmethod
    def fromBytes(data):
        return ('image', data)


components.Image = FakeImage
from astrbot_plugin_suwayomi_reader.reader import Reader, _stitch_images


_PAGE_CACHE = {}


def page_bytes(width=60, height=90):
    key = (width, height)
    if key not in _PAGE_CACHE:
        buf = BytesIO()
        PILImage.new('RGB', (width, height), (220, 230, 240)).save(buf, 'PNG')
        _PAGE_CACHE[key] = buf.getvalue()
    return _PAGE_CACHE[key]


def image_size(image):
    with PILImage.open(BytesIO(image[1])) as opened:
        return opened.size


class Event:
    unified_msg_origin = 'weixin:FriendMessage:fixture'

    def __init__(self, text='', private=True, sender='test'):
        self.message_str = self.text = text
        self.private = private
        self.sender = sender
        self.stopped = False
        self.sent = []
        self.images = []

    def get_message_str(self):
        return self.message_str

    def get_sender_id(self):
        return self.sender

    def is_private_chat(self):
        return self.private

    def stop_event(self):
        self.stopped = True

    def plain_result(self, text):
        return ('text', text)

    def chain_result(self, chain):
        return ('chain', chain)

    async def send(self, result):
        if isinstance(result, tuple) and result[0] == 'chain':
            self.images.extend(result[1])
        else:
            self.sent.append(result)
        return None


class Client:
    def __init__(self, books, chapters, pages, *, fail_once=None, page_size=(60, 90)):
        self.books = books
        self._chapters = chapters
        self._pages = pages
        self.fail_once = set(fail_once or ())
        self.page_size = page_size
        self.calls = []

    async def search(self, keyword):
        self.calls.append(('search', keyword))
        return list(self.books)

    async def chapters(self, manga_id):
        self.calls.append(('chapters', manga_id))
        return list(self._chapters)

    async def pages(self, chapter_id):
        self.calls.append(('pages', chapter_id))
        return list(self._pages.get(chapter_id, []))

    async def image(self, path):
        self.calls.append(('image', path))
        if path in self.fail_once:
            self.fail_once.remove(path)
            raise RuntimeError('temporary')
        return page_bytes(*self.page_size)


async def main():
    books = [
        {'id': 9, 'title': '测试漫画', 'sourceName': '中文源', 'thumbnailUrl': '',
         'author': '作者', 'description': '简介'},
        {'id': 10, 'title': '另一个漫画', 'sourceName': '中文源', 'thumbnailUrl': '',
         'author': '', 'description': ''},
    ]
    chapters = [
        {'id': 101, 'name': '第1话', 'chapterNumber': '1', 'scanlator': '连载', 'sourceOrder': '1', 'uploadDate': 100},
        {'id': 102, 'name': '第2话', 'chapterNumber': '2', 'scanlator': '连载', 'sourceOrder': '2', 'uploadDate': 200},
        {'id': 103, 'name': '单行本1', 'chapterNumber': '1', 'scanlator': '单行本', 'sourceOrder': '1', 'uploadDate': 300},
        {'id': 104, 'name': '第3话', 'chapterNumber': '3', 'scanlator': '连载', 'sourceOrder': '3', 'uploadDate': 300},
        {'id': 105, 'name': '单行本3', 'chapterNumber': '3', 'scanlator': '单行本', 'sourceOrder': '3', 'uploadDate': 300},
    ]
    pages = {
        101: [f'/api/v1/manga/9/chapter/101/page/{i}' for i in range(5)],
        102: ['/api/v1/manga/9/chapter/102/page/0'],
        103: ['/api/v1/manga/9/chapter/103/page/0', '/api/v1/manga/9/chapter/103/page/1'],
        104: ['/api/v1/manga/9/chapter/104/page/0'],
        105: ['/api/v1/manga/9/chapter/105/page/0'],
    }
    cfg = {'search_limit': 10, 'preview_pages': 2, 'pages_per_batch': 2, 'show_cover': False}
    e = Event()
    client = Client(books, chapters, pages)
    reader = Reader(client, cfg)

    assert reader.matches('下一页') and reader.matches('继续阅读') and reader.matches('试读 测试')
    assert reader.matches('章节1') and reader.matches('阅读1 3') and reader.matches('看#3')
    assert not reader.matches('搜索 测试') and not reader.matches('我要看 测试')
    assert not reader.has_session(e)
    assert Reader.confirm_choice('要') == 'yes' and Reader.confirm_choice('要下载！') == 'yes'
    assert Reader.confirm_choice('好') == 'yes' and Reader.confirm_choice('不用') == 'no'
    assert Reader.confirm_choice('继续') == '' and Reader.confirm_choice('下载1') == ''

    reply = await reader.handle(e, '搜索 测试')
    assert '测试漫画' in reply and '另一个漫画' in reply and '预览1' in reply
    assert reader.has_session(e)
    assert reader.title(e, 1) == '测试漫画' and reader.title(e, 2) == '另一个漫画'

    reply = await reader.handle(e, '章节1')
    assert '目录 1/1' in reply and 'ID:101' in reply and '单行本1' in reply
    assert '目录下一页' in reply
    reply = await reader.handle(e, '目录下一页')
    assert '目录页码范围' in reply

    reply = await reader.handle(e, '预览1')
    assert '第 1–2/5 页已拼接为一张预览图' in reply and len(e.images) == 1
    assert '怎么样，要下载吗？' in reply and image_size(e.images[0]) == (60, 192)
    assert reader.pending_title(e) == '测试漫画'
    reply = await reader.handle(e, '继续')
    assert '第 3–4/5 页' in reply and len(e.images) == 3
    assert reader.pending_title(e) == ''
    reply = await reader.handle(e, '继续')
    assert '本话已读完' in reply and len(e.images) == 4
    reply = await reader.handle(e, '继续')
    assert '本话已读完' in reply and len(e.images) == 4
    reply = await reader.handle(e, '上一页')
    assert '第 3–4/5 页' in reply and len(e.images) == 6
    reply = await reader.handle(e, '跳页5')
    assert '第 5–5/5 页' in reply and len(e.images) == 7
    reply = await reader.handle(e, '上一话')
    assert '没有上一话' in reply

    reply = await reader.handle(e, '下一话')
    assert '第2话' in reply and len(e.images) == 8
    reply = await reader.handle(e, '看第1话')
    assert '找到 2 个版本' in reply and '看#1' in reply and '#3' in reply, repr(reply)
    reply = await reader.handle(e, '看#3')
    assert '单行本1' in reply and '第 1–2/2 页' in reply and len(e.images) == 10
    reply = await reader.handle(e, '阅读1 3')
    assert '找到 2 个版本' in reply and 'ID:104' in reply and 'ID:105' in reply
    reply = await reader.handle(e, '阅读1 #4')
    assert '第3话' in reply and len(e.images) == 11
    reply = await reader.handle(e, '上一话')
    assert '第2话' in reply and len(e.images) == 12

    # Trial opening and session isolation.
    single = Event(sender='single')
    client.books = books[:1]
    reader2 = Reader(client, cfg)
    reply = await reader2.handle(single, '试读 测试')
    assert '第 1–2/5 页已拼接为一张预览图' in reply and len(single.images) == 1
    assert '怎么样，要下载吗？' in reply
    other = Event(sender='other')
    assert '先发送' in await reader2.handle(other, '继续')
    public = Event(private=False)
    assert '私聊' in await reader2.handle(public, '搜索 测试')
    assert reader2.title(single, 1) == '测试漫画' and reader2.title(other, 1) == ''
    assert '退出阅读' in await reader2.handle(single, '退出阅读')
    assert not reader2.has_session(single)

    # Natural trigger: 「我要看 书名」.
    natural = Event(sender='natural')
    natural_client = Client(books, chapters, pages)
    reader4 = Reader(natural_client, cfg)
    assert Reader.wants('我要看 测试') and Reader.wants('我想看测试')
    assert Reader.wants('我要看一下《测试漫画》') and Reader.wants('看一下测试漫画')
    assert not Reader.wants('我要看') and not Reader.wants('看看手机')
    reply = await reader4.handle(natural, '我要看 测试')
    assert '搜索结果' in reply and '另一个漫画' in reply and not natural.images
    assert ('search', '测试') in natural_client.calls
    natural_client.books = books[:1]
    reply = await reader4.handle(natural, '我要看《测试漫画》')
    assert '第 1–2/5 页已拼接为一张预览图' in reply and len(natural.images) == 1
    assert '怎么样，要下载吗？' in reply and reader4.pending_title(natural) == '测试漫画'
    assert ('search', '测试漫画') in natural_client.calls
    reply = await reader4.handle(natural, '我要看下一话')
    assert '第2话' in reply and len(natural.images) == 2
    assert reader4.pending_title(natural) == ''
    reply = await reader4.handle(natural, '我要看目录')
    assert '目录 1/1' in reply
    before = len(natural_client.calls)
    reply = await reader4.handle(natural, '看一下测试漫画')
    assert '第 1–2/5 页已拼接为一张预览图' in reply and len(natural.images) == 3
    assert ('search', '测试') in natural_client.calls[before:]

    # Default preview is 10 stitched pages; too-tall previews become 2 columns.
    books10 = [{'id': 99, 'title': '长篇漫画', 'sourceName': '源', 'thumbnailUrl': '',
                'author': '', 'description': ''}]
    chapters10 = [{'id': 201, 'name': '第1话', 'chapterNumber': '1', 'scanlator': '',
                   'sourceOrder': '1', 'uploadDate': 1}]
    pages10 = {201: [f'/api/v1/manga/99/chapter/201/page/{i}' for i in range(12)]}
    ten = Event(sender='ten')
    client10 = Client(books10, chapters10, pages10, page_size=(60, 900))
    reader10 = Reader(client10, {'search_limit': 10, 'show_cover': False})
    reply = await reader10.handle(ten, '我要看《长篇漫画》')
    assert '第 1–10/12 页已拼接为一张预览图' in reply and len(ten.images) == 1
    assert '怎么样，要下载吗？' in reply and image_size(ten.images[0]) == (132, 4548)
    assert reader10.pending_title(ten) == '长篇漫画'
    tall = [page_bytes(60, 900) for _ in range(10)]
    stitched = PILImage.open(BytesIO(_stitch_images(tall)))
    assert stitched.size == (132, 4548)
    reply = await reader10.handle(ten, '继续')
    assert len(ten.images) == 3 and reader10.pending_title(ten) == ''
    await reader10.close()

    # A failed page is not included in the preview; 「继续」 retries from that page.
    fail = Event(sender='fail')
    client.books = books[:1]
    bad = Client(books[:1], chapters, pages, fail_once={pages[101][1]})
    reader3 = Reader(bad, cfg)
    await reader3.handle(fail, '搜索 测试')
    reply = await reader3.handle(fail, '预览1')
    assert '第 1–1/5 页已拼接为一张预览图' in reply and len(fail.images) == 1
    assert '第 2/5 页暂未取到' in reply and '怎么样，要下载吗？' in reply
    assert reader3.pending_title(fail) == '测试漫画'
    reply = await reader3.handle(fail, '继续')
    assert '第 2–3/5 页' in reply and len(fail.images) == 3
    await reader3.close()
    assert not reader3.sessions
    await reader.close()
    print('Suwayomi reader search, catalog, stitched preview, batching and isolation OK')


if __name__ == '__main__':
    asyncio.run(main())

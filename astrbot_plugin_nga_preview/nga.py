import asyncio
import html
import json
import re
from dataclasses import dataclass
from urllib.parse import parse_qs, urlsplit, urlunsplit

import aiohttp
import json5

ROOT = 'https://bbs.nga.cn/read.php'
LINK = r'(?i)(?<![a-z0-9_.@/-])(?:https?://)?(?:(?:bbs|www|nga|m)\.)?(?:nga\.cn|ngabbs\.com|178\.com)/read\.php\?[a-z0-9_%=&;+.-]+'
IMAGE = re.compile(r'\[img(?:=[^\]]*)?\](.*?)\[/img\]', re.I | re.S)
CDNS = {'img.nga.178.com', 'img.nga.cn', 'img4.nga.cn', 'imgsa.nga.cn', 'img.ngabbs.com'}


class ReadError(Exception):
    pass


@dataclass
class Topic:
    title: str
    author: str
    body: str
    images: list[str]
    replies: int
    page_size: int


def extract_tid(message):
    for link in re.finditer(LINK, html.unescape(message)):
        query = parse_qs(link.group().split('?', 1)[1])
        tid = query.get('tid', [''])[0]
        if re.fullmatch(r'[1-9][0-9]{0,14}', tid):
            return tid
    return None


def image_url(value):
    value = html.unescape(value.strip())
    if value.startswith('./'):
        value = 'https://img.nga.178.com/attachments/' + value[2:]
    elif value.startswith('//'):
        value = 'https:' + value
    try:
        parts = urlsplit(value)
    except ValueError:
        return None
    if parts.scheme not in ('http', 'https') or parts.netloc.lower() not in CDNS:
        return None
    return urlunsplit(('https', parts.netloc.lower(), parts.path, parts.query, ''))


def clean(raw, images=None):
    def replace_image(match):
        if images is None:
            return '[图片]'
        url = image_url(match[1])
        if not url:
            return '[外链图片]'
        images.append(url)
        return ''

    text = IMAGE.sub(replace_image, str(raw or ''))
    text = re.sub(r'<br\s*/?>|\[br\]', '\n', text, flags=re.I)
    text = re.sub(r'<[^>\n]+>', '', text)
    text = re.sub(r'\[/?(?:b|i|u|s|del|color|size|font|url|align|quote|collapse|pid|uid|code|list|li|center|attach)(?:=[^\]]*)?\]', '', text, flags=re.I)
    text = html.unescape(text).replace('\r', '').replace('\xa0', ' ')
    return re.sub(r'\n\s*\n+', '\n\n', text).strip()


def number(value, default=0):
    try:
        return int(value)
    except (ValueError, TypeError):
        return default


def decode(raw):
    try:
        text = raw.decode('utf-8-sig')
    except UnicodeDecodeError:
        text = raw.decode('gb18030', errors='replace')
    text = text.strip().rstrip(';')
    if text.startswith('window.script_muti_get_var_store'):
        text = text.partition('=')[2].strip()
    try:
        obj = json.loads(text, strict=False)
    except ValueError:
        # 部分老接口返回 JS 对象字面量，绝不执行响应代码。
        obj = json5.loads(text)
    data = obj.get('data', obj) if isinstance(obj, dict) else None
    if not isinstance(data, dict) or '__R__' not in data:
        raise ReadError('NGA 未返回帖子，请检查 Cookie、帖子权限或帖子是否已删除。')
    return data


async def download(session, url, limit, **kwargs):
    async with session.get(url, allow_redirects=False, **kwargs) as response:
        if response.status != 200:
            raise ReadError(f'NGA 请求失败（HTTP {response.status}），请检查 Cookie 或稍后重试。')
        buf = bytearray()
        async for chunk in response.content.iter_chunked(65536):
            buf.extend(chunk)
            if len(buf) > limit:
                raise ReadError('NGA 返回内容过大。')
        return bytes(buf)


async def page_data(session, tid, cookie, page):
    raw = await download(session, ROOT, 3 * 1024**2,
                         params={'tid': tid, 'page': page, '__output': 14},
                         headers={'Cookie': cookie, 'Referer': f'{ROOT}?tid={tid}'})
    return await asyncio.to_thread(decode, raw)


def rows(data):
    items = data['__R__']
    if isinstance(items, dict):
        items = items.values()
    return [row for row in items if isinstance(row, dict) and 'content' in row]


def main_post(data):
    thread = data.get('__T__') or {}
    posts = rows(data)
    main = next((r for r in posts if number(r.get('lou'), -1) == 0), None)
    if main is None and posts and 'lou' not in posts[0]:
        main = posts[0]
    if main is None:
        raise ReadError('未读到主楼，请检查帖子权限及 Cookie。')
    users = data.get('__U__') or {}
    user = users.get(str(main.get('authorid'))) if isinstance(users, dict) else None
    author = (user or {}).get('username') if isinstance(user, dict) else None
    images = []
    body = clean(main['content'], images)
    return Topic(clean(thread.get('subject') or main.get('subject')) or 'NGA 帖子',
                 clean(author or thread.get('author') or '匿名'), body, images,
                 number(thread.get('replies'), number(data.get('__ROWS'), -1) - 1),
                 max(1, number(data.get('__R__ROWS_PAGE') or data.get('__ROWS_PAGE'), 20)))


async def hot_comments(session, tid, cookie, topic, first, pages, count):
    comments = {}
    partial = False
    for page in range(1, pages + 1):
        offset = (page - 1) * topic.page_size
        if topic.replies >= 0 and offset > topic.replies:
            break
        try:
            if page == 1:
                data = first
            else:
                await asyncio.sleep(0.4)
                data = await page_data(session, tid, cookie, page)
            posts = rows(data)
        except (aiohttp.ClientError, asyncio.TimeoutError, ReadError, ValueError, TypeError):
            partial = True
            break
        for index, post in enumerate(posts):
            floor = number(post.get('lou'), offset + index)
            score = number(post.get('score', post.get('recommend')))
            if floor <= 0 or score <= 0:
                continue
            text = re.sub(r'\[quote\].*?\[/quote\]', '', str(post['content']), flags=re.I | re.S)
            text = ' '.join(clean(text).split())
            if text:
                comments[floor] = (score, text)
        if not posts or (topic.replies < 0 and len(posts) < topic.page_size):
            break
    ranked = sorted(comments, key=lambda n: (-comments[n][0], n))[:count]
    lines = [f'{floor}楼：{comments[floor][1]}' for floor in ranked]
    if partial:
        lines.append('部分页面读取失败，仅统计已读取的回复。')
    return '\n'.join(lines) or '已读取的回复中暂无热门评论。'

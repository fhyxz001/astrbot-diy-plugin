import asyncio
import html
import json
import re
from dataclasses import dataclass
from urllib.parse import parse_qs, urlsplit, urlunsplit

import aiohttp
import json5
from astrbot.api import logger
from bs4 import BeautifulSoup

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
        value = 'https://img.nga.cn/attachments/' + value[2:]
    elif value.startswith('/attachments/'):
        value = 'https://img.nga.cn' + value
    elif value.startswith('//'):
        value = 'https:' + value
    try:
        parts = urlsplit(value)
    except ValueError:
        return None
    if parts.scheme not in ('http', 'https') or parts.netloc.lower() not in CDNS:
        return None
    host = parts.netloc.lower()
    if host == 'img.nga.178.com':
        host = 'img.nga.cn'
    return urlunsplit(('https', host, parts.path, parts.query, ''))


async def photo_bytes(session, url, unavailable):
    parts = urlsplit(url)
    hosts = [parts.netloc]
    if parts.path.startswith('/attachments/'):
        hosts.extend(['img.nga.cn', 'img4.nga.cn', 'img.ngabbs.com'])
    for host in dict.fromkeys(hosts):
        if host not in CDNS or host in unavailable:
            continue
        candidate = urlunsplit(('https', host, parts.path, parts.query, ''))
        try:
            raw = await download(session, candidate, 16 * 1024**2,
                                 headers={'Referer': 'https://bbs.nga.cn/'})
            if raw.startswith((b'\xff\xd8\xff', b'\x89PNG\r\n\x1a\n', b'GIF87a', b'GIF89a')) or (
                    raw.startswith(b'RIFF') and raw[8:12] == b'WEBP'):
                return raw
            reason = '非图片响应'
        except (aiohttp.ClientConnectorError, asyncio.TimeoutError) as exc:
            unavailable.add(host)
            reason = type(exc).__name__
        except (ReadError, aiohttp.ClientError) as exc:
            reason = str(exc) if isinstance(exc, ReadError) else type(exc).__name__
        logger.warning('NGA 配图下载失败 host=%s reason=%s', host, reason)
    return None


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


class FormatError(ReadError):
    pass


def decode_html(text, page):
    soup = BeautifulSoup(text, 'html.parser')
    posts = []
    subject = soup.find(id='postsubject0') or soup.title
    for node in soup.find_all(id=re.compile(r'^postcontent\d+$')):
        key = node['id'][11:]
        for br in node.find_all('br'):
            br.replace_with('\n')
        for img in node.find_all('img'):
            src = img.get('data-src') or img.get('data-original') or img.get('src', '')
            img.replace_with(f'[img]{src}[/img]' if image_url(src) else img.get('alt', ''))
        post_index = soup.find(id='postindex' + key)
        floor = re.search(r'\d+', post_index.get_text()) if post_index else None
        score = soup.find(id='postscore' + key) or soup.find(id='score' + key)
        votes = re.search(r'-?\d+', score.get_text()) if score else None
        posts.append({'lou': int(floor[0]) if floor else (page - 1) * 20 + int(key),
                      'score': int(votes[0]) if votes else 0, 'content': node.get_text()})
    if not posts:
        if any(word in text for word in ('验证码', '访问验证', '安全验证', '访问过于频繁')):
            raise ReadError('NGA 要求访问验证，请在浏览器完成验证后更新 Cookie。')
        if any(word in text for word in ('请先登录', '未登录', '尚未登录', '没有权限', '权限不足')):
            raise ReadError('NGA 提示未登录或权限不足，请更新 Cookie 并确认账号可查看此帖。')
        raise FormatError('NGA 返回网页但未找到帖子正文。')
    author = soup.find(id='poster0')
    return {'__R__': posts, '__T__': {'subject': subject.get_text(strip=True) if subject else '',
                                      'author': author.get_text(strip=True) if author else ''}}


def decode(raw, page=1):
    try:
        text = raw.decode('utf-8-sig')
    except UnicodeDecodeError:
        text = raw.decode('gb18030', errors='replace')
    text = text.strip().rstrip(';')
    if text.startswith('<'):
        return decode_html(text, page)
    if not text:
        raise FormatError('NGA 返回空响应。')
    if not text.startswith(('{', '[')):
        start, end = text.find('{'), text.rfind('}')
        if start < 0 or end < start:
            raise FormatError('NGA 返回非结构化内容。')
        text = text[start:end + 1]
    try:
        obj = json.loads(text, strict=False)
    except ValueError as exc:
        try:
            # JS 数字键及非法转义，例如 0:{...}、\xNN。
            fixed = re.sub(r'([,{]\s*)(-?\d+)(?=\s*:)', r'\1"\2"', text)
            obj = json5.loads(fixed)
        except (ValueError, RecursionError):
            raise FormatError(f'NGA 数据解析失败（偏移 {getattr(exc, "pos", -1)}）。') from None
    data = obj.get('data', obj) if isinstance(obj, dict) else None
    if not isinstance(data, dict) or '__R__' not in data:
        if isinstance(obj, dict) and ('error' in obj or '__MESSAGE' in obj):
            raise ReadError('NGA 返回错误，请检查 Cookie、帖子权限或帖子是否已删除。')
        raise FormatError('NGA 响应缺少回帖字段。')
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
    for mode, extra in [('legacy', {'__json': 1}), ('json', {'__output': 14}), ('html', {})]:
        raw = await download(session, ROOT, 3 * 1024**2,
                             params={'tid': tid, 'page': page, **extra},
                             headers={'Cookie': cookie, 'Referer': f'{ROOT}?tid={tid}'})
        try:
            return await asyncio.to_thread(decode, raw, page)
        except FormatError as exc:
            logger.warning('NGA 解析 tid=%s page=%s mode=%s bytes=%s reason=%s',
                           tid, page, mode, len(raw), exc)
            if mode == 'html':
                raise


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


def reply_score(post):
    for key in ('score', 'recommend', 'vote', 'likes', 'like_count', 'upvote'):
        value = post.get(key)
        if isinstance(value, dict):
            value = number(value.get('up')) - number(value.get('down'))
        score = number(value)
        if score:
            return score
    return 0


def reply_text(post):
    raw = str(post.get('content') or '')
    raw = re.sub(r'\[quote(?:=[^\]]*)?\].*?\[/quote\]', '', raw, flags=re.I | re.S)
    raw = re.sub(r'^\s*\[b\]Reply\s+to\b.*?\[/b\]', '', raw, flags=re.I | re.S)
    text = re.sub(r'\[s:[^\[\]\r\n]+\]', '', clean(raw), flags=re.I)
    return ' '.join(text.split())


def featured_replies(first):
    # 站方热评可能直接内嵌在主楼，也可能只给出帖子 ID。
    posts = rows(first)
    for source in (first, first.get('__T__'), posts[0] if posts else None):
        if not isinstance(source, dict):
            continue
        for key in ('hot_post', 'hot_replies', '__HOT_POST__'):
            items = source.get(key)
            if isinstance(items, dict):
                items = [items] if 'pid' in items else items.values()
            elif not isinstance(items, list):
                continue
            for item in items:
                if isinstance(item, dict):
                    yield item
                elif number(item) > 0:
                    yield {'pid': item}


async def hot_comments(session, tid, cookie, topic, first, pages, count):
    comments = {}
    featured = list(featured_replies(first))
    hot_ids = {number(row.get('pid')) for row in featured} - {0}
    hot_floors = set()
    for post in featured:
        floor = number(post.get('lou', post.get('floor')))
        if floor > 0:
            hot_floors.add(floor)
            text = reply_text(post)
            if text:
                comments[floor] = (reply_score(post), text)
    partial = False
    read_pages = 0
    fields = set()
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
        read_pages += 1
        for index, post in enumerate(posts):
            floor = number(post.get('lou', post.get('floor')), offset + index)
            if floor <= 0:
                continue
            fields.update(k for k in post if re.fullmatch(r'[a-zA-Z_][a-zA-Z_0-9]{0,31}', k))
            text = reply_text(post)
            if not text:
                continue
            if number(post.get('pid')) in hot_ids:
                hot_floors.add(floor)
            score = reply_score(post)
            if floor not in comments or score > comments[floor][0]:
                comments[floor] = (score, text)
        if not posts or (topic.replies < 0 and len(posts) < topic.page_size):
            break

    hot = [n for n, (score, _) in comments.items() if n in hot_floors or score > 0]
    hot.sort(key=lambda n: (n not in hot_floors, -comments[n][0], n))
    selected = (hot or sorted(comments))[:count]
    logger.info('NGA 热评 tid=%s pages=%s replies=%s featured=%s positive=%s returned=%s mode=%s',
                tid, read_pages, len(comments), len(hot_floors.intersection(comments)),
                sum(score > 0 for score, _ in comments.values()), len(selected),
                'hot' if hot else 'floor' if selected else 'empty')
    if not hot:
        logger.info('NGA 回复字段 tid=%s fields=%s', tid, ','.join(sorted(fields)[:50]))
    lines = []
    if not selected:
        lines.append('已读取的页面中没有可展示的回复。')
    elif not hot:
        lines.append('普通回复（未读到热评排名，按楼层展示）：')
    lines.extend(f'{floor}楼：{comments[floor][1]}' for floor in selected)
    if partial:
        lines.append('部分页面读取失败，仅统计已读取的回复。')
    return '\n'.join(lines)

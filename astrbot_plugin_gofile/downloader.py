"""GoFile official listings and streamed, bounded downloads."""
import asyncio
import hashlib
import os
import re
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import unquote, urljoin, urlsplit

import aiohttp

UUID = r'[a-fA-F0-9]{8}-(?:[a-fA-F0-9]{4}-){3}[a-fA-F0-9]{12}'
CODE = rf'(?:{UUID}|[a-zA-Z0-9]{{8}}|[a-zA-Z0-9]{{6}})'
LINK = re.compile(
    rf'(?<![\w./@-])(?:https?://)?(?:(?:www\.)?gofile\.io/d/({CODE})(?![a-zA-Z0-9_-])'
    r'|((?:store[a-z0-9-]*)\.gofile\.io/download/direct/[a-z0-9-]{1,64}/[^\s<>"\x27，。！？；、（）【】]+))',
    re.I | re.ASCII,
)


class DownloadError(Exception):
    pass


def links(text):
    for match in LINK.finditer(text):
        yield match[1] or 'https://' + match[2].rstrip('.,;:!?)】]}')


def clean(name):
    name = re.sub(r'[\x00-\x1f<>:"/\\|?*\u202a-\u202e\u2066-\u2069]', '_', name)
    name = name.encode()[:190].decode(errors='ignore').strip(' .') or 'unnamed'
    if re.fullmatch(r'CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9]', name.split('.')[0].rstrip(), re.I):
        name = '_' + name
    return name


def directory(parent, name):
    path = parent / clean(name)
    if path.is_symlink() or path.resolve().parent != parent:
        raise DownloadError('目录包含不安全的路径')
    path.mkdir(exist_ok=True)
    return path


def valid_store(url):
    u = urlsplit(url)
    path = unquote(u.path)
    return (u.scheme == 'https' and re.fullmatch(r'store[a-z0-9-]*\.gofile\.io', u.netloc, re.I | re.ASCII)
            and '..' not in path.split('/') and '\\' not in path
            and path.startswith(('/download/direct/', '/download/web/')))


class Transfer:
    def __init__(self, config):
        self.root = Path(config['download_dir'].strip()).expanduser().resolve()
        self.proxy = config.get('proxy', '').strip() or None
        self.token = config.get('api_token', '').strip()
        self.remaining = max(1, int(config.get('max_mb', 2048))) * 1024**2
        self.limit = max(1, int(config.get('max_files', 100)))
        self.saved = self.skipped = self.visits = 0

    async def run(self, key):
        if self.proxy and urlsplit(self.proxy).scheme not in ('http', 'https', 'socks5'):
            raise DownloadError('代理地址需要 http://、https:// 或 socks5:// 前缀')
        connector = None
        if self.proxy and self.proxy.startswith('socks5://'):
            from aiohttp_socks import ProxyConnector
            connector = ProxyConnector.from_url(self.proxy, rdns=True)
            self.proxy = None
        timeout = aiohttp.ClientTimeout(total=None, connect=30, sock_read=90)
        async with aiohttp.ClientSession(timeout=timeout, connector=connector,
                                         cookie_jar=aiohttp.DummyCookieJar()) as self.http:
            self.root.mkdir(parents=True, exist_ok=True)
            if key.startswith('https://'):
                path = urlsplit(key).path
                dest = directory(self.root, path.split('/')[3])
                await self.file(dest, {'link': key, 'name': unquote(path.rsplit('/', 1)[-1])}, False)
            else:
                if not self.token:
                    raise DownloadError('解析 /d/ 分享链接需要在插件配置中填写 GoFile Premium API Token')
                await self.walk(key, directory(self.root, key), 0)
                if not self.saved + self.skipped:
                    raise DownloadError('没有可下载的文件')

    async def walk(self, code, dest, depth):
        if depth > 12 or not re.fullmatch(CODE, code):
            raise DownloadError('目录过深或内容 ID 无效')
        page = 1
        while True:
            self.visits += 1
            if self.visits > self.limit + 20:
                raise DownloadError('目录或分页过多')
            async with self.http.get(f'https://api.gofile.io/contents/{code}',
                    headers={'Authorization': 'Bearer ' + self.token}, proxy=self.proxy,
                    params={'page': page, 'pageSize': 100}, allow_redirects=False) as response:
                if response.status != 200:
                    raise DownloadError(f'分享解析失败 HTTP {response.status}，请检查链接和 API 权限')
                result = await response.json()
            if result.get('status') == 'error-notPremium':
                raise DownloadError('GoFile 要求 Premium API 权限')
            if result.get('status') != 'ok':
                raise DownloadError('分享不可读取，请检查权限、有效期及 Token')
            data = result['data']
            if data.get('passwordStatus') not in (None, 'passwordOk'):
                raise DownloadError('不支持加密分享')
            if data['type'] == 'file':
                return await self.file(dest, data)
            for ident, item in data['children'].items():
                if item['type'] == 'folder':
                    await self.walk(item.get('id', ident), directory(dest, item['name']), depth + 1)
                elif item['type'] == 'file':
                    await self.file(dest, item)
            if not result.get('metadata', {}).get('hasNextPage'):
                return
            page += 1

    @asynccontextmanager
    async def stream(self, url, authenticated):
        for _ in range(6):
            if not valid_store(url):
                raise DownloadError('非 GoFile 下载地址，已拒绝')
            headers = {'Accept-Encoding': 'identity'}
            if authenticated:
                headers['Cookie'] = 'accountToken=' + self.token
            async with self.http.get(url, headers=headers, proxy=self.proxy,
                                     auto_decompress=False, allow_redirects=False) as response:
                if response.status in (301, 302, 303, 307, 308):
                    url = urljoin(url, response.headers['Location'])
                    continue
                if response.status != 200:
                    raise DownloadError(f'文件下载失败 HTTP {response.status}')
                if response.content_type == 'text/html' and not response.content_disposition:
                    raise DownloadError('下载地址返回网页，文件可能已失效')
                yield response
                return
        raise DownloadError('下载重定向次数过多')

    async def file(self, dest, item, authenticated=True):
        if self.saved + self.skipped >= self.limit:
            raise DownloadError('达到单链接文件数量上限')
        target = dest / clean(item['name'])
        size = item.get('size')
        if target.is_symlink():
            raise DownloadError('拒绝写入符号链接')
        if target.exists():
            if not target.is_file() or (size is not None and target.stat().st_size != size):
                raise DownloadError('同名文件冲突，请先移走原文件')
            self.skipped += 1
            return
        if size is not None and size > self.remaining:
            raise DownloadError('超过单链接下载容量限制')
        async with self.stream(item['link'], authenticated) as response:
            if (response.content_length or 0) > self.remaining:
                raise DownloadError('超过单链接下载容量限制')
            digest = hashlib.md5(usedforsecurity=False)
            total = 0
            tmp = tempfile.NamedTemporaryFile(dir=dest, suffix='.part', delete=False)
            try:
                with tmp:
                    async for chunk in response.content.iter_chunked(256 * 1024):
                        if len(chunk) > self.remaining:
                            raise DownloadError('超过单链接下载容量限制')
                        self.remaining -= len(chunk)
                        total += len(chunk)
                        digest.update(chunk)
                        await asyncio.to_thread(tmp.write, chunk)
                if size is not None and total != size:
                    raise DownloadError('文件长度校验失败')
                if item.get('md5') and digest.hexdigest() != item['md5'].lower():
                    raise DownloadError('文件 MD5 校验失败')
                if target.exists() or target.is_symlink():
                    raise DownloadError('目标文件已存在')
                os.replace(tmp.name, target)
                self.saved += 1
            finally:
                Path(tmp.name).unlink(missing_ok=True)

"""Small Suwayomi GraphQL/image client for preview and reading.

Written for the murasame toolbox against Suwayomi-Server's public GraphQL
interface.  The upstream plugin is AGPL-3.0; no code is copied from it.
"""
from __future__ import annotations

import asyncio
import base64
import json
from decimal import Decimal, InvalidOperation
from urllib.parse import unquote, urlsplit

import aiohttp

from astrbot.api import logger


SOURCES_QUERY = (
    'query{sources{nodes{id name lang displayName supportsLatest}}}'
)
LIBRARY_SEARCH = (
    'query($t:String!,$n:Int!){mangas(filter:{title:{includes:$t}},first:$n){'
    'nodes{id title url sourceId status thumbnailUrl inLibrary author artist description genre}}}'
)
SOURCE_SEARCH = (
    'mutation($sid:LongString!,$q:String!,$p:Int!){fetchSourceManga(input:{'
    'source:$sid,type:SEARCH,page:$p,query:$q}){mangas{'
    'id title url sourceId status thumbnailUrl inLibrary author artist description genre}'
    'hasNextPage}}'
)
CHAPTERS_QUERY = (
    'query($id:Int!){manga(id:$id){chapters{nodes{'
    'id url name chapterNumber uploadDate isDownloaded sourceOrder mangaId pageCount scanlator}}}}'
)
FETCH_CHAPTERS = (
    'mutation($mid:Int!){fetchChapters(input:{mangaId:$mid}){chapters{'
    'id url name chapterNumber uploadDate isDownloaded sourceOrder mangaId pageCount scanlator}}}'
)
FETCH_PAGES = (
    'mutation($cid:Int!){fetchChapterPages(input:{chapterId:$cid}){pages}}'
)
LOGIN = (
    'mutation($u:String!,$p:String!){login(input:{username:$u,password:$p})'
    '{accessToken refreshToken}}'
)
REFRESH = (
    'mutation($r:String!){refreshToken(input:{refreshToken:$r}){accessToken}}'
)
MAX_IMAGE_BYTES = 20 * 1024 * 1024
MAX_RESULTS = 100


class ReaderError(Exception):
    """A user-safe failure; never contains credentials or signed paths."""


def _safe_message(value, limit=180):
    return ' '.join(str(value or '').split())[:limit]


def _as_int(value, default=0):
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return default


def _as_float(value):
    try:
        number = Decimal(str(value))
        return number if number.is_finite() else None
    except (InvalidOperation, ValueError):
        return None


class SuwayomiClient:
    def __init__(self, config, *, session_factory=None, clock=None):
        self.config = config or {}
        self._session = None
        self._session_factory = session_factory
        self._clock = clock
        self._token = None
        self._refresh_token = None
        self._auth_lock = asyncio.Lock()
        self._sources_cache = None
        self._sources_at = 0.0
        self._server = ''
        self._origin = None

    # ------------------------------------------------------------------ config
    def _setting(self, name, default=None):
        value = self.config.get(name, default)
        return default if value is None else value

    def _timeout(self):
        try:
            value = float(self._setting('timeout', 20))
        except (TypeError, ValueError, OverflowError):
            value = 20
        return min(120.0, max(1.0, value))

    def _server_url(self):
        raw = str(self._setting('server_url', '') or '').strip().rstrip('/')
        if not raw:
            raise ReaderError('请先在漫画阅读模块配置 Suwayomi 服务器地址。')
        try:
            parts = urlsplit(raw)
            port = parts.port
        except ValueError as exc:
            raise ReaderError('Suwayomi 服务器地址无效，请填写 http:// 或 https:// 开头的地址。') from exc
        if (parts.scheme not in ('http', 'https') or not parts.hostname
                or parts.username is not None or parts.password is not None
                or parts.query or parts.fragment):
            raise ReaderError('Suwayomi 服务器地址无效，请填写 http:// 或 https:// 开头的地址。')
        origin = (parts.scheme, parts.hostname.lower(), port or (443 if parts.scheme == 'https' else 80))
        self._server = raw
        self._origin = origin
        return raw

    def _auth_mode(self):
        mode = str(self._setting('auth_mode', 'none') or 'none').strip().lower()
        return mode if mode in ('none', 'basic', 'jwt') else 'none'

    def _credentials(self):
        username = str(self._setting('username', '') or '')
        password = str(self._setting('password', '') or '')
        return username, password

    # ------------------------------------------------------------------ session
    def _new_session(self):
        timeout = aiohttp.ClientTimeout(total=self._timeout(), sock_connect=min(10.0, self._timeout()))
        return aiohttp.ClientSession(timeout=timeout, cookie_jar=aiohttp.DummyCookieJar())

    async def _get_session(self):
        if self._session is None or self._session.closed:
            if self._session_factory is not None:
                self._session = self._session_factory()
            else:
                self._session = self._new_session()
        return self._session

    async def close(self):
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None
        self._token = None
        self._refresh_token = None
        self._sources_cache = None

    def _base_headers(self):
        return {'Content-Type': 'application/json', 'Accept': 'application/json'}

    def _basic_headers(self):
        mode = self._auth_mode()
        if mode != 'basic':
            return {}
        username, password = self._credentials()
        if not username:
            raise ReaderError('已选择 Basic 认证，但未填写用户名。')
        raw = f'{username}:{password}'.encode('utf-8')
        return {'Authorization': 'Basic ' + base64.b64encode(raw).decode('ascii')}

    async def _auth_headers(self, retry=False):
        mode = self._auth_mode()
        if mode == 'none':
            return {}
        if mode == 'basic':
            return self._basic_headers()
        await self._ensure_token()
        return {'Authorization': f'Bearer {self._token}'}

    async def _ensure_token(self):
        if self._token:
            return
        async with self._auth_lock:
            if self._token:
                return
            if self._refresh_token:
                try:
                    await self._refresh()
                    return
                except ReaderError:
                    self._refresh_token = None
            await self._login()

    async def _login(self):
        username, password = self._credentials()
        if not username:
            raise ReaderError('已选择 JWT 认证，但未填写用户名。')
        status, payload = await self._post_graphql(LOGIN, {'u': username, 'p': password})
        data = self._data(status, payload)
        login = data.get('login')
        if not isinstance(login, dict) or not login.get('accessToken'):
            raise ReaderError('Suwayomi 登录失败，请检查认证配置。')
        self._token = login.get('accessToken')
        self._refresh_token = login.get('refreshToken') or None

    async def _refresh(self):
        status, payload = await self._post_graphql(REFRESH, {'r': self._refresh_token})
        data = self._data(status, payload)
        result = data.get('refreshToken')
        if not isinstance(result, dict) or not result.get('accessToken'):
            raise ReaderError('Suwayomi 登录已失效，请重新检查认证配置。')
        self._token = result['accessToken']

    async def _renew_after_401(self, failed):
        async with self._auth_lock:
            if self._token and self._token != failed:
                return
            if self._refresh_token:
                try:
                    await self._refresh()
                    return
                except ReaderError:
                    self._refresh_token = None
            await self._login()

    @staticmethod
    def _unauthorized(status, payload):
        if status == 401:
            return True
        errors = payload.get('errors') if isinstance(payload, dict) else None
        return bool(isinstance(errors, list) and any(
            isinstance(error, dict) and 'unauthorized' in str(error.get('message', '')).lower()
            for error in errors))

    # ------------------------------------------------------------------ GraphQL
    async def _post_graphql(self, query, variables=None, *, headers=None):
        base = self._server_url()
        url = base + '/api/graphql'
        body = {'query': query}
        if variables:
            body['variables'] = variables
        session = await self._get_session()
        request_headers = self._base_headers()
        if headers:
            request_headers.update(headers)
        try:
            async with session.post(url, json=body, headers=request_headers) as response:
                raw = await response.text()
                status = response.status
        except asyncio.TimeoutError as exc:
            raise ReaderError('Suwayomi 请求超时，请稍后重试或检查服务器。') from exc
        except aiohttp.ClientError as exc:
            raise ReaderError('无法连接 Suwayomi 服务器，请检查地址、网络和认证配置。') from exc
        try:
            payload = json.loads(raw) if raw else {}
        except (ValueError, TypeError):
            payload = {'errors': [{'message': f'HTTP {status}: invalid JSON response'}]}
        if not isinstance(payload, dict):
            payload = {'errors': [{'message': f'HTTP {status}: invalid GraphQL response'}]}
        return status, payload

    @staticmethod
    def _data(status, payload):
        errors = payload.get('errors')
        if errors:
            first = errors[0] if isinstance(errors, list) and errors else errors
            message = first.get('message') if isinstance(first, dict) else str(first)
            raise ReaderError('Suwayomi 返回错误：' + (_safe_message(message) or '未知错误'))
        if status >= 400:
            raise ReaderError(f'Suwayomi 请求失败（HTTP {status}）。')
        data = payload.get('data')
        if not isinstance(data, dict):
            raise ReaderError('Suwayomi 响应缺少数据，请检查服务器版本。')
        return data

    async def _query(self, query, variables=None):
        mode = self._auth_mode()
        headers = {}
        token = None
        if mode != 'none':
            headers = await self._auth_headers()
            token = self._token if mode == 'jwt' else None
        status, payload = await self._post_graphql(query, variables, headers=headers)
        if mode == 'jwt' and self._unauthorized(status, payload):
            await self._renew_after_401(token)
            headers = {'Authorization': f'Bearer {self._token}'}
            status, payload = await self._post_graphql(query, variables, headers=headers)
        return self._data(status, payload)

    # ------------------------------------------------------------------ API
    @staticmethod
    def _manga(raw, source_name=''):
        if not isinstance(raw, dict):
            return None
        manga_id = _as_int(raw.get('id'), -1)
        title = _safe_message(raw.get('title'), 160)
        if manga_id < 0 or not title:
            return None
        return {
            'id': manga_id,
            'title': title,
            'sourceId': str(raw.get('sourceId') or ''),
            'sourceName': source_name or _safe_message(raw.get('sourceName'), 60),
            'thumbnailUrl': str(raw.get('thumbnailUrl') or ''),
            'author': _safe_message(raw.get('author'), 120),
            'artist': _safe_message(raw.get('artist'), 120),
            'description': _safe_message(raw.get('description'), 600),
            'inLibrary': bool(raw.get('inLibrary')),
        }

    async def sources(self):
        clock = self._clock
        now = clock() if clock else asyncio.get_running_loop().time()
        if self._sources_cache is not None and now - self._sources_at < 60:
            return list(self._sources_cache)
        data = await self._query(SOURCES_QUERY)
        nodes = ((data.get('sources') or {}).get('nodes') or [])
        result = []
        for raw in nodes:
            if not isinstance(raw, dict):
                continue
            source_id = str(raw.get('id') or '')
            if not source_id or source_id == '0':
                continue
            result.append({
                'id': source_id,
                'name': _safe_message(raw.get('name'), 80),
                'lang': _safe_message(raw.get('lang'), 16),
                'displayName': _safe_message(raw.get('displayName'), 80),
                'supportsLatest': bool(raw.get('supportsLatest')),
            })
        self._sources_cache = tuple(result)
        self._sources_at = now
        return result

    def _lang_matches(self, lang):
        wanted = [str(x or '').strip().lower().replace('_', '-') for x in (self._setting('langs', []) or [])]
        if not wanted:
            return True
        normalized = str(lang or '').strip().lower().replace('_', '-')
        for item in wanted:
            if not item:
                continue
            if normalized == item or normalized.startswith(item + '-'):
                return True
        return False

    async def _sources_for_search(self):
        catalog = await self.sources()
        wanted = self._setting('source_ids', []) or []
        if not isinstance(wanted, list):
            wanted = [wanted]
        selected = []
        if wanted:
            lookup = {}
            for source in catalog:
                for key in (source['id'], source['name'], source['displayName']):
                    if key:
                        lookup.setdefault(str(key).strip().lower(), source)
            seen = set()
            for name in wanted:
                key = str(name or '').strip().lower()
                source = lookup.get(key)
                if source and source['id'] not in seen:
                    seen.add(source['id'])
                    selected.append(source)
        else:
            try:
                max_sources = int(self._setting('max_sources', 3))
            except (TypeError, ValueError):
                max_sources = 3
            max_sources = min(10, max(1, max_sources))
            selected = [s for s in catalog if self._lang_matches(s.get('lang'))][:max_sources]
        if not self._server:
            self._server_url()
        return selected

    async def search(self, keyword):
        keyword = str(keyword or '').strip()
        if not keyword or len(keyword) > 120 or '\n' in keyword:
            raise ReaderError('请输入单行书名关键词（最多 120 字）。')
        self._server_url()
        library_only = bool(self._setting('library_only', False))
        try:
            limit = min(100, max(1, int(self._setting('search_limit', 10))))
        except (TypeError, ValueError):
            limit = 10

        library = []
        library_error = None
        try:
            data = await self._query(LIBRARY_SEARCH, {'t': keyword, 'n': max(limit, 20)})
            nodes = ((data.get('mangas') or {}).get('nodes') or [])
            for raw in nodes:
                item = self._manga(raw)
                if item:
                    item['inLibrary'] = True
                    item['sourceName'] = item['sourceName'] or '书库'
                    library.append(item)
        except ReaderError as exc:
            library_error = exc

        if library_only:
            if library_error and not library:
                raise library_error
            return self._rank(keyword, library, [])[:limit]

        try:
            selected = await self._sources_for_search()
        except ReaderError:
            if library:
                return self._rank(keyword, library, [])[:limit]
            raise
        if not selected:
            if library:
                return self._rank(keyword, library, [])[:limit]
            raise ReaderError('没有可用的 Suwayomi 漫画源，请安装漫画源或检查语言和源筛选配置。')

        query = keyword.replace('+', ' ')
        semaphore = asyncio.Semaphore(4)

        async def one(source):
            async with semaphore:
                try:
                    data = await self._query(SOURCE_SEARCH, {'sid': source['id'], 'q': query, 'p': 1})
                    payload = data.get('fetchSourceManga') or {}
                    rows = []
                    for raw in payload.get('mangas') or []:
                        item = self._manga(raw, source['displayName'] or source['name'])
                        if item:
                            rows.append(item)
                    return rows, None
                except ReaderError as exc:
                    return [], exc

        outcomes = await asyncio.gather(*(one(source) for source in selected))
        remote = []
        failed = 0
        for rows, error in outcomes:
            if error is not None:
                failed += 1
                logger.warning('Suwayomi 搜索源跳过：%s', type(error).__name__)
            remote.extend(rows)
        if not remote and not library and failed == len(selected):
            if library_error:
                raise library_error
            raise ReaderError('Suwayomi 漫画源搜索失败，请稍后重试或检查服务器。')
        return self._rank(keyword, library, remote)[:limit]

    @staticmethod
    def _rank(keyword, library, remote):
        needle = keyword.casefold()

        def score(item):
            title = str(item.get('title') or '').casefold()
            if title == needle:
                relevance = 0
            elif title.startswith(needle):
                relevance = 1
            elif needle in title:
                relevance = 2
            else:
                relevance = 3
            return (0 if item.get('inLibrary') else 1, relevance)

        ordered = []
        seen = set()
        # Keep server order inside equal-rank rows; library hits naturally come first.
        for item in sorted(library + remote, key=score):
            ident = item.get('id')
            if ident in seen:
                continue
            seen.add(ident)
            ordered.append(item)
        return ordered

    @staticmethod
    def _chapter(raw):
        if not isinstance(raw, dict):
            return None
        chapter_id = _as_int(raw.get('id'), -1)
        if chapter_id < 0:
            return None
        number = _as_float(raw.get('chapterNumber'))
        if number is None:
            number = Decimal(0)
        order = _as_float(raw.get('sourceOrder'))
        uploaded = _as_int(raw.get('uploadDate'), 0)
        return {
            'id': chapter_id,
            'name': _safe_message(raw.get('name'), 120),
            'chapterNumber': str(number),
            'scanlator': _safe_message(raw.get('scanlator'), 60),
            'sourceOrder': str(order) if order is not None else '',
            'uploadDate': uploaded,
            'pageCount': _as_int(raw.get('pageCount'), 0),
            'isDownloaded': bool(raw.get('isDownloaded')),
        }

    @staticmethod
    def _sort_chapters(chapters):
        def key(item):
            number = _as_float(item.get('chapterNumber'))
            order = _as_float(item.get('sourceOrder'))
            return (
                order if order is not None else Decimal('Infinity'),
                number if number is not None else Decimal('Infinity'),
                item.get('id', 0),
            )
        groups = {}
        for chapter in chapters:
            groups.setdefault(chapter.get('scanlator') or '', []).append(chapter)
        # Freshly updated versions first, then stable source order inside each version.
        def version_key(pair):
            group, rows = pair
            latest = max((row.get('uploadDate', 0) for row in rows), default=0)
            if latest > 10 ** 12:
                latest //= 1000
            return (-latest, group)
        ordered = []
        for _, rows in sorted(groups.items(), key=version_key):
            ordered.extend(sorted(rows, key=key))
        return ordered

    async def chapters(self, manga_id):
        manga_id = _as_int(manga_id, -1)
        if manga_id < 0:
            raise ReaderError('漫画编号无效。')
        data = await self._query(CHAPTERS_QUERY, {'id': manga_id})
        nodes = (((data.get('manga') or {}).get('chapters') or {}).get('nodes') or [])
        if not nodes:
            fetched = await self._query(FETCH_CHAPTERS, {'mid': manga_id})
            nodes = ((fetched.get('fetchChapters') or {}).get('chapters') or [])
        chapters = [chapter for chapter in (self._chapter(raw) for raw in nodes) if chapter]
        return self._sort_chapters(chapters)

    async def pages(self, chapter_id):
        chapter_id = _as_int(chapter_id, -1)
        if chapter_id < 0:
            raise ReaderError('章节编号无效。')
        data = await self._query(FETCH_PAGES, {'cid': chapter_id})
        raw_pages = ((data.get('fetchChapterPages') or {}).get('pages') or [])
        result = []
        for path in raw_pages:
            try:
                self._image_url(path)
            except ReaderError:
                continue
            result.append(str(path))
        return result

    # ------------------------------------------------------------------ image
    def _image_url(self, path):
        base = self._server_url()
        raw = str(path or '').strip()
        if not raw or '\n' in raw or '\r' in raw or '\x00' in raw:
            raise ReaderError('图片地址无效。')
        parsed = urlsplit(raw)
        if parsed.scheme or parsed.netloc:
            if parsed.scheme not in ('http', 'https') or not parsed.hostname:
                raise ReaderError('图片地址无效。')
            try:
                port = parsed.port
            except ValueError as exc:
                raise ReaderError('图片地址无效。') from exc
            origin = (parsed.scheme, parsed.hostname.lower(), port or (443 if parsed.scheme == 'https' else 80))
            if origin != self._origin:
                raise ReaderError('图片不属于当前 Suwayomi 服务器。')
            full_path = parsed.path
            candidate = raw
        else:
            if not raw.startswith('/') or raw.startswith('//') or '\\' in raw:
                raise ReaderError('图片地址无效。')
            full_path = parsed.path
            candidate = base + raw
        decoded = unquote(full_path)
        segments = decoded.split('/')
        if not decoded.startswith('/api/') or '..' in segments or '.' in segments:
            raise ReaderError('图片地址无效。')
        return candidate

    async def image(self, path):
        mode = self._auth_mode()
        headers = {}
        token = None
        if mode != 'none':
            headers = await self._auth_headers()
            token = self._token if mode == 'jwt' else None
        url = self._image_url(path)
        for attempt in range(2):
            session = await self._get_session()
            try:
                async with session.get(url, headers=headers, allow_redirects=False) as response:
                    status = response.status
                    if status == 401 and mode == 'jwt' and attempt == 0:
                        await self._renew_after_401(token)
                        headers = {'Authorization': f'Bearer {self._token}'}
                        token = self._token
                        continue
                    if status != 200:
                        raise ReaderError(f'Suwayomi 图片获取失败（HTTP {status}）。')
                    length = response.headers.get('Content-Length')
                    if length and str(length).isdigit() and int(length) > MAX_IMAGE_BYTES:
                        raise ReaderError('图片超过 20 MiB，已跳过。')
                    chunks = []
                    total = 0
                    async for chunk in response.content.iter_chunked(65536):
                        total += len(chunk)
                        if total > MAX_IMAGE_BYTES:
                            raise ReaderError('图片超过 20 MiB，已跳过。')
                        chunks.append(chunk)
                    data = b''.join(chunks)
                    if not data:
                        raise ReaderError('图片为空。')
                    return data
            except asyncio.TimeoutError as exc:
                raise ReaderError('图片下载超时，请稍后重试。') from exc
            except aiohttp.ClientError as exc:
                raise ReaderError('图片下载失败，请检查 Suwayomi 连接。') from exc
        raise ReaderError('图片鉴权失败，请检查认证配置。')

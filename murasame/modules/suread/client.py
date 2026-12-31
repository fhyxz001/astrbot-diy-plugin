"""Small Suwayomi GraphQL/image client for preview and reading.

Written for the murasame toolbox against Suwayomi-Server's public GraphQL
interface.  The upstream plugin is AGPL-3.0; no code is copied from it.
"""
from __future__ import annotations

import asyncio
import base64
import json
from decimal import Decimal, InvalidOperation
from urllib.parse import parse_qs, unquote, urlsplit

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
    def __init__(self, config, *, session_factory=None, clock=None, mangapilot=None):
        self.config = config or {}
        self.mangapilot = mangapilot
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
        self._local_revisions = {}

    def _mp_suread(self):
        return bool(self.mangapilot is not None and self.mangapilot.enabled_for('suread'))

    def _mp_local(self):
        return bool(self.mangapilot is not None and self.mangapilot.enabled_for('local_reader'))

    @staticmethod
    def _mp_manga(raw, source_name=''):
        if not isinstance(raw, dict):
            return None
        manga_id = _as_int(raw.get('id'), -1)
        title = _safe_message(raw.get('title'), 160)
        if manga_id < 0 or not title:
            return None
        thumb = str(raw.get('raw_thumbnail_url') or raw.get('thumbnail_url') or raw.get('thumbnailUrl') or '')
        return {
            'id': manga_id,
            'title': title,
            'sourceId': str(raw.get('source_id') or raw.get('sourceId') or ''),
            'sourceName': source_name or _safe_message(raw.get('source_name') or raw.get('sourceName'), 60),
            'thumbnailUrl': thumb,
            'author': _safe_message(raw.get('author'), 120),
            'artist': _safe_message(raw.get('artist'), 120),
            'description': _safe_message(raw.get('description'), 600),
            'inLibrary': bool(raw.get('in_library') or raw.get('inLibrary')),
        }

    @staticmethod
    def _local_manga(raw):
        if not isinstance(raw, dict):
            return None
        series_id = _as_int(raw.get('id'), -1)
        title = _safe_message(raw.get('title') or raw.get('title_zh'), 160)
        if series_id < 0 or not title:
            return None
        authors = raw.get('authors') or []
        author_text = ', '.join(str(a) for a in authors[:3] if a) if isinstance(authors, list) else str(authors or '')
        return {
            'id': f'local:{series_id}',
            'title': title,
            'sourceId': 'local',
            'sourceName': '本地书架',
            'thumbnailUrl': str(raw.get('cover_url') or ''),
            'author': _safe_message(author_text, 120),
            'artist': '',
            'description': _safe_message(raw.get('summary'), 600),
            'inLibrary': True,
            'local': True,
        }

    @staticmethod
    def _mp_chapter(raw):
        if not isinstance(raw, dict):
            return None
        chapter_id = _as_int(raw.get('id'), -1)
        if chapter_id < 0:
            return None
        number = _as_float(raw.get('chapter_number') if 'chapter_number' in raw else raw.get('chapterNumber'))
        if number is None:
            number = Decimal(0)
        uploaded = _as_int(raw.get('upload_date') if 'upload_date' in raw else raw.get('uploadDate'), 0)
        return {
            'id': chapter_id,
            'name': _safe_message(raw.get('name'), 120),
            'chapterNumber': str(number),
            'scanlator': _safe_message(raw.get('scanlator'), 60),
            'sourceOrder': '',
            'uploadDate': uploaded,
            'pageCount': _as_int(raw.get('page_count') if 'page_count' in raw else raw.get('pageCount'), 0),
            'isDownloaded': bool(raw.get('is_downloaded') or raw.get('isDownloaded')),
        }

    async def _local_chapters(self, series_id):
        try:
            detail = await self.mangapilot.series_detail(series_id)
        except Exception as exc:
            raise ReaderError(str(exc)) from exc
        raw_items = detail.get('items') or []
        chapters = []
        for idx, item in enumerate(raw_items):
            if not isinstance(item, dict) or item.get('missing'):
                continue
            item_id = _as_int(item.get('id'), -1)
            if item_id < 0:
                continue
            vol = _as_float(item.get('volume_no'))
            ch = _as_float(item.get('chapter_no'))
            number = ch if ch is not None else (vol if vol is not None else Decimal(idx + 1))
            label = item.get('title') or item.get('file_name') or f'第{idx + 1}项'
            fmt = str(item.get('file_format') or '').upper()
            scanlator = _safe_message(item.get('translator') or fmt, 60)
            chapters.append({
                'id': f'local:{item_id}',
                'name': _safe_message(label, 120),
                'chapterNumber': str(number),
                'scanlator': scanlator,
                'sourceOrder': str(idx),
                'uploadDate': 0,
                'pageCount': _as_int(item.get('page_count'), 0),
                'isDownloaded': True,
                'local': True,
            })
        return chapters

    async def _local_pages(self, item_id):
        try:
            info = await self.mangapilot.reader_book(item_id)
        except Exception as exc:
            raise ReaderError(str(exc)) from exc
        total = _as_int(info.get('total'), 0)
        if total <= 0:
            return []
        self._local_revisions[item_id] = _as_int(info.get('revision'), 0)
        return [f'mp-local:{item_id}:{p}' for p in range(1, total + 1)]

    async def sync_local_progress(self, chapter_id, page, finished=False):
        """Best-effort sync for local manga reading progress back to MangaPilot."""
        raw = str(chapter_id or '')
        if not raw.startswith('local:') or not self._mp_local():
            return
        item_id = _as_int(raw[6:], -1)
        if item_id < 0 or page < 1:
            return
        revision = self._local_revisions.get(item_id)
        if revision is None:
            return
        try:
            result = await self.mangapilot.reader_progress(item_id, page, revision, finished=finished)
            if isinstance(result, dict) and result.get('revision') is not None:
                self._local_revisions[item_id] = _as_int(result.get('revision'), revision)
        except Exception:
            pass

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
        if self._mp_suread():
            try:
                nodes = await self.mangapilot.suwayomi_sources()
            except Exception as exc:
                raise ReaderError(str(exc)) from exc
            result = []
            for raw in nodes:
                if not isinstance(raw, dict):
                    continue
                source_id = str(raw.get('id') or '')
                if not source_id or source_id == '0':
                    continue
                name = _safe_message(raw.get('name'), 80)
                result.append({
                    'id': source_id,
                    'name': name,
                    'lang': _safe_message(raw.get('lang'), 16),
                    'displayName': _safe_message(raw.get('displayName') or name, 80),
                    'supportsLatest': bool(raw.get('supports_latest') or raw.get('supportsLatest')),
                })
            self._sources_cache = tuple(result)
            self._sources_at = now
            return result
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
        if not self._mp_suread() and not self._server:
            self._server_url()
        return selected

    async def _mp_search_online(self, keyword, limit):
        library_only = bool(self._setting('library_only', False))
        library = []
        library_error = None
        needle = keyword.casefold()
        try:
            payload = await self.mangapilot.suwayomi_library()
            for raw in payload.get('items') or []:
                title = str((raw or {}).get('title') or '')
                if needle not in title.casefold():
                    continue
                item = self._mp_manga(raw)
                if item:
                    item['inLibrary'] = True
                    item['sourceName'] = item['sourceName'] or '书库'
                    library.append(item)
        except Exception as exc:
            library_error = ReaderError(str(exc))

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
                    payload = await self.mangapilot.suwayomi_search(source['id'], q=query, page=1, mode='search')
                    rows = []
                    for raw in payload.get('items') or []:
                        item = self._mp_manga(raw, source['displayName'] or source['name'])
                        if item:
                            rows.append(item)
                    return rows, None
                except Exception as exc:
                    return [], ReaderError(str(exc))

        outcomes = await asyncio.gather(*(one(source) for source in selected))
        remote = []
        failed = 0
        for rows, error in outcomes:
            if error is not None:
                failed += 1
                logger.warning('MangaPilot Suwayomi 搜索源跳过：%s', type(error).__name__)
            remote.extend(rows)
        if not remote and not library and failed == len(selected):
            if library_error:
                raise library_error
            raise ReaderError('Suwayomi 漫画源搜索失败，请稍后重试或检查 MangaPilot。')
        return self._rank(keyword, library, remote)[:limit]

    async def search(self, keyword):
        keyword = str(keyword or '').strip()
        if not keyword or len(keyword) > 120 or '\n' in keyword:
            raise ReaderError('请输入单行书名关键词（最多 120 字）。')
        try:
            limit = min(100, max(1, int(self._setting('search_limit', 10))))
        except (TypeError, ValueError):
            limit = 10

        local_hits = []
        if self._mp_local():
            try:
                payload = await self.mangapilot.list_series(q=keyword, count=limit)
                for raw in payload.get('items') or []:
                    item = self._local_manga(raw)
                    if item:
                        local_hits.append(item)
            except Exception as exc:
                logger.warning('MangaPilot 本地书架搜索跳过：%s', type(exc).__name__)

        if self._mp_suread():
            try:
                online = await self._mp_search_online(keyword, limit)
            except ReaderError:
                if local_hits:
                    return local_hits[:limit]
                raise
            return (local_hits + online)[:limit]

        try:
            self._server_url()
        except ReaderError:
            if local_hits:
                return local_hits[:limit]
            raise
        library_only = bool(self._setting('library_only', False))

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
                if local_hits:
                    return local_hits[:limit]
                raise library_error
            return (local_hits + self._rank(keyword, library, []))[:limit]

        try:
            selected = await self._sources_for_search()
        except ReaderError:
            if local_hits or library:
                return (local_hits + self._rank(keyword, library, []))[:limit]
            raise
        if not selected:
            if local_hits or library:
                return (local_hits + self._rank(keyword, library, []))[:limit]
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
        if not remote and not library and not local_hits and failed == len(selected):
            if library_error:
                raise library_error
            raise ReaderError('Suwayomi 漫画源搜索失败，请稍后重试或检查服务器。')
        return (local_hits + self._rank(keyword, library, remote))[:limit]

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
        raw_id = str(manga_id or '')
        if raw_id.startswith('local:'):
            if not self._mp_local():
                raise ReaderError('本地漫画阅读未启用。')
            series_id = _as_int(raw_id[6:], -1)
            if series_id < 0:
                raise ReaderError('本地漫画编号无效。')
            return await self._local_chapters(series_id)
        manga_id = _as_int(manga_id, -1)
        if manga_id < 0:
            raise ReaderError('漫画编号无效。')
        if self._mp_suread():
            try:
                detail = await self.mangapilot.suwayomi_manga(manga_id, refresh=False)
                nodes = detail.get('chapters') or []
                if not nodes:
                    detail = await self.mangapilot.suwayomi_manga(manga_id, refresh=True)
                    nodes = detail.get('chapters') or []
            except Exception as exc:
                raise ReaderError(str(exc)) from exc
            chapters = [c for c in (self._mp_chapter(raw) for raw in nodes) if c]
            return self._sort_chapters(chapters)
        data = await self._query(CHAPTERS_QUERY, {'id': manga_id})
        nodes = (((data.get('manga') or {}).get('chapters') or {}).get('nodes') or [])
        if not nodes:
            fetched = await self._query(FETCH_CHAPTERS, {'mid': manga_id})
            nodes = ((fetched.get('fetchChapters') or {}).get('chapters') or [])
        chapters = [chapter for chapter in (self._chapter(raw) for raw in nodes) if chapter]
        return self._sort_chapters(chapters)

    async def pages(self, chapter_id):
        raw_id = str(chapter_id or '')
        if raw_id.startswith('local:'):
            if not self._mp_local():
                raise ReaderError('本地漫画阅读未启用。')
            item_id = _as_int(raw_id[6:], -1)
            if item_id < 0:
                raise ReaderError('本地漫画条目编号无效。')
            return await self._local_pages(item_id)
        chapter_id = _as_int(chapter_id, -1)
        if chapter_id < 0:
            raise ReaderError('章节编号无效。')
        if self._mp_suread():
            try:
                payload = await self.mangapilot.suwayomi_pages(chapter_id)
            except Exception as exc:
                raise ReaderError(str(exc)) from exc
            raw_pages = payload.get('pages') or []
            result = []
            for entry in raw_pages:
                if isinstance(entry, dict):
                    path = entry.get('raw_path') or entry.get('url') or ''
                else:
                    path = str(entry or '')
                if path:
                    result.append(str(path))
            return result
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
        raw = str(path or '').strip()
        if raw.startswith('mp-local:'):
            if not self._mp_local():
                raise ReaderError('本地漫画阅读未启用。')
            parts = raw.split(':')
            if len(parts) != 3:
                raise ReaderError('本地漫画页码标识无效。')
            item_id = _as_int(parts[1], -1)
            page = _as_int(parts[2], -1)
            if item_id < 0 or page < 1:
                raise ReaderError('本地漫画页码无效。')
            try:
                return await self.mangapilot.reader_page(item_id, page)
            except Exception as exc:
                raise ReaderError(str(exc)) from exc
        if raw.startswith('/api/v1/manga/covers/') and (self._mp_local() or self._mp_suread()):
            try:
                return await self.mangapilot.get_bytes(raw)
            except Exception as exc:
                raise ReaderError(str(exc)) from exc
        if self._mp_suread():
            target = raw
            if raw.startswith('/api/v1/manga/suwayomi/image'):
                qs = parse_qs(urlsplit(raw).query)
                target = (qs.get('path') or [''])[0]
            try:
                return await self.mangapilot.suwayomi_image(target)
            except Exception as exc:
                raise ReaderError(str(exc)) from exc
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

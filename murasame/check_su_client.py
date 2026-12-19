"""Offline protocol checks for the Suwayomi reading client (no network)."""
import asyncio
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from check_modules import host

host(Path(tempfile.gettempdir()))
from astrbot_plugin_suwayomi_reader.client import ReaderError, SuwayomiClient


class Response:
    def __init__(self, status=200, payload=None, chunks=(), headers=None):
        self.status = status
        self._payload = payload
        self._chunks = list(chunks)
        self.headers = headers or {}

        class Content:
            def __init__(self, chunks):
                self.chunks = chunks

            async def iter_chunked(self, size):
                for chunk in self.chunks:
                    yield chunk

        self.content = Content(self._chunks)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def text(self):
        return json.dumps(self._payload) if self._payload is not None else ''


class Session:
    def __init__(self, handler):
        self.handler = handler
        self.closed = False
        self.calls = []

    def post(self, url, **kwargs):
        self.calls.append(('post', url, kwargs))
        return self.handler('post', url, kwargs)

    def get(self, url, **kwargs):
        self.calls.append(('get', url, kwargs))
        return self.handler('get', url, kwargs)

    async def close(self):
        self.closed = True


async def main():
    # Configuration validation never touches the network.
    client = SuwayomiClient({})
    try:
        await client.sources()
        raise AssertionError('missing server should fail')
    except ReaderError as exc:
        assert '配置' in str(exc)
    bad = SuwayomiClient({'server_url': 'file:///etc/passwd'})
    try:
        await bad.sources()
        raise AssertionError('invalid scheme should fail')
    except ReaderError as exc:
        assert '地址无效' in str(exc)
    await client.close()
    await bad.close()

    queries = []

    def handler(method, url, kwargs):
        if method == 'get':
            if 'big' in url:
                return Response(200, chunks=[b'x'], headers={'Content-Length': str(21 * 1024 * 1024)})
            if 'auth' in url:
                assert kwargs['headers']['Authorization'].startswith('Bearer ')
            return Response(200, chunks=[b'ab', b'cd'])
        body = kwargs['json']
        query = body['query']
        variables = body.get('variables') or {}
        queries.append((query, variables))
        if 'login(' in query:
            return Response(200, {'data': {'login': {'accessToken': 'old', 'refreshToken': 'refresh'}}})
        if 'refreshToken(' in query:
            return Response(200, {'data': {'refreshToken': {'accessToken': 'new'}}})
        if 'sources{' in query:
            return Response(200, {'data': {'sources': {'nodes': [
                {'id': '0', 'name': 'local', 'lang': 'zh'},
                {'id': '1', 'name': 'zhsrc', 'lang': 'zh', 'displayName': '中文源'},
                {'id': '2', 'name': 'ensrc', 'lang': 'en', 'displayName': 'English'},
                {'id': '3', 'name': 'hans', 'lang': 'zh-Hans', 'displayName': '简体'},
            ]}}})
        if 'mangas(filter:' in query:
            return Response(200, {'data': {'mangas': {'nodes': [
                {'id': '10', 'title': '测试漫画', 'sourceId': '1', 'inLibrary': True,
                 'thumbnailUrl': '/api/v1/manga/10/thumbnail', 'author': '作者', 'description': '简介'},
            ]}}})
        if 'fetchSourceManga' in query:
            sid = variables['sid']
            assert isinstance(sid, str)
            if sid == '3':
                return Response(200, {'errors': [{'message': 'source unavailable'}]})
            return Response(200, {'data': {'fetchSourceManga': {'mangas': [
                {'id': '20', 'title': '测试漫画 在线', 'sourceId': sid, 'inLibrary': False},
                {'id': '10', 'title': '测试漫画', 'sourceId': sid, 'inLibrary': False},
            ], 'hasNextPage': False}}})
        if 'fetchChapters(' in query:
            assert variables['mid'] == 9
            return Response(200, {'data': {'fetchChapters': {'chapters': [
                {'id': '101', 'name': '第1话', 'chapterNumber': '1', 'scanlator': '连载', 'sourceOrder': '1', 'uploadDate': '100'},
                {'id': '102', 'name': '第2话', 'chapterNumber': '2', 'scanlator': '连载', 'sourceOrder': '2', 'uploadDate': '300'},
                {'id': '103', 'name': '单行本1', 'chapterNumber': '1', 'scanlator': '单行本', 'sourceOrder': '1', 'uploadDate': '200'},
            ]}}})
        if 'chapters{' in query:
            assert variables['id'] == 9
            return Response(200, {'data': {'manga': {'chapters': {'nodes': []}}}})
        if 'fetchChapterPages' in query:
            return Response(200, {'data': {'fetchChapterPages': {'pages': [
                '/api/v1/manga/9/chapter/101/page/0',
                'https://other.example/evil.jpg',
                '/api/v1/manga/9/chapter/101/page/1',
            ]}}})
        raise AssertionError('unexpected query: ' + query[:60])

    session = Session(handler)
    cfg = {'server_url': 'http://example.test:4567/', 'auth_mode': 'none',
           'langs': ['zh'], 'max_sources': 2, 'library_only': False}
    c = SuwayomiClient(cfg, session_factory=lambda: session)
    sources = await c.sources()
    assert [s['id'] for s in sources] == ['1', '2', '3']
    found = await c.search('测试')
    assert found[0]['id'] == 10 and found[0]['inLibrary'] is True
    assert any(x['id'] == 20 and x['sourceName'] for x in found)
    assert all(x['id'] != 10 for x in found[1:])  # merged duplicate
    source_vars = [v for q, v in queries if 'fetchSourceManga' in q]
    assert [v['sid'] for v in source_vars] == ['1', '3']
    assert all(v['q'] == '测试' and v['p'] == 1 for v in source_vars)

    # Explicit source IDs override language filtering and keep configured order.
    cfg['source_ids'] = ['2']
    c2 = SuwayomiClient(cfg, session_factory=lambda: session)
    await c2.search('测试')
    assert [v['sid'] for q, v in queries if 'fetchSourceManga' in q][-1] == '2'

    # Library-only never invokes an online source.
    before = len([q for q, _ in queries if 'fetchSourceManga' in q])
    cfg['library_only'] = True
    cfg['source_ids'] = []
    c3 = SuwayomiClient(cfg, session_factory=lambda: session)
    only = await c3.search('测试')
    assert only and only[0]['inLibrary'] is True
    assert len([q for q, _ in queries if 'fetchSourceManga' in q]) == before

    # Chapters without local rows trigger fetchChapters and are grouped by version freshness.
    cfg['library_only'] = False
    chapters = await c.chapters(9)
    assert [ch['id'] for ch in chapters] == [101, 102, 103]
    pages = await c.pages(101)
    assert pages == ['/api/v1/manga/9/chapter/101/page/0', '/api/v1/manga/9/chapter/101/page/1']

    # Image URLs must stay on the configured server.
    data = await c.image('/api/v1/manga/9/chapter/101/page/0')
    assert data == b'abcd'
    for bad_path in ('https://other.example/a.jpg', '//other.example/a.jpg',
                     '/api/../secret', 'http://example.test/not-api', 'file:///etc/passwd'):
        try:
            c._image_url(bad_path)
            raise AssertionError('should reject ' + bad_path)
        except ReaderError:
            pass
    try:
        await c.image('/api/v1/big')
        raise AssertionError('oversize image should fail')
    except ReaderError as exc:
        assert '20 MiB' in str(exc)

    # Basic authentication is attached to both GraphQL and image requests.
    seen_headers = []

    def basic_handler(method, url, kwargs):
        seen_headers.append(kwargs.get('headers', {}))
        if method == 'get':
            return Response(200, chunks=[b'img'])
        return Response(200, {'data': {'sources': {'nodes': []}}})

    basic = SuwayomiClient({'server_url': 'http://example.test:4567', 'auth_mode': 'basic',
                             'username': 'u', 'password': 'p'},
                           session_factory=lambda: Session(basic_handler))
    await basic.sources()
    await basic.image('/api/v1/manga/1/page/0')
    assert all(h.get('Authorization', '').startswith('Basic ') for h in seen_headers)

    # JWT login, unauthorized query retry and image retry.
    state = {'unauth': True, 'image_unauth': True, 'logins': 0}

    def jwt_handler(method, url, kwargs):
        headers = kwargs.get('headers', {})
        if method == 'get':
            if state['image_unauth']:
                state['image_unauth'] = False
                return Response(401)
            assert headers.get('Authorization') == 'Bearer new'
            return Response(200, chunks=[b'ok'])
        body = kwargs['json']
        query = body['query']
        if 'login(' in query:
            state['logins'] += 1
            return Response(200, {'data': {'login': {'accessToken': 'old', 'refreshToken': 'refresh'}}})
        if 'refreshToken(' in query:
            return Response(200, {'data': {'refreshToken': {'accessToken': 'new'}}})
        if 'sources{' in query:
            if state['unauth']:
                state['unauth'] = False
                return Response(401, {'errors': [{'message': 'Unauthorized'}]})
            assert headers.get('Authorization') == 'Bearer new'
            return Response(200, {'data': {'sources': {'nodes': []}}})
        raise AssertionError(query)

    jwt = SuwayomiClient({'server_url': 'http://example.test:4567', 'auth_mode': 'jwt',
                           'username': 'u', 'password': 'p'},
                         session_factory=lambda: Session(jwt_handler))
    await jwt.sources()
    await jwt.image('/api/v1/manga/1/page/0')
    assert state['logins'] == 1
    await c.close()
    await c2.close()
    await c3.close()
    await basic.close()
    await jwt.close()
    print('Suwayomi client protocol, auth, source selection and image checks OK')


if __name__ == '__main__':
    asyncio.run(main())

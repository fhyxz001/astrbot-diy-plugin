import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from astrbot_plugin_gofile.downloader import Transfer, DownloadError, links, valid_store, clean

DIRECT = 'https://store.gofile.io/download/direct/abc123/demo.txt'
WEB = 'https://store-1.gofile.io/download/web/abc123/demo.txt'


def response(data=None, body=b'abc'):
    r = MagicMock(status=200, content_length=len(body), content_type='text/plain')
    r.json = AsyncMock(return_value=data)
    r.__aenter__.return_value = r
    r.content.iter_chunked.return_value.__aiter__.return_value = [body]
    return r


class Tests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.cfg = {'download_dir': tmp.name, 'proxy': 'http://localhost:7890', 'api_token': 'test'}
        self.t = Transfer(self.cfg)
        mock = patch('aiohttp.ClientSession')
        session = MagicMock()
        mock.start().return_value.__aenter__.return_value = session
        self.get = session.get
        self.addCleanup(mock.stop)

    def test_parse(self):
        text = f'请收https://gofile.io/d/AbCd12?x=1，还有 gofile.io/d/12345678。{DIRECT}。'
        self.assertEqual(list(links(text)), ['AbCd12', '12345678', DIRECT])
        self.assertFalse(list(links('fakegofile.io/d/abc123 sub.gofile.io/d/abc123')))
        self.assertFalse(valid_store(WEB.replace('io/', 'io.example/')))
        self.assertFalse(valid_store(WEB + '/%2e%2e/foo'))
        self.assertNotIn('/', clean('../../a'))
        self.assertEqual(clean('CON.txt'), '_CON.txt')

    async def test_walk_and_page(self):
        item = {'name':'demo.txt','type':'file','link':WEB,'size':3,'md5':'900150983cd24fb0d6963f7d28e17f72'}
        def folder(children, more=False):
            return response({'status':'ok','data':{'type':'folder','children':children},'metadata':{'hasNextPage':more}})
        self.get.side_effect = [folder({'12345678':{'type':'folder','name':'sub'}},True),
                                folder({'x':item}), response(), folder({})]
        await self.t.run('abc123')
        self.assertEqual((self.root/'abc123/sub/demo.txt').read_bytes(), b'abc')
        calls = self.get.call_args_list
        self.assertEqual(calls[-1].kwargs['params']['page'], 2)
        self.assertEqual(calls[2].kwargs['headers']['Cookie'], 'accountToken=test')
        self.assertTrue(all(c.kwargs['proxy']==self.cfg['proxy'] for c in calls))

    async def test_direct_skip(self):
        self.get.return_value = response()
        await self.t.run(DIRECT)
        await self.t.run(DIRECT)
        self.assertEqual((self.t.saved, self.t.skipped), (1,1))
        self.assertNotIn('Cookie', self.get.call_args.kwargs['headers'])

    async def test_cleanup(self):
        self.t.remaining = 2
        r = response()
        r.content_length = None
        self.get.return_value = r
        with self.assertRaises(DownloadError):
            await self.t.run(DIRECT)
        self.assertFalse(list((self.root/'abc123').iterdir()))

    async def test_redirect(self):
        r = response()
        r.status = 302
        r.headers = {'Location':'https://example.org/other'}
        self.get.return_value = r
        with self.assertRaises(DownloadError):
            await self.t.run(DIRECT)
        self.get.assert_called_once()

    async def test_no_token(self):
        self.t.token = ''
        with self.assertRaisesRegex(DownloadError, 'Premium'):
            await self.t.run('123456')
        self.get.assert_not_called()

    async def test_chat(self):
        mods = {k:MagicMock() for k in ('astrbot','astrbot.api','astrbot.api.star','astrbot.api.event','astrbot.api.provider')}
        class Star:
            def __init__(self, context):
                self.context = context
        mods['astrbot.api.star'].Star = Star
        mods['astrbot.api.event'].filter.on_llm_request.return_value = lambda f:f
        with patch.dict(sys.modules, mods):
            from astrbot_plugin_gofile.main import GoFilePlugin
            cfg = json.loads((Path(__file__).parents[1]/'_conf_schema.json').read_text(encoding='utf8'))
            plugin = GoFilePlugin(AsyncMock(), {k:v['default'] for k,v in cfg.items()})
            event = MagicMock(message_str=DIRECT+' '+DIRECT)
            event.get_sender_id.return_value = '123'
            event.is_admin.return_value = False
            plugin.download = AsyncMock()
            await plugin.on_request(event,None)
            self.assertFalse(plugin.tasks)
            plugin.config['allowed_users'] = ['123']
            await plugin.on_request(event,None)
            await plugin.on_request(event,None)
            await asyncio.gather(*plugin.tasks.values())
            plugin.download.assert_awaited_once()
            await plugin.terminate()

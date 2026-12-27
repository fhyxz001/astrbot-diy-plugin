from __future__ import annotations

import logging
import socket
import sys
import types
import unittest
from pathlib import Path

from aiohttp import web

ROOT = Path(__file__).resolve().parents[1]


def _ensure_astrbot_stubs() -> None:
    if "astrbot" in sys.modules:
        return
    astrbot_mod = types.ModuleType("astrbot")
    api_mod = types.ModuleType("astrbot.api")
    event_mod = types.ModuleType("astrbot.api.event")
    star_mod = types.ModuleType("astrbot.api.star")

    class AstrBotConfig(dict):
        pass

    class AstrMessageEvent:
        pass

    class _Filter:
        class EventMessageType:
            ALL = 7

        @staticmethod
        def command(*args, **kwargs):
            return lambda fn: fn

        @staticmethod
        def event_message_type(*args, **kwargs):
            return lambda fn: fn

        @staticmethod
        def llm_tool(*args, **kwargs):
            return lambda fn: fn

    class Context:
        pass

    class Star:
        def __init__(self, context=None):
            self.context = context

    def register(*args, **kwargs):
        return lambda cls: cls

    api_mod.AstrBotConfig = AstrBotConfig
    api_mod.logger = logging.getLogger("mangalib.test")
    event_mod.AstrMessageEvent = AstrMessageEvent
    event_mod.filter = _Filter()
    star_mod.Context = Context
    star_mod.Star = Star
    star_mod.register = register

    sys.modules["astrbot"] = astrbot_mod
    sys.modules["astrbot.api"] = api_mod
    sys.modules["astrbot.api.event"] = event_mod
    sys.modules["astrbot.api.star"] = star_mod


_ensure_astrbot_stubs()
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from main import (  # noqa: E402
    MangaPlugin,
    extract_nl_keyword,
    human_size,
    normalize_base_url,
    parse_search_args,
    search_folders,
)


class FakeEvent:
    def __init__(
        self,
        text: str = "",
        *,
        umo: str = "aiocqhttp:FriendMessage:100",
        private: bool = True,
        group_id: str = "",
    ):
        self.message_str = text
        self.unified_msg_origin = umo
        self._private = private
        self._group_id = group_id
        self.stopped = False
        self.llm_called: bool | None = None

    def is_private_chat(self) -> bool:
        return self._private

    def get_group_id(self) -> str:
        return self._group_id

    def plain_result(self, text: str):
        return text

    def stop_event(self) -> None:
        self.stopped = True

    def should_call_llm(self, val: bool) -> None:
        self.llm_called = val


async def _collect(agen):
    out = []
    async for item in agen:
        out.append(item)
    return out


class MangaLibTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.api_calls = 0
        app = web.Application()

        async def folders_handler(request: web.Request):
            self.api_calls += 1
            return web.json_response(
                {
                    "ok": True,
                    "dir": "/vol1/1000/Manga",
                    "count": 5,
                    "total_bytes": 1024 * 1024 * 500,
                    "folders": [
                        {"name": "[作者] 孤独摇滚 第1卷", "size_bytes": 100},
                        {"name": "孤独摇滚", "size_bytes": 50},
                        {"name": "孤独摇滚 外传", "size_bytes": 80},
                        {"name": "电锯人", "size_bytes": "not-a-num"},
                        {"name": "86 -不存在的战区-", "size_bytes": 300},
                    ],
                }
            )

        app.router.add_get("/api/folders", folders_handler)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()
        site = web.TCPSite(self.runner, "127.0.0.1", port)
        await site.start()
        self.host_port = f"127.0.0.1:{port}"

    async def asyncTearDown(self) -> None:
        await self.runner.cleanup()

    def test_pure_helpers(self) -> None:
        self.assertEqual(normalize_base_url("192.168.1.100:518/"), "http://192.168.1.100:518")
        self.assertEqual(normalize_base_url("https://manga.local/api/"), "https://manga.local/api")
        self.assertEqual(human_size("bad"), "0.00 B")

        self.assertEqual(extract_nl_keyword("本地漫画里有《孤独摇滚》吗"), "孤独摇滚")
        self.assertEqual(extract_nl_keyword("本地漫画里有电锯人吗"), "电锯人")
        self.assertEqual(extract_nl_keyword("查一下本地漫画 孤独摇滚"), "孤独摇滚")
        self.assertEqual(extract_nl_keyword("看看我的本地漫画"), "")
        self.assertEqual(extract_nl_keyword("看看漫画库里有什么"), "")

        self.assertEqual(parse_search_args("86"), ("86", 1))
        self.assertEqual(parse_search_args("孤独摇滚 2"), ("孤独摇滚", 2))
        self.assertEqual(parse_search_args("孤独摇滚 第3页"), ("孤独摇滚", 3))

        folders = [
            {"name": "[作者] 孤独摇滚 第1卷", "size_bytes": 200},
            {"name": "孤独摇滚", "size_bytes": 50},
            {"name": "孤独摇滚 外传", "size_bytes": 80},
        ]
        res = search_folders(folders, "孤独 摇滚")
        self.assertEqual([f["name"] for f in res], ["孤独摇滚", "孤独摇滚 外传", "[作者] 孤独摇滚 第1卷"])

    async def test_private_only_cache_pagination_and_no_duplicate(self) -> None:
        plugin = MangaPlugin(
            object(),
            {
                "baseurl": self.host_port,
                "cache_ttl": 60,
                "per_page": 2,
                "enable_regex_trigger": True,
                "enable_llm_tool": True,
            },
        )
        try:
            # 群聊禁止：显式指令拒绝，正则静默忽略
            grp_cmd = FakeEvent("/manga", umo="aiocqhttp:GroupMessage:99", private=False, group_id="99")
            grp_out = await _collect(plugin.manga(grp_cmd))
            self.assertTrue(grp_cmd.stopped)
            self.assertIn("禁止群聊", grp_out[0])

            grp_nl = FakeEvent("看看本地漫画", umo="aiocqhttp:GroupMessage:99", private=False, group_id="99")
            self.assertEqual(await _collect(plugin.handle_private_chat(grp_nl)), [])
            self.assertFalse(grp_nl.stopped)

            # /manga 本地漫画 不能触发两次：handle_private_chat 直接跳过命令
            cmd_dup = FakeEvent("/manga 本地漫画")
            self.assertEqual(await _collect(plugin.handle_private_chat(cmd_dup)), [])

            # 私聊多词搜索 + 分页 + 缓存复用
            s1 = await _collect(plugin.manga(FakeEvent("/漫库 孤独 摇滚")))
            self.assertIn("共 3 个结果（第 1/2 页）", s1[0])
            self.assertEqual(self.api_calls, 1)

            next_ev = FakeEvent("下一页")
            s2 = await _collect(plugin.handle_private_chat(next_ev))
            self.assertTrue(next_ev.stopped)
            self.assertEqual(next_ev.llm_called, False)
            self.assertIn("第 2/2 页", s2[0])
            self.assertEqual(self.api_calls, 1)  # 命中缓存，未重请求后端

            # /manga 刷新 强制绕过缓存
            ref = await _collect(plugin.manga(FakeEvent("/manga 刷新")))
            self.assertIn("/vol1/1000/Manga", ref[0])
            self.assertEqual(self.api_calls, 2)

            # 无书名号自然语言搜索
            nl_ev = FakeEvent("本地漫画里有电锯人吗")
            nl_res = await _collect(plugin.handle_private_chat(nl_ev))
            self.assertTrue(nl_ev.stopped)
            self.assertIn("电锯人", nl_res[0])

            # LLM Tool 查询
            llm_out = await plugin.llm_query_manga(FakeEvent(""), keyword="86")
            self.assertIn("86 -不存在的战区-", llm_out)
            self.assertIn("禁止群聊", await plugin.llm_query_manga(FakeEvent("", private=False), keyword="86"))
        finally:
            await plugin.terminate()


if __name__ == "__main__":
    unittest.main()

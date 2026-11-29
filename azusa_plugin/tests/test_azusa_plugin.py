from __future__ import annotations

import logging
import socket
import sys
import tempfile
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
    core_mod = types.ModuleType("astrbot.core")
    core_msg_mod = types.ModuleType("astrbot.core.message")
    core_mer_mod = types.ModuleType("astrbot.core.message.message_event_result")

    class AstrBotConfig(dict):
        pass

    class AstrMessageEvent:
        pass

    class MessageChain:
        def __init__(self):
            self.parts = []

        def message(self, text: str):
            self.parts.append(text)
            return self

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

    temp_dir = Path(tempfile.mkdtemp(prefix="azusa_test_data_"))

    class StarTools:
        @staticmethod
        def get_data_dir(name: str) -> Path:
            p = temp_dir / name
            p.mkdir(parents=True, exist_ok=True)
            return p

    def register(*args, **kwargs):
        return lambda cls: cls

    api_mod.AstrBotConfig = AstrBotConfig
    api_mod.logger = logging.getLogger("azusa.test")
    event_mod.AstrMessageEvent = AstrMessageEvent
    event_mod.filter = _Filter()
    star_mod.Context = Context
    star_mod.Star = Star
    star_mod.StarTools = StarTools
    star_mod.register = register
    core_mer_mod.MessageChain = MessageChain

    sys.modules["astrbot"] = astrbot_mod
    sys.modules["astrbot.api"] = api_mod
    sys.modules["astrbot.api.event"] = event_mod
    sys.modules["astrbot.api.star"] = star_mod
    sys.modules["astrbot.core"] = core_mod
    sys.modules["astrbot.core.message"] = core_msg_mod
    sys.modules["astrbot.core.message.message_event_result"] = core_mer_mod


_ensure_astrbot_stubs()
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from azusa_client import DEFAULT_USER_AGENT, AzusaClient  # noqa: E402
from main import AzusaPlugin, _fmt_duration, _parse_short_indices  # noqa: E402
from qb_client import QbClient  # noqa: E402


class FakePlainResult:
    def __init__(self, text: str):
        self.text = text
        self.chain = [types.SimpleNamespace(text=text)]


class FakeEvent:
    def __init__(
        self,
        text: str = "",
        *,
        umo: str = "aiocqhttp:FriendMessage:1001",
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
        return FakePlainResult(text)

    def stop_event(self) -> None:
        self.stopped = True

    def should_call_llm(self, val: bool) -> None:
        self.llm_called = val


class FakeAzusaClient:
    def __init__(self):
        self.user_agent = DEFAULT_USER_AGENT
        self.calls: list[tuple[str, str, dict | None]] = []

    async def request(self, action: str, method: str = "POST", params: dict | None = None) -> dict:
        self.calls.append((action, method, params))
        if action == "site.info":
            return {"site": {"name": "Azusa"}, "user": {"id": 42, "username": "hexb"}}
        if action == "torrent.search":
            page = (params or {}).get("page", 1)
            return {
                "items": [
                    {
                        "id": 100 + page * 10 + 1,
                        "name": f"漫画A 第{page}页",
                        "size": 1024 * 1024 * 50,
                        "seeders": 12,
                        "leechers": 1,
                        "completed": 99,
                        "is_free": True,
                        "added": "2026-11-29 10:00:00",
                    },
                    {
                        "id": 100 + page * 10 + 2,
                        "name": f"漫画B 第{page}页",
                        "size": 1024 * 1024 * 80,
                        "seeders": 5,
                        "leechers": 0,
                        "completed": 20,
                        "promotion": "50%",
                        "added": "2026-11-29 11:00:00",
                    },
                ],
                "pagination": {"current_page": page, "last_page": 3, "total": 6, "has_more": page < 3},
            }
        if action == "torrent.detail":
            tid = (params or {}).get("id", 0)
            return {"id": tid, "name": f"漫画详情 {tid}", "size": 123456, "descr": "<b>简介</b>"}
        if action == "torrent.download":
            tid = (params or {}).get("id", 0)
            return {"url": f"https://azusa.wiki/download.php?id={tid}", "expires_in": 3600}
        return {}

    async def close(self):
        return None


async def _collect(agen):
    items = []
    async for item in agen:
        items.append(item.text)
    return items


class AzusaPluginTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.qb_login_count = 0
        self.qb_added_urls: list[str] = []

        app = web.Application()

        async def qb_version(request: web.Request):
            if request.headers.get("X-API-Key") == "good-key" or request.cookies.get("SID") == "ok":
                return web.Response(text="v4.6.0")
            return web.Response(status=403)

        async def qb_login(request: web.Request):
            self.qb_login_count += 1
            data = await request.post()
            if data.get("username") == "admin" and data.get("password") == "pass":
                resp = web.Response(text="Ok.")
                resp.set_cookie("SID", "ok")
                return resp
            return web.Response(text="Fails.")

        async def qb_add(request: web.Request):
            if request.headers.get("X-API-Key") != "good-key" and request.cookies.get("SID") != "ok":
                return web.Response(status=403)
            data = await request.post()
            self.qb_added_urls.append(str(data.get("urls", "")))
            return web.json_response({"pending_count": 1, "success_count": 0, "failure_count": 0})

        app.router.add_get("/api/v2/app/version", qb_version)
        app.router.add_post("/api/v2/auth/login", qb_login)
        app.router.add_post("/api/v2/torrents/add", qb_add)

        self.runner = web.AppRunner(app)
        await self.runner.setup()
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()
        site = web.TCPSite(self.runner, "127.0.0.1", port)
        await site.start()
        self.qb_url = f"http://127.0.0.1:{port}"

    async def asyncTearDown(self) -> None:
        await self.runner.cleanup()

    def test_helpers_and_signature(self) -> None:
        self.assertIn("Chrome/131.0.0.0", DEFAULT_USER_AGENT)
        self.assertEqual(_fmt_duration(90), "90 秒")
        self.assertEqual(_fmt_duration(180), "3 分钟")
        self.assertEqual(_parse_short_indices("1, 3-4"), [1, 3, 4])

        client = AzusaClient("ak", "sk")
        sig1 = client._sign("POST", "", "1700000000", "abcd1234", b"{}")
        sig2 = client._sign("POST", "", "1700000000", "abcd1234", b"{}")
        self.assertEqual(len(sig1), 64)
        self.assertEqual(sig1, sig2)

    async def test_qb_client_fallback_login_and_reuse(self) -> None:
        qb = QbClient(self.qb_url, username="admin", password="pass", api_key="bad-key")
        try:
            await qb.ping()
            await qb.add_url("https://example.com/1.torrent")
            await qb.add_url("https://example.com/2.torrent")
        finally:
            await qb.close()
        self.assertEqual(self.qb_login_count, 1)
        self.assertEqual(len(self.qb_added_urls), 2)

    async def test_private_only_and_umo_isolation(self) -> None:
        plugin = AzusaPlugin(object(), {"qb_url": self.qb_url, "qb_username": "admin", "qb_password": "pass"})
        plugin.client = FakeAzusaClient()
        plugin._owner_umo = "aiocqhttp:FriendMessage:1001"
        try:
            # 群聊显式指令被拒绝
            grp_ev = FakeEvent("/azusa 搜索 漫画", umo="aiocqhttp:GroupMessage:999", private=False, group_id="999")
            grp_res = await _collect(plugin.azusa(grp_ev))
            self.assertTrue(grp_ev.stopped)
            self.assertIn("禁止群聊", grp_res[0])

            # 群聊普通快捷词静默忽略
            grp_short = FakeEvent("推送1", umo="aiocqhttp:GroupMessage:999", private=False, group_id="999")
            self.assertEqual(await _collect(plugin.handle_private_followup(grp_short)), [])
            self.assertFalse(grp_short.stopped)

            # 其他私聊用户无权操作已绑定账号
            other_ev = FakeEvent("/azusa 状态", umo="aiocqhttp:FriendMessage:2002", private=True)
            other_res = await _collect(plugin.azusa(other_ev))
            self.assertIn("无权操作", other_res[0])
        finally:
            await plugin.terminate()

    async def test_search_pagination_batch_push_llm_and_confirm(self) -> None:
        config = {
            "qb_url": self.qb_url,
            "qb_username": "admin",
            "qb_password": "pass",
            "confirm_expire_sec": 90,
            "user_agent": "CustomUA/1.0",
        }
        plugin = AzusaPlugin(object(), config)
        fake_api = FakeAzusaClient()
        plugin.client = fake_api
        umo = "aiocqhttp:FriendMessage:1001"

        try:
            # 1. 搜索并展示优惠标签 + 更新上下文
            res = await _collect(plugin.azusa(FakeEvent("/azusa 搜索 孤独摇滚", umo=umo)))
            self.assertIn("[Free]", res[0])
            self.assertIn("[50%]", res[0])
            self.assertEqual(fake_api.user_agent, "CustomUA/1.0")

            # 2. 直接回复“下一页”翻页
            next_ev = FakeEvent("下一页", umo=umo)
            next_res = await _collect(plugin.handle_private_followup(next_ev))
            self.assertTrue(next_ev.stopped)
            self.assertIn("第 2/3 页", next_res[0])

            # 3. 批量快捷推送“推送 1,2”并复用 QbClient（仅登录 1 次）
            push_ev = FakeEvent("推送 1,2", umo=umo)
            push_res = await _collect(plugin.handle_private_followup(push_ev))
            self.assertTrue(push_ev.stopped)
            self.assertIn("121", push_res[0])
            self.assertIn("122", push_res[0])

            # 再次单推依然复用同一个 QbClient 会话，不会重复 login
            await _collect(plugin.handle_private_followup(FakeEvent("推送1", umo=umo)))
            self.assertEqual(self.qb_login_count, 1)

            # 4. LLM 搜索也同步写入 _search_contexts，支持接“下载1”
            llm_out = await plugin.lt_search(FakeEvent("", umo=umo), "电锯人", page=1)
            self.assertIn("漫画A 第1页", llm_out)
            dl_res = await _collect(plugin.handle_private_followup(FakeEvent("下载1", umo=umo)))
            self.assertIn("download.php?id=111", dl_res[0])

            # 5. 二次确认提示时长与 confirm_expire_sec=90 一致，且支持直接回复“取消”/“确认”
            unbind_res = await _collect(plugin.azusa(FakeEvent("/azusa 解绑", umo=umo)))
            self.assertIn("90 秒内有效", unbind_res[0])

            cancel_ev = FakeEvent("取消", umo=umo)
            cancel_res = await _collect(plugin.handle_private_followup(cancel_ev))
            self.assertTrue(cancel_ev.stopped)
            self.assertIn("已取消", cancel_res[0])
            self.assertIsNotNone(plugin.client)

            await _collect(plugin.azusa(FakeEvent("/azusa 解绑", umo=umo)))
            confirm_ev = FakeEvent("确认", umo=umo)
            confirm_res = await _collect(plugin.handle_private_followup(confirm_ev))
            self.assertTrue(confirm_ev.stopped)
            self.assertIn("已删除本地授权凭证", confirm_res[0])
            self.assertIsNone(plugin.client)
        finally:
            await plugin.terminate()


if __name__ == "__main__":
    unittest.main()

from __future__ import annotations

import asyncio
import logging
import sys
import tempfile
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _ensure_stubs() -> None:
    if "httpx" not in sys.modules:
        httpx_mod = types.ModuleType("httpx")

        class _AsyncClient:
            def __init__(self, *args, **kwargs):
                pass

            async def aclose(self):
                return None

        class _HTTPError(Exception):
            pass

        class _TimeoutException(_HTTPError):
            pass

        class _NetworkError(_HTTPError):
            pass

        class _AsyncBaseTransport:
            pass

        class _Response:
            pass

        httpx_mod.AsyncClient = _AsyncClient
        httpx_mod.HTTPError = _HTTPError
        httpx_mod.TimeoutException = _TimeoutException
        httpx_mod.NetworkError = _NetworkError
        httpx_mod.AsyncBaseTransport = _AsyncBaseTransport
        httpx_mod.Response = _Response
        sys.modules["httpx"] = httpx_mod

    if "astrbot" not in sys.modules:
        astrbot_mod = types.ModuleType("astrbot")
        api_mod = types.ModuleType("astrbot.api")
        event_mod = types.ModuleType("astrbot.api.event")
        star_mod = types.ModuleType("astrbot.api.star")
        core_mod = types.ModuleType("astrbot.core")
        core_utils_mod = types.ModuleType("astrbot.core.utils")
        astrbot_path_mod = types.ModuleType("astrbot.core.utils.astrbot_path")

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

        class _CmdGroup:
            def command(self, *args, **kwargs):
                return lambda fn: fn

        class _Filter:
            class EventMessageType:
                ALL = 7

            @staticmethod
            def command_group(*args, **kwargs):
                def decorator(fn):
                    fn.command = lambda *a, **kw: (lambda sub: sub)
                    return fn
                return decorator

            @staticmethod
            def event_message_type(*args, **kwargs):
                return lambda fn: fn

        class Context:
            def __init__(self):
                self.sent: list[tuple[str, list[str]]] = []

            async def send_message(self, umo: str, chain: MessageChain) -> bool:
                self.sent.append((umo, list(chain.parts)))
                return True

        class Star:
            def __init__(self, context=None):
                self.context = context

        def register(*args, **kwargs):
            return lambda cls: cls

        temp_root = tempfile.mkdtemp(prefix="copymanga_test_data_")
        api_mod.AstrBotConfig = AstrBotConfig
        api_mod.logger = logging.getLogger("copymanga.test")
        event_mod.AstrMessageEvent = AstrMessageEvent
        event_mod.MessageChain = MessageChain
        event_mod.filter = _Filter()
        star_mod.Context = Context
        star_mod.Star = Star
        star_mod.register = register
        astrbot_path_mod.get_astrbot_root = lambda: temp_root
        astrbot_path_mod.get_astrbot_plugin_data_path = lambda: str(Path(temp_root) / "plugin_data")

        sys.modules["astrbot"] = astrbot_mod
        sys.modules["astrbot.api"] = api_mod
        sys.modules["astrbot.api.event"] = event_mod
        sys.modules["astrbot.api.star"] = star_mod
        sys.modules["astrbot.core"] = core_mod
        sys.modules["astrbot.core.utils"] = core_utils_mod
        sys.modules["astrbot.core.utils.astrbot_path"] = astrbot_path_mod


_ensure_stubs()
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from astrbot.api.star import Context as StubContext  # noqa: E402
from main import CopyMangaPlugin  # noqa: E402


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

    def get_sender_id(self) -> str:
        return "100"

    def plain_result(self, text: str):
        return text

    def stop_event(self) -> None:
        self.stopped = True

    def should_call_llm(self, val: bool) -> None:
        self.llm_called = val


class FakeApiClient:
    def __init__(self):
        self.api_domain = "api.copy202601.com"
        self.get_chapter_calls = 0
        self.search_pages: list[int] = []

    async def search(self, keyword: str, page: int = 1) -> dict:
        self.search_pages.append(page)
        return {
            "total": 25,
            "list": [
                {
                    "name": f"葬送的芙莉莲 第{page}页",
                    "path_word": "frieren",
                    "author": [{"name": "山田钟人"}],
                }
            ],
        }

    async def get_comic(self, path_word: str) -> dict:
        return {
            "comic": {"name": "葬送的芙莉莲"},
            "groups": {
                "default": {"name": "默认"},
                "tankobon": {"name": "单行本"},
            },
        }

    async def get_group_chapters(self, path_word: str, group: str) -> list[dict]:
        return [
            {"uuid": f"{group}-1", "name": f"{group}第1话", "ordered": 10, "size": 2, "index": 0},
            {"uuid": f"{group}-2", "name": f"{group}第2话", "ordered": 20, "size": 2, "index": 1},
        ]

    async def get_chapter(self, path_word: str, uuid: str, token: str) -> dict:
        self.get_chapter_calls += 1
        group, _, num = uuid.partition("-")
        return {
            "chapter": {
                "name": f"{group}第{num}话",
                "ordered": 10 if uuid.endswith("1") else 20,
                "contents": [
                    {"url": "https://img.test/1.c800x.webp"},
                    {"url": "https://img.test/2.c800x.webp"},
                ],
                "words": [0, 1],
            }
        }

    async def get_image(self, url: str) -> tuple[bytes, str]:
        return b"RIFF0000WEBP", "webp"

    async def register(self, u: str, p: str) -> None:
        return None

    async def login(self, u: str, p: str) -> str:
        return "tok"

    async def get_user_profile(self, tok: str) -> dict:
        return {"token": tok}

    async def close(self) -> None:
        return None


async def _collect(agen):
    out = []
    async for item in agen:
        out.append(item)
    return out


class CopyMangaPluginTest(unittest.IsolatedAsyncioTestCase):
    async def test_search_catalog_download_skip_existing_status_and_hot_reload(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            ctx = StubContext()
            cfg = {"download_dir": temp, "chapter_delay_ms": 0}
            plugin = CopyMangaPlugin(ctx, cfg)
            fake_client = FakeApiClient()
            plugin.client = fake_client
            plugin.pool.client = fake_client
            plugin.downloader.client = fake_client

            try:
                # 1. 群聊拒绝
                grp = FakeEvent("/cp 搜索 芙莉莲", umo="aiocqhttp:GroupMessage:1", private=False, group_id="1")
                grp_res = await _collect(plugin.search(grp))
                self.assertTrue(grp.stopped)
                self.assertIn("仅支持私聊", grp_res[0])

                # 2. 搜索 + 下一页翻页
                s1 = await _collect(plugin.search(FakeEvent("/cp 搜索 芙莉莲")))
                self.assertIn("第 1/2 页", s1[0])
                next_ev = FakeEvent("下一页")
                s2 = await _collect(plugin.handle_private_followup(next_ev))
                self.assertTrue(next_ev.stopped)
                self.assertIn("第 2/2 页", s2[0])

                # 3. 详情展示分组 + 目录浏览
                det = await _collect(plugin.detail(FakeEvent("/cp 详情 1")))
                self.assertIn("tankobon(单行本)", det[0])

                cat = await _collect(plugin.catalog(FakeEvent("/cp 目录 1 tankobon")))
                self.assertIn("[tankobon]", cat[0])
                self.assertIn("tankobon第1话", cat[0])

                # 4. 下载中文名带范围 "/cp 下载 葬送的芙莉莲 1-2"（默认打包为 ZIP 并清理子目录）
                dl = await _collect(plugin.download(FakeEvent("/cp 下载 葬送的芙莉莲 1-2")))
                self.assertIn("已创建下载任务", dl[0])
                key = plugin._session_key(FakeEvent())
                if key in plugin._tasks:
                    await plugin._tasks[key]
                self.assertEqual(fake_client.get_chapter_calls, 2)
                self.assertTrue(any("新下载 2 章" in m for _, msgs in ctx.sent for m in msgs))

                comic_dir = Path(temp) / "葬送的芙莉莲"
                zip1 = comic_dir / "0001 default第1话.zip"
                zip2 = comic_dir / "0002 default第2话.zip"
                self.assertTrue(zip1.is_file())
                self.assertTrue(zip2.is_file())
                self.assertFalse((comic_dir / "0001 default第1话").exists())
                self.assertFalse((comic_dir / "0002 default第2话").exists())

                # 5. 再次下载同一范围：is_chapter_downloaded 直接命中 ZIP 跳过，不再调用 get_chapter！
                calls_before = fake_client.get_chapter_calls
                await _collect(plugin.download(FakeEvent("/cp 下载 葬送的芙莉莲 1-2")))
                if key in plugin._tasks:
                    await plugin._tasks[key]
                self.assertEqual(fake_client.get_chapter_calls, calls_before)
                self.assertTrue(any("已存在 2 章" in m for _, msgs in ctx.sent for m in msgs))

                # 6. /cp 状态 & 热更新
                cfg["image_quality"] = "original"
                cfg["pack_zip"] = False
                st = await _collect(plugin.status_cmd(FakeEvent("/cp 状态")))
                self.assertIn("清晰度：original", st[0])
                self.assertIn("格式：文件夹", st[0])
            finally:
                await plugin.terminate()


if __name__ == "__main__":
    unittest.main()

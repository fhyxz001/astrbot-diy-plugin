from __future__ import annotations

import asyncio
import logging
import os
import sys
import tempfile
import threading
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _ensure_astrbot_stubs() -> None:
    if "astrbot" in sys.modules:
        return
    astrbot_mod = types.ModuleType("astrbot")
    api_mod = types.ModuleType("astrbot.api")
    event_mod = types.ModuleType("astrbot.api.event")
    star_mod = types.ModuleType("astrbot.api.star")

    class MessageChain:
        def __init__(self):
            self.parts = []

        def message(self, text: str):
            self.parts.append(text)
            return self

    class Context:
        pass

    class Star:
        def __init__(self, context=None):
            self.context = context

    api_mod.logger = logging.getLogger("astrbot.folder_watcher.test")
    event_mod.MessageChain = MessageChain
    star_mod.Context = Context
    star_mod.Star = Star

    sys.modules["astrbot"] = astrbot_mod
    sys.modules["astrbot.api"] = api_mod
    sys.modules["astrbot.api.event"] = event_mod
    sys.modules["astrbot.api.star"] = star_mod


_ensure_astrbot_stubs()
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from main import (  # noqa: E402
    DEFAULT_IGNORE_PATTERNS,
    FolderWatcherPlugin,
    SnapshotTracker,
    WatchItem,
    scan_folder,
    scan_folder_snapshot,
)


class FakeLLMResponse:
    def __init__(self, text: str):
        self.completion_text = text


class FakeContext:
    def __init__(self, ai_reply: str = "主人，下载目录刚有新动静哦！"):
        self.ai_reply = ai_reply
        self.llm_calls: list[dict] = []
        self.sent_messages: list[tuple[str, object]] = []

    async def get_current_chat_provider_id(self, umo: str) -> str:
        return "mock-provider"

    async def llm_generate(self, *, chat_provider_id: str, prompt: str, system_prompt: str):
        self.llm_calls.append(
            {
                "provider": chat_provider_id,
                "prompt": prompt,
                "system_prompt": system_prompt,
            }
        )
        return FakeLLMResponse(self.ai_reply)

    async def send_message(self, umo: str, chain) -> bool:
        self.sent_messages.append((umo, chain))
        return True


class FolderWatcherTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def test_scan_folder_scandir_and_symlinks(self) -> None:
        (self.root / "a.mkv").write_bytes(b"123")
        sub = self.root / "sub"
        sub.mkdir()
        (sub / "b.mp4").write_bytes(b"4567")
        (sub / ".hidden.txt").write_bytes(b"h")
        (self.root / "downloading.part").write_bytes(b"tmp")
        git_dir = self.root / ".git"
        git_dir.mkdir()
        (git_dir / "HEAD").write_text("ref", encoding="utf-8")

        # 构造外部文件与目录，尝试创建符号链接（Windows 无权限时自动跳过链接部分断言）
        outside = self.root.parent / f"outside_{os.getpid()}.txt"
        outside.write_bytes(b"secret")
        self.addCleanup(lambda: outside.unlink(missing_ok=True))

        link_created = False
        try:
            os.symlink(outside, self.root / "link_file.txt")
            link_created = True
        except OSError:
            pass

        paths = scan_folder(str(self.root), True, DEFAULT_IGNORE_PATTERNS)
        self.assertEqual(paths, {"a.mkv", "sub/b.mp4"})
        if link_created:
            self.assertNotIn("link_file.txt", paths)

        snap = scan_folder_snapshot(
            str(self.root), True, DEFAULT_IGNORE_PATTERNS, collect_stats=True
        )
        self.assertEqual(snap["a.mkv"][0], 3)
        self.assertEqual(snap["sub/b.mp4"][0], 4)

    def test_snapshot_tracker_stability_checks(self) -> None:
        tracker = SnapshotTracker(stable_checks=1)
        # 首次建立基线
        self.assertIsNone(tracker.update({"old.mkv": (100, 1)}))

        # 新文件出现且大小变化中 -> 暂不推送
        added, removed = tracker.update({"old.mkv": (100, 1), "big.mkv": (10, 10)})
        self.assertEqual((added, removed), (set(), set()))

        added, removed = tracker.update({"old.mkv": (100, 1), "big.mkv": (50, 20)})
        self.assertEqual((added, removed), (set(), set()))

        # 连续两次扫描大小与 mtime 不变 -> 确认新增！
        added, removed = tracker.update({"old.mkv": (100, 1), "big.mkv": (50, 20)})
        self.assertEqual(added, {"big.mkv"})
        self.assertEqual(removed, set())

        # 临时文件未稳定就消失 -> 零噪音
        tracker.update({"old.mkv": (100, 1), "big.mkv": (50, 20), "flash.dat": (5, 30)})
        added, removed = tracker.update({"old.mkv": (100, 1), "big.mkv": (50, 20)})
        self.assertEqual((added, removed), (set(), set()))

        # 已确认文件被删除 -> 正常触发删除
        added, removed = tracker.update({"big.mkv": (50, 20)})
        self.assertEqual((added, removed), (set(), {"old.mkv"}))

        # stable_checks=0 时立即推送
        fast = SnapshotTracker(stable_checks=0)
        self.assertIsNone(fast.update({"old.mkv": None}))
        added, removed = fast.update({"old.mkv": None, "new.mkv": None})
        self.assertEqual(added, {"new.mkv"})

    async def test_ai_intro_mode_and_fallback(self) -> None:
        ctx = FakeContext(ai_reply="叮咚！新番已经躺进目录啦，快去看吧~")
        plugin = FolderWatcherPlugin(
            ctx,
            {
                "ai_enabled": True,
                "ai_mode": "intro",
                "ai_fallback_to_template": True,
                "max_files_per_message": 20,
            },
        )
        plugin._read_global_config()
        item = WatchItem(
            key="watch_abc",
            folder_path="/watched/downloads",
            description="下载目录",
            bind_umo="aiocqhttp:FriendMessage:100",
            poll_interval=30,
        )
        added = {"[VCB-Studio] Special  Name_01 (10bit).mkv"}
        msg = await plugin._compose_message(item, added, set())
        self.assertIsNotNone(msg)
        self.assertIn("叮咚！新番已经躺进目录啦，快去看吧~", msg)
        self.assertIn("路径：/watched/downloads", msg)
        self.assertIn("+ [VCB-Studio] Special  Name_01 (10bit).mkv", msg)
        # intro 模式不会发送完整容器路径给 LLM
        self.assertNotIn("container_path", ctx.llm_calls[0]["prompt"])

        # AI 返回空时回退模板
        ctx.ai_reply = ""
        fallback_msg = await plugin._compose_message(item, added, set())
        self.assertIn("📁 文件夹变动提醒", fallback_msg)
        self.assertIn("+ [VCB-Studio] Special  Name_01 (10bit).mkv", fallback_msg)

    def test_stable_watch_keys_independent_of_order(self) -> None:
        dir_a = str(self.root / "a")
        dir_b = str(self.root / "b")
        cfg_two = {
            "watch_items": [
                {"folder_path": dir_a, "description": "A", "bind_umo": "p:FriendMessage:1"},
                {"folder_path": dir_b, "description": "B", "bind_umo": "p:FriendMessage:1"},
            ]
        }
        cfg_one = {
            "watch_items": [
                {"folder_path": dir_b, "description": "B", "bind_umo": "p:FriendMessage:1"},
            ]
        }
        p2 = FolderWatcherPlugin(FakeContext(), cfg_two)
        p1 = FolderWatcherPlugin(FakeContext(), cfg_one)
        items2 = p2._parse_watch_items()
        items1 = p1._parse_watch_items()
        self.assertEqual(items2[1].key, items1[0].key)

    async def test_staggered_initialize_and_terminate(self) -> None:
        dir_a = self.root / "a"
        dir_b = self.root / "b"
        dir_a.mkdir()
        dir_b.mkdir()
        plugin = FolderWatcherPlugin(
            FakeContext(),
            {
                "watch_items": [
                    {"folder_path": str(dir_a), "description": "A", "bind_umo": "p:FriendMessage:1"},
                    {"folder_path": str(dir_b), "description": "B", "bind_umo": "p:FriendMessage:1"},
                ],
                "default_poll_interval": 30,
            },
        )
        await plugin.initialize()
        try:
            self.assertEqual(len(plugin._tasks), 2)
        finally:
            await plugin.terminate()
        self.assertEqual(len(plugin._tasks), 0)


if __name__ == "__main__":
    unittest.main()

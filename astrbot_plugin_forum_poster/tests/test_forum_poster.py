"""论坛热帖推送插件本地测试（不依赖真实 AstrBot）。

运行：python tests/test_forum_poster.py
"""

from __future__ import annotations

import asyncio
import importlib.util
import os
import sys
import tempfile
import types
from datetime import datetime, timedelta
from pathlib import Path

PLUGIN_DIR = Path(__file__).resolve().parents[1]


def install_stubs() -> None:
    astrbot = types.ModuleType("astrbot")
    api = types.ModuleType("astrbot.api")
    event_mod = types.ModuleType("astrbot.api.event")
    star_mod = types.ModuleType("astrbot.api.star")

    import logging

    api.logger = logging.getLogger("forum_poster_test")
    api.AstrBotConfig = dict

    class MessageChain:
        def __init__(self):
            self.chain = []

        def message(self, text):
            self.chain.append(("text", text))
            return self

        def file_image(self, path):
            self.chain.append(("image", path))
            return self

    class _Filter:
        @staticmethod
        def command(*args, **kwargs):
            def decorator(func):
                return func

            return decorator

    event_mod.AstrMessageEvent = object
    event_mod.MessageChain = MessageChain
    event_mod.filter = _Filter()

    class Star:
        def __init__(self, context, config=None):
            self.context = context
            self.config = config

    star_mod.Context = object
    star_mod.Star = Star
    star_mod.register = lambda *a, **k: (lambda cls: cls)

    sys.modules["astrbot"] = astrbot
    sys.modules["astrbot.api"] = api
    sys.modules["astrbot.api.event"] = event_mod
    sys.modules["astrbot.api.star"] = star_mod


install_stubs()
spec = importlib.util.spec_from_file_location(
    "forum_poster_main", PLUGIN_DIR / "main.py"
)
main = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = main
spec.loader.exec_module(main)


def check(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)
    print(f"ok - {message}")


class FakeContext:
    def __init__(self):
        self.sent = []

    async def send_message(self, umo, chain):
        self.sent.append((umo, list(chain.chain)))
        return True


def put(watch: Path, name: str, data: bytes = b"img") -> Path:
    path = watch / name
    path.write_bytes(data)
    return path


async def run() -> None:
    # 1. 文件名解析
    parsed = main.parse_filename("forum_nga_20261211_1351_01of02.jpg", "forum_")
    check(parsed is not None and parsed.source == "nga", "解析 NGA 批次文件名")
    check(parsed.batch_key == "nga_20261211_1351", "批次 key 正确")
    check(main.parse_filename("rank_day_p1.jpg", "forum_") is None, "海报图不解析")
    check(
        main.parse_filename("forum_nga_20261211_1351_03of02.jpg", "forum_") is None,
        "序号超过总组数视为无效",
    )

    # 2. 安静时段
    quiet = main.parse_quiet_hours("23-8")
    check(main.in_quiet_hours(quiet, datetime(2026, 12, 11, 23, 30)), "23:30 在安静时段")
    check(main.in_quiet_hours(quiet, datetime(2026, 12, 11, 7, 59)), "07:59 在安静时段")
    check(not main.in_quiet_hours(quiet, datetime(2026, 12, 11, 8, 0)), "08:00 不在安静时段")

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        watch = root / "muse"
        watch.mkdir()
        data_dir = root / "data"
        config = {
            "watch_dir": str(watch),
            "poll_interval_seconds": 60,
            "batch_wait_minutes": 10,
        }
        context = FakeContext()
        plugin = main.ForumPosterPlugin(context, dict(config), data_dir=data_dir)

        # 3. 首次扫描只建基线：已有图不推送、不移动
        old = put(watch, "forum_nga_20261210_0900_01of01.jpg", b"old")
        put(watch, "rank_day_p1.jpg", b"poster")
        put(watch, ".tmp-forum_nga_20261211_1351_01of02.jpg", b"partial")
        result = await plugin.poll_once()
        check("基线" in result, "首次扫描建基线")
        check(not context.sent, "基线不推送已有图")
        check(old.is_file(), "基线文件不移动")

        # 4. 未绑定时新图攒着，不推送、不移动
        nga1 = put(watch, "forum_nga_20261211_1351_01of02.jpg", b"nga-1")
        nga2 = put(watch, "forum_nga_20261211_1351_02of02.jpg", b"nga-2")
        xhh1 = put(watch, "forum_xhh_20261211_1351_01of01.jpg", b"xhh-1")
        result = await plugin.poll_once()
        check("绑定" in result and not context.sent, "未绑定时不推送")
        check(nga1.is_file() and nga2.is_file() and xhh1.is_file(), "未绑定时不移动文件")
        check(
            plugin.state.data.get("last_pending_batches") == 2,
            "待推送批次数为 2（NGA / 小黑盒分批）",
        )

        # 5. 绑定后按批推送，NGA 两组同批、小黑盒单独一批，推完移入归档
        plugin.state.bound_umos.append("test:private:1")
        plugin.state.save()
        result = await plugin.poll_once()
        check("已推送 2 批" in result, f"绑定后推送两批：{result}")
        check(len(context.sent) == 2, "发出两条消息")
        nga_chain = next(c for _, c in context.sent if "NGA" in c[0][1])
        check(
            [kind for kind, _ in nga_chain] == ["text", "image", "image"],
            "NGA 批含两张图",
        )
        check(
            not nga1.exists() and not nga2.exists() and not xhh1.exists(),
            "推送后原文件移出监听目录",
        )
        archived = sorted((watch / "archive").rglob("forum_*.jpg"))
        check(len(archived) == 3, "三张图已归档到 archive/<日期>/")
        check(old.is_file(), "基线文件仍留在监听目录")

        # 6. 重复扫描不重推；同名同内容文件再放回来也不重推
        result = await plugin.poll_once()
        check("没有新的" in result and len(context.sent) == 2, "重复扫描不重推")
        again = put(watch, "forum_xhh_20261211_1351_01of01.jpg", b"xhh-1")
        # 还原成与已推送记录相同的修改时间，模拟同一文件被重新放回。
        record = next(
            r
            for r in plugin.state.seen.values()
            if r.get("filename") == again.name and r.get("status") == "pushed"
        )
        os.utime(again, (record["mtime"], record["mtime"]))
        result = await plugin.poll_once()
        check("没有新的" in result and len(context.sent) == 2, "同一文件放回不重推")
        check(not again.exists(), "已推送文件放回后被移入归档清理")

        # 7. 过旧的图跳过
        stale = put(watch, "forum_nga_20261211_1600_01of01.jpg", b"stale")
        old_ts = (datetime.now() - timedelta(hours=100)).timestamp()
        os.utime(stale, (old_ts, old_ts))
        result = await plugin.poll_once()
        check("没有新的" in result, "超过 max_age_hours 的图不推送")

        # 8. 批次未凑齐先等，超时后推已有的并注明缺组
        part = put(watch, "forum_nga_20261211_1700_01of02.jpg", b"part")
        result = await plugin.poll_once()
        check("还没凑齐" in result and len(context.sent) == 2, "未凑齐批次先等待")
        check(part.is_file(), "等待中的文件不移动")
        record = next(
            r for r in plugin.state.seen.values() if r.get("filename") == part.name
        )
        record["first_seen_at"] = (
            datetime.now().astimezone() - timedelta(minutes=11)
        ).isoformat()
        plugin.state.save()
        result = await plugin.poll_once()
        check("已推送 1 批" in result, "等待超时后推送已有组")
        check("还没到" in context.sent[-1][1][0][1], "注明缺组")
        check(not part.exists(), "超时推送后原文件移入归档")

        # 9. 状态持久化：新实例读回绑定与已推送记录
        plugin2 = main.ForumPosterPlugin(FakeContext(), dict(config), data_dir=data_dir)
        check(plugin2.state.bound_umos == ["test:private:1"], "绑定会话持久化")
        check(
            any(r.get("status") == "pushed" for r in plugin2.state.seen.values()),
            "已推送状态持久化",
        )
        check(plugin2.state.data.get("baseline_done"), "基线状态持久化")

    print("全部测试通过")


if __name__ == "__main__":
    asyncio.run(run())

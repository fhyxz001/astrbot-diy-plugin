"""论坛热帖推送插件本地测试（不依赖真实 AstrBot / 图床）。

运行：python tests/test_forum_poster.py
"""

from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import sys
import tempfile
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path

PLUGIN_DIR = Path(__file__).resolve().parents[1]


def install_stubs() -> None:
    aiohttp = types.ModuleType("aiohttp")

    class ClientSession:  # pragma: no cover - 测试中不会真正建连
        def __init__(self, *args, **kwargs):
            self.closed = False

        async def close(self):
            self.closed = True

    class CookieJar:
        def __init__(self, *args, **kwargs):
            pass

    class ClientTimeout:
        def __init__(self, *args, **kwargs):
            pass

    aiohttp.ClientSession = ClientSession
    aiohttp.CookieJar = CookieJar
    aiohttp.ClientTimeout = ClientTimeout
    sys.modules["aiohttp"] = aiohttp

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


def make_item(image_id: str, filename: str, created: datetime, data: bytes = b"img"):
    return {
        "id": image_id,
        "filename": filename,
        "original_name": filename,
        "created_at": created.isoformat().replace("+00:00", "Z"),
        "expires_at": (created + timedelta(hours=72))
        .isoformat()
        .replace("+00:00", "Z"),
        "links": {"direct": f"/i/{image_id}"},
        "sha256": hashlib.sha256(data).hexdigest(),
        "_data": data,
    }


class FakeClient:
    def __init__(self, items):
        self.items = items

    async def list_images(self):
        return [dict(item) for item in self.items]

    async def download(self, url: str) -> bytes:
        image_id = url.rsplit("/", 1)[-1]
        for item in self.items:
            if item["id"] == image_id:
                return item["_data"]
        raise main.ImageHostError("not found")


class FakeContext:
    def __init__(self):
        self.sent = []

    async def send_message(self, umo, chain):
        self.sent.append((umo, list(chain.chain)))
        return True


CONFIG = {
    "image_host_url": "http://127.0.0.1:17777",
    "image_host_username": "admin",
    "image_host_password": "secret",
    "poll_interval_minutes": 5,
    "batch_wait_minutes": 10,
}


async def run() -> None:
    now = datetime.now(timezone.utc)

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
        data_dir = Path(tmp)
        context = FakeContext()
        plugin = main.ForumPosterPlugin(context, dict(CONFIG), data_dir=data_dir)

        old = make_item("old1", "forum_nga_20261210_0900_01of01.jpg", now - timedelta(hours=2))
        poster = make_item("rank1", "rank_day_p1.jpg", now)
        plugin._client_override = FakeClient([poster, old])

        # 3. 首次轮询只建基线
        result = await plugin.poll_once()
        check("基线" in result, "首次轮询建基线")
        check(not context.sent, "基线不推送已有图")

        # 4. 未绑定时新图攒着
        nga1 = make_item("nga1", "forum_nga_20261211_1351_01of02.jpg", now, b"nga-1")
        nga2 = make_item("nga2", "forum_nga_20261211_1351_02of02.jpg", now, b"nga-2")
        xhh1 = make_item("xhh1", "forum_xhh_20261211_1351_01of01.jpg", now, b"xhh-1")
        plugin._client_override = FakeClient([xhh1, nga2, nga1, poster, old])
        result = await plugin.poll_once()
        check("绑定" in result and not context.sent, "未绑定时不推送")

        # 5. 绑定后按批推送，NGA 两组同批、小黑盒单独一批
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
        archived = list((data_dir / "archive").rglob("forum_*.jpg"))
        check(len(archived) == 3, "三张图已归档到本地")

        # 6. 重复轮询不重推
        result = await plugin.poll_once()
        check("没有新的" in result and len(context.sent) == 2, "重复轮询不重推")

        # 7. 过期图跳过
        expired = make_item("exp1", "forum_nga_20261211_1600_01of01.jpg", now)
        expired["expires_at"] = (now - timedelta(hours=1)).isoformat()
        plugin._client_override = FakeClient([expired, xhh1, nga2, nga1])
        result = await plugin.poll_once()
        check("没有新的" in result, "过期图不推送")

        # 8. 批次未凑齐先等，超时后推已有的并注明缺组
        part = make_item("part1", "forum_nga_20261211_1700_01of02.jpg", now, b"part")
        plugin._client_override = FakeClient([part])
        result = await plugin.poll_once()
        check("还没凑齐" in result and len(context.sent) == 2, "未凑齐批次先等待")
        record = plugin.state.seen["part1"]
        record["first_seen_at"] = (now - timedelta(minutes=11)).isoformat()
        plugin.state.save()
        result = await plugin.poll_once()
        check("已推送 1 批" in result, "等待超时后推送已有组")
        check("还没到" in context.sent[-1][1][0][1], "注明缺组")

        # 9. 状态持久化：新实例读回绑定与已推送记录
        plugin2 = main.ForumPosterPlugin(FakeContext(), dict(CONFIG), data_dir=data_dir)
        check(plugin2.state.bound_umos == ["test:private:1"], "绑定会话持久化")
        check(
            plugin2.state.seen["nga1"]["status"] == "pushed", "已推送状态持久化"
        )

    print("全部测试通过")


if __name__ == "__main__":
    asyncio.run(run())

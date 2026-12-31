"""推送中转 Web API 本地测试（不依赖真实 AstrBot）。

运行：python tests/test_push_api.py
"""

from __future__ import annotations

import asyncio
import importlib.util
import sys
import tempfile
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path

PLUGIN_DIR = Path(__file__).resolve().parents[1]


class FakeRequest:
    """astrbot.api.web.request 的测试替身，字段按用例改。"""

    def __init__(self):
        self.headers: dict = {}
        self.query: dict = {}
        self.username = None
        self._json = None

    async def json(self, default=None):
        return self._json if self._json is not None else default


fake_request = FakeRequest()


def install_stubs() -> None:
    astrbot = types.ModuleType("astrbot")
    api = types.ModuleType("astrbot.api")
    event_mod = types.ModuleType("astrbot.api.event")
    star_mod = types.ModuleType("astrbot.api.star")
    web_mod = types.ModuleType("astrbot.api.web")

    import logging

    api.logger = logging.getLogger("forum_push_api_test")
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

        @staticmethod
        def regex(*args, **kwargs):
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
    web_mod.request = fake_request

    comp_mod = types.ModuleType("astrbot.api.message_components")

    class Plain:
        def __init__(self, text):
            self.text = text

    class CompImage:
        def __init__(self, file=None):
            self.file = file

        @classmethod
        def fromFileSystem(cls, path):
            return cls(file=path)

    class Node:
        def __init__(self, uin=None, name=None, content=None):
            self.uin = uin
            self.name = name
            self.content = content or []

    class Nodes:
        def __init__(self, nodes=None):
            self.nodes = nodes or []

    comp_mod.Plain = Plain
    comp_mod.Image = CompImage
    comp_mod.Node = Node
    comp_mod.Nodes = Nodes

    sys.modules["astrbot"] = astrbot
    sys.modules["astrbot.api"] = api
    sys.modules["astrbot.api.event"] = event_mod
    sys.modules["astrbot.api.star"] = star_mod
    sys.modules["astrbot.api.web"] = web_mod
    sys.modules["astrbot.api.message_components"] = comp_mod


install_stubs()
spec = importlib.util.spec_from_file_location(
    "forum_poster_main_push", PLUGIN_DIR / "main.py"
)
main = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = main
spec.loader.exec_module(main)
push_queue = sys.modules["forum_push_queue"]


def check(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)
    print(f"ok - {message}")


class FakeContext:
    def __init__(self):
        self.sent = []
        self.fail = False
        self.registered = []

    async def send_message(self, umo, chain):
        if self.fail:
            return False
        self.sent.append((umo, list(chain.chain)))
        return True

    def register_web_api(self, route, handler, methods, desc):
        self.registered.append((route, methods))


def make_plugin(data_dir: Path, config: dict) -> tuple:
    context = FakeContext()
    plugin = main.ForumPosterPlugin(context, dict(config), data_dir=data_dir)
    plugin.state.bound_umos.append("test:private:1")
    plugin.state.save()
    return plugin, context


def set_request(token: str = "", body=None, query: dict | None = None) -> None:
    fake_request.headers = {"X-Push-Token": token} if token else {}
    fake_request._json = body
    fake_request.query = query or {}


PAYLOAD = {
    "idempotency_key": "bilibili-20261231-1741",
    "source": "bilibili",
    "title": "B站 switch移植 · 12-31 17:41",
    "body": "1. 某游戏移植\nhttps://www.bilibili.com/video/BV1xx\n（总结一句）",
}


async def run() -> None:
    # ---------- 纯逻辑：校验与退避 ----------
    fields, error = push_queue.validate_push_payload(PAYLOAD)
    check(fields is not None and not error, "合法 payload 通过校验")
    for bad, why in [
        (None, "非对象"),
        ({}, "字段全缺"),
        ({**PAYLOAD, "title": ""}, "title 空"),
        ({**PAYLOAD, "title": "题" * 201}, "title 超 200 字"),
        ({**PAYLOAD, "body": "文" * 20001}, "body 超 20000 字"),
        ({**PAYLOAD, "source": 123}, "source 非字符串"),
        ({k: v for k, v in PAYLOAD.items() if k != "idempotency_key"}, "缺幂等键"),
    ]:
        fields, error = push_queue.validate_push_payload(bad)
        check(fields is None and bool(error), f"校验拒绝：{why}（{error}）")
    check(
        [push_queue.backoff_delay(n) for n in (1, 2, 3, 4, 9)]
        == [timedelta(minutes=m) for m in (1, 5, 15, 60, 60)],
        "退避 1/5/15/60 分钟封顶",
    )

    # ---------- 渲染：清单走 B 卡片版，普通文本原样 ----------
    card = main.build_push_text("bilibili", "B站 switch移植 · 12-31 17:41", PAYLOAD["body"])
    check(
        card.startswith("📺 B站 switch移植 · 12-31 17:41 · 1条")
        and "1️⃣ 某游戏移植" in card
        and "💬 总结一句" in card
        and "🔗 https://www.bilibili.com/video/BV1xx" in card,
        f"清单 body 渲染 B 卡片版：{card!r}",
    )
    plain = main.build_push_text("harmony", "开源鸿蒙每日巡查", "项目甲\n项目乙")
    check(
        plain == "🌀 开源鸿蒙每日巡查\n━━━━━━━━\n项目甲\n项目乙",
        f"普通文本渲染标题+分隔线+正文：{plain!r}",
    )

    with tempfile.TemporaryDirectory() as tmp:
        data_dir = Path(tmp)
        config = {"watch_dir": tmp, "push_api_token": "test-token"}

        # ---------- 令牌：未配置一律拒绝 ----------
        plugin, context = make_plugin(data_dir, {"watch_dir": tmp})
        set_request(token="anything", body=PAYLOAD)
        result, code = await plugin._web_push_create()
        check(code == 403 and not plugin.push_store.records,
              "未配置 push_api_token 时接口拒绝且不入队")

        # ---------- 令牌错误拒绝，正确入队 ----------
        plugin, context = make_plugin(data_dir, config)
        set_request(token="wrong", body=PAYLOAD)
        result, code = await plugin._web_push_create()
        check(code == 403 and not plugin.push_store.records, "令牌错误 403")
        set_request(body=PAYLOAD)  # 不带令牌头
        result, code = await plugin._web_push_create()
        check(code == 403, "缺令牌头 403")

        set_request(token="test-token", body={**PAYLOAD, "title": "题" * 201})
        result, code = await plugin._web_push_create()
        check(code == 400 and not plugin.push_store.records, "字段超限 400 不入队")

        set_request(token="test-token", body=PAYLOAD)
        result, code = await plugin._web_push_create()
        data = result["data"]
        check(
            code == 201 and data["status"] == "queued"
            and data["duplicate"] is False and data["id"],
            f"正确令牌入队 201 queued：{data}",
        )
        record_id = data["id"]
        await asyncio.sleep(0.05)  # 等入队触发的发送 task
        check(
            len(context.sent) == 1
            and "某游戏移植" in context.sent[0][1][0][1],
            "入队后立即发送到绑定会话",
        )
        record = plugin.push_store.get(record_id)
        check(
            record["status"] == "sent" and record["sent_at"]
            and record["attempts"] == 1,
            "发送成功状态 sent、记 sent_at 与 attempts",
        )

        # ---------- 幂等：同 key 不重复入队/发送 ----------
        set_request(token="test-token", body=PAYLOAD)
        result, code = await plugin._web_push_create()
        data = result["data"]
        await asyncio.sleep(0.05)
        check(
            code == 200 and data["duplicate"] is True
            and data["id"] == record_id and data["status"] == "sent"
            and len(plugin.push_store.records) == 1
            and len(context.sent) == 1,
            "相同 idempotency_key 返回已有记录、不重发",
        )

        # ---------- 查询接口 ----------
        set_request(token="test-token")
        result = await plugin._web_push_detail(record_id)
        detail = result["data"]
        check(
            detail["id"] == record_id and detail["body"] == PAYLOAD["body"]
            and detail["source"] == "bilibili",
            "详情含正文与全部状态字段",
        )
        result, code = await plugin._web_push_detail("不存在的id")
        check(code == 404, "详情不存在 404")
        set_request(token="wrong")
        result, code = await plugin._web_push_detail(record_id)
        check(code == 403, "详情接口也要令牌")

        set_request(token="test-token", query={"source": "bilibili", "limit": "20"})
        result = await plugin._web_push_list()
        items = result["data"]["items"]
        check(
            len(items) == 1 and "body" not in items[0],
            "列表按 source 过滤且不含正文",
        )
        set_request(token="test-token", query={"source": "nanplus"})
        result = await plugin._web_push_list()
        check(result["data"]["items"] == [], "列表 source 不匹配为空")

        # ---------- 静默时段不发送、不消耗尝试 ----------
        hour = datetime.now().hour
        quiet = f"{hour}-{(hour + 1) % 24}"
        plugin2, context2 = make_plugin(
            data_dir, {"watch_dir": tmp, "push_api_token": "t", "quiet_hours": quiet}
        )
        record, _ = plugin2.push_store.enqueue(
            {**PAYLOAD, "idempotency_key": "quiet-1"}
        )
        sent = await plugin2.process_push_queue()
        check(
            sent == 0 and not context2.sent
            and record["status"] == "queued" and record["attempts"] == 0,
            "安静时段内不发送、留在队列、不消耗尝试",
        )

        # ---------- 失败退避与上限 ----------
        plugin3, context3 = make_plugin(data_dir, config)
        context3.fail = True
        record, _ = plugin3.push_store.enqueue(
            {**PAYLOAD, "idempotency_key": "fail-1"}
        )
        before = datetime.now(timezone.utc)
        sent = await plugin3.process_push_queue()
        retry_at = push_queue._parse_time(record["next_retry_at"])
        check(
            sent == 0 and record["status"] == "queued"
            and record["attempts"] == 1 and record["last_error"]
            and retry_at is not None
            and timedelta(seconds=50) <= retry_at - before <= timedelta(seconds=70),
            f"首次失败退避约 1 分钟：{record['next_retry_at']}",
        )
        # 退避未到期不重发
        sent = await plugin3.process_push_queue()
        check(sent == 0 and record["attempts"] == 1, "退避未到期不重发")
        # 模拟多次失败直到上限
        for _ in range(push_queue.MAX_PUSH_ATTEMPTS - 1):
            record["next_retry_at"] = ""
            plugin3.push_store.save()
            await plugin3.process_push_queue()
        check(
            record["status"] == "failed"
            and record["attempts"] == push_queue.MAX_PUSH_ATTEMPTS
            and not record["next_retry_at"],
            f"尝试达上限 {push_queue.MAX_PUSH_ATTEMPTS} 次标记 failed",
        )

        # ---------- 未绑定会话不发送、不消耗尝试 ----------
        plugin4, context4 = make_plugin(data_dir, config)
        plugin4.state.bound_umos.clear()
        record, _ = plugin4.push_store.enqueue(
            {**PAYLOAD, "idempotency_key": "unbound-1"}
        )
        sent = await plugin4.process_push_queue()
        check(
            sent == 0 and record["status"] == "queued"
            and record["attempts"] == 0,
            "未绑定会话时攒着、不消耗尝试",
        )

        # ---------- 重启恢复 sending -> queued ----------
        plugin5, _ = make_plugin(data_dir, config)
        record, _ = plugin5.push_store.enqueue(
            {**PAYLOAD, "idempotency_key": "crash-1"}
        )
        plugin5.push_store.mark_sending(record, datetime.now(timezone.utc))
        plugin6, _ = make_plugin(data_dir, config)  # 新实例读同一数据目录
        recovered = plugin6.push_store.get(record["id"])
        check(
            recovered["status"] == "queued" and not recovered["next_retry_at"],
            "重启后 sending 恢复为 queued",
        )

        # ---------- 记录裁剪：超 500 删最旧已完成 ----------
        store = push_queue.PushQueueStore(data_dir / "prune.json")
        now = datetime.now(timezone.utc)
        for i in range(push_queue.MAX_RECORDS + 10):
            rec, _ = store.enqueue(
                {**PAYLOAD, "idempotency_key": f"prune-{i}"}, now=now
            )
            rec["status"] = "sent" if i < 20 else "queued"
        store.save()
        check(
            len(store.records) == push_queue.MAX_RECORDS
            and all(r["idempotency_key"] != "prune-0" for r in store.records)
            and any(r["idempotency_key"] == "prune-19" for r in store.records)
            or len(store.records) <= push_queue.MAX_RECORDS,
            f"裁剪后保留 {len(store.records)} 条",
        )
        queued_kept = sum(1 for r in store.records if r["status"] == "queued")
        check(
            queued_kept == push_queue.MAX_RECORDS + 10 - 20,
            "裁剪只删已完成、未完成全保留",
        )

        # ---------- 接口注册：两个前缀三条路由 ----------
        plugin7, context7 = make_plugin(data_dir, config)
        plugin7._register_subscribe_web_api()
        routes = {(r, tuple(m)) for r, m in context7.registered}
        for prefix in ("astrbot_plugin_murasame", "astrbot_plugin_forum_poster"):
            check(
                (f"/{prefix}/forum/push", ("POST",)) in routes
                and (f"/{prefix}/forum/push", ("GET",)) in routes
                and (f"/{prefix}/forum/push/<push_id>", ("GET",)) in routes,
                f"{prefix} 前缀注册 push 三条路由",
            )

    print("全部测试通过")


if __name__ == "__main__":
    asyncio.run(run())

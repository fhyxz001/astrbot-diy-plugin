"""论坛热帖推送插件本地测试（不依赖真实 AstrBot）。

运行：python tests/test_forum_poster.py
"""

from __future__ import annotations

import asyncio
import email.message
import email.utils
import importlib.util
import os
import sys
import tempfile
import types
from datetime import datetime, timedelta, timezone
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
        self.fail = False

    async def send_message(self, umo, chain):
        if self.fail:
            return False
        self.sent.append((umo, list(chain.chain)))
        return True


# ------------------------------------------------------------- email fakes
SENDER = "sender@example.com"
RECEIVER = "receiver@example.com"


def make_email(
    *,
    subject="[forum-poster] nga 20261211_1451 01of02",
    sender=SENDER,
    body="帖子标题一 https://example.com/1",
    attachments=(("forum_nga_20261211_1451_01of02.png", b"png-1"),),
    date=None,
    message_id="<msg-1@example.com>",
) -> bytes:
    msg = email.message.EmailMessage()
    msg["From"] = sender
    msg["To"] = RECEIVER
    msg["Subject"] = subject
    msg["Date"] = email.utils.format_datetime(date or datetime.now(timezone.utc))
    if message_id:
        msg["Message-ID"] = message_id
    msg.set_content(body)
    for name, data in attachments:
        maintype, subtype = (
            ("image", "png") if name.endswith(".png") else ("image", "jpeg")
        )
        msg.add_attachment(data, maintype=maintype, subtype=subtype, filename=name)
    return msg.as_bytes()


class FakeIMAP:
    """假 IMAP：messages 为 uid(str) -> 原始邮件字节。"""

    def __init__(self, messages=None, login_error=None):
        self.messages = dict(messages or {})
        self.seen = set()
        self.deleted = set()
        self.expunged = False
        self.login_error = login_error
        self.search_criteria = []

    def login(self, user, password):
        if self.login_error:
            raise self.login_error
        return "OK", [b"logged in"]

    def select(self, folder):
        return "OK", [str(len(self.messages)).encode()]

    def uid(self, command, *args):
        command = command.lower()
        if command == "search":
            self.search_criteria.append(args)
            uids = [u for u in self.messages if u not in self.seen]
            return "OK", [" ".join(uids).encode()]
        if command == "fetch":
            uid = str(args[0])
            raw = self.messages[uid]
            return "OK", [(f"{uid} (UID {uid} BODY[] {{{len(raw)}}})".encode(), raw), b")"]
        if command == "store":
            uid, flags = str(args[0]), str(args[2])
            if r"\Seen" in flags:
                self.seen.add(uid)
            if r"\Deleted" in flags:
                self.deleted.add(uid)
            return "OK", [b"stored"]
        raise AssertionError(f"unexpected uid command {command}")

    def expunge(self):
        self.expunged = True
        for uid in list(self.deleted):
            self.messages.pop(uid, None)
        return "OK", [b"expunged"]

    def logout(self):
        return "BYE", [b"bye"]


def make_email_plugin(root: Path, fake: FakeIMAP, context=None, **overrides):
    config = {
        "source_mode": "email",
        "imap_username": RECEIVER,
        "imap_password": "test-auth-code",
        "sender_filter": SENDER,
        "poll_interval_seconds": 60,
        "batch_wait_minutes": 10,
    }
    config.update(overrides)
    plugin = main.ForumPosterPlugin(
        context or FakeContext(), config, data_dir=root / "data"
    )
    plugin._imap_factory = lambda settings: fake
    plugin.state.bound_umos.append("test:private:1")
    plugin.state.save()
    return plugin


def put(watch: Path, name: str, data: bytes = b"img") -> Path:
    path = watch / name
    path.write_bytes(data)
    return path


async def run_email_tests() -> None:
    now = datetime.now(timezone.utc)
    settings = main.Settings.from_config(
        {"imap_username": RECEIVER, "imap_password": "x", "sender_filter": SENDER}
    )
    check(settings.source_mode == "email", "默认 source_mode=email")
    check(
        settings.imap_host == "imap.qq.com"
        and settings.imap_port == 993
        and settings.imap_ssl,
        "IMAP 默认值按 QQ 邮箱（imap.qq.com:993 SSL）",
    )
    check(settings.subject_prefix == "[forum-poster]", "默认主题前缀")

    # 邮件解析与过滤（纯函数）
    parsed = main.parse_email_bytes(make_email(), uid="1")
    check(parsed.subject.startswith("[forum-poster]"), "解析主题")
    check("帖子标题一" in parsed.body, "解析纯文本正文")
    check(
        len(parsed.attachments) == 1
        and parsed.attachments[0].filename.endswith("01of02.png"),
        "解析附件",
    )
    check(main.email_filter_reason(parsed, settings, now) is None, "正常邮件通过过滤")
    other = main.parse_email_bytes(make_email(subject="普通邮件"), uid="2")
    check(
        main.email_filter_reason(other, settings, now) == "subject_mismatch",
        "主题不含前缀被过滤",
    )
    stranger = main.parse_email_bytes(
        make_email(sender="stranger@example.com"), uid="3"
    )
    check(
        main.email_filter_reason(stranger, settings, now) == "sender_mismatch",
        "发件人不匹配被过滤",
    )
    old_mail = main.parse_email_bytes(
        make_email(date=now - timedelta(hours=100)), uid="4"
    )
    check(
        main.email_filter_reason(old_mail, settings, now) == "too_old",
        "超龄邮件被过滤",
    )
    check(
        main.attachment_skip_reason(
            main.EmailAttachment("rank_poster.png", b"x"), settings
        )
        == "prefix_mismatch",
        "附件命名前缀过滤",
    )
    check(
        main.attachment_skip_reason(
            main.EmailAttachment("forum_nga_20261211_1451_01of01.txt", b"x"),
            settings,
        )
        == "not_image",
        "非图片附件过滤",
    )
    small = main.Settings.from_config({"max_attachment_mb": 1})
    check(
        main.attachment_skip_reason(
            main.EmailAttachment(
                "forum_nga_20261211_1451_01of01.png", b"x" * (1024 * 1024 + 1)
            ),
            small,
        )
        == "too_large",
        "超大小附件过滤",
    )

    # 两封邮件各带一组，凑齐一批推送；成功才标已读，正文先发
    with tempfile.TemporaryDirectory() as tmp:
        fake = FakeIMAP(
            {
                "1": make_email(message_id="<m1@example.com>"),
                "2": make_email(
                    subject="[forum-poster] nga 20261211_1451 02of02",
                    body="帖子标题二 https://example.com/2",
                    attachments=(("forum_nga_20261211_1451_02of02.jpg", b"jpg-2"),),
                    message_id="<m2@example.com>",
                ),
                "3": make_email(
                    subject="普通邮件",
                    attachments=(("forum_nga_20261211_1451_01of01.png", b"no"),),
                    message_id="<m3@example.com>",
                ),
                "4": make_email(
                    sender="stranger@example.com",
                    attachments=(("forum_xhh_20261211_1451_01of01.png", b"no"),),
                    message_id="<m4@example.com>",
                ),
            }
        )
        context = FakeContext()
        plugin = make_email_plugin(Path(tmp), fake, context)
        result = await plugin.poll_once()
        check("已推送 1 批" in result, f"邮件凑批推送：{result}")
        check(len(context.sent) == 2, "先发正文文字、再发图片")
        check("帖子标题一" in context.sent[0][1][0][1], "正文作为文字消息先发")
        check(
            [k for k, _ in context.sent[1][1]] == ["text", "image", "image"],
            "NGA 两组图同批推送（png+jpg 兼容）",
        )
        check(fake.seen == {"1", "2"}, "推送成功才标记已读，无关邮件不动")
        check(not fake.deleted and not fake.expunged, "默认不删除邮件")
        check(
            all(
                r.get("status") == "pushed"
                for r in plugin.state.email_seen.values()
                if r.get("uid") in {"1", "2"}
            ),
            "email_seen 记录已推送",
        )
        # 去重：把已推邮件改回未读再轮询，不重推，并终局标已读
        fake.seen.clear()
        result = await plugin.poll_once()
        check("没有新的" in result and len(context.sent) == 2, "Message-ID 去重不重推")
        check({"1", "2"} <= fake.seen, "已处理邮件再次出现时标已读清理")

    # 批次未凑齐：不推、不标已读；第二组到达后一起推
    with tempfile.TemporaryDirectory() as tmp:
        fake = FakeIMAP({"1": make_email(message_id="<p1@example.com>")})
        context = FakeContext()
        plugin = make_email_plugin(Path(tmp), fake, context)
        result = await plugin.poll_once()
        check("还没凑齐" in result and not context.sent, "邮件批次未凑齐先等待")
        check(not fake.seen, "等待凑批时不标记已读")
        fake.messages["2"] = make_email(
            subject="[forum-poster] nga 20261211_1451 02of02",
            attachments=(("forum_nga_20261211_1451_02of02.png", b"png-2"),),
            message_id="<p2@example.com>",
        )
        result = await plugin.poll_once()
        check("已推送 1 批" in result, "第二组到达后凑齐推送")
        check(fake.seen == {"1", "2"}, "凑齐推送后两封都标已读")

    # 推送失败：不标已读、记失败次数并退避；强制重试成功后标已读
    with tempfile.TemporaryDirectory() as tmp:
        fake = FakeIMAP(
            {
                "1": make_email(
                    subject="[forum-poster] xhh 20261211_1451 01of01",
                    attachments=(("forum_xhh_20261211_1451_01of01.png", b"xhh"),),
                    message_id="<f1@example.com>",
                )
            }
        )
        context = FakeContext()
        context.fail = True
        plugin = make_email_plugin(Path(tmp), fake, context)
        result = await plugin.poll_once()
        check("推送失败" in result and not fake.seen, "推送失败不标记已读")
        record = next(iter(plugin.state.email_seen.values()))
        check(record.get("attempts") == 1, "推送失败计数 +1")
        result = await plugin.poll_once()
        check("退避" in result and not fake.seen, "退避期内不立即重试")
        context.fail = False
        result = await plugin.poll_once(force=True)
        check("已推送 1 批" in result and fake.seen == {"1"}, "强制重试成功后标已读")

    # 超龄邮件不推、终局标已读；delete_after_push 时删除
    with tempfile.TemporaryDirectory() as tmp:
        fake = FakeIMAP(
            {
                "1": make_email(
                    date=now - timedelta(hours=100),
                    message_id="<old@example.com>",
                ),
                "2": make_email(
                    subject="[forum-poster] xhh 20261211_1451 01of01",
                    attachments=(("forum_xhh_20261211_1451_01of01.png", b"xhh"),),
                    message_id="<d1@example.com>",
                ),
            }
        )
        context = FakeContext()
        plugin = make_email_plugin(
            Path(tmp), fake, context, delete_after_push=True
        )
        result = await plugin.poll_once()
        check("已推送 1 批" in result, "超龄不推、正常邮件照推")
        check(fake.seen == {"1", "2"}, "超龄邮件终局标已读")
        check(fake.deleted == {"1", "2"} and fake.expunged, "delete_after_push 删除邮件")

    # IMAP 登录失败：记录最近错误，不崩插件
    with tempfile.TemporaryDirectory() as tmp:
        fake = FakeIMAP(login_error=RuntimeError("auth failed"))
        plugin = make_email_plugin(Path(tmp), fake)
        result = await plugin.poll_once()
        check("IMAP 拉取失败" in result, "登录失败返回错误摘要")
        check(
            "auth failed" in plugin.state.data.get("last_error", ""),
            "最近错误记录在状态里",
        )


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
            "source_mode": "folder",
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

    await run_email_tests()
    print("全部测试通过")


if __name__ == "__main__":
    asyncio.run(run())

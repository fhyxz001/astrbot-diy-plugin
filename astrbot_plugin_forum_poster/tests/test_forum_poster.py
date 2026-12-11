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
    sys.modules["astrbot.api.message_components"] = comp_mod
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
        # 第几次图片发送返回 False（0=不失败），用于逐图防重发测试。
        self.fail_image_at = 0
        self.image_attempts = 0

    async def send_message(self, umo, chain):
        if self.fail:
            return False
        if any(kind == "image" for kind, _ in chain.chain):
            self.image_attempts += 1
            if self.image_attempts == self.fail_image_at:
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

    def __init__(
        self,
        messages=None,
        login_error=None,
        subject_search_empty=False,
        reject_since=False,
    ):
        self.messages = dict(messages or {})
        self.seen = set()
        self.deleted = set()
        self.expunged = False
        self.login_error = login_error
        self.search_criteria = []
        # 模拟 QQ：SUBJECT 搜索返回 OK 但空结果（方括号匹配问题）。
        self.subject_search_empty = subject_search_empty
        # 模拟服务器拒绝 SINCE 条件，触发 UNSEEN 兜底。
        self.reject_since = reject_since
        self.full_fetches = []
        self.header_fetches = []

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
            criteria = [str(a) for a in args if a is not None]
            if self.reject_since and "SINCE" in criteria:
                return "NO", [b"SINCE not supported"]
            if self.subject_search_empty and "SUBJECT" in criteria:
                return "OK", [b""]
            uids = list(self.messages)
            if "UNSEEN" in criteria:
                uids = [u for u in uids if u not in self.seen]
            if "SUBJECT" in criteria:
                needle = criteria[criteria.index("SUBJECT") + 1].strip('"').lower()
                matched = []
                for u in uids:
                    msg = email.message_from_bytes(self.messages[u])
                    if needle in str(msg.get("Subject", "")).lower():
                        matched.append(u)
                uids = matched
            # SINCE 在假服务器里不做日期过滤（本地 Date 过滤兜底）。
            return "OK", [" ".join(uids).encode()]
        if command == "fetch":
            uid = str(args[0])
            raw = self.messages[uid]
            spec = str(args[1]) if len(args) > 1 else ""
            if "HEADER.FIELDS" in spec:
                self.header_fetches.append(uid)
                msg = email.message_from_bytes(raw)
                header = "".join(
                    f"{k}: {msg.get(k)}\r\n"
                    for k in ("Message-ID", "From", "Subject", "Date")
                    if msg.get(k)
                ).encode() + b"\r\n"
                return "OK", [
                    (f"{uid} (UID {uid} BODY[HEADER] {{{len(header)}}})".encode(), header),
                    b")",
                ]
            self.full_fetches.append(uid)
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
        check(
            len(context.sent) == 3,
            "合并文字一条 + 两张图逐条发送（共3条）",
        )
        intro = context.sent[0][1][0][1]
        check(
            intro.startswith("NGA 晴风村")
            and "热帖（共 2 张）" in intro
            and "帖子标题一" in intro
            and "帖子标题二" in intro
            and "http" not in intro,
            f"标题与清单合并一条、链接已清洗：{intro!r}",
        )
        check(
            context.sent[0][1][0][1].index("帖子标题一")
            < context.sent[0][1][0][1].index("帖子标题二"),
            "正文清单顺序与组号一致",
        )
        check(
            [k for k, _ in context.sent[1][1]] == ["image"]
            and [k for k, _ in context.sent[2][1]] == ["image"],
            "NGA 两张图逐张单独发送（png+jpg 兼容）",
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
        # 去重：已推邮件无论已读未读再被搜到，都不重推
        fake.seen.clear()
        result = await plugin.poll_once()
        check("没有新的" in result and len(context.sent) == 3, "Message-ID 去重不重推")
        check(
            all(
                "UNSEEN" not in [str(a) for a in criteria if a is not None]
                for criteria in fake.search_criteria
            ),
            "搜索不再只搜未读（无 UNSEEN 条件）",
        )
        check(
            any(
                "SUBJECT" in [str(a) for a in criteria if a is not None]
                and "SINCE" in [str(a) for a in criteria if a is not None]
                for criteria in fake.search_criteria
            ),
            "搜索条件含 SUBJECT + SINCE",
        )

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



async def run_v121_tests() -> None:
    """v1.2.1：已读邮件拉取、分段压缩、逐图防重发、正文拼接、状态。"""
    now = datetime.now(timezone.utc)

    # SINCE 日期格式：英文月、留余量
    settings = main.Settings.from_config({"max_age_hours": 72})
    since = main.imap_since_date(
        settings, datetime(2026, 12, 11, 14, 0, tzinfo=timezone.utc)
    )
    check(since == "07-Dec-2026", f"SINCE 日期格式与余量：{since}")

    # 核心修复：主人自己读过的邮件（已读）照样拉取推送；已推送不重推
    with tempfile.TemporaryDirectory() as tmp:
        fake = FakeIMAP(
            {
                "1": make_email(
                    subject="[forum-poster] nga 20261211_1436 01of02",
                    body="NGA清单一",
                    attachments=(
                        ("forum_nga_20261211_1436_01of02.png", b"png-1"),
                    ),
                    message_id="<read-1@example.com>",
                ),
                "2": make_email(
                    subject="[forum-poster] nga 20261211_1436 02of02",
                    body="NGA清单二",
                    attachments=(
                        ("forum_nga_20261211_1436_02of02.png", b"png-2"),
                    ),
                    message_id="<read-2@example.com>",
                ),
            }
        )
        fake.seen = {"1", "2"}  # 主人已在邮箱里读过
        context = FakeContext()
        plugin = make_email_plugin(Path(tmp), fake, context)
        result = await plugin.poll_once()
        check("已推送 1 批" in result, f"已读邮件照样拉取推送：{result}")
        check(
            any(
                "NGA清单一" in v and "NGA清单二" in v
                for _, chain in context.sent
                for k, v in chain
                if k == "text"
            ),
            "已读批次正文两封拼齐",
        )
        sent_count = len(context.sent)
        result = await plugin.poll_once()
        check(
            "没有新的" in result and len(context.sent) == sent_count,
            "已推送的已读邮件不重推（去重）",
        )

    # 正文拼接去重（纯函数）：乱序到达按组号排、同文不重复
    with tempfile.TemporaryDirectory() as tmp:
        state = main.StateStore(Path(tmp) / "state.json")
        main.record_email_body(state, "nga_x", 2, "清单二", "<b2>", now)
        main.record_email_body(state, "nga_x", 1, "清单一", "<b1>", now)
        main.record_email_body(state, "nga_x", 1, "清单一", "<b1>", now)
        merged = main.merged_email_body(state.email_bodies["nga_x"])
        check(
            merged == "清单一\n清单二",
            f"正文多封拼接去重且按组号排序：{merged!r}",
        )
        chunks = main.split_body_chunks("行" * 10 + "\n" + "字" * 2000)
        check(
            len(chunks) >= 2 and all(len(c) <= main.MAX_BODY_CHARS for c in chunks),
            "长正文按上限拆条",
        )

    # 逐图送达记录：第二张图失败，强制重试只补第二张
    with tempfile.TemporaryDirectory() as tmp:
        fake = FakeIMAP(
            {
                "1": make_email(
                    subject="[forum-poster] nga 20261211_1500 01of02",
                    body="清单",
                    attachments=(
                        ("forum_nga_20261211_1500_01of02.png", b"png-1"),
                    ),
                    message_id="<part-1@example.com>",
                ),
                "2": make_email(
                    subject="[forum-poster] nga 20261211_1500 02of02",
                    body="清单二",
                    attachments=(
                        ("forum_nga_20261211_1500_02of02.png", b"png-2"),
                    ),
                    message_id="<part-2@example.com>",
                ),
            }
        )
        context = FakeContext()
        context.fail_image_at = 2  # 第二张图发送返回 False
        plugin = make_email_plugin(Path(tmp), fake, context)
        result = await plugin.poll_once()
        check("推送失败" in result and not fake.seen, "第二张图失败整批不标已读")
        kinds = [k for _, chain in context.sent for k, _ in chain]
        check(
            kinds == ["text", "image"],
            f"失败前已发合并文字+第一张图：{kinds}",
        )
        result = await plugin.poll_once(force=True)
        check("已推送 1 批" in result and fake.seen == {"1", "2"}, "重试成功标已读")
        kinds = [k for _, chain in context.sent for k, _ in chain]
        check(
            kinds == ["text", "image", "image"],
            f"重试只补第二张图，合并文字/第一张不重发：{kinds}",
        )
        delivered = [
            r.get("delivered_parts") or {}
            for r in plugin.state.seen.values()
            if r.get("status") == "pushed"
        ]
        check(
            len(delivered) == 2 and all(delivered),
            "逐图送达记录已落盘（delivered_parts）",
        )

    # 图片分段/压缩（Pillow 可用时）与缺失回退
    try:
        from PIL import Image
    except Exception:
        Image = None
    if Image is not None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tall = root / "forum_xhh_20261211_1436_01of01.png"
            Image.new("RGB", (300, 9600), (200, 180, 160)).save(tall)
            parts = main.prepare_send_parts(tall, root / "segments", 1)
            check(
                len(parts) == 1 and parts[0].height == 9600,
                f"9600px 单帖图不切段（阈值12000）：{len(parts)}",
            )
            huge = root / "forum_xhh_20261211_1436_02of02.png"
            Image.new("RGB", (300, 13000), (200, 180, 160)).save(huge)
            parts = main.prepare_send_parts(huge, root / "segments", 2)
            check(len(parts) == 2, f"13000px 超高图切成2段：{len(parts)}")
            check(
                all(part.height <= 12000 for part in parts)
                and [part.height for part in parts] == [12000, 1000],
                "每段高度不超过12000px",
            )
            check(
                all(part.path.suffix == ".jpg" and part.width == 300 for part in parts),
                "段为 JPEG 且宽度不变",
            )
            with Image.open(parts[0].path) as seg:
                check(seg.size == (300, 12000), "段文件实际尺寸正确")
            check(tall.is_file(), "分段不影响原图")
            normal = root / "forum_nga_20261211_1436_01of01.png"
            Image.new("RGB", (400, 1000), (10, 20, 30)).save(normal)
            parts = main.prepare_send_parts(normal, root / "segments", 1)
            check(
                len(parts) == 1 and parts[0].path.suffix == ".jpg",
                "普通图转 JPEG 压缩单段发送",
            )

        # 超高图整批集成：合并文字+2段逐条
        with tempfile.TemporaryDirectory() as tmp:
            import io

            buffer = io.BytesIO()
            Image.new("RGB", (300, 13000), (180, 200, 220)).save(
                buffer, format="PNG"
            )
            fake = FakeIMAP(
                {
                    "1": make_email(
                        subject="[forum-poster] xhh 20261211_1436 01of01",
                        body="小黑盒清单",
                        attachments=(
                            (
                                "forum_xhh_20261211_1436_01of01.png",
                                buffer.getvalue(),
                            ),
                        ),
                        message_id="<tall@example.com>",
                    )
                }
            )
            context = FakeContext()
            plugin = make_email_plugin(Path(tmp), fake, context)
            result = await plugin.poll_once()
            kinds = [k for _, chain in context.sent for k, _ in chain]
            check(
                "已推送 1 批" in result
                and kinds == ["text", "image", "image"],
                f"超高图分2段逐条发送：{kinds}",
            )
    else:
        print("skip - Pillow 不可用，跳过分段用例")

    # Pillow 缺失回退原图，不崩
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        source = root / "forum_nga_20261211_1436_01of01.png"
        source.write_bytes(b"not-a-real-png")
        original_loader = main._load_pillow
        main._load_pillow = lambda: None
        try:
            parts = main.prepare_send_parts(source, root / "segments", 1)
        finally:
            main._load_pillow = original_loader
        check(
            len(parts) == 1 and parts[0].path == source,
            "Pillow 缺失回退原图直发",
        )
        # 图片无法解码也回退原图
        parts = main.prepare_send_parts(source, root / "segments", 1)
        check(
            len(parts) == 1 and parts[0].path == source,
            "图片无法解码回退原图直发",
        )

    # 状态命令：待推送 / 最近推送 / 退避信息
    with tempfile.TemporaryDirectory() as tmp:
        fake = FakeIMAP()
        plugin = make_email_plugin(Path(tmp), fake)
        plugin.state.data["last_pending_batches"] = 2
        plugin.state.data["last_pending"] = 3
        plugin.state.data["last_email_matched"] = 4
        plugin._record_push_result(
            ok=False,
            label="NGA 晴风村 · 12-11 14:36",
            error="图片发送失败：平台实例未找到",
        )
        plugin.state.seen["k1"] = {
            "filename": "forum_nga_20261211_1436_01of02.png",
            "status": "pending",
            "first_seen_at": now.isoformat(),
            "next_retry_at": (now + timedelta(minutes=30)).isoformat(),
        }
        plugin.state.save()

        class FakeEvent:
            unified_msg_origin = "test:private:1"

            def stop_event(self):
                pass

            def plain_result(self, text):
                return text

        texts = [item async for item in plugin.status(FakeEvent())]
        status_text = "\n".join(texts)
        check("待推送：2 批 / 3 张" in status_text, "状态含待推送批/图数")
        check(
            "最近推送" in status_text and "失败" in status_text,
            "状态含最近推送结果与失败原因",
        )
        check(
            "退避中：1 批" in status_text and "下次重试" in status_text,
            "状态含退避批次与下次重试时间",
        )
        check("上次轮询匹配邮件：4 封" in status_text, "状态文案为匹配邮件")



async def run_v122_tests() -> None:
    """v1.2.2：合并文字消息、正文清洗、一帖一图、阈值12000。"""
    # 正文清洗：旧格式（重复首行 + 计数 + 链接）只剩标题
    old_body = (
        "NGA 晴风村 · 2026-12-11 14:36 热门新帖 5 条\n"
        "谈了五年，被绿一年（回复114） https://bbs.nga.cn/read.php?tid=48082904\n"
        "认识不久的女生要礼物 什么情况？（回复83） https://bbs.nga.cn/read.php?tid=48081119\n"
        "\n"
        "女票这个搭配（认真问）像精神小妹吗（回复46） https://bbs.nga.cn/read.php?tid=48082816\n"
    )
    titles = main.clean_body_titles(old_body)
    check(
        titles
        == [
            "谈了五年，被绿一年",
            "认识不久的女生要礼物 什么情况？",
            "女票这个搭配（认真问）像精神小妹吗",
        ],
        f"旧正文清洗去首行/计数/链接、标题括号保留：{titles}",
    )
    xhh_titles = main.clean_body_titles(
        "小黑盒 情投一盒 · 2026-12-11 14:36 热门新帖 2 条\n"
        "1. 兄弟们彩礼没有底怎么办啊？（评论150） https://www.xiaoheihe.cn/app/bbs/link/199061532\n"
        "2. 自从有了女朋友（点赞17） https://www.xiaoheihe.cn/app/bbs/link/199087324"
    )
    check(
        xhh_titles == ["1. 兄弟们彩礼没有底怎么办啊？", "2. 自从有了女朋友"],
        f"小黑盒旧正文清洗保留编号顺序：{xhh_titles}",
    )
    check(main.clean_body_titles("") == [], "空正文清洗为空清单")
    merged = main.build_merged_chain("清单文字", [Path("/tmp/a.jpg"), Path("/tmp/b.jpg")])
    check(
        merged is not None
        and len(merged.chain) == 1
        and len(merged.chain[0].nodes) == 3
        and merged.chain[0].nodes[0].content[0].text == "清单文字"
        and merged.chain[0].nodes[1].content[0].file == "/tmp/a.jpg",
        "合并转发链：文字节点+图片节点装进一个 Nodes",
    )
    check(
        main.Settings.from_config({"merged_forward": True}).merged_forward is True
        and main.Settings.from_config({}).merged_forward is False,
        "merged_forward 配置默认关、可开启",
    )
    live_titles = main.clean_body_titles(
        "1. 就喜欢包臀裙\n"
        "丛雨点评：线条感拉满。\n"
        "实况图附带：OOT黑👋🏿 https://www.xiaohongshu.com/explore/abc123"
    )
    check(
        live_titles[-1]
        == "实况图附带：OOT黑👋🏿 https://www.xiaohongshu.com/explore/abc123",
        f"实况图附带行保留链接：{live_titles}",
    )
    check(
        main.MAX_SEGMENT_HEIGHT == 12000, "分段阈值放宽到12000px"
    )

    # 合并文字：标题行 + 缺张提示 + 标题清单；无正文只有标题行
    batch = main.Batch(
        key="nga_20261211_1436",
        label="NGA 晴风村 · 12-11 14:36",
        total=5,
        items={1: object(), 2: object(), 4: object(), 5: object()},
    )
    intro = main.build_intro_text(batch, old_body)
    lines = intro.splitlines()
    check(
        lines[0] == "NGA 晴风村 · 12-11 14:36 热帖（共 5 张）",
        f"合并文字标题行：{lines[0]}",
    )
    check(
        lines[1] == "⚠️ 第 3 张还没到，先推已有的。",
        f"缺张提示在标题行下：{lines[1]}",
    )
    check(
        lines[2:] == titles and "http" not in intro and "回复" not in intro,
        "合并文字只列标题",
    )
    single = main.Batch(
        key="xhh_20261211_1436",
        label="小黑盒情投一盒 · 12-11 14:36",
        total=1,
        items={1: object()},
    )
    check(
        main.build_intro_text(single, "")
        == "小黑盒情投一盒 · 12-11 14:36 热帖",
        "无正文时只发标题行",
    )

    # 一帖一图集成：5个附件一封邮件，正文只列标题，1条文字+5张图
    with tempfile.TemporaryDirectory() as tmp:
        attachments = tuple(
            (f"forum_nga_20261211_1451_{i:02d}of05.png", f"png-{i}".encode())
            for i in range(1, 6)
        )
        fake = FakeIMAP(
            {
                "1": make_email(
                    subject="[forum-poster] nga 20261211_1451 01of05",
                    body=old_body,
                    attachments=attachments,
                    message_id="<v122@example.com>",
                )
            }
        )
        context = FakeContext()
        plugin = make_email_plugin(Path(tmp), fake, context)
        result = await plugin.poll_once()
        kinds = [k for _, chain in context.sent for k, _ in chain]
        check(
            "已推送 1 批" in result
            and kinds == ["text"] + ["image"] * 5,
            f"一帖一图：合并文字1条+图片5条：{kinds}",
        )
        intro_sent = context.sent[0][1][0][1]
        check(
            "共 5 张" in intro_sent
            and "谈了五年，被绿一年" in intro_sent
            and "http" not in intro_sent
            and "回复114" not in intro_sent
            and intro_sent.count("热门新帖") == 0,
            f"集成推送文字只展示标题：{intro_sent!r}",
        )


async def run_search_fallback_tests() -> None:
    """搜索兜底：SUBJECT 空结果→SINCE；SINCE 被拒→UNSEEN；本地过滤。"""
    # SUBJECT 返回 OK 但 0 封时自动 SINCE 兜底，成功拉到已读邮件；
    # SINCE 宽搜索下非论坛邮件被本地过滤：不下载全文、不标已读/删除。
    with tempfile.TemporaryDirectory() as tmp:
        fake = FakeIMAP(
            {
                "1": make_email(
                    subject="[forum-poster] nga 20261211_1436 01of01",
                    body="NGA清单",
                    attachments=(
                        ("forum_nga_20261211_1436_01of01.png", b"png-1"),
                    ),
                    message_id="<fb-1@example.com>",
                ),
                "2": make_email(
                    subject="普通邮件不要动",
                    body="无关",
                    attachments=(("photo.png", b"no"),),
                    message_id="<fb-2@example.com>",
                ),
                "3": make_email(
                    subject="[forum-poster] nga 20261211_1436 01of01",
                    sender="stranger@example.com",
                    body="冒充",
                    attachments=(
                        ("forum_nga_20261211_1436_01of01.png", b"evil"),
                    ),
                    message_id="<fb-3@example.com>",
                ),
            },
            subject_search_empty=True,
        )
        fake.seen = {"1"}  # 主人已读过论坛邮件，兜底也要拉到
        context = FakeContext()
        plugin = make_email_plugin(Path(tmp), fake, context)
        result = await plugin.poll_once()
        check("已推送 1 批" in result, f"SUBJECT 空结果 SINCE 兜底推送已读邮件：{result}")
        criteria_list = [
            [str(a) for a in c if a is not None] for c in fake.search_criteria
        ]
        check(
            any("SUBJECT" in c and "SINCE" in c for c in criteria_list)
            and any(c[0] == "SINCE" for c in criteria_list if c),
            "先 SUBJECT+SINCE、空结果后只 SINCE 兜底",
        )
        check(
            "2" not in fake.full_fetches and "3" not in fake.full_fetches,
            "SINCE 兜底时非论坛/冒充邮件只查邮件头不下载全文",
        )
        check(
            "2" not in fake.seen
            and "3" not in fake.seen
            and not fake.deleted,
            "本地过滤掉的邮件不动（不标已读不删除）",
        )
        summary = plugin.state.data.get("last_search_summary", "")
        check(
            "SUBJECT+SINCE 命中0封" in summary and "SINCE 命中3封" in summary,
            f"搜索诊断摘要记录命中数：{summary}",
        )

        class FakeEvent:
            unified_msg_origin = "test:private:1"

            def stop_event(self):
                pass

            def plain_result(self, text):
                return text

        texts = [item async for item in plugin.status(FakeEvent())]
        status_text = "\n".join(texts)
        check(
            "上次搜索方式/命中数：SUBJECT+SINCE 命中0封 → SINCE 命中3封"
            in status_text,
            "状态命令展示上次搜索方式/命中数",
        )

    # SINCE 也被拒绝时退回 UNSEEN 本地过滤（未读论坛邮件照样推）
    with tempfile.TemporaryDirectory() as tmp:
        fake = FakeIMAP(
            {
                "1": make_email(
                    subject="[forum-poster] xhh 20261211_1436 01of01",
                    attachments=(
                        ("forum_xhh_20261211_1436_01of01.png", b"xhh"),
                    ),
                    message_id="<fb-u1@example.com>",
                ),
                "2": make_email(
                    subject="普通未读邮件",
                    attachments=(("photo.png", b"no"),),
                    message_id="<fb-u2@example.com>",
                ),
            },
            reject_since=True,
        )
        context = FakeContext()
        plugin = make_email_plugin(Path(tmp), fake, context)
        result = await plugin.poll_once()
        check("已推送 1 批" in result, f"SINCE 被拒退回 UNSEEN 推送：{result}")
        summary = plugin.state.data.get("last_search_summary", "")
        check(
            "SINCE 被拒绝" in summary and "UNSEEN 命中2封" in summary,
            f"UNSEEN 兜底诊断摘要：{summary}",
        )
        check(
            "2" not in fake.full_fetches and "2" not in fake.seen,
            "UNSEEN 兜底时非论坛邮件本地过滤不动",
        )



async def run_v140_tests() -> None:
    """v1.4.0 图床链接模式：配置解析、直链提取、清单拼装、上传失败不发。"""
    # Settings 解析新配置
    default = main.Settings.from_config({})
    check(
        default.push_mode == "image"
        and default.image_host_expires_hours == 72
        and default.image_host_privacy == "public"
        and not default.image_host_configured,
        "push_mode 默认 image、expires_hours 默认72、图床默认未配置",
    )
    link_settings = main.Settings.from_config(
        {
            "push_mode": "link",
            "image_host_base_url": "http://host.example:17777/",
            "image_host_token": "tok",
        }
    )
    check(
        link_settings.is_link_mode
        and link_settings.image_host_base_url == "http://host.example:17777"
        and link_settings.image_host_configured,
        "push_mode=link + Token 时图床视为已配置、地址去尾斜杠",
    )
    check(
        main.Settings.from_config({"push_mode": "bogus"}).push_mode == "image",
        "push_mode 非法值回退 image",
    )

    # 直链提取：多种字段，只认直链，页面链接不冒充
    check(
        main.extract_direct_url(
            {"links": {"direct": "http://h.example/i/a.jpg", "page": "http://h.example/image/1"}}
        )
        == "http://h.example/i/a.jpg",
        "优先 links.direct 直链",
    )
    check(
        main.extract_direct_url({"data": {"links": {"direct": "http://h.example/x.png"}}})
        == "http://h.example/x.png",
        "data.links.direct 直链",
    )
    check(
        main.extract_direct_url({"direct_url": "http://h.example/y.webp"})
        == "http://h.example/y.webp",
        "direct_url 直链",
    )
    check(
        main.extract_direct_url({"url": "http://h.example/z.jpg?sig=1"})
        == "http://h.example/z.jpg?sig=1",
        "url 带图片扩展名视为直链",
    )
    check(
        main.extract_direct_url({"url": "http://h.example/image/123"}) == ""
        and main.extract_direct_url({"data": {"url": "http://h.example/i/abc"}}) == ""
        and main.extract_direct_url({"links": {"page": "http://h.example/p/1"}}) == ""
        and main.extract_direct_url(None) == "",
        "页面链接不冒充直链、无直链返回空",
    )

    # 真实 RangPic 响应结构（v1.4.1 修复）：results[].image.links，
    # bbcode 为相对路径直链，须用 base_url 拼成完整直链
    real_payload = {
        "results": [
            {
                "image": {
                    "album_id": None,
                    "content_type": "image/jpeg",
                    "expires_at": "2026-12-14T13:06:01Z",
                    "ext": "jpg",
                    "filename": "forum_nga_20261211_2102_01of01.jpg",
                    "height": 1114,
                    "id": "0fca1a39-0000-4000-8000-000000000000",
                    "links": {"bbcode": "[img]/i/0fca1a39.jpg[/img]"},
                }
            }
        ]
    }
    check(
        main.extract_direct_url(real_payload, "http://host.example:17777")
        == "http://host.example:17777/i/0fca1a39.jpg",
        "真实结构 results[].image.links.bbcode 相对路径拼完整直链",
    )
    check(
        main.extract_direct_url(
            {"results": [{"image": {"links": {"direct": "http://cdn.example/i/x.jpg"}}}]},
            "http://host.example:17777",
        )
        == "http://cdn.example/i/x.jpg"
        and main.extract_direct_url(
            {"results": [{"image": {"links": {"direct": "/i/y.jpg"}}}]},
            "http://host.example:17777",
        )
        == "http://host.example:17777/i/y.jpg"
        and main.extract_direct_url(
            {"results": [{"links": {"direct": "/i/z.png"}}]},
            "http://host.example:17777/",
        )
        == "http://host.example:17777/i/z.png"
        and main.extract_direct_url(
            {"data": {"results": [{"image": {"links": {"direct": "/i/w.webp"}}}]}},
            "http://host.example:17777",
        )
        == "http://host.example:17777/i/w.webp",
        "results[].image.links.direct 绝对/相对及其变体嵌套",
    )
    check(
        main.extract_direct_url(
            {"image": {"links": {"markdown": "![x](/i/m.jpg)"}}},
            "http://host.example:17777",
        )
        == "http://host.example:17777/i/m.jpg"
        and main.extract_direct_url(
            {"image": {"links": {"html": '<img src="/i/h.jpg">'}}},
            "http://host.example:17777",
        )
        == "http://host.example:17777/i/h.jpg"
        and main.extract_direct_url(
            {"image": {"links": {"bbcode": "[img]/image/123[/img]"}}},
            "http://host.example:17777",
        )
        == "",
        "links.markdown/html 提取直链、bbcode 页面链接不冒充",
    )

    # RangPicClient 真实请求体：multipart 带 expires_hours=72 与 Bearer
    with tempfile.TemporaryDirectory() as tmp:
        img = Path(tmp) / "forum_nga_20261211_1951_01of01.jpg"
        img.write_bytes(b"jpg-bytes")
        client = main.RangPicClient(link_settings)
        captured = {}

        class FakeResponse:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return b'{"links": {"direct": "http://host.example/a.jpg"}}'

        class FakeOpener:
            def open(self, request, timeout=None):
                captured["url"] = request.full_url
                captured["data"] = request.data
                captured["auth"] = request.headers.get("Authorization")
                return FakeResponse()

        client._opener = FakeOpener()
        check(
            client.upload(img) == "http://host.example/a.jpg"
            and captured["url"].endswith("/api/upload")
            and b'name="expires_hours"' in captured["data"]
            and b"\r\n72\r\n" in captured["data"]
            and b'name="privacy"' in captured["data"]
            and captured["auth"] == "Bearer tok",
            "上传请求带 expires_hours=72、privacy 与 Bearer Token",
        )

    # 清单拼装：标题+点评+链接顺序，实况图行保留
    batch = main.Batch(
        key="xhs_20261211_1951",
        label="小红书 · 12-11 19:51",
        total=2,
        items={1: object(), 2: object()},
    )
    text = main.build_link_text(
        batch,
        "1. 标题一\n丛雨点评：点评一。\n2. 标题二\n丛雨点评：点评二。\n"
        "实况图附带：实况标题 https://www.xiaohongshu.com/explore/abc",
        {1: "http://h.example/1.jpg", 2: "http://h.example/2.jpg"},
    )
    check(
        text.splitlines()
        == [
            "小红书 · 12-11 19:51 热帖（共 2 张）",
            "1. 标题一",
            "丛雨点评：点评一。",
            "http://h.example/1.jpg",
            "2. 标题二",
            "丛雨点评：点评二。",
            "http://h.example/2.jpg",
            "实况图附带：实况标题 https://www.xiaohongshu.com/explore/abc",
        ],
        f"link 清单标题+点评+直链顺序、实况图行保留：{text!r}",
    )
    unnumbered = main.build_link_text(
        batch, "标题甲\n标题乙", {1: "http://h.example/1.jpg", 2: "http://h.example/2.jpg"}
    )
    check(
        unnumbered.splitlines()[1:]
        == ["标题甲", "http://h.example/1.jpg", "标题乙", "http://h.example/2.jpg"],
        "无编号标题按顺序配直链",
    )

    # link 模式集成：只发文字清单不发图；上传带 expires_hours=72
    with tempfile.TemporaryDirectory() as tmp:
        fake = FakeIMAP(
            {
                "1": make_email(
                    subject="[forum-poster] xhs 20261211_1951 01of02",
                    body="1. 标题一\n丛雨点评：点评一。\n2. 标题二\n丛雨点评：点评二。",
                    attachments=(
                        ("forum_xhs_20261211_1951_01of02.jpg", b"jpg-1"),
                        ("forum_xhs_20261211_1951_02of02.jpg", b"jpg-2"),
                    ),
                    message_id="<v140@example.com>",
                )
            }
        )
        context = FakeContext()
        plugin = make_email_plugin(
            Path(tmp),
            fake,
            context,
            push_mode="link",
            image_host_base_url="http://host.example:17777",
            image_host_token="tok",
        )
        uploads = []

        def fake_upload(settings, path):
            uploads.append((settings.image_host_expires_hours, path.name))
            return f"http://host.example/{path.name}"

        plugin._image_host_uploader = fake_upload
        result = await plugin.poll_once()
        kinds = [k for _, chain in context.sent for k, _ in chain]
        sent_text = context.sent[0][1][0][1] if context.sent else ""
        check(
            "已推送 1 批" in result and kinds == ["text"],
            f"link 模式只发一条文字清单、不发图：{kinds}",
        )
        check(
            "http://host.example/forum_xhs_20261211_1951_01of02.jpg" in sent_text
            and "丛雨点评：点评一。" in sent_text,
            "link 清单含直链与点评",
        )
        check(
            uploads
            == [
                (72, "forum_xhs_20261211_1951_01of02.jpg"),
                (72, "forum_xhs_20261211_1951_02of02.jpg"),
            ],
            f"上传带 expires_hours=72：{uploads}",
        )
        check(
            all(
                r.get("image_host_url")
                for r in plugin.state.seen.values()
                if r.get("status") == "pushed"
            ),
            "直链记入 state 防重复上传",
        )

    # 上传失败：不发清单、邮件不标已读
    with tempfile.TemporaryDirectory() as tmp:
        fake = FakeIMAP(
            {
                "1": make_email(
                    subject="[forum-poster] nga 20261211_1951 01of01",
                    body="1. 标题一",
                    attachments=(("forum_nga_20261211_1951_01of01.jpg", b"jpg-1"),),
                    message_id="<v140-fail@example.com>",
                )
            }
        )
        context = FakeContext()
        plugin = make_email_plugin(
            Path(tmp),
            fake,
            context,
            push_mode="link",
            image_host_base_url="http://host.example:17777",
            image_host_token="tok",
        )

        def failing_upload(settings, path):
            raise main.ImageHostError("图床上传响应里没有直链")

        plugin._image_host_uploader = failing_upload
        result = await plugin.poll_once()
        check(
            not context.sent and "1" not in fake.seen,
            f"上传失败不发清单、邮件不标已读：{result}",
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
        check(
            len(context.sent) == 5,
            "两批共5条消息（NGA标题+2图、小黑盒标题+1图，逐条发送）",
        )
        image_names = [
            Path(v).name
            for _, chain in context.sent
            for kind, v in chain
            if kind == "image"
        ]
        check(
            len(image_names) == 3
            and sum("nga" in n for n in image_names) == 2
            and sum("xhh" in n for n in image_names) == 1,
            "NGA 两张图与小黑盒一张图逐张发送",
        )
        check(
            all(len(chain) == 1 for _, chain in context.sent),
            "每条消息只含标题或一张图，不再整批塞一条",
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
        check("没有新的" in result and len(context.sent) == 5, "重复扫描不重推")
        again = put(watch, "forum_xhh_20261211_1351_01of01.jpg", b"xhh-1")
        # 还原成与已推送记录相同的修改时间，模拟同一文件被重新放回。
        record = next(
            r
            for r in plugin.state.seen.values()
            if r.get("filename") == again.name and r.get("status") == "pushed"
        )
        os.utime(again, (record["mtime"], record["mtime"]))
        result = await plugin.poll_once()
        check("没有新的" in result and len(context.sent) == 5, "同一文件放回不重推")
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
        check("还没凑齐" in result and len(context.sent) == 5, "未凑齐批次先等待")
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
        check(
            any("还没到" in v for _, chain in context.sent for k, v in chain if k == "text"),
            "标题注明缺哪张",
        )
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
    await run_v121_tests()
    await run_v122_tests()
    await run_search_fallback_tests()
    await run_v140_tests()
    print("全部测试通过")


if __name__ == "__main__":
    asyncio.run(run())

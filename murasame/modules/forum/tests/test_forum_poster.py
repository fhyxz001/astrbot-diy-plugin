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


def put(watch: Path, name: str, data: bytes = b"img") -> Path:
    path = watch / name
    path.write_bytes(data)
    return path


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
    url_titles = main.clean_body_titles(
        "1. 一个普通男生从毕业到当下，可能有点长\n"
        "https://www.xiaoheihe.cn/app/bbs/link/199462524\n"
        "2. 鼓起勇气和暗恋的好朋友表白了\n"
        "https://www.xiaoheihe.cn/app/bbs/link/199472732"
    )
    check(
        url_titles == [
            "1. 一个普通男生从毕业到当下，可能有点长",
            "https://www.xiaoheihe.cn/app/bbs/link/199462524",
            "2. 鼓起勇气和暗恋的好朋友表白了",
            "https://www.xiaoheihe.cn/app/bbs/link/199472732",
        ],
        f"独立行原帖链接保留：{url_titles}",
    )
    merged = main.build_merged_chain("清单文字", [Path("/tmp/a.jpg"), Path("/tmp/b.jpg")])
    check(
        merged is not None
        and len(merged.chain) == 1
        and len(merged.chain[0].nodes) == 3
        and merged.chain[0].nodes[0].content[0].text == "清单文字"
        and merged.chain[0].nodes[1].content[0].file == str(Path("/tmp/a.jpg")),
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
        lines[0] == "NGA 晴风村 · 12-11 14:36 热帖（共 5 条）",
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
        label="小黑盒 情投一盒 · 12-11 14:36",
        total=1,
        items={1: object()},
    )
    check(
        main.build_intro_text(single, "")
        == "小黑盒 情投一盒 · 12-11 14:36 热帖",
        "无正文时只发标题行",
    )

async def run_v140_tests() -> None:
    """v1.4.0 图床链接模式：配置解析、直链提取、清单拼装、上传失败不发。"""
    # Settings 解析新配置
    default = main.Settings.from_config({})
    check(
        default.push_mode == "image"
        and default.image_host_expires_hours == 72
        and default.image_host_privacy == "public"
        and not default.image_host_configured
        and default.image_host_label == "自建RangPic图床"
        and not default.configured,
        "push_mode 默认 image、自建图床默认未配置、expires_hours 默认72、watch_dir 未填视为未配置",
    )
    # 旧配置残留字段直接忽略，不报错
    legacy = main.Settings.from_config(
        {
            "source_mode": "email",
            "imap_host": "imap.qq.com",
            "imap_username": "a@example.com",
            "imap_password": "x",
            "sender_filter": "b@example.com",
            "subject_prefix": "[forum-poster]",
            "mark_seen_after_push": True,
            "delete_after_push": False,
            "download_dir": "/tmp/inbox",
            "max_attachment_mb": 20,
            "image_host_provider": "pixhost",
            "watch_dir": "/tmp/photos",
        }
    )
    check(
        legacy.configured and legacy.watch_dir == "/tmp/photos",
        "旧配置残留字段忽略、watch_dir 正常解析",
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
            headers = {}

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

    # 瞬时失败（连接被重置）单张自动重试，成功后不整批退避
    with tempfile.TemporaryDirectory() as tmp:
        img = Path(tmp) / "forum_xhs_20261212_0851_02of06.jpg"
        img.write_bytes(b"jpg-bytes")
        client = main.ImageHostClient(link_settings)
        client._RETRY_DELAYS = (0, 0)
        attempts = {"n": 0}

        class FakeResponse:
            headers = {}

            def __init__(self, body):
                self._body = body

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return self._body

        class FlakyOpener:
            def open(self, request, timeout=None):
                attempts["n"] += 1
                if attempts["n"] == 1:
                    raise ConnectionResetError(104, "Connection reset by peer")
                return FakeResponse(
                    b'{"links": {"direct": "http://host.example/abc.jpg"}}'
                )

        client._opener = FlakyOpener()
        check(
            client.upload(img) == "http://host.example/abc.jpg"
            and attempts["n"] == 2,
            "连接被重置后单张自动重试成功（自建 RangPic）",
        )

    # 图床明确拒绝（审核/超限）不重试、带原话抛错
    with tempfile.TemporaryDirectory() as tmp:
        img = Path(tmp) / "forum_xhs_20261212_0851_02of06.jpg"
        img.write_bytes(b"jpg-bytes")
        client = main.ImageHostClient(link_settings)
        client._RETRY_DELAYS = (0, 0)
        attempts = {"n": 0}

        class RejectOpener:
            def open(self, request, timeout=None):
                attempts["n"] += 1
                return FakeResponse(
                    '{"status": false, "message": "图片涉嫌违规，禁止上传"}'.encode()
                )

        client._opener = RejectOpener()
        try:
            client.upload(img)
            rejected = ""
        except main.ImageHostError as exc:
            rejected = str(exc)
        check(
            "图片涉嫌违规" in rejected and attempts["n"] == 1,
            f"图床审核拒绝不重试且透传原因：{rejected}",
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

    # link 模式集成（文件夹）：只发文字清单不发图；上传带 expires_hours=72
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        watch = root / "photos"
        watch.mkdir()
        config = {
            "watch_dir": str(watch),
            "poll_interval_seconds": 60,
            "batch_wait_minutes": 10,
            "push_mode": "link",
            "image_host_base_url": "http://host.example:17777",
            "image_host_token": "tok",
        }
        context = FakeContext()
        plugin = main.ForumPosterPlugin(context, dict(config), data_dir=root / "data")
        await plugin.poll_once()  # 建基线
        plugin.state.bound_umos.append("test:private:1")
        plugin.state.save()
        put(
            watch,
            "20261211_195501_111_forum_xhs_20261211_1951_01of02.jpg",
            make_jpeg_with_text("标题一\n黑丝 JK 长发"),
        )
        put(
            watch,
            "20261211_195501_112_forum_xhs_20261211_1951_02of02.jpg",
            make_jpeg_with_text("标题二\n白丝 双马尾"),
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
            "http://host.example/" in sent_text
            and "01of02.jpg" in sent_text
            and "黑丝 JK 长发" in sent_text,
            "link 清单含直链与 tag",
        )
        check(
            uploads
            == [
                (72, "20261211_195501_111_forum_xhs_20261211_1951_01of02.jpg"),
                (72, "20261211_195501_112_forum_xhs_20261211_1951_02of02.jpg"),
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

    # link 模式未配置自建图床：上传报错、不发清单
    with tempfile.TemporaryDirectory() as tmp:
        img = Path(tmp) / "forum_nga_20261211_1951_01of01.jpg"
        img.write_bytes(b"jpg-bytes")
        client = main.ImageHostClient(
            main.Settings.from_config({"push_mode": "link"})
        )
        try:
            client.upload(img)
            unconfigured = ""
        except main.ImageHostError as exc:
            unconfigured = str(exc)
        check(
            "自建图床未配置" in unconfigured
            and "image_host_base_url" in unconfigured,
            f"link 模式未配置图床报错文案：{unconfigured}",
        )

    # 上传失败：不发清单、文件留在监听目录、退避后可重试
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        watch = root / "photos"
        watch.mkdir()
        config = {
            "watch_dir": str(watch),
            "poll_interval_seconds": 60,
            "batch_wait_minutes": 10,
            "push_mode": "link",
            "image_host_base_url": "http://host.example:17777",
            "image_host_token": "tok",
        }
        context = FakeContext()
        plugin = main.ForumPosterPlugin(context, dict(config), data_dir=root / "data")
        await plugin.poll_once()  # 建基线
        plugin.state.bound_umos.append("test:private:1")
        plugin.state.save()
        kept = put(
            watch,
            "20261211_195501_111_forum_nga_20261211_1951_01of01.jpg",
            make_jpeg_with_text("标题一"),
        )

        def failing_upload(settings, path):
            raise main.ImageHostError("图床上传响应里没有直链")

        plugin._image_host_uploader = failing_upload
        result = await plugin.poll_once()
        check(
            not context.sent and kept.is_file(),
            f"上传失败不发清单、文件保留待重试：{result}",
        )
        result = await plugin.poll_once()
        check("退避" in result, f"推送失败后退避等待：{result}")

def make_jpeg_with_text(text: str) -> bytes:
    """构造带 FORUM-POSTER-TEXT COM 段的最小 JPEG 字节（头部即可）。"""
    payload = b"FORUM-POSTER-TEXT\n" + text.encode("utf-8")
    segment = b"\xff\xfe" + (len(payload) + 2).to_bytes(2, "big") + payload
    return b"\xff\xd8" + segment + b"\xff\xda" + b"\x00" * 16


async def run_v170_tests() -> None:
    """v1.7.0 上传接口链路：时间戳前缀命名、COM 清单、文件夹模式带标题。"""
    # 带时间戳前缀的保存名解析与原名批次一致
    prefixed = main.parse_filename(
        "20261212_111459_631_forum_xhs_20261212_1251_01of05.jpg", "forum_"
    )
    plain = main.parse_filename("forum_xhs_20261212_1251_01of05.jpg", "forum_")
    check(
        prefixed is not None
        and plain is not None
        and prefixed.batch_key == plain.batch_key == "xhs_20261212_1251"
        and prefixed.source == "xhs"
        and prefixed.index == 1
        and prefixed.total == 5,
        "带时间戳前缀保存名解析出来源/批次/序号/总数",
    )
    check(
        main.parse_filename(
            "20261212_111459_631_rank_day_p1.jpg", "forum_"
        )
        is None,
        "带前缀但非约定名的图不解析",
    )

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        watch = root / "photos"
        watch.mkdir()
        settings = main.Settings.from_config(
            {"watch_dir": str(watch)}
        )
        put(
            watch,
            "20261212_125501_123_forum_xhs_20261212_1251_01of02.jpg",
            make_jpeg_with_text(
                "标题一\n黑丝 JK 长发\n实况图附带：某实况 https://example.com/x"
            ),
        )
        put(
            watch,
            "20261212_125501_124_forum_xhs_20261212_1251_02of02.jpg",
            make_jpeg_with_text("2. 标题二\n白丝 双马尾"),
        )
        put(watch, "20261212_125501_125_other.jpg", b"other")
        files = main.scan_watch_dir(settings)
        check(
            len(files) == 2,
            "文件夹扫描收带时间戳前缀的约定图、忽略无关图",
        )

        # COM 提取：中文标题/tag/附带行原样读回；无 COM 返回空串
        first = next(f for f in files if "01of02" in f.name)
        check(
            main.extract_image_text(first.path)
            == "标题一\n黑丝 JK 长发\n实况图附带：某实况 https://example.com/x",
            "COM 清单提取中文标题/tag/附带行",
        )
        no_com = put(watch, "forum_xhs_20261212_1300_01of01.jpg", b"\xff\xd8\xff\xda")
        check(main.extract_image_text(no_com) == "", "无 COM 清单返回空串")
        check(
            main.extract_image_text(watch / "不存在.jpg") == "",
            "文件不存在时 COM 提取返回空串不抛错",
        )

        # batch_body 组装：编号不重复、tag 跟随、附带行置末尾
        batch = main.Batch(
            key="xhs_20261212_1251",
            label="小红书 · 12-12 12:51",
            total=2,
            items={1: files[0], 2: files[1]}
            if "01of02" in files[0].name
            else {1: files[1], 2: files[0]},
        )
        body = main.batch_body_from_images(batch)
        check(
            body
            == "1. 标题一\n黑丝 JK 长发\n2. 标题二\n白丝 双马尾\n"
            "实况图附带：某实况 https://example.com/x",
            f"batch_body 组装标题/tag 且附带行置末尾：{body!r}",
        )

    # 文件夹模式推送带标题/tag（图片模式）
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        watch = root / "photos"
        watch.mkdir()
        config = {
            "watch_dir": str(watch),
            "poll_interval_seconds": 60,
            "batch_wait_minutes": 10,
        }
        context = FakeContext()
        plugin = main.ForumPosterPlugin(context, dict(config), data_dir=root / "data")
        result = await plugin.poll_once()
        check("基线" in result, "文件夹模式首次扫描建基线")
        plugin.state.bound_umos.append("test:private:1")
        plugin.state.save()
        put(
            watch,
            "20261212_125501_123_forum_nga_20261212_1251_01of02.jpg",
            make_jpeg_with_text("帖子标题一"),
        )
        put(
            watch,
            "20261212_125501_124_forum_nga_20261212_1251_02of02.jpg",
            make_jpeg_with_text("帖子标题二"),
        )
        result = await plugin.poll_once()
        texts = [
            v for _, chain in context.sent for kind, v in chain if kind == "text"
        ]
        images = [
            v for _, chain in context.sent for kind, v in chain if kind == "image"
        ]
        check(
            "已推送 1 批" in result
            and any("1. 帖子标题一" in t and "2. 帖子标题二" in t for t in texts)
            and len(images) == 2,
            f"文件夹模式推送带 COM 标题清单：{result} / {texts}",
        )



async def run_v180_tests() -> None:
    """v1.8.0 减法：旧 state 残留数据忽略、状态命令文案。"""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        watch = root / "photos"
        watch.mkdir()
        data_dir = root / "data"
        data_dir.mkdir(parents=True)
        (data_dir / "state.json").write_text(
            "{"
            '"version": 2, "baseline_done": true, "baseline_dir": "'
            + watch.as_posix()
            + '", "bound_umos": ["test:private:1"], "seen": {},'
            ' "email_seen": {"a": {"status": "pending"}},'
            ' "email_bodies": {"b": {"text": "x"}},'
            ' "email_settled_ids": {"c": {}},'
            ' "last_email_matched": 3, "last_search_summary": "x"'
            "}",
            encoding="utf-8",
        )
        plugin = main.ForumPosterPlugin(
            FakeContext(),
            {"watch_dir": str(watch), "push_mode": "link"},
            data_dir=data_dir,
        )
        check(
            plugin.state.bound_umos == ["test:private:1"]
            and plugin.state.data.get("baseline_done"),
            "旧 state 残留数据忽略、绑定与基线保留",
        )
        plugin.state.save()
        saved = (data_dir / "state.json").read_text(encoding="utf-8")
        check(
            "email_" not in saved and "last_search" not in saved,
            "保存后旧 state 残留字段清掉",
        )

        class FakeEvent:
            unified_msg_origin = "test:private:1"

            def stop_event(self):
                pass

            def plain_result(self, text):
                return text

        lines = []
        async for out in plugin.status(FakeEvent()):
            lines.append(out)
        status_text = "\n".join(lines)
        check(
            "监听目录" in status_text
            and "推送模式：图床链接（自建RangPic图床·未配置）" in status_text,
            f"状态命令显示监听目录与自建图床模式：{status_text!r}",
        )



async def run_v190_tests() -> None:
    """v1.9.0 纯文字清单：txt 解析、拼装格式、防重/归档/失败不归档。"""
    parsed = main.parse_text_filename(
        "20261215_130358_193_forum_xhh_20261215_1151.txt", "forum_"
    )
    plain = main.parse_text_filename("forum_xhh_20261215_1151.txt", "forum_")
    check(
        parsed is not None
        and plain is not None
        and parsed.batch_key == plain.batch_key == "xhh_20261215_1151"
        and parsed.batch_label == "小黑盒 情投一盒 · 12-15 11:51",
        "txt 清单名解析（含时间戳前缀）出来源/批次/标签",
    )
    check(
        main.parse_text_filename("forum_xhh_20261215_1151_01of03.jpg", "forum_")
        is None
        and main.parse_text_filename("notes.txt", "forum_") is None,
        "非清单 txt/图片名不按纯文字清单解析",
    )
    body = (
        "1. 一个普通男生从毕业到当下，可能有点长\n"
        "https://www.xiaoheihe.cn/app/bbs/link/199462524\n"
        "2. 暗恋是一个人的兵荒马乱，还好结果是你和我。\n"
        "https://www.xiaoheihe.cn/app/bbs/link/199473611\n"
        "3. 鼓起勇气和暗恋的好朋友表白了\n"
        "https://www.xiaoheihe.cn/app/bbs/link/199472732\n"
    )
    card = main.build_text_list_text(parsed, body)
    check(
        card.startswith("🎮 小黑盒 情投一盒 · 12-15 11:51 · 3条\n━━━━━━━━\n1️⃣ ")
        and "🔗 https://www.xiaoheihe.cn/app/bbs/link/199462524\n\n2️⃣ " in card,
        f"纯文字清单卡片版拼装：{card!r}",
    )

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        watch = root / "photos"
        watch.mkdir()
        config = {"watch_dir": str(watch), "poll_interval_seconds": 60}
        context = FakeContext()
        plugin = main.ForumPosterPlugin(context, dict(config), data_dir=root / "data")
        # 基线时已有的 txt 不推
        baseline_txt = put(
            watch, "forum_nga_20261215_1051.txt", "1. 旧帖\nhttps://example.com/1\n".encode()
        )
        result = await plugin.poll_once()
        check("基线" in result and not context.sent, "基线已有 txt 不推送")
        plugin.state.bound_umos.append("test:private:1")
        plugin.state.save()
        result = await plugin.poll_once()
        check(not context.sent and baseline_txt.is_file(), "基线 txt 之后也不补推")

        # 新 txt（带时间戳前缀）推送纯文字并归档
        txt = put(
            watch,
            "20261215_130358_193_forum_xhh_20261215_1151.txt",
            body.encode(),
        )
        result = await plugin.poll_once()
        texts = [v for _, chain in context.sent for k, v in chain if k == "text"]
        check(
            "已推送 1 批" in result
            and texts
            and texts[0].startswith("🎮 小黑盒 情投一盒 · 12-15 11:51 · 3条")
            and "https://www.xiaoheihe.cn/app/bbs/link/199462524" in texts[0],
            f"txt 清单推送纯文字带链接：{result} / {texts}",
        )
        check(not txt.exists(), "txt 推送后删除")
        archived = list((watch / "archive").rglob("*.txt"))
        check(len(archived) == 0, "txt 推送后直接删除不归档")

        # 重复扫描/同清单再上传（新时间戳前缀）不重推
        result = await plugin.poll_once()
        check("没有新的" in result and len(context.sent) == 1, "txt 重复扫描不重推")
        again = put(
            watch,
            "20261215_140000_999_forum_xhh_20261215_1151.txt",
            body.encode(),
        )
        result = await plugin.poll_once()
        check(
            len(context.sent) == 1 and "没有新的" in result,
            "同批次清单重复上传不重推",
        )

        # 推送失败不归档、文件留原地
        context.fail = True
        fail_txt = put(
            watch,
            "forum_nga_20261215_1451.txt",
            "1. 新帖\nhttps://bbs.nga.cn/read.php?tid=1\n".encode(),
        )
        result = await plugin.poll_once()
        check(
            fail_txt.is_file() and "失败" in result,
            f"txt 推送失败不删除、下一轮可重试：{result}",
        )
        context.fail = False
        # 绕过退避强制重试成功
        result = await plugin.poll_once(force=True)
        check(
            "已推送 1 批" in result and not fail_txt.exists(),
            f"txt 退避后重试推送成功并删除：{result}",
        )


async def run_v1100_tests() -> None:
    """v1.10.0：nanplus 标签、关注提示置末、作者映射与数字订阅。"""
    import json as _json

    parsed = main.parse_text_filename("forum_nanplus_20261217_1421.txt", "forum_")
    check(
        parsed is not None and parsed.batch_label == "南+ 茶馆 · 12-17 14:21",
        f"nanplus 来源标签为南+ 茶馆：{parsed}",
    )

    mapping = {
        "1": {"note_id": "n1", "author_id": "a1", "author_name": "作者甲",
              "profile_url": "https://example.com/u/a1", "title": "标题一"},
        "2": {"note_id": "n2", "author_id": "a2", "author_name": "作者乙",
              "profile_url": "https://example.com/u/a2", "title": "标题二"},
    }
    map_line = main.AUTHOR_MAP_PREFIX + _json.dumps(mapping, ensure_ascii=False)
    check(
        main.parse_author_map_line(map_line)["1"]["author_id"] == "a1"
        and main.parse_author_map_line("作者映射：不是json") == {}
        and main.parse_author_map_line("普通行") == {},
        "作者映射行解析、损坏映射不抛错",
    )

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        watch = root / "photos"
        watch.mkdir()
        config = {"watch_dir": str(watch), "batch_wait_minutes": 10}
        context = FakeContext()
        plugin = main.ForumPosterPlugin(context, dict(config), data_dir=root / "data")
        await plugin.poll_once()  # 基线
        plugin.state.bound_umos.append("test:private:1")
        plugin.state.save()
        put(
            watch,
            "forum_xhs_20261217_1551_01of02.jpg",
            make_jpeg_with_text(
                "标题一\n黑丝 JK\n关注提示：回复笔记编号即可关注对应作者，"
                "例如回复：1 3 5\n实况图附带：某实况 https://example.com/x\n"
                + map_line
            ),
        )
        put(
            watch,
            "forum_xhs_20261217_1551_02of02.jpg",
            make_jpeg_with_text("标题二\n白丝 双马尾"),
        )
        result = await plugin.poll_once()
        texts = [v for _, chain in context.sent for k, v in chain if k == "text"]
        intro = texts[0] if texts else ""
        check(
            "已推送 1 批" in result
            and "作者映射" not in intro
            and intro.rstrip().endswith("例如回复：1 3 5")
            and intro.index("实况图附带") < intro.index("关注提示"),
            f"映射行不展示、关注提示恒定置末：{intro!r}",
        )
        check(
            plugin.author_store.latest_batch()[1]["items"]["2"]["author_id"] == "a2",
            "推送成功后作者映射存档",
        )

        class FakeEvent:
            def __init__(self, text, umo="test:private:1"):
                self._text = text
                self.unified_msg_origin = umo
                self.stopped = False

            def get_message_str(self):
                return self._text

            def stop_event(self):
                self.stopped = True

            def plain_result(self, text):
                return text

        async def reply(text, umo="test:private:1"):
            event = FakeEvent(text, umo)
            out = [o async for o in plugin.author_subscribe_reply(event)]
            return event, out

        event, out = await reply("1 2")
        check(
            event.stopped and out and "已关注：作者甲、作者乙" in out[0],
            f"数字回复订阅并回执：{out}",
        )
        event, out = await reply("1")
        check(out and "已在关注列表：作者甲" in out[0], "重复订阅不重复建档")
        event, out = await reply("关注作者1 2")
        check(event.stopped and "已在关注列表：作者甲、作者乙" in out[0], "明确订阅指令解析多个编号")
        event, out = await reply("关注作者123")
        check(not event.stopped and not out, "不拆分超长编号")
        event, out = await reply("9")
        check(not event.stopped and not out, "编号不在映射里静默放行")
        event, out = await reply("1", umo="other:private:9")
        check(not event.stopped and not out, "非绑定会话数字不处理")
        check(
            [entry["numbers"] for entry in plugin.author_store.data["queue"]] == [["1", "2"], ["1"], ["1", "2"]]
            and plugin.author_store.data["authors"]["a1"]["status"] == "active",
            "订阅事件进同步队列、作者库落盘",
        )


async def run_v1123_tests() -> None:
    """v1.12.3：单图失败不挡后面的图；退避轮不把最近结果记成成功。"""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        watch = root / "photos"
        watch.mkdir()
        config = {"watch_dir": str(watch), "poll_interval_seconds": 60}
        context = FakeContext()
        plugin = main.ForumPosterPlugin(context, dict(config), data_dir=root / "data")
        result = await plugin.poll_once()
        check("基线" in result, "v1.12.3 基线建立")
        plugin.state.bound_umos.append("test:private:1")
        plugin.state.save()
        for i in (1, 2, 3):
            put(watch, f"forum_x_20261219_0831_0{i}of03.jpg", f"img-{i}".encode())
        # 第 2 张发送失败：第 3 张仍应发出，整批记失败走退避。
        context.fail_image_at = 2
        result = await plugin.poll_once()
        sent_images = [
            Path(v).name
            for _, chain in context.sent
            for kind, v in chain
            if kind == "image"
        ]
        check(
            len(sent_images) == 2
            and any("01of03" in n for n in sent_images)
            and any("03of03" in n for n in sent_images),
            f"单图失败不挡后面的图：{sent_images}",
        )
        check("失败" in result, f"有图失败整批记失败：{result}")
        last = plugin.state.data.get("last_push_result") or {}
        check(last.get("ok") is False, f"最近推送记失败：{last}")
        # 退避中的普通轮次不尝试推送，也不能把最近结果改成成功。
        sent_before = len(context.sent)
        result = await plugin.poll_once()
        last = plugin.state.data.get("last_push_result") or {}
        check(
            len(context.sent) == sent_before and last.get("ok") is False,
            f"退避轮不假报成功：{result} / {last}",
        )
        # 强制重试只补失败的第 2 张，不重发已成功的。
        context.fail_image_at = 0
        result = await plugin.poll_once(force=True)
        sent_images = [
            Path(v).name
            for _, chain in context.sent
            for kind, v in chain
            if kind == "image"
        ]
        check(
            "已推送 1 批" in result
            and len(sent_images) == 3
            and sum("02of03" in n for n in sent_images) == 1,
            f"重试只补失败图：{result} / {sent_images}",
        )


async def run_v1140_tests() -> None:
    """v1.14.0：南+ gofile 文件按帖子名+日期归档，绝不推微信。"""
    import base64 as _b64
    import errno as _errno
    import logging as _logging
    import time as _time
    from unittest.mock import patch as _patch

    def b64u(text: str) -> str:
        return _b64.urlsafe_b64encode(text.encode("utf-8")).decode("ascii").rstrip("=")

    def put_stable(folder: Path, name: str, data: bytes = b"gofile-data", age_sec: float = 30.0) -> Path:
        path = put(folder, name, data)
        ts = _time.time() - age_sec
        os.utime(path, (ts, ts))
        return path

    # 1. 两个官方示例解码与路径映射
    ex1_name = (
        "20261226_212100_123_nanplus_gofile_3038943.2026-12-26."
        "5YiG5Lqr5oiR55qE5Y-v54ix5aWz5Y-LIOesrOS6jOW8uS_lrZDnm67lvZVB.photo 1.jpg"
    )
    ex2_name = (
        "nanplus_gofile_3038943.2026-12-26."
        "5YiG5Lqr5oiR55qE5Y-v54ix5aWz5Y-LIOesrOS6jOW8uQ.top.png"
    )
    p1 = main.parse_nanplus_gofile_filename(ex1_name)
    p2 = main.parse_nanplus_gofile_filename(ex2_name)
    check(
        p1 is not None
        and p1.is_new
        and p1.tid == "3038943"
        and p1.date == "2026-12-26"
        and p1.title == "分享我的可爱女友 第二弹"
        and p1.subdirs == ("子目录A",)
        and p1.original_name == "photo 1.jpg",
        f"示例1解析正确（带时间戳前缀+子目录）：{p1}",
    )
    check(
        p2 is not None
        and p2.is_new
        and p2.tid == "3038943"
        and p2.date == "2026-12-26"
        and p2.title == "分享我的可爱女友 第二弹"
        and p2.subdirs == ()
        and p2.original_name == "top.png",
        f"示例2解析正确（无子目录）：{p2}",
    )

    # 2. 端到端集成：积压补归档（首轮即归档，含 watch_dir 与旧 <tid> 目录）、
    #    未绑定与 quiet_hours 照常归档、绝不推微信、任意扩展名、冲突改名、清洗防逃逸、解码失败不删且日志去重
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        watch = root / "muse"
        watch.mkdir()
        archive = root / "archive_custom"
        nanplus_root = archive / "nanplus_gofile"

        # 构造启动前的积压：
        # a) watch_dir 顶层新格式（含示例1、示例2、视频/压缩包/txt 等任意扩展名）
        put_stable(watch, ex1_name, b"ex1-bytes")
        put_stable(watch, ex2_name, b"ex2-bytes")
        put_stable(
            watch,
            f"20261226_212101_000_nanplus_gofile_3038943.2026-12-26.{b64u('分享我的可爱女友 第二弹')}.clip.mp4",
            b"mp4-bytes",
        )
        put_stable(
            watch,
            f"nanplus_gofile_3038943.2026-12-26.{b64u('分享我的可爱女友 第二弹')}.notes.txt",
            b"txt-bytes",
        )
        # b) 被旧版误移进 <archive_path>/nanplus_gofile/<tid>/ 的新格式文件（清空后应删空目录）
        misfiled_dir = nanplus_root / "998877"
        misfiled_dir.mkdir(parents=True)
        put_stable(
            misfiled_dir,
            f"20261226_212102_111_nanplus_gofile_998877.2026-12-25.{b64u('旧误移帖子/层1/层2')}.pack.tar.gz",
            b"tar-bytes",
        )
        # c) 混合目录：一个 <tid>/ 里既有合法旧文件又有误移新格式文件 -> 只移走新格式，保留旧文件和目录
        mixed_dir = nanplus_root / "112233"
        mixed_dir.mkdir(parents=True)
        legit_old = put_stable(mixed_dir, "legacy_kept.jpg", b"legit-old")
        put_stable(
            mixed_dir,
            f"nanplus_gofile_112233.2026-12-24.{b64u('混合帖子')}.extra.zip",
            b"zip-bytes",
        )

        # 配置包含安静时段（覆盖当前小时）且不绑定任何会话
        now_hour = datetime.now().hour
        quiet_str = f"{now_hour}-{(now_hour + 1) % 24}"
        config = {
            "watch_dir": str(watch),
            "archive_dir": str(archive),
            "quiet_hours": quiet_str,
            "prefix": "forum_",
        }
        context = FakeContext()
        plugin = main.ForumPosterPlugin(context, dict(config), data_dir=root / "data")

        # 捕获日志验证：成功含 tid 与目标相对路径，失败含原因且不刷屏
        records = []

        class _MemHandler(_logging.Handler):
            def emit(self, rec):
                records.append((rec.levelno, rec.getMessage()))

        handler = _MemHandler()
        old_level = main.logger.level
        main.logger.setLevel(_logging.INFO)
        main.logger.addHandler(handler)
        try:
            # 第一轮（建基线，且未绑定会话、处于 quiet_hours）
            res1 = await plugin.poll_once()
            check("基线" in res1 and not context.sent, f"首轮建基线且绝不推微信：{res1}")
            ex1_dest = nanplus_root / "分享我的可爱女友 第二弹_2026-12-26" / "子目录A" / "photo 1.jpg"
            ex2_dest = nanplus_root / "分享我的可爱女友 第二弹_2026-12-26" / "top.png"
            mp4_dest = nanplus_root / "分享我的可爱女友 第二弹_2026-12-26" / "clip.mp4"
            txt_dest = nanplus_root / "分享我的可爱女友 第二弹_2026-12-26" / "notes.txt"
            backlog_dest = nanplus_root / "旧误移帖子_2026-12-25" / "层1" / "层2" / "pack.tar.gz"
            mixed_dest = nanplus_root / "混合帖子_2026-12-24" / "extra.zip"
            check(
                ex1_dest.is_file() and ex1_dest.read_bytes() == b"ex1-bytes"
                and ex2_dest.is_file() and ex2_dest.read_bytes() == b"ex2-bytes"
                and mp4_dest.is_file() and txt_dest.is_file()
                and backlog_dest.is_file() and backlog_dest.read_bytes() == b"tar-bytes"
                and mixed_dest.is_file() and mixed_dest.read_bytes() == b"zip-bytes",
                "示例1/2、任意扩展名及积压补归档全部落位正确",
            )
            check(not misfiled_dir.exists(), "清空的误移 <tid> 目录被删除")
            check(legit_old.is_file() and legit_old.read_bytes() == b"legit-old", "已归档旧格式文件不动")
            check(
                any("3038943" in msg and "nanplus_gofile/" in msg for _, msg in records),
                "归档日志包含 tid 与目标相对路径",
            )

            # 绑定会话后继续验证：
            plugin.state.bound_umos.append("test:private:1")
            plugin.state.save()

            # 3. 修改时间 < 10 秒的文件先跳过，不归档也不推微信
            fresh = put_stable(
                watch,
                f"nanplus_gofile_3038943.2026-12-26.{b64u('分享我的可爱女友 第二弹')}.fresh.jpg",
                b"fresh",
                age_sec=1.0,
            )
            await plugin.poll_once()
            check(fresh.is_file() and not context.sent, "修改时间小于10秒的文件跳过，待下轮处理")
            old_ts = _time.time() - 20.0
            os.utime(fresh, (old_ts, old_ts))
            res_fresh = await plugin.poll_once()
            check(
                not fresh.exists()
                and (nanplus_root / "分享我的可爱女友 第二弹_2026-12-26" / "fresh.jpg").is_file()
                and not context.sent
                and "没有新的" in res_fresh,
                f"稳定后归档且不推微信：{res_fresh}",
            )

            # 4. 目标冲突自动改名，绝不覆盖
            put_stable(watch, ex2_name, b"ex2-v2")
            await plugin.poll_once()
            put_stable(watch, ex2_name, b"ex2-v3-again")
            await plugin.poll_once()
            c1 = nanplus_root / "分享我的可爱女友 第二弹_2026-12-26" / "top (1).png"
            c2 = nanplus_root / "分享我的可爱女友 第二弹_2026-12-26" / "top (2).png"
            check(
                ex2_dest.read_bytes() == b"ex2-bytes"
                and c1.is_file() and c1.read_bytes() == b"ex2-v2"
                and c2.is_file() and c2.read_bytes() == b"ex2-v3-again",
                "目标冲突自动按 主名 (1)/(2).扩展名 改名，不覆盖原文件",
            )

            # 5. 旧格式兼容与冲突改名
            put_stable(watch, "20261226_212100_123_nanplus_gofile_555666_old.mp3", b"old-1")
            await plugin.poll_once()
            put_stable(watch, "nanplus_gofile_555666_old.mp3", b"old-2")
            await plugin.poll_once()
            old_dir = nanplus_root / "555666"
            check(
                (old_dir / "old.mp3").read_bytes() == b"old-1"
                and (old_dir / "old (1).mp3").read_bytes() == b"old-2"
                and not context.sent,
                "旧格式 nanplus_gofile_<tid>_<原文件名> 兼容归档且冲突改名",
            )

            # 6. 防御性清洗：../ 危险段与非法字符被清洗且不逃逸出 nanplus_gofile
            evil_b64 = b64u("../危险:标题*?/../../子目录/.././a\\b")
            put_stable(watch, f"nanplus_gofile_777888.2026-12-26.{evil_b64}.safe.png", b"safe")
            evil_only = b64u("../../etc/passwd")
            put_stable(watch, f"nanplus_gofile_777888.2026-12-26.{evil_only}.shadow.txt", b"shadow")
            await plugin.poll_once()
            safe_dest = nanplus_root / "危险_标题___2026-12-26" / "子目录" / "a_b" / "safe.png"
            etc_dest = nanplus_root / "etc_2026-12-26" / "passwd" / "shadow.txt"
            check(
                safe_dest.is_file()
                and safe_dest.resolve().is_relative_to(nanplus_root.resolve())
                and etc_dest.is_file()
                and etc_dest.resolve().is_relative_to(nanplus_root.resolve()),
                "危险 ../ 与非法字符被清洗且严格限制在 nanplus_gofile 目录内",
            )

            # 7. 实际落盘名只剩 80 字符主名和扩展名，标题在汉字中间被截断。
            records.clear()
            clipped = (
                "nanplus_gofile_3039404.2026-12-27."
                "5oOz5byA5Y-R5p6B5ZOB6ICB5amG55qE5ZCO57ut5pu05p.jpg"
            )
            stamps = ("20261227_002708_337", "20261227_002709_912", "20261227_002711_438")
            sources = [put_stable(watch, f"{stamp}_{clipped}", stamp.encode()) for stamp in stamps]
            await plugin.poll_once()
            recovered = nanplus_root / "想开发极品老婆的后续更…_3039404_2026-12-27"
            check(
                all(
                    not src.exists() and (recovered / src.name).read_bytes() == stamp.encode()
                    for src, stamp in zip(sources, stamps)
                )
                and sum("文件名截断" in msg for _, msg in records) == len(stamps)
                and not context.sent
                and not any(level >= _logging.WARNING for level, _ in records),
                "截断的标题仅保留完整字符，三份同帖图片均按落盘名归档、不覆盖、不推送",
            )

            # 截断也可能落在完整 UTF-8 字符之后，或只剩一个 Base64 字符。
            for tid in ("3039404", "13039404"):
                full = f"nanplus_gofile_{tid}.2026-12-27.{b64u('A' * 40)}.photo.PNG"
                saved = full[:80] + ".PNG"
                parsed = main.parse_nanplus_gofile_filename(saved)
                check(
                    parsed is not None and parsed.truncated and parsed.original_name == saved
                    and parsed.title == "A" * (34 if len(tid) == 7 else 33),
                    f"截断边界只保留完整字节且不丢图片后缀：tid={tid}",
                )
            no_ext = main.parse_nanplus_gofile_filename(ex2_name.replace("top.png", "README"))
            check(
                no_ext is not None and not no_ext.truncated and no_ext.original_name == "README",
                "完整编码配无扩展名原文件不误判为截断",
            )

            # 8. 解码失败不删文件、不推微信、日志带原因且后续轮次去重不刷屏
            records.clear()
            bad1 = put_stable(watch, "nanplus_gofile_3038943.2026-12-26.bad!b64.jpg", b"bad1")
            bad2 = put_stable(watch, "nanplus_gofile_3038943.2026-12-26._8A.jpg", b"bad2")
            bad3 = put_stable(watch, f"nanplus_gofile_3038943.2026-12-26.{b64u('../..')}.jpg", b"bad3")
            # 同长度但 UTF-8 中间损坏，或原文件名仍完整，都不能当作上传截断。
            broken = _b64.urlsafe_b64encode(b"a" * 16 + b"\xff" + b"b" * 17).decode().rstrip("=")
            bad4 = put_stable(watch, f"nanplus_gofile_3039404.2026-12-27.{broken}.jpg")
            bad5 = put_stable(watch, clipped.removesuffix(".jpg") + ".photo.jpg")
            await plugin.poll_once()
            await plugin.poll_once()
            await plugin.poll_once()
            warn_msgs = [msg for lvl, msg in records if lvl >= _logging.WARNING and "解码失败" in msg]
            check(
                all(bad.is_file() for bad in (bad1, bad2, bad3, bad4, bad5))
                and not context.sent
                and len(warn_msgs) == 5,
                f"解码失败文件保留在原地不推微信，且三轮扫描仅各报一次日志：{len(warn_msgs)}",
            )

            # 9. 跨文件系统 rename 失败回退复制+删除
            cross_src = put_stable(
                watch,
                f"nanplus_gofile_888999.2026-12-26.{b64u('跨盘测试')}.xdev.bin",
                b"cross-fs-data",
            )
            real_rename = os.rename

            def fake_rename(src, dst):
                if "xdev.bin" in str(src):
                    raise OSError(_errno.EXDEV, "Invalid cross-device link")
                return real_rename(src, dst)

            with _patch("os.rename", side_effect=fake_rename):
                await plugin.poll_once()
            xdev_dest = nanplus_root / "跨盘测试_2026-12-26" / "xdev.bin"
            check(
                not cross_src.exists()
                and xdev_dest.is_file()
                and xdev_dest.read_bytes() == b"cross-fs-data",
                "跨文件系统 rename 失败时回退复制+删除成功",
            )
        finally:
            main.logger.removeHandler(handler)
            main.logger.setLevel(old_level)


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

    await run_v122_tests()
    await run_v140_tests()
    await run_v170_tests()
    await run_v180_tests()
    await run_v190_tests()
    await run_v1100_tests()
    await run_v1123_tests()
    await run_v1140_tests()
    print("全部测试通过")


if __name__ == "__main__":
    asyncio.run(run())

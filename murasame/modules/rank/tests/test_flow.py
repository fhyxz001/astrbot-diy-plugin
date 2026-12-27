"""本地端到端测试（不依赖真实 AstrBot / 下载服务）。

用 aiohttp 启动一个同时模拟「排行榜海报服务」和「开放下载接口」的服务器，
再用 tests/stubs 里的最小 AstrBot 桩件加载插件，验证：

1. 每次查询都成对请求图片和链接两个接口（参数一致）；
2. 海报、下载状态、序号范围正确；
3. 切换榜单 / 翻页 / 取消 / 非法序号；
4. 按序号提交开放下载任务：URL 对应序号、key、path 子目录；
5. key 错误时的提示；
6. 解析工具和配置默认值。

运行： python tests/test_flow.py
"""

from __future__ import annotations

import asyncio
import io
import os
import socket
import sys
import tempfile
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests" / "stubs"))
sys.path.insert(0, str(ROOT.parent))

TEMP_ROOT = Path(tempfile.mkdtemp(prefix="rank_poster_test_"))
os.environ["ASTRBOT_STUB_DATA_DIR"] = str(TEMP_ROOT / "plugin_data")

from aiohttp import web  # noqa: E402
from PIL import Image  # noqa: E402

from rank.core.config import (  # noqa: E402
    DEFAULT_OPEN_DOWNLOAD_KEY,
    PluginSettings,
)
from rank.core.image_host import (  # noqa: E402
    ImageHostClient,
    ImageHostError,
)
from rank.core.image_util import crop_page  # noqa: E402
from rank.core.open_download import (  # noqa: E402
    OpenDownloadClient,
    build_target_path,
    format_file_size,
)
from rank.core.parsing import (  # noqa: E402
    detect_page,
    detect_type,
    parse_selection,
)
from rank.main import RankPosterPlugin  # noqa: E402

COVERS_PER_GROUP = 10
GROUP_HEIGHT = 2560
GROUP_GAP = 12
GROUPS_PER_PAGE = 3
PAGE_HEIGHT = GROUPS_PER_PAGE * GROUP_HEIGHT + (GROUPS_PER_PAGE - 1) * GROUP_GAP
COLORS = [(220, 40, 40), (40, 180, 60), (50, 80, 220), (200, 180, 40)]
LABELS = {"day": "日榜", "week": "周榜", "month": "月榜", "year": "总榜"}

# 服务端新版式：封面按原比例缩放，行高不固定，四周与行间留 16px 空白。
PADDED_BG = (16, 16, 18)
PADDED_PAD = 16
PADDED_CELL = (288, 512)
PADDED_ROW_HEIGHTS = (512, 430, 164, 164, 512, 384)


def padded_row_color(index: int) -> tuple[int, int, int]:
    return (40 + (37 * index) % 180, 40 + (53 * index) % 180, 40 + (71 * index) % 180)


def padded_tops(heights: list[int]) -> list[int]:
    """每一行内容的起始 y（不含该行上方的 16px 留白）。"""
    tops = []
    top = PADDED_PAD
    for height in heights:
        tops.append(top)
        top += height + PADDED_PAD
    return tops


def padded_collage(groups: int, items: int | None = None) -> tuple[bytes, list[int]]:
    """按服务端新版式拼图，返回 (JPEG 字节, 每行高度)。"""
    count = min(items if items is not None else groups * COVERS_PER_GROUP, groups * COVERS_PER_GROUP)
    heights = [PADDED_ROW_HEIGHTS[i % len(PADDED_ROW_HEIGHTS)] for i in range(-(-count // 2))]
    canvas = Image.new(
        "RGB", (2 * PADDED_CELL[0] + 3 * PADDED_PAD, PADDED_PAD + sum(h + PADDED_PAD for h in heights)),
        PADDED_BG,
    )
    for index, (top, row_h) in enumerate(zip(padded_tops(heights), heights)):
        number = index * 2
        if index == 0:
            # 第 1 行：左侧封面缺失（只剩底色），右侧是接近底色的暗色封面。
            canvas.paste(Image.new("RGB", (PADDED_CELL[0], row_h), (2, 2, 2)), (320, top))
            continue
        canvas.paste(Image.new("RGB", (PADDED_CELL[0], row_h), padded_row_color(index)), (16, top))
        if number + 1 < count:
            short = (row_h * 3) // 5
            canvas.paste(
                Image.new("RGB", (PADDED_CELL[0], short), padded_row_color(index)),
                (320, top + (row_h - short) // 2),
            )
    buffer = io.BytesIO()
    canvas.save(buffer, format="JPEG", quality=85)
    return buffer.getvalue(), heights


def check(condition, message):
    if not condition:
        raise AssertionError(message)


def close_color(pixel, expected, tolerance: int = 12) -> bool:
    """JPEG 有损压缩会轻微改变像素值，按容差比较颜色。"""
    return all(abs(int(a) - int(b)) <= tolerance for a, b in zip(pixel, expected))


class MockState:
    def __init__(self):
        self.image_calls: list[tuple[str, int]] = []
        self.link_calls: list[tuple[str, int]] = []
        self.submit_calls: list[dict] = []
        self.upload_calls: list[dict] = []
        self.uploaded_images: dict[str, bytes] = {}
        self.tasks: dict[str, dict] = {}
        self.open_key = "test-key"
        self.download_root = "/data/downloads"
        self.rangpic_logins: list[dict] = []
        self.padded = False  # True 时按服务端新版式（行高不固定）出图


def build_app(state: MockState) -> web.Application:
    app = web.Application()

    async def image(request: web.Request):
        type_key = request.query.get("type", "day")
        groups = int(request.query.get("groups", "1"))
        state.image_calls.append((type_key, groups))

        if state.padded:
            body, _ = padded_collage(groups)
            return web.Response(body=body, content_type="image/jpeg")

        height = groups * GROUP_HEIGHT + (groups - 1) * GROUP_GAP
        canvas = Image.new("RGB", (576, height), (0, 0, 0))
        for group in range(groups):
            block = Image.new("RGB", (576, GROUP_HEIGHT), COLORS[group % len(COLORS)])
            canvas.paste(block, (0, group * (GROUP_HEIGHT + GROUP_GAP)))
        buffer = io.BytesIO()
        canvas.save(buffer, format="JPEG", quality=95)
        return web.Response(body=buffer.getvalue(), content_type="image/jpeg")

    async def links(request: web.Request):
        type_key = request.query.get("type", "day")
        groups = int(request.query.get("groups", "1"))
        state.link_calls.append((type_key, groups))

        origin = str(request.url.origin())
        items = [
            {
                "group": (index - 1) // COVERS_PER_GROUP + 1,
                "index": index,
                "video_url": f"{origin}/video/{index}?type={type_key}&groups={groups}",
            }
            for index in range(1, groups * COVERS_PER_GROUP + 1)
        ]
        return web.json_response(
            {
                "ok": True,
                "type": type_key,
                "label": LABELS.get(type_key, type_key),
                "groups": groups,
                "count": len(items),
                "items": items,
            }
        )

    async def open_download(request: web.Request):
        payload = await request.json()
        url = str(payload.get("url") or "").strip()
        path = str(payload.get("path") or "").strip()
        key = str(payload.get("key") or "")
        state.submit_calls.append({"url": url, "path": path, "key": key})

        if key != state.open_key:
            return web.json_response(
                {"ok": False, "error": "key 无效或未在设置中启用"}, status=401
            )
        if not url.startswith(("http://", "https://")):
            return web.json_response(
                {"ok": False, "error": "下载链接必须是 http/https 直链"}, status=400
            )
        if not path:
            return web.json_response({"ok": False, "error": "下载路径不能为空"}, status=400)

        resolved = f"{state.download_root}/{path}"
        task_id = uuid.uuid4().hex
        task = {
            "task_id": task_id,
            "url": url,
            "path": resolved,
            "status": "pending",
            "error": None,
            "size": None,
            "created_at": "2026-11-04 16:38:48",
            "finished_at": None,
        }
        state.tasks[task_id] = task
        return web.json_response({"ok": True, "task": task})

    async def open_download_status(request: web.Request):
        task_id = request.match_info["task_id"]
        task = state.tasks.get(task_id)
        if task is None:
            return web.json_response({"ok": False, "error": "任务不存在或已过期"}, status=404)
        return web.json_response({"ok": True, "task": task})

    async def mock_rangpic_login(request: web.Request):
        payload = await request.json()
        state.rangpic_logins.append(payload)
        response = web.json_response({"you": {"username": payload.get("username")}})
        response.set_cookie("session", "test-session")
        return response

    async def mock_rangpic_upload(request: web.Request):
        if request.cookies.get("session") != "test-session":
            return web.json_response({"error": "未认证，请先登录"}, status=401)
        reader = await request.multipart()
        fields: dict[str, str] = {}
        file_bytes = b""
        while True:
            part = await reader.next()
            if part is None:
                break
            if part.name == "file":
                file_bytes = await part.read()
            else:
                fields[part.name] = await part.text()
        image_id = uuid.uuid4().hex
        direct = f"/i/{image_id}"
        url = f"{request.url.origin()}{direct}"
        state.uploaded_images[url] = file_bytes
        state.upload_calls.append(
            {"provider": "rangpic", "fields": fields, "size": len(file_bytes), "url": url}
        )
        return web.json_response(
            {
                "results": [
                    {
                        "ok": True,
                        "image": {"id": image_id, "links": {"direct": direct}},
                    }
                ]
            }
        )

    app.router.add_get("/api/rank-poster/image", image)
    app.router.add_get("/api/rank-poster/links", links)
    app.router.add_post("/api/open/download", open_download)
    app.router.add_get("/api/open/download/{task_id}", open_download_status)
    app.router.add_post("/mock/rangpic/login", mock_rangpic_login)
    app.router.add_post("/mock/rangpic/upload", mock_rangpic_upload)
    return app


class FakeEvent:
    def __init__(self, text: str = "", umo: str = "aiocqhttp:GroupMessage:100"):
        self.message_str = text
        self.unified_msg_origin = umo
        self.is_at_or_wake_command = False
        self.stopped = False
        self.results: list[tuple[str, str]] = []

    def get_message_str(self) -> str:
        return self.message_str

    def plain_result(self, text: str):
        item = ("text", text)
        self.results.append(item)
        return item

    def image_result(self, path: str):
        item = ("image", path)
        self.results.append(item)
        return item

    def stop_event(self) -> None:
        self.stopped = True


class FakeContext:
    def __init__(self):
        self.messages: list[tuple[str, object]] = []


async def say(plugin: RankPosterPlugin, event: FakeEvent, text: str) -> list[tuple[str, str]]:
    event.message_str = text
    event.results = []
    results = []
    async for item in plugin.on_message(event):
        results.append(item)
    return results


def texts_of(results) -> list[str]:
    return [value for kind, value in results if kind == "text"]


def submit_calls(state: MockState) -> list[dict]:
    return [call for call in state.submit_calls if call["url"]]


def test_parsing() -> None:
    check(detect_type("看看周榜") == "week", "周榜解析失败")
    check(detect_type("月榜第2页") == "month", "月榜解析失败")
    check(detect_type("总榜") == "year", "总榜解析失败")
    check(detect_type("rank week") == "week", "英文 week 解析失败")
    check(detect_type("今天天气") is None, "普通文本不应识别榜单")

    check(detect_page("第2页").absolute == 2, "第2页解析失败")
    check(detect_page("第二页").absolute == 2, "第二页解析失败")
    check(detect_page("下一页").delta == 1, "下一页解析失败")
    check(detect_page("翻一页").delta == 1, "翻一页解析失败")
    check(detect_page("上一页").delta == -1, "上一页解析失败")

    check(parse_selection("3").numbers == (3,), "单个序号解析失败")
    check(parse_selection("1,3,5").numbers == (1, 3, 5), "多数序号解析失败")
    check(parse_selection("1-3").numbers == (1, 2, 3), "范围解析失败")
    check(parse_selection("第三个").numbers == (3,), "中文序号解析失败")
    check(parse_selection("第三个和第五个").numbers == (3, 5), "中文多序号解析失败")
    check(parse_selection("0").kind == "cancel", "0 应取消")
    check(parse_selection("不用了").kind == "cancel", "不用了应取消")
    check(parse_selection("全部").kind == "all", "全部解析失败")
    check(parse_selection("我今天买了3个苹果").kind == "none", "普通聊天不应触发下载")

    check(
        build_target_path("", "week", 12, "https://x/a/b.mp4") == "week_p012_b.mp4",
        "默认路径生成失败",
    )
    check(
        build_target_path("astrbot/", "day", 1, "https://x/a.mp4")
        == "astrbot/day_p001_a.mp4",
        "子目录路径生成失败",
    )
    check(
        build_target_path("", "day", 2, "https://x/no-ext")
        == "day_p002_no-ext.mp4",
        "无扩展名时未回退到 mp4",
    )

    default = PluginSettings.from_config({})
    check(default.open_download_key == DEFAULT_OPEN_DOWNLOAD_KEY, "默认开放下载 Key 异常")
    check(default.download_subdir == "", "默认下载子目录应为空")
    check(
        PluginSettings.from_config({"download_subdir": "/astrbot/"}).download_subdir == "astrbot",
        "下载子目录未规范化",
    )
    check(
        OpenDownloadClient._detail(400, '{"ok":false,"error":"x"}', {"ok": False, "error": "x"})
        == "x",
        "错误详情解析失败",
    )
    check(format_file_size(15728640) == "15.0 MB", "文件大小格式化异常")
    check(default.image_host_url == "http://122.51.115.245:17777", "默认图床地址异常")
    check(default.image_host_username == "hexbkyoma", "默认图床账号异常")
    check(default.image_host_password == "", "默认图床密码应为空，由用户在 WebUI 填写")
    check(default.image_host_expires_hours == 1, "默认图床保留时长应为 1 小时")


def test_padded_layout() -> None:
    """新版式行高不固定：翻页要按行间留白裁剪，不能按固定组高估算。"""
    data, heights = padded_collage(6)
    tops = padded_tops(heights)
    full_height = PADDED_PAD + sum(h + PADDED_PAD for h in heights)
    page_top = tops[15] - PADDED_PAD  # 第 16 行（序号 31）上方的留白

    out, cropped = crop_page(data, 6, 2, count=60)
    check(cropped, "新版式第 2 页未裁剪")
    with Image.open(io.BytesIO(out)) as poster:
        poster = poster.convert("RGB")
        width, height = poster.size
        check(width == 2 * PADDED_CELL[0] + 3 * PADDED_PAD, f"新版式裁剪宽度异常：{poster.size}")
        check(abs(height - (full_height - page_top)) <= 8, f"新版式第 2 页高度异常：{height}")
        first = poster.getpixel((40, PADDED_PAD + 24))
        last = poster.getpixel((40, height - PADDED_PAD - 24))
    check(close_color(first, padded_row_color(15)), f"第 2 页顶部不是序号 31 所在行：{first}")
    check(close_color(last, padded_row_color(29)), f"第 2 页底部不是序号 59-60 所在行：{last}")

    # 最后一页不满 30 个（65 个榜单条目 = 33 行）：只裁到第 33 行下方的留白
    data, heights = padded_collage(7, items=65)
    tops = padded_tops(heights)
    full_height = PADDED_PAD + sum(h + PADDED_PAD for h in heights)
    page_top = tops[30] - PADDED_PAD
    out, cropped = crop_page(data, 7, 3, count=65)
    check(cropped, "新版式最后一页（不满页）未裁剪")
    with Image.open(io.BytesIO(out)) as poster:
        poster = poster.convert("RGB")
        height = poster.size[1]
        check(abs(height - (full_height - page_top)) <= 8, f"新版式最后一页高度异常：{height}")
        first = poster.getpixel((40, PADDED_PAD + 24))
        last = poster.getpixel((40, height - PADDED_PAD - 24))
    check(close_color(first, padded_row_color(30)), f"最后一页顶部不是序号 61 所在行：{first}")
    check(close_color(last, padded_row_color(32)), f"最后一页底部不是序号 65 所在行：{last}")

    # 行数与留白条数对不上（未知版式）：保持原图，交给提示文案说明
    canvas = Image.new("RGB", (2 * PADDED_CELL[0] + 3 * PADDED_PAD, 3000), PADDED_BG)
    for number, top in enumerate(range(PADDED_PAD, 3000 - PADDED_PAD, 64)):
        canvas.paste(Image.new("RGB", (592, 48), padded_row_color(number)), (16, top))
    buffer = io.BytesIO()
    canvas.save(buffer, format="JPEG", quality=85)
    unknown = buffer.getvalue()
    out, cropped = crop_page(unknown, 6, 2, count=60)
    check(not cropped and out == unknown, "未知版式不应裁剪")


async def test_flow() -> None:
    state = MockState()
    app = build_app(state)
    runner = web.AppRunner(app)
    await runner.setup()
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    site = web.TCPSite(runner, "127.0.0.1", port)
    await site.start()
    base = f"http://127.0.0.1:{port}"

    config = {
        "server_url": base,
        "open_download_key": "test-key",
        "download_subdir": "",
        "group_require_at": False,
        "request_timeout": 30,
        "state_ttl": 300,
        "image_host_url": base,
        "image_host_username": "test-admin",
        "image_host_password": "test-pass",
    }

    context = FakeContext()
    plugin = RankPosterPlugin(context, config)
    await plugin.initialize()
    plugin._image_host_endpoints = {
        "login": f"{base}/mock/rangpic/login",
        "upload": f"{base}/mock/rangpic/upload",
    }
    umo = "aiocqhttp:GroupMessage:100"

    try:
        # 1. 关键词触发：必须同时请求两个接口，并上传图床返回链接而非直接发图
        event = FakeEvent(umo=umo)
        results = await say(plugin, event, "排行榜")
        check(event.stopped, "触发后应终止事件传播")
        check(state.image_calls == [("day", GROUPS_PER_PAGE)], f"图片接口调用异常：{state.image_calls}")
        check(state.link_calls == [("day", GROUPS_PER_PAGE)], f"链接接口调用异常：{state.link_calls}")

        image_paths = [value for kind, value in results if kind == "image"]
        check(len(image_paths) == 0, f"不应直接发送图片：{image_paths}")
        check(len(state.upload_calls) == 1, f"应上传图床 1 次：{state.upload_calls}")
        uploaded_url = state.upload_calls[-1]["url"]
        with Image.open(io.BytesIO(state.uploaded_images[uploaded_url])) as poster:
            check(poster.size == (576, PAGE_HEIGHT), f"第1页海报尺寸异常（应为 30 张封面的高度）：{poster.size}")
        prompt = "\n".join(texts_of(results))
        check(uploaded_url in prompt, f"回复未包含图床链接：{prompt}")
        check("序号 1-30" in prompt, f"提示缺少序号范围：{prompt}")
        check("回复 0" in prompt, "提示缺少 0 取消说明")

        current = plugin._states[umo]
        check(current.type_key == "day" and current.page == 1, "状态错误")
        check(current.indices == list(range(1, 31)), "第1页序号应为 1-30")

        # 2. 切换榜单：重新同时请求两个接口
        await say(plugin, event, "周榜")
        check(state.image_calls[-1] == ("week", GROUPS_PER_PAGE), f"切周榜失败：{state.image_calls}")
        check(state.link_calls[-1] == ("week", GROUPS_PER_PAGE), f"切周榜链接失败：{state.link_calls}")
        check(plugin._states[umo].type_key == "week", "状态未切到周榜")

        # 3. 翻页：请求 groups=6 并裁出第 4-6 组（序号 31-60）后上传图床
        before_images = len(state.image_calls)
        results = await say(plugin, event, "下一页")
        check(len(state.image_calls) == before_images + 1, "翻页应重新查询")
        check(
            state.image_calls[-1] == ("week", GROUPS_PER_PAGE * 2),
            f"翻页参数异常：{state.image_calls}",
        )
        check(
            state.link_calls[-1] == ("week", GROUPS_PER_PAGE * 2),
            f"翻页链接参数异常：{state.link_calls}",
        )

        page2 = plugin._states[umo]
        check(page2.page == 2, "页码未更新")
        check(page2.indices == list(range(31, 61)), f"第2页序号异常：{page2.indices}")
        prompt = "\n".join(texts_of(results))
        check("序号 31-60" in prompt, f"第2页提示异常：{prompt}")

        page2_url = state.upload_calls[-1]["url"]
        check(page2_url in prompt, f"第2页提示未包含图床链接：{prompt}")
        with Image.open(io.BytesIO(state.uploaded_images[page2_url])) as poster:
            check(poster.size == (576, PAGE_HEIGHT), f"裁剪后高度异常：{poster.size}")
            pixel = poster.convert("RGB").getpixel((20, 20))
        check(close_color(pixel, COLORS[3]), f"裁剪到的不是第4组：{pixel}")

        # 3.1 再翻一页：groups=9，裁出第 7-9 组（序号 61-90）
        results = await say(plugin, event, "第3页")
        check(state.image_calls[-1] == ("week", GROUPS_PER_PAGE * 3), f"第3页参数异常：{state.image_calls}")
        page3 = plugin._states[umo]
        check(page3.indices == list(range(61, 91)), f"第3页序号异常：{page3.indices}")
        page3_url = state.upload_calls[-1]["url"]
        with Image.open(io.BytesIO(state.uploaded_images[page3_url])) as poster:
            check(poster.size == (576, PAGE_HEIGHT), f"第3页裁剪高度异常：{poster.size}")
            pixel = poster.convert("RGB").getpixel((20, 20))
        check(close_color(pixel, COLORS[6 % len(COLORS)]), f"裁剪到的不是第7组：{pixel}")

        # 3.2 页码超过上限时回落到最后一页（最多 3 页）
        await say(plugin, event, "第9页")
        check(plugin._states[umo].page == 3, f"页码未回落到 3：{plugin._states[umo].page}")
        check(plugin._states[umo].indices == list(range(61, 91)), "超限页码序号异常")

        # 3.3 回到第 1 页，后续选号在 1-30 范围内进行
        await say(plugin, event, "第1页")
        check(plugin._states[umo].page == 1, "回到第1页失败")
        check(plugin._states[umo].indices == list(range(1, 31)), "回到第1页后序号异常")


        # 4. 无关消息不应被处理
        check(await say(plugin, event, "今天天气不错") == [], "无关消息不应被插件处理")

        # 5. 按序号提交开放下载：使用当前快照，并保留状态支持继续选号
        before_images, before_links = len(state.image_calls), len(state.link_calls)
        results = await say(plugin, FakeEvent(umo=umo), "25")
        check(len(state.image_calls) == before_images, "提交不应再请求图片接口")
        check(len(state.link_calls) == before_links, "提交不应再请求链接接口")
        check(umo in plugin._states, "提交后应保留会话状态以支持继续选号或翻页")
        check(25 in plugin._states[umo].submitted, "已提交序号应记录在状态中")

        reply = "\n".join(texts_of(results))
        check("已提交到下载服务" in reply and "序号 25" in reply, f"提交回复异常：{reply}")
        calls = submit_calls(state)
        check(len(calls) == 1, f"下载服务应收到 1 个任务：{calls}")
        check(
            calls[0]["url"].endswith(f"/video/25?type=week&groups={GROUPS_PER_PAGE}"),
            "提交的 URL 与序号不匹配",
        )
        check(calls[0]["path"] == "week_p025_25.mp4", f"提交路径异常：{calls[0]}")
        check(calls[0]["key"] == "test-key", f"key 未正确传递：{calls[0]}")
        check("/data/downloads/week_p025_25.mp4" in reply, f"回复未包含服务端保存路径：{reply}")

        # 5.1 连续选号：重复提交 25 被跳过，新选 26 正常提交
        results = await say(plugin, FakeEvent(umo=umo), "25,26")
        reply = "\n".join(texts_of(results))
        check("序号 25 本轮已提交过" in reply, f"重复提交未提示跳过：{reply}")
        check("已提交到下载服务 1 个任务" in reply and "序号 26" in reply, f"连续选号提交失败：{reply}")
        calls = submit_calls(state)
        check(
            len(calls) == 2
            and calls[-1]["url"].endswith(f"/video/26?type=week&groups={GROUPS_PER_PAGE}"),
            "连续选号未提交第 26 个",
        )

        # 5.2 查询下载进度：模拟任务 12 完成、任务 13 失败
        task_ids = list(state.tasks.keys())
        state.tasks[task_ids[0]]["status"] = "success"
        state.tasks[task_ids[0]]["size"] = 15728640
        state.tasks[task_ids[1]]["status"] = "failed"
        state.tasks[task_ids[1]]["error"] = "HTTP 403"

        status_reply = "\n".join(texts_of(await say(plugin, FakeEvent(umo=umo), "进度")))
        check("下载完成（15.0 MB）" in status_reply, f"进度未显示完成大小：{status_reply}")
        check("下载失败（HTTP 403）" in status_reply, f"进度未显示失败原因：{status_reply}")

        cmd_event = FakeEvent(text=f"/rankstatus {task_ids[0]}", umo=umo)
        cmd_results = [item async for item in plugin.rankstatus(cmd_event)]
        cmd_text = "\n".join(texts_of(cmd_results))
        check("下载完成（15.0 MB）" in cmd_text, f"/rankstatus 单任务查询异常：{cmd_text}")

        # 5.3 下载完成后手动输入 0 结束会话
        end_reply = "\n".join(texts_of(await say(plugin, FakeEvent(umo=umo), "0")))
        check("结束" in end_reply and umo not in plugin._states, f"0 应结束会话：{end_reply}")

        # 6. 非法序号：提示范围且保留状态
        event3 = FakeEvent(umo=umo)
        await say(plugin, event3, "排行榜")
        check(umo in plugin._states, "重新查看榜单后应有状态")
        results = await say(plugin, event3, "45")
        check(any("不在当前页" in text for text in texts_of(results)), "非法序号应提示范围")
        check(umo in plugin._states, "非法序号不应清除状态")

        # 7. 取消
        results = await say(plugin, event3, "0")
        check(any("结束" in text for text in texts_of(results)), "0 应取消")
        check(umo not in plugin._states, "取消后应清除状态")

        # 8. 没有状态时的裸数字不应触发
        check(await say(plugin, FakeEvent(umo=umo), "3") == [], "无状态时的数字不应触发")

        # 9. 指令风格：rank week 2
        await say(plugin, FakeEvent(umo="aiocqhttp:GroupMessage:200"), "rank week 2")
        check(
            state.image_calls[-1] == ("week", GROUPS_PER_PAGE * 2),
            f"rank week 2 解析失败：{state.image_calls}",
        )

        # 9.1 服务端新版式（行高不固定）：翻页按行间留白裁剪后再上传图床
        state.padded = True
        padded_plugin = RankPosterPlugin(FakeContext(), dict(config))
        await padded_plugin.initialize()
        padded_plugin._image_host_endpoints = plugin._image_host_endpoints
        padded_event = FakeEvent(umo="aiocqhttp:GroupMessage:600")
        await say(padded_plugin, padded_event, "排行榜")
        results = await say(padded_plugin, padded_event, "下一页")
        state.padded = False
        _, heights = padded_collage(6)
        tops = padded_tops(heights)
        expected_height = PADDED_PAD + sum(h + PADDED_PAD for h in heights) - (tops[15] - PADDED_PAD)
        prompt = "\n".join(texts_of(results))
        check("序号 31-60" in prompt and "未能裁剪" not in prompt, f"新版式第 2 页提示异常：{prompt}")
        with Image.open(io.BytesIO(state.uploaded_images[state.upload_calls[-1]["url"]])) as poster:
            check(abs(poster.size[1] - expected_height) <= 8, f"新版式第 2 页上传高度异常：{poster.size}")
        await padded_plugin.terminate()

        # 10. 自检指令
        check_event = FakeEvent(umo="aiocqhttp:GroupMessage:300")
        check_results = [item async for item in plugin.rankcheck(check_event)]
        check_text = "\n".join(value for kind, value in check_results if kind == "text")
        check("榜单服务正常" in check_text, "自检未报告榜单正常")
        check("开放下载接口正常" in check_text, "自检未报告开放下载正常")
        check(f"海报图床：{base}" in check_text, "自检未报告图床配置")

        # 11. 多选 + 子目录
        sub_plugin = RankPosterPlugin(FakeContext(), dict(config, download_subdir="astrbot"))
        await sub_plugin.initialize()
        sub_plugin._image_host_endpoints = plugin._image_host_endpoints
        sub_umo = "aiocqhttp:GroupMessage:400"
        sub_event = FakeEvent(umo=sub_umo)
        await say(sub_plugin, sub_event, "排行榜")
        results = await say(sub_plugin, sub_event, "1,3")
        check(any("已提交到下载服务 2 个任务" in text for text in texts_of(results)), "多选提交失败")
        calls = submit_calls(state)[-2:]
        check(
            {call["path"] for call in calls}
            == {"astrbot/day_p001_1.mp4", "astrbot/day_p003_3.mp4"},
            f"多选路径异常：{calls}",
        )
        await sub_plugin.terminate()

        # 12. key 错误时应提示，且失败序号可再次尝试
        bad_plugin = RankPosterPlugin(FakeContext(), dict(config, open_download_key="bad-key"))
        await bad_plugin.initialize()
        bad_plugin._image_host_endpoints = plugin._image_host_endpoints
        bad_umo = "aiocqhttp:GroupMessage:500"
        bad_event = FakeEvent(umo=bad_umo)
        await say(bad_plugin, bad_event, "排行榜")
        results = await say(bad_plugin, bad_event, "1")
        reply = "\n".join(texts_of(results))
        check("Key 无效" in reply, f"错误 key 未提示：{reply}")
        check(1 not in bad_plugin._states[bad_umo].submitted, "提交失败的序号不应标记为已提交")
        await bad_plugin.terminate()

        # 13. probe：空 URL 只校验 key，不创建任务
        probe_settings = PluginSettings.from_config(
            {"server_url": base, "open_download_key": "test-key"}
        )
        probe_client = OpenDownloadClient(plugin._ensure_session(), probe_settings)
        await probe_client.probe()

        # 14. RangPic 图床：管理员登录、expires_hours=1、返回直链
        rangpic_client = ImageHostClient(
            plugin._ensure_session(),
            PluginSettings.from_config(config),
            endpoints=plugin._image_host_endpoints,
        )
        rangpic_res = await rangpic_client.upload(b"\xff\xd8\xfftest", filename="p.jpg")
        check(rangpic_res.provider == "rangpic" and "/i/" in rangpic_res.url, f"RangPic 上传异常：{rangpic_res}")
        check(state.rangpic_logins[-1] == {"username": "test-admin", "password": "test-pass"}, "图床未使用配置的账号登录")
        check(state.upload_calls[-1]["fields"].get("expires_hours") == "1", "过期时间未传 1 小时")
    finally:
        await plugin.terminate()
        await runner.cleanup()


def test_config_keywords_mojibake_repair() -> None:
    l1 = [word.encode("utf-8").decode("latin-1") for word in ("排行榜", "日榜", "rank")]
    l2 = [word.encode("utf-8").decode("latin-1") for word in l1]
    for sample in (l1, l2):
        settings = PluginSettings.from_config({"trigger_keywords": sample})
        check(
            settings.trigger_keywords == ("排行榜", "日榜", "rank"),
            f"触发词乱码修复失败：{settings.trigger_keywords}",
        )
    check(PluginSettings.from_config({"trigger_keywords": []}).trigger_keywords == (), "显式清空应保持为空")


async def main() -> None:
    test_parsing()
    test_padded_layout()
    test_config_keywords_mojibake_repair()
    await test_flow()
    print("ALL TESTS PASSED")


if __name__ == "__main__":
    asyncio.run(main())

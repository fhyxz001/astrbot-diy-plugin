"""虾萌搜图插件逻辑测试：指令解析、AI 过滤、排序/同作者限2、
图片 URL 代理替换、响应解析。stub 掉 astrbot 后直接 import main。
运行：python3 -m pytest tests/ 或 python3 tests/test_sharemoe_logic.py
"""
import asyncio
import sys
import time
import types
from datetime import date
from pathlib import Path

# ---- stub astrbot ----
astrbot = types.ModuleType("astrbot")
api = types.ModuleType("astrbot.api")
api.AstrBotConfig = dict
api.logger = types.SimpleNamespace(
    info=lambda *a, **k: None, warning=lambda *a, **k: None,
    exception=lambda *a, **k: None)
event_mod = types.ModuleType("astrbot.api.event")
event_mod.AstrMessageEvent = object
event_mod.MessageChain = object
event_mod.filter = types.SimpleNamespace(
    command=lambda *a, **k: (lambda fn: fn))
star_mod = types.ModuleType("astrbot.api.star")
star_mod.Context = object
star_mod.Star = object
star_mod.register = lambda *a, **k: (lambda cls: cls)
sys.modules.update({
    "astrbot": astrbot, "astrbot.api": api,
    "astrbot.api.event": event_mod, "astrbot.api.star": star_mod,
})
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import main as m  # noqa: E402

TODAY = date(2026, 12, 14)


def raw(id, bookmarks=100, artist=1, created="2026-12-01", tags=None,
        xrestrict=0, tools=None):
    return {
        "id": id, "artistId": artist, "title": f"作品{id}", "type": "illust",
        "artistPreView": {"id": artist, "name": f"作者{artist}"},
        "tags": [{"name": t, "translatedName": ""} for t in (tags or ["丛雨"])],
        "tools": tools or [],
        "imageUrls": [{
            "large": f"https://i.pximg.net/c/600x1200_90_webp/img-master/img/x/{id}_p0_master1200.jpg",
            "original": f"https://i.pximg.net/img-original/img/x/{id}_p0.jpg",
        }],
        "createDate": created, "pageCount": 1,
        "totalBookmarks": bookmarks, "totalView": bookmarks * 10,
        "xrestrict": xrestrict, "sanityLevel": 2,
    }


def test_parse_command():
    assert m.parse_search_command("搜图 丛雨") == ("丛雨", 5)
    assert m.parse_search_command("搜图 丛雨巫女服 3张") == ("丛雨巫女服", 3)
    assert m.parse_search_command("搜图 丛雨 99张") == ("丛雨", 20)
    assert m.parse_search_command("搜图", 7) == ("", 7)
    assert m.parse_search_command("搜图 2024") == ("2024", 5)  # 纯数字不吃


def test_ai_filter():
    assert m.is_ai_illust(raw(1, tags=["AI生成", "丛雨"]))
    assert m.is_ai_illust(raw(2, tags=["AIイラスト"]))
    assert m.is_ai_illust(raw(3, tools=["NovelAI"]))
    assert not m.is_ai_illust(raw(4, tags=["丛雨", "巫女"]))


def test_select_sort_and_artist_limit():
    items = [
        raw(1, bookmarks=100, artist=1),
        raw(2, bookmarks=5000, artist=1),
        raw(3, bookmarks=4000, artist=1),   # 同作者第3张应被限掉
        raw(4, bookmarks=3000, artist=2),
        raw(5, bookmarks=9999, artist=3, tags=["AI生成"]),  # AI 排除
        raw(6, bookmarks=8888, artist=4, xrestrict=1),      # R18 默认跳过
    ]
    picked = m.select_illusts(items, 5, today=TODAY)
    assert [p.id for p in picked] == [2, 3, 4]  # 同作者限2，id=1 被限掉
    picked_r18 = m.select_illusts(items, 5, allow_r18=True, today=TODAY)
    assert picked_r18[0].id == 6


def test_recency_weight():
    old_hot = raw(1, bookmarks=2000, artist=1, created="2025-01-01")
    new_warm = raw(2, bookmarks=1500, artist=2, created="2026-12-13")
    picked = m.select_illusts([old_hot, new_warm], 2, today=TODAY)
    assert picked[0].id == 2  # 近期加权后新图优先


def test_min_bookmarks_and_dedupe():
    items = [raw(1, bookmarks=10), raw(1, bookmarks=10), raw(2, bookmarks=500)]
    picked = m.select_illusts(items, 5, min_bookmarks=100, today=TODAY)
    assert [p.id for p in picked] == [2]


def test_proxy_urls():
    urls = m.proxy_image_urls("https://i.pximg.net/img-original/img/x/1_p0.jpg")
    assert urls[0] == "https://o.edcms.pw/img-original/img/x/1_p0.jpg"
    assert urls[1] == "https://i.pixiv.re/img-original/img/x/1_p0.jpg"
    assert urls[2].startswith("https://i.pximg.net/")
    assert m.proxy_image_urls("https://example.com/a.jpg") == ["https://example.com/a.jpg"]
    assert m.proxy_image_urls("") == []


def test_parse_response_shapes():
    assert len(m.parse_search_response([raw(1), raw(2)])) == 2
    assert len(m.parse_search_response({"data": [raw(1)]})) == 1
    assert len(m.parse_search_response({"data": {"items": [raw(1)]}})) == 1
    assert m.parse_search_response({"message": "ok"}) == []
    try:
        m.parse_search_response({"message": "账户未登录"})
        raise AssertionError("应抛 auth 错误")
    except m.ShareMoeError as exc:
        assert exc.auth


def test_parse_illust_and_manifest():
    illust = m.parse_illust(raw(123, bookmarks=456))
    assert illust.pixiv_url == "https://www.pixiv.net/artworks/123"
    text = m.format_manifest("丛雨", [illust])
    assert "作品123" in text and "收藏 456" in text
    assert "https://www.pixiv.net/artworks/123" in text
    assert m.parse_illust({"id": "x"}) is None
    assert m.parse_illust({"id": 1, "imageUrls": []}) is None


def test_settings():
    s = m.Settings.from_config({
        "sharemoe_token": " abc ", "default_count": 99,
        "min_bookmarks": -5, "allow_r18": True,
        "allowed_user_ids": "111, 222"})
    assert s.sharemoe_token == "abc" and s.configured
    assert s.default_count == 20 and s.min_bookmarks == 0 and s.allow_r18
    assert s.allowed_user_ids == frozenset({"111", "222"})


def test_search_tier_widening():
    """近90天不够时放宽档位补齐，且不重复。"""
    client = m.ShareMoeClient("dummy")
    calls = []

    def fake_page(keyword, page=1, *, begin_date="", min_bookmarks=0):
        calls.append(begin_date)
        if page > 1:
            return []
        if begin_date == "2026-09-15":      # 近90天档
            return [raw(1, bookmarks=900, artist=1), raw(2, bookmarks=800, artist=2)]
        return [raw(2, bookmarks=800, artist=2),   # 重复，应去重
                raw(3, bookmarks=700, artist=3),
                raw(4, bookmarks=600, artist=4),
                raw(5, bookmarks=500, artist=5)]

    client.search_page = fake_page
    picked = client.search("丛雨", 5, today=TODAY)
    assert [p.id for p in picked] == [1, 2, 3, 4, 5]
    assert calls[0] == "2026-09-15"




def test_rangpic_extract_direct_url():
    base = "http://1.2.3.4:17777"
    # 真实 RangPic 响应形状
    payload = {"results": [{"image": {"links": {
        "bbcode": "[img]/i/abc123.jpg[/img]"}}}]}
    assert m.extract_direct_url(payload, base) == f"{base}/i/abc123.jpg"
    assert m.extract_direct_url(
        {"data": {"links": {"direct": "https://img.example.com/i/x.png"}}},
        base) == "https://img.example.com/i/x.png"
    assert m.extract_direct_url(
        {"links": {"markdown": "![a](/i/y.webp)"}}, base) == f"{base}/i/y.webp"
    assert m.extract_direct_url(
        {"url": "https://img.example.com/pic.jpg"}, base) \
        == "https://img.example.com/pic.jpg"
    # 页面链接不冒充直链
    assert m.extract_direct_url({"url": f"{base}/image/123"}, base) == ""
    assert m.extract_direct_url({"status": True}, base) == ""
    assert m.extract_direct_url(None, base) == ""


def test_r18_routing():
    """R18 分流：上传成功给直链；未配置/失败不直发（无链接+标注）。"""
    illust = m.parse_illust(raw(9, xrestrict=1))
    assert illust.is_r18

    class FakeClient:
        def upload_bytes(self, data, filename):
            assert data == b"img" and filename == "pixiv_9.jpg"
            return "http://1.2.3.4:17777/i/abc.jpg"

    link, note = m.resolve_r18_link(illust, b"img", ".jpg", FakeClient())
    assert link == "http://1.2.3.4:17777/i/abc.jpg" and note == ""

    link, note = m.resolve_r18_link(illust, b"img", ".jpg", None)
    assert link == "" and "未配置" in note and "未直发" in note

    class FailClient:
        def upload_bytes(self, data, filename):
            raise m.RangPicError("图床请求失败 HTTP 500")

    link, note = m.resolve_r18_link(illust, b"img", ".jpg", FailClient())
    assert link == "" and "上传失败" in note and "未直发" in note

    # 清单：R18 条目带直链标注；失败条目只给原帖链接
    ok_text = m.format_manifest("kw", [illust], {9: link or "http://h/i/a.jpg"})
    assert "[R18]" in ok_text and "图床直链：http://h/i/a.jpg" in ok_text
    fail_text = m.format_manifest("kw", [illust], {}, {9: note})
    assert "图床直链" not in fail_text
    assert "https://www.pixiv.net/artworks/9" in fail_text


def test_non_r18_unchanged_and_filtered_stats():
    items = [raw(1, bookmarks=100), raw(2, bookmarks=999, xrestrict=1)]
    stats = {}
    picked = m.select_illusts(items, 5, today=TODAY, stats=stats)
    assert [p.id for p in picked] == [1] and not picked[0].is_r18
    assert stats.get("filtered_r18") == 1
    text = m.format_manifest("kw", picked)
    assert "[R18]" not in text and "图床直链" not in text


def test_rangpic_settings():
    s = m.Settings.from_config({
        "rangpic_base_url": "http://1.2.3.4:17777/",
        "rangpic_token": " tok "})
    assert s.rangpic_base_url == "http://1.2.3.4:17777"
    assert s.rangpic_configured
    s2 = m.Settings.from_config({
        "rangpic_base_url": "http://h", "rangpic_username": "u",
        "rangpic_password": "p"})
    assert s2.rangpic_configured
    assert not m.Settings.from_config({"rangpic_base_url": "http://h"}) \
        .rangpic_configured
    assert not m.Settings.from_config({}).rangpic_configured
    # 未配置时 upload 直接抛错，不发请求
    try:
        m.RangPicClient(m.Settings()).upload_bytes(b"x", "a.jpg")
        raise AssertionError("应抛未配置错误")
    except m.RangPicError as exc:
        assert "未配置" in str(exc)


def _fake_plugin(sent):
    plugin = m.ShareMoeSearchPlugin.__new__(m.ShareMoeSearchPlugin)
    plugin.config = {"sharemoe_token": "tok"}
    plugin._data_dir = Path("/tmp/sharemoe-test-data")

    async def send_text(session, text):
        sent.append(("text", text))

    async def send_image(session, path):
        sent.append(("image", str(path)))

    plugin._send_text = send_text
    plugin._send_image = send_image
    return plugin


class _FakeEvent:
    unified_msg_origin = "test:FriendMessage:1"

    def get_message_str(self):
        return "搜图 丛雨"

    def get_sender_id(self):
        return "1"

    def stop_event(self):
        pass

    def plain_result(self, text):
        return text


def test_manifest_before_download_and_concurrent(monkeypatch=None):
    """清单先于图片发送；下载并发（5 张各睡 0.3s，总耗时远小于串行）。"""
    sent = []
    plugin = _fake_plugin(sent)
    illusts = [m.parse_illust(raw(i, bookmarks=1000 - i, artist=i))
               for i in range(1, 6)]

    class FakeClient:
        def __init__(self, token, proxy=None):
            pass

        def search(self, keyword, count, **kw):
            return illusts

        def download_image(self, illust, image_size="large"):
            assert image_size == "large"
            time.sleep(0.3)
            return b"img", ".jpg"

    orig = m.ShareMoeClient
    m.ShareMoeClient = FakeClient
    try:
        stage = {"text": "搜索"}
        t0 = time.monotonic()
        asyncio.run(plugin._do_search(
            _FakeEvent(), m.Settings(sharemoe_token="tok"),
            "丛雨", 5, stage))
        elapsed = time.monotonic() - t0
    finally:
        m.ShareMoeClient = orig
    assert sent[0][0] == "text" and "找到了 5 张" in sent[0][1]
    assert [k for k, _ in sent[1:]] == ["image"] * 5
    assert elapsed < 1.0, f"并发下载应远快于串行 1.5s，实际 {elapsed:.2f}s"
    assert stage["text"] == "完成"


def test_image_bridge_preserves_manifest_numbers():
    import tempfile
    from unittest.mock import patch
    plugin = _fake_plugin([])
    items = [m.parse_illust(raw(i, artist=i)) for i in range(1, 4)]
    delivered = []

    class Client:
        def __init__(self, *args, **kwargs):
            self.download_urls = {3: 'https://example.org/3.jpg'}

        def search(self, *args, **kwargs):
            return items

        def download_image(self, item, size):
            if item.id == 1:
                raise ValueError('missing image')
            return bytes([item.id]), '.jpg'

    async def send_image(session, path):
        return path.stem == 'pixiv_3'

    class Bridge:
        def sent(self, *args, title):
            delivered.append((*args, title))

    plugin._image_bridge = Bridge()
    plugin._send_image = send_image
    with tempfile.TemporaryDirectory() as tmp, patch.object(m, 'ShareMoeClient', Client):
        plugin._data_dir = Path(tmp)
        asyncio.run(plugin._do_search(_FakeEvent(), m.Settings(sharemoe_token='tok'),
                                      '丛雨', 3, {'batch': 'fixture'}))
    assert delivered == [('fixture', 3, b'\x03', 'https://example.org/3.jpg', '作品3')]


def test_watchdog_reports_stage():
    """整体超时兜底：超过阈值先回报当前阶段，不无限沉默。"""
    sent = []
    plugin = _fake_plugin(sent)

    async def slow_do_search(event, settings, keyword, count, stage):
        stage["text"] = "下载图片（5 张并发）"
        await asyncio.sleep(0.6)

    plugin._do_search = slow_do_search
    orig = m.OVERALL_WATCHDOG
    m.OVERALL_WATCHDOG = 0.1
    try:
        async def run():
            results = []
            async for r in plugin.search(_FakeEvent()):
                results.append(r)
            return results
        results = asyncio.run(run())
    finally:
        m.OVERALL_WATCHDOG = orig
    assert "稍等" in results[0]
    assert any("下载图片" in text for kind, text in sent if kind == "text")


def test_image_size_setting():
    assert m.Settings.from_config({}).image_size == "large"
    assert m.Settings.from_config(
        {"image_size": "original"}).image_size == "original"
    assert m.Settings.from_config(
        {"image_size": "bogus"}).image_size == "large"
    # large 优先时下载候选第一位是 large 的代理地址
    illust = m.parse_illust(raw(1))
    urls = []
    for u in (illust.image_url, illust.original_url):
        urls.extend(m.proxy_image_urls(u))
    assert "master1200" in urls[0]


def test_proxy_parse_and_mask():
    assert m.parse_proxy_url("") is None
    assert m.parse_proxy_url(None) is None
    assert m.parse_proxy_url("  ") is None
    p = m.parse_proxy_url("http://192.168.1.10:7890")
    assert (p.scheme, p.host, p.port) == ("http", "192.168.1.10", 7890)
    assert p.display == "http://192.168.1.10:7890"
    p = m.parse_proxy_url("http://user:p%40ss@proxy.local:8080/")
    assert p.username == "user" and p.password == "p@ss"
    # 脱敏：display 不含账号密码；urllib_url 含认证且已转义
    assert "user" not in p.display and "p@ss" not in p.display
    assert p.urllib_url() == "http://user:p%40ss@proxy.local:8080"
    p = m.parse_proxy_url("socks5://u:p@[::1]:7891")
    assert p.scheme == "socks5" and p.host == "::1"
    assert p.display == "socks5://[::1]:7891"
    assert m.parse_proxy_url("socks5h://h:1").scheme == "socks5"
    # 友好报错：缺协议头/https/不支持协议/缺端口/带路径
    for bad in ("192.168.1.10:7890", "https://h:7890", "ftp://h:21",
                "http://h", "http://h:99999", "http://h:7890/path",
                "socks5://h:7891?x=1"):
        try:
            m.parse_proxy_url(bad)
            raise AssertionError(f"应报错：{bad}")
        except m.ShareMoeError as exc:
            assert str(exc)


def test_proxy_opener_injection():
    import urllib.request as ur
    # 直连：显式空 ProxyHandler 抑制环境变量代理
    # （urllib 会把空 ProxyHandler 丢掉，结果即无任何代理 handler）
    opener = m.build_opener(None)
    assert not any(isinstance(h, ur.ProxyHandler) and h.proxies
                   for h in opener.handlers)
    # http 代理：http/https 目标都走同一代理（含认证）
    proxy = m.parse_proxy_url("http://user:pass@192.168.1.10:7890")
    opener = m.build_opener(proxy)
    handlers = [h for h in opener.handlers
                if isinstance(h, ur.ProxyHandler)]
    assert handlers[0].proxies == {
        "http": "http://user:pass@192.168.1.10:7890",
        "https": "http://user:pass@192.168.1.10:7890"}
    # socks5：注入手写 handler，无 ProxyHandler
    proxy = m.parse_proxy_url("socks5://192.168.1.10:7891")
    opener = m.build_opener(proxy)
    assert any(isinstance(h, m._Socks5HTTPHandler) for h in opener.handlers)
    assert any(isinstance(h, m._Socks5HTTPSHandler) for h in opener.handlers)
    assert not any(isinstance(h, ur.ProxyHandler) for h in opener.handlers)
    # 客户端/图床接线：图床默认直连，rangpic_use_proxy 才走代理
    client = m.ShareMoeClient("tok", proxy=proxy)
    assert client.proxy is proxy
    settings = m.Settings.from_config({
        "proxy_url": " socks5://192.168.1.10:7891 ",
        "rangpic_base_url": "http://h:1", "rangpic_token": "t"})
    assert settings.proxy_config().scheme == "socks5"
    assert not settings.rangpic_use_proxy
    assert m.RangPicClient(settings, proxy=proxy).proxy is None
    settings2 = m.Settings.from_config({
        "proxy_url": "http://h:7890", "rangpic_use_proxy": True,
        "rangpic_base_url": "http://h:1", "rangpic_token": "t"})
    assert m.RangPicClient(
        settings2, proxy=settings2.proxy_config()).proxy is not None
    # 错误提示脱敏
    hint = m.proxy_error_hint(m.parse_proxy_url("http://u:secret@h:7890"))
    assert "secret" not in hint and "http://h:7890" in hint
    assert "proxy_url" in m.proxy_error_hint(None)


def test_socks5_handshake_integration():
    """本地假 SOCKS5 服务器（带账号密码认证）转发到本地 HTTP 服务，
    经插件 opener 请求假域名，验证手写 CONNECT 全链路。"""
    import http.server
    import socket
    import threading

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            body = b"socks-ok"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    http_port = httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    seen = {}

    def socks_server(listener):
        conn, _ = listener.accept()
        with conn:
            ver, nmethods = m._recv_exactly(conn, 2)
            methods = m._recv_exactly(conn, nmethods)
            assert ver == 5 and 2 in methods
            conn.sendall(b"\x05\x02")                    # 选账号密码认证
            aver, ulen = m._recv_exactly(conn, 2)
            user = m._recv_exactly(conn, ulen)
            plen = m._recv_exactly(conn, 1)[0]
            passwd = m._recv_exactly(conn, plen)
            seen["auth"] = (user, passwd)
            conn.sendall(b"\x01\x00")
            ver, cmd, _, atyp = m._recv_exactly(conn, 4)
            assert (ver, cmd, atyp) == (5, 1, 3)         # CONNECT+域名
            dlen = m._recv_exactly(conn, 1)[0]
            seen["dest"] = m._recv_exactly(conn, dlen).decode()
            seen["port"] = int.from_bytes(m._recv_exactly(conn, 2), "big")
            upstream = socket.create_connection(("127.0.0.1", http_port))
            conn.sendall(b"\x05\x00\x00\x01\x7f\x00\x00\x01\x00\x00")

            def pump(src, dst):
                try:
                    while True:
                        data = src.recv(65536)
                        if not data:
                            break
                        dst.sendall(data)
                except OSError:
                    pass
                finally:
                    try:
                        dst.shutdown(socket.SHUT_WR)
                    except OSError:
                        pass

            t = threading.Thread(target=pump, args=(conn, upstream),
                                 daemon=True)
            t.start()
            pump(upstream, conn)

    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    socks_port = listener.getsockname()[1]
    threading.Thread(target=socks_server, args=(listener,),
                     daemon=True).start()
    try:
        proxy = m.parse_proxy_url(
            f"socks5://alice:wonder@127.0.0.1:{socks_port}")
        opener = m.build_opener(proxy)
        with opener.open(f"http://example.test:{http_port}/x",
                         timeout=5) as resp:
            assert resp.read() == b"socks-ok"
        assert seen["auth"] == (b"alice", b"wonder")
        assert seen["dest"] == "example.test" and seen["port"] == http_port
    finally:
        httpd.shutdown()
        listener.close()


def test_seen_history_and_dedupe():
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        hist = m.SeenHistory(Path(tmp) / "seen.json", max_per_key=3)
        hist.add("sess1", "丛雨", [1, 2])
        assert hist.get("sess1", "丛雨") == {1, 2}
        hist.add("sess1", " 丛雨 ", [2, 3, 4])
        # max_per_key=3 trims oldest
        assert hist.get("sess1", "丛雨") == {2, 3, 4}
        # reload from disk
        hist2 = m.SeenHistory(Path(tmp) / "seen.json", max_per_key=3)
        assert hist2.get("sess1", "丛雨") == {2, 3, 4}
        assert hist2.clear("sess1", "丛雨") == 3
        assert hist2.get("sess1", "丛雨") == set()


def test_tag_matching_and_danbooru_r18():
    assert m.extract_r18_flag("芙宁娜 R18") == ("芙宁娜", True)
    assert m.extract_r18_flag("r-18 巨乳") == ("巨乳", True)
    assert m.extract_r18_flag("丛雨") == ("丛雨", False)

    # Tag relevance filtering rejects unrelated items
    items = [
        raw(1, bookmarks=9999, artist=1, tags=["東雲絵名"]),
        raw(2, bookmarks=100, artist=2, tags=["巨乳"]),
    ]
    stats = {}
    picked = m.select_illusts(items, 5, today=TODAY, match_keywords=["巨乳"], stats=stats)
    assert [p.id for p in picked] == [2]
    assert stats["filtered_mismatch"] == 1

    # Danbooru parsing + rating:e force_r18 + image proxy
    db_raw = {
        "id": 88888,
        "title": "",
        "tags": [{"name": "furina_(genshin_impact)"}, {"name": "large_breasts"}],
        "imageUrls": [{"large": "https://cdn.donmai.us/sample/abc.jpg"}],
        "rating": "e",
        "xrestrict": 0,
    }
    illust = m.parse_illust(db_raw, default_source="danbooru", force_r18=True)
    assert illust is not None and illust.is_r18
    assert illust.source == "danbooru"
    assert illust.pixiv_url == "https://danbooru.donmai.us/posts/88888"
    urls = m.proxy_image_urls(illust.image_url)
    assert urls[0] == "https://pixivic.com/danbooru-image/sample/abc.jpg"
    assert urls[1] == "https://cdn.donmai.us/sample/abc.jpg"
    assert m._matches_any_keyword(db_raw, ["furina_(genshin_impact)"])
    assert m._is_valid_image_bytes(b"\xff\xd8\xff\xe0" + b"0" * 16)
    assert not m._is_valid_image_bytes(b"<html>403</html>")


def test_tag_resolver_and_ai_cleanup():
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        res = m.TagResolver(Path(tmp) / "aliases.json")
        mapped, exact, _ = res.resolve_local("丛雨")
        assert exact and "ムラサメ" in mapped
        res.set_alias("测试词", "test_tag")
        assert res.resolve_local("测试词")[:2] == ("test_tag", True)
        assert res.remove_alias("测试词")
    assert m._clean_ai_tag_response("Tag: #サンドローネ") == "サンドローネ"
    assert m._clean_ai_tag_response("抱歉，我无法回答这个问题。") == ""


if __name__ == "__main__":
    tests = [(n, f) for n, f in sorted(globals().items())
             if n.startswith("test_") and callable(f)]
    for name, fn in tests:
        fn()
        print(f"PASS {name}")
    print(f"{len(tests)} tests passed")

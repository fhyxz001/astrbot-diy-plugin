"""AstrBot 插件：直接调用虾萌 ShareMoe 接口搜 Pixiv 图并返回聊天框。

替代旧的 Muse 轮询链路（astrbot_plugin_muse_pixiv + VPS 队列）：
聊天里发「搜图 <关键词> [N张]」→ 本插件带主人虾萌账号 token 调
https://pix.ipv4.host/illustrations/all-sources 搜索（mode=hot 热门
优先、beginDate 近 90 天）→ 本地过滤 AI 生成图与成人向、按收藏数+
近期加权排序、同作者最多 2 张 → 经图片代理 o.edcms.pw 下载图片
字节 → 先发清单文字，再逐张发图回原会话。全程不经过 Muse。
成人向（xrestrict>0）作品不直接发图：先上传主人自建 RangPic 图床，
清单里附直链；图床未配置/上传失败也绝不回退直发，只给原帖链接。

虾萌登录接口需要图形验证码，插件无法自动登录；token 由主人在
浏览器登录 pixivic.com 后从 localStorage 取出填入配置（见 README）。
token 失效时插件会回复提示重新获取。

出站请求可走代理（配置 proxy_url）：支持 http://host:port、
http://user:pass@host:port、socks5://[user:pass@]host:port，
作用于虾萌 API 搜索与图片下载；RangPic 上传默认直连，
rangpic_use_proxy 打开才走代理。留空=全部直连（不读环境变量代理）。

纯标准库实现（urllib + asyncio.to_thread），无第三方依赖；
SOCKS5 为标准库手写 CONNECT（见下方 _socks5_connect）。
"""
from __future__ import annotations

import asyncio
import functools
import gzip
import http.client
import http.cookiejar
import json
import mimetypes
import math
import re
import shutil
import socket
import ssl
import struct
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.star import Context, Star, register

try:
    from astrbot.api.message_components import Image as CompImage
    from astrbot.api.message_components import Plain
except Exception:  # pragma: no cover
    CompImage = Plain = None  # type: ignore

try:
    from astrbot.core.utils.astrbot_path import get_astrbot_plugin_data_path
except Exception:  # pragma: no cover
    def get_astrbot_plugin_data_path() -> str:
        return str(Path.cwd() / "data" / "plugin_data")


PLUGIN_NAME = "astrbot_plugin_sharemoe_search"
PLUGIN_VERSION = "1.3.0"
API_BASE = "https://pix.ipv4.host"
IMAGE_PROXY_HOSTS = ("https://o.edcms.pw", "https://i.pixiv.re")
USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
              "AppleWebKit/537.36 (KHTML, like Gecko) "
              "Chrome/131.0.0.0 Safari/537.36")
RECENT_DAYS = 90          # 近期热门：先只搜近 90 天
WIDEN_DAYS = 365          # 不够再放宽到近一年
PAGE_SIZE = 30
MAX_PAGES = 5             # 每档最多翻 5 页（凑够数量立即停，仅重复搜图时向后翻页）
MAX_HISTORY_PER_KEY = 500 # 每个会话+关键词最多保留的历史去重 ID 数
MAX_IMAGE_BYTES = 15 * 1024 * 1024
SEARCH_TIMEOUT = 15.0        # 单次搜索请求超时（秒）
IMAGE_HOST_TIMEOUT = 15.0    # 单个图片代理 host 超时（秒）
IMAGE_TOTAL_BUDGET = 45.0    # 单图下载总预算（含代理回退，秒）
OVERALL_WATCHDOG = 120.0     # 整体超时兜底：超过先回报卡在哪一步
AI_TAG_TIMEOUT = 12.0        # 调用 AstrBot AI 转换 Tag 超时（秒）
LOG_PREFIX = "[sharemoe_search]"



class ShareMoeError(Exception):
    """虾萌接口错误；auth=True 表示 token 未填/失效。"""

    def __init__(self, message: str, auth: bool = False):
        super().__init__(message)
        self.auth = auth


# --------------------------------------------------------------------- 代理
@dataclass(frozen=True)
class ProxyConfig:
    """解析后的代理配置。display 只含 scheme://host:port，绝不带账号
    密码，日志/状态回复一律用 display。"""
    scheme: str               # "http" 或 "socks5"
    host: str
    port: int
    username: str = ""
    password: str = ""

    @property
    def display(self) -> str:
        host = f"[{self.host}]" if ":" in self.host else self.host
        return f"{self.scheme}://{host}:{self.port}"

    def urllib_url(self) -> str:
        """给 urllib ProxyHandler 用的完整 URL（含认证，仅内部使用）。"""
        auth = ""
        if self.username:
            auth = urllib.parse.quote(self.username, safe="")
            if self.password:
                auth += ":" + urllib.parse.quote(self.password, safe="")
            auth += "@"
        host = f"[{self.host}]" if ":" in self.host else self.host
        return f"http://{auth}{host}:{self.port}"


def parse_proxy_url(raw: Any) -> ProxyConfig | None:
    """解析 proxy_url 配置；空返回 None（直连）。

    支持 http://host:port、http://user:pass@host:port、
    socks5://[user:pass@]host:port（socks5h 同义，DNS 均在代理端
    解析）。格式不对抛 ShareMoeError 给友好提示，不假装支持。
    """
    text = str(raw or "").strip()
    if not text:
        return None
    if "://" not in text:
        raise ShareMoeError(
            f"代理地址格式不对：「{text}」缺少协议头，请写成 "
            "http://192.168.1.10:7890 或 socks5://192.168.1.10:7891")
    parsed = urllib.parse.urlparse(text)
    scheme = parsed.scheme.lower()
    if scheme in ("socks5", "socks5h"):
        scheme = "socks5"
    elif scheme == "https":
        raise ShareMoeError(
            "代理协议请用 http:// 或 socks5://（填 http 代理时 https "
            "目标也会经 CONNECT 隧道加密传输，不用写 https://）")
    elif scheme != "http":
        raise ShareMoeError(
            f"不支持的代理协议「{parsed.scheme}」，只支持 http:// 与 "
            "socks5://，如 http://192.168.1.10:7890")
    if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        raise ShareMoeError(
            "代理地址不要带路径/参数，只写 scheme://[账号:密码@]host:port，"
            f"如 http://192.168.1.10:7890（当前填的是「{text}」）")
    host = parsed.hostname or ""
    if not host:
        raise ShareMoeError(
            f"代理地址缺少主机名：「{text}」，请写成 http://192.168.1.10:7890")
    try:
        port = parsed.port
    except ValueError:
        port = None
    if not port or not (1 <= port <= 65535):
        raise ShareMoeError(
            f"代理地址缺少有效端口：「{text}」，请写成 http://192.168.1.10:7890")
    username = urllib.parse.unquote(parsed.username or "")
    password = urllib.parse.unquote(parsed.password or "")
    if len(username.encode()) > 255 or len(password.encode()) > 255:
        raise ShareMoeError("代理账号/密码太长（超过 255 字节）")
    return ProxyConfig(scheme=scheme, host=host, port=port,
                       username=username, password=password)


def _recv_exactly(sock: socket.socket, count: int) -> bytes:
    data = b""
    while len(data) < count:
        chunk = sock.recv(count - len(data))
        if not chunk:
            raise OSError("SOCKS5 代理连接被关闭")
        data += chunk
    return data


_SOCKS5_REPLIES = {
    1: "代理通用失败", 2: "代理不允许连接", 3: "目标网络不可达",
    4: "目标主机不可达", 5: "目标拒绝连接", 6: "TTL 过期",
    7: "代理不支持该命令", 8: "代理不支持该地址类型",
}


def _socks5_connect(proxy: ProxyConfig, dest_host: str, dest_port: int,
                    timeout: float | None) -> socket.socket:
    """经 SOCKS5 代理 CONNECT 到目标，返回已连通的 socket。

    标准库手写 RFC 1928/1929：无认证或账号密码认证；目标域名以
    域名形式发给代理（远程 DNS，socks5h 语义），本机不解析。
    """
    sock = socket.create_connection((proxy.host, proxy.port), timeout=timeout)
    try:
        methods = b"\x00\x02" if proxy.username else b"\x00"
        sock.sendall(b"\x05" + bytes([len(methods)]) + methods)
        ver, method = _recv_exactly(sock, 2)
        if ver != 5 or method == 0xFF:
            raise OSError("SOCKS5 代理握手失败（无可用认证方式）")
        if method == 2:
            user = proxy.username.encode()
            passwd = proxy.password.encode()
            sock.sendall(b"\x01" + bytes([len(user)]) + user
                         + bytes([len(passwd)]) + passwd)
            _, status = _recv_exactly(sock, 2)
            if status != 0:
                raise OSError("SOCKS5 代理账号密码认证失败")
        elif method != 0:
            raise OSError(f"SOCKS5 代理返回未知认证方式 {method}")
        try:
            host_bytes = dest_host.encode("idna")
        except (UnicodeError, ValueError):
            host_bytes = dest_host.encode()
        if len(host_bytes) > 255:
            raise OSError("目标域名太长")
        sock.sendall(b"\x05\x01\x00\x03" + bytes([len(host_bytes)])
                     + host_bytes + struct.pack("!H", dest_port))
        ver, reply, _, atyp = _recv_exactly(sock, 4)
        if ver != 5:
            raise OSError("SOCKS5 代理响应异常")
        if atyp == 1:
            _recv_exactly(sock, 4)
        elif atyp == 3:
            _recv_exactly(sock, _recv_exactly(sock, 1)[0])
        elif atyp == 4:
            _recv_exactly(sock, 16)
        else:
            raise OSError("SOCKS5 代理响应地址类型异常")
        _recv_exactly(sock, 2)      # BND.PORT
        if reply != 0:
            raise OSError("SOCKS5 代理连接目标失败："
                          + _SOCKS5_REPLIES.get(reply, f"错误码 {reply}"))
        return sock
    except Exception:
        sock.close()
        raise


class _Socks5HTTPConnection(http.client.HTTPConnection):
    def __init__(self, host, *args, proxy: ProxyConfig, **kwargs):
        super().__init__(host, *args, **kwargs)
        self._proxy = proxy

    def connect(self):
        self.sock = _socks5_connect(
            self._proxy, self.host, self.port, self.timeout)
        if self._tunnel_host:
            self._tunnel()


class _Socks5HTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, host, *args, proxy: ProxyConfig, **kwargs):
        super().__init__(host, *args, **kwargs)
        self._proxy = proxy

    def connect(self):
        sock = _socks5_connect(
            self._proxy, self.host, self.port, self.timeout)
        if self._tunnel_host:
            self.sock = sock
            self._tunnel()
            sock = self.sock
        context = self._context or ssl.create_default_context()
        self.sock = context.wrap_socket(sock, server_hostname=self.host)


class _Socks5HTTPHandler(urllib.request.HTTPHandler):
    def __init__(self, proxy: ProxyConfig):
        super().__init__()
        self._proxy = proxy

    def http_open(self, req):
        return self.do_open(
            functools.partial(_Socks5HTTPConnection, proxy=self._proxy), req)


class _Socks5HTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self, proxy: ProxyConfig):
        super().__init__()
        self._proxy = proxy

    def https_open(self, req):
        return self.do_open(
            functools.partial(_Socks5HTTPSConnection, proxy=self._proxy),
            req, context=self._context)


def build_opener(proxy: ProxyConfig | None, *extra_handlers):
    """按代理配置建 opener。proxy=None 时显式 ProxyHandler({}) 直连，
    不受环境变量 http_proxy 等影响；http 代理走 ProxyHandler
    （https 目标自动 CONNECT）；socks5 走手写 handler。"""
    if proxy is None:
        handlers = [urllib.request.ProxyHandler({})]
    elif proxy.scheme == "socks5":
        # ProxyHandler({}) 抑制 build_opener 自动加的环境变量代理，
        # 否则请求会先被环境 http_proxy 劫走、根本到不了 SOCKS5。
        handlers = [urllib.request.ProxyHandler({}),
                    _Socks5HTTPHandler(proxy), _Socks5HTTPSHandler(proxy)]
    else:
        url = proxy.urllib_url()
        handlers = [urllib.request.ProxyHandler({"http": url, "https": url})]
    return urllib.request.build_opener(*handlers, *extra_handlers)


def proxy_error_hint(proxy: ProxyConfig | None) -> str:
    """连接失败时附带的排查提示（脱敏，只含 host:port）。"""
    if proxy is None:
        return "（当前直连，若 NAS 直连不通可在插件配置 proxy_url 走代理）"
    return f"（已配置代理 {proxy.display}，请检查代理是否可用/地址端口是否正确）"


# --------------------------------------------------------------------- 解析
_COUNT_RE = re.compile(r"(?:\s(\d{1,2})\s*(?:张|幅|枚|个)?|\s*(\d{1,2})\s*(?:张|幅|枚|个))\s*$")


def parse_search_command(text: str, default_count: int = 5) -> tuple[str, int]:
    """解析「搜图 丛雨巫女服 3张」→ (关键词, 数量)。数量缺省用
    default_count，夹在 1–20；关键词为空返回 ("", default_count)。"""
    body = (text or "").strip()
    for prefix in ("搜图", "pixiv搜图", "Pixiv搜图", "/搜图",
                   "/pixiv_search", "pixiv_search",
                   "/sharemoe_search", "sharemoe_search"):
        if body.startswith(prefix):
            body = body[len(prefix):].strip(" :：")
            break
    count = default_count
    m = _COUNT_RE.search(body)
    if m and body[: m.start()].strip():
        count = int(m.group(1) or m.group(2))
        body = body[: m.start()].strip()
    return body, max(1, min(count, 20))


_R18_FLAG_RE = re.compile(r"(?:^|\s)r-?18(?=\s|$)", re.IGNORECASE)


def extract_r18_flag(keyword: str) -> tuple[str, bool]:
    """检测关键词里是否显式带 R18/R-18 标记，返回 (剥离后的关键词, 是否 R18 模式)。"""
    text = (keyword or "").strip()
    if not text:
        return "", False
    has_r18 = bool(_R18_FLAG_RE.search(text))
    if not has_r18:
        return text, False
    cleaned = _R18_FLAG_RE.sub(" ", text)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned, True


def parse_allowed_ids(raw: Any) -> set[str]:
    if isinstance(raw, (list, tuple)):
        return {str(x).strip() for x in raw if str(x).strip()}
    return {x.strip() for x in re.split(r"[,，\s]+", str(raw or "")) if x.strip()}


@dataclass
class Settings:
    sharemoe_token: str = ""
    default_count: int = 5
    min_bookmarks: int = 0
    allow_r18: bool = False
    allowed_user_ids: frozenset = frozenset()
    # R18 图先传自建 RangPic 图床再回直链（不在聊天里直发）。
    rangpic_base_url: str = ""
    rangpic_token: str = ""
    rangpic_username: str = ""
    rangpic_password: str = ""
    image_size: str = "large"   # large（默认，快）/ original（原图，慢）
    # 出站代理：虾萌 API + 图片下载走代理；图床默认直连（多半内网）。
    proxy_url: str = ""
    rangpic_use_proxy: bool = False
    enable_ai_tag: bool = True
    r18_use_danbooru: bool = True

    @classmethod
    def from_config(cls, config: Any) -> "Settings":
        def get(key, default):
            try:
                value = config.get(key, default)
            except Exception:
                value = getattr(config, key, default)
            return default if value is None else value

        return cls(
            sharemoe_token=str(get("sharemoe_token", "")).strip(),
            default_count=max(1, min(20, int(get("default_count", 5) or 5))),
            min_bookmarks=max(0, int(get("min_bookmarks", 0) or 0)),
            allow_r18=bool(get("allow_r18", False)),
            allowed_user_ids=frozenset(parse_allowed_ids(get("allowed_user_ids", ""))),
            rangpic_base_url=str(get("rangpic_base_url", "")).strip().rstrip("/"),
            rangpic_token=str(get("rangpic_token", "")).strip(),
            rangpic_username=str(get("rangpic_username", "")).strip(),
            rangpic_password=str(get("rangpic_password", "")).strip(),
            image_size=("original"
                        if str(get("image_size", "large")).strip().lower()
                        == "original" else "large"),
            proxy_url=str(get("proxy_url", "")).strip(),
            rangpic_use_proxy=bool(get("rangpic_use_proxy", False)),
            enable_ai_tag=bool(get("enable_ai_tag", True)),
            r18_use_danbooru=bool(get("r18_use_danbooru", True)),
        )

    def proxy_config(self) -> ProxyConfig | None:
        """解析 proxy_url；格式不对抛 ShareMoeError（友好提示）。"""
        return parse_proxy_url(self.proxy_url)

    @property
    def configured(self) -> bool:
        return bool(self.sharemoe_token)

    @property
    def rangpic_configured(self) -> bool:
        return bool(self.rangpic_base_url and (
            self.rangpic_token
            or (self.rangpic_username and self.rangpic_password)))


# ------------------------------------------------------------------ 作品模型
@dataclass
class Illust:
    id: int
    title: str
    author: str
    artist_id: int
    bookmarks: int
    create_date: str
    xrestrict: int
    tags: list = field(default_factory=list)
    image_url: str = ""       # large（master1200），下载用
    original_url: str = ""
    link: str = ""
    source: str = "pixiv"

    @property
    def is_r18(self) -> bool:
        return self.xrestrict > 0

    @property
    def pixiv_url(self) -> str:
        if self.link:
            return self.link
        if self.source == "danbooru":
            return f"https://danbooru.donmai.us/posts/{self.id}"
        return f"https://www.pixiv.net/artworks/{self.id}"


_AI_TAG_MARKERS = (
    "ai生成", "aiイラスト", "ai-generated", "ai generated", "aigc",
    "ai绘画", "ai作画", "aiart", "ai art", "novelai", "stable diffusion",
    "stablediffusion", "midjourney",
)


def is_ai_illust(raw: dict) -> bool:
    """tags / tools 含 AI 标记则判定为 AI 生成图。"""
    texts: list[str] = []
    for tag in raw.get("tags") or []:
        if isinstance(tag, dict):
            texts.append(str(tag.get("name") or ""))
            texts.append(str(tag.get("translatedName") or ""))
        else:
            texts.append(str(tag))
    for tool in raw.get("tools") or []:
        texts.append(str(tool))
    joined = " ".join(texts).lower().replace("_", " ")
    return any(marker in joined for marker in _AI_TAG_MARKERS)


def parse_illust(raw: dict, *, default_source: str = "pixiv",
                 force_r18: bool = False) -> Illust | None:
    """把虾萌作品对象转成 Illust；缺 id 或无图返回 None。"""
    try:
        illust_id = int(raw.get("id"))
    except (TypeError, ValueError):
        return None
    image_urls = raw.get("imageUrls") or []
    first = image_urls[0] if image_urls and isinstance(image_urls[0], dict) else {}
    image_url = first.get("large") or first.get("medium") or ""
    if not image_url and not first.get("original"):
        return None
    preview = raw.get("artistPreView") or {}
    tags = []
    for tag in raw.get("tags") or []:
        if isinstance(tag, dict):
            name = tag.get("translatedName") or tag.get("name")
        else:
            name = str(tag)
        if name:
            tags.append(str(name))
    xrestrict = int(raw.get("xrestrict") or 0)
    rating = str(raw.get("rating") or "").strip().lower()
    if xrestrict == 0 and rating in ("e", "q", "explicit", "questionable"):
        xrestrict = 1
    if force_r18 and xrestrict == 0:
        xrestrict = 1
    link = str(raw.get("link") or "").strip()
    source = str(raw.get("source") or default_source or "pixiv").strip().lower()
    if "donmai.us" in str(image_url) or "donmai.us" in link:
        source = "danbooru"
    return Illust(
        id=illust_id,
        title=str(raw.get("title") or (f"Danbooru #{illust_id}" if source == "danbooru" else "无题")),
        author=str(preview.get("name") or "未知作者"),
        artist_id=int(raw.get("artistId") or preview.get("id") or 0),
        bookmarks=int(raw.get("totalBookmarks") or 0),
        create_date=str(raw.get("createDate") or "")[:10],
        xrestrict=xrestrict,
        tags=tags,
        image_url=str(image_url),
        original_url=str(first.get("original") or ""),
        link=link,
        source=source,
    )


def parse_search_response(payload: Any) -> list[dict]:
    """兼容虾萌搜索响应的几种形状，返回作品 dict 列表。"""
    if isinstance(payload, list):
        return [x for x in payload if isinstance(x, dict)]
    if isinstance(payload, dict):
        message = str(payload.get("message") or "")
        if "未登录" in message or "登录" in message and "成功" not in message:
            raise ShareMoeError("虾萌账号未登录或 token 已失效", auth=True)
        for key in ("data", "items", "illustrations", "results"):
            value = payload.get(key)
            if isinstance(value, list):
                return [x for x in value if isinstance(x, dict)]
            if isinstance(value, dict):
                for sub in ("items", "data", "list"):
                    if isinstance(value.get(sub), list):
                        return [x for x in value[sub] if isinstance(x, dict)]
    return []


def _age_days(create_date: str, today: date) -> int:
    try:
        created = date.fromisoformat(create_date[:10])
    except ValueError:
        return 3650
    return max(0, (today - created).days)


def rank_score(illust: Illust, today: date) -> float:
    """收藏数为主、近期加权：90 天内线性衰减，越新权重越高。"""
    age = _age_days(illust.create_date, today)
    recency = max(0.0, 1.0 - age / RECENT_DAYS)       # 90 天内 1→0
    return math.log10(illust.bookmarks + 10) * (1.0 + 0.5 * recency)


def _raw_searchable_text(raw: dict) -> str:
    """提取作品 title 与所有 tag 的 name / translatedName 用于相关性校验。"""
    parts: list[str] = [str(raw.get("title") or "")]
    for tag in raw.get("tags") or []:
        if isinstance(tag, dict):
            if tag.get("name"):
                parts.append(str(tag["name"]))
            if tag.get("translatedName"):
                parts.append(str(tag["translatedName"]))
        elif tag:
            parts.append(str(tag))
    return " ".join(parts).lower().replace("_", " ")


def _matches_any_keyword(raw: dict, match_keywords: tuple[str, ...] | list[str]) -> bool:
    """检查作品标题或标签是否包含任意一组搜索词的所有分词。"""
    haystack = _raw_searchable_text(raw)
    if not haystack:
        return False
    for kw in match_keywords:
        tokens = [
            re.sub(r"[_\s]*\([^)]*\)$", "", t).replace("_", " ").strip().lower()
            for t in (kw or "").split()
            if t.strip() and not t.lower().startswith("rating:")
        ]
        tokens = [t for t in tokens if t]
        if tokens and all(t in haystack for t in tokens):
            return True
    return False


def select_illusts(raw_items: list[dict], count: int, *,
                   allow_r18: bool = False, min_bookmarks: int = 0,
                   today: date | None = None,
                   seen_ids: set[int] | None = None,
                   exclude_ids: set[int] | None = None,
                   match_keywords: tuple[str, ...] | list[str] | None = None,
                   default_source: str = "pixiv",
                   force_r18: bool = False,
                   artist_counts: dict[int, int] | None = None,
                   stats: dict | None = None) -> list[Illust]:
    """过滤（AI/标签相关性/成人向/收藏门槛/去重）+ 排序 + 同作者最多 2 张。"""
    today = today or date.today()
    seen = set(seen_ids or ())
    candidates: list[Illust] = []
    for raw in raw_items:
        if is_ai_illust(raw):
            continue
        illust = parse_illust(raw, default_source=default_source, force_r18=force_r18)
        if illust is None:
            continue
        if illust.id in seen:
            if exclude_ids and illust.id in exclude_ids and stats is not None:
                stats.setdefault("_history_hits", set()).add(illust.id)
            continue
        if match_keywords and not _matches_any_keyword(raw, match_keywords):
            if stats is not None:
                stats["filtered_mismatch"] = stats.get("filtered_mismatch", 0) + 1
            continue
        if illust.xrestrict > 0 and not allow_r18:
            if stats is not None:
                stats["filtered_r18"] = stats.get("filtered_r18", 0) + 1
            continue
        if illust.bookmarks < min_bookmarks:
            continue
        seen.add(illust.id)
        candidates.append(illust)
    candidates.sort(key=lambda x: rank_score(x, today), reverse=True)
    picked: list[Illust] = []
    per_artist: dict[int, int] = dict(artist_counts or {})
    for illust in candidates:
        if per_artist.get(illust.artist_id, 0) >= 2:
            continue
        per_artist[illust.artist_id] = per_artist.get(illust.artist_id, 0) + 1
        picked.append(illust)
        if len(picked) >= count:
            break
    return picked


def _is_valid_image_bytes(data: bytes) -> bool:
    """校验常见图片文件头魔数，防止代理返回 HTML 错误页被当成图片。"""
    if len(data) < 12:
        return False
    if data[:3] == b"\xff\xd8\xff":
        return True
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return True
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return True
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return True
    if data[:2] == b"BM":
        return True
    return False


def proxy_image_urls(url: str) -> list[str]:
    """i.pximg.net / cdn.donmai.us 原链 → 图片代理候选列表。"""
    if not url:
        return []
    parsed = urllib.parse.urlparse(url)
    path = parsed.path + (f"?{parsed.query}" if parsed.query else "")
    if parsed.netloc == "i.pximg.net":
        return [host + path for host in IMAGE_PROXY_HOSTS] + [url]
    if parsed.netloc in ("cdn.donmai.us", "danbooru.donmai.us"):
        return [f"https://pixivic.com/danbooru-image{path}", url]
    return [url]


def format_manifest(keyword: str, illusts: list[Illust],
                    r18_links: dict[int, str] | None = None,
                    notes: dict[int, str] | None = None) -> str:
    """清单文字。R18 条目标注 [R18] 并附图床直链（r18_links）；
    上传失败/未配置时 notes 给原因，只附 Pixiv 原帖链接，不直发图。"""
    r18_links = r18_links or {}
    notes = notes or {}
    lines = [f"🎨 「{keyword}」找到了 {len(illusts)} 张："]
    for i, illust in enumerate(illusts, 1):
        tag = " [R18]" if illust.is_r18 else ""
        lines.append(
            f"{i}. {illust.title}（{illust.author}）{tag}"
            f" 收藏 {illust.bookmarks}")
        if illust.id in r18_links:
            lines.append(f"图床直链：{r18_links[illust.id]}")
        if illust.id in notes:
            lines.append(notes[illust.id])
        lines.append(illust.pixiv_url)
    return "\n".join(lines)


# ---------------------------------------------------------------- 虾萌客户端
class ShareMoeClient:
    """同步 urllib 客户端，调用方用 asyncio.to_thread 包一层。"""

    def __init__(self, token: str, timeout: float = SEARCH_TIMEOUT,
                 proxy: ProxyConfig | None = None):
        self.token = token
        self.timeout = timeout
        self.proxy = proxy
        self._opener = build_opener(proxy)
        self.download_urls: dict[int, str] = {}

    def _headers(self) -> dict:
        return {
            "User-Agent": USER_AGENT,
            "Referer": "https://pixivic.com/",
            "Accept": "application/json",
            "Authorization": self.token,
        }

    def search_page(self, keyword: str, page: int = 1, *,
                    begin_date: str = "", min_bookmarks: int = 0,
                    mode: str = "hot", source: str = "pixiv") -> list[dict]:
        params = {
            "keyword": keyword,
            "page": page,
            "pageSize": PAGE_SIZE,
            "source": source or "pixiv",
        }
        if mode:
            params["mode"] = mode
        if begin_date:
            params["beginDate"] = begin_date
        if min_bookmarks > 0:
            params["minBookmarks"] = min_bookmarks
        url = f"{API_BASE}/illustrations/all-sources?" + urllib.parse.urlencode(params)
        req = urllib.request.Request(url, headers=self._headers())
        try:
            with self._opener.open(req, timeout=self.timeout) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403):
                raise ShareMoeError("虾萌 token 无效或已过期", auth=True) from exc
            raise ShareMoeError(f"虾萌接口返回 HTTP {exc.code}") from exc
        except (urllib.error.URLError, OSError) as exc:
            raise ShareMoeError(
                f"连接虾萌接口失败：{exc}{proxy_error_hint(self.proxy)}"
            ) from exc
        return parse_search_response(payload)

    def search(self, keyword: str, count: int, *,
               allow_r18: bool = False, min_bookmarks: int = 0,
               today: date | None = None,
               stats: dict | None = None,
               exclude_ids: set[int] | None = None,
               match_keywords: tuple[str, ...] | list[str] | None = None,
               source: str = "pixiv",
               force_r18: bool = False) -> list[Illust]:
        """近期热门优先：近90天 → 近一年 → 不限日期。只在结果不足时
        才翻下一页/放宽下一档，每页拿到就立刻筛选，够了马上停。
        若 mode=hot 返回结果但标签全不匹配，自动回退默认排序重试。"""
        today = today or date.today()
        tiers = [
            ("近90天", (today - timedelta(days=RECENT_DAYS)).isoformat()),
            ("近一年", (today - timedelta(days=WIDEN_DAYS)).isoformat()),
            ("不限日期", ""),
        ]
        picked: list[Illust] = []
        exclude_set = set(exclude_ids or ())
        seen_ids: set[int] = set(exclude_set)
        keywords_to_match = list(match_keywords) if match_keywords else [keyword]
        started = time.monotonic()
        logger.info("%s 搜索开始 source=%s keyword=%r count=%d allow_r18=%s "
                    "历史排除=%d 代理=%s",
                    LOG_PREFIX, source, keyword, count, allow_r18,
                    len(exclude_set),
                    self.proxy.display if self.proxy else "直连")
        sample_tags: list[str] = []

        def _run_tiers(mode: str) -> None:
            for tier_name, begin_date in tiers:
                if len(picked) >= count:
                    break
                for page in range(1, MAX_PAGES + 1):
                    if len(picked) >= count:
                        break
                    t0 = time.monotonic()
                    if mode == "hot" and source == "pixiv":
                        items = self.search_page(
                            keyword, page, begin_date=begin_date,
                            min_bookmarks=min_bookmarks)
                    else:
                        kw_args: dict[str, Any] = {
                            "begin_date": begin_date,
                            "min_bookmarks": min_bookmarks,
                            "mode": mode,
                        }
                        if source != "pixiv":
                            kw_args["source"] = source
                        items = self.search_page(keyword, page, **kw_args)
                    if not sample_tags and items:
                        for raw in items[:3]:
                            tlist = [
                                (t.get("name") or t.get("translatedName") or "")
                                if isinstance(t, dict) else str(t)
                                for t in (raw.get("tags") or [])[:5]
                            ]
                            sample_tags.append(
                                f"id={raw.get('id')} title={raw.get('title')!r} tags={tlist}")
                    artist_counts: dict[int, int] = {}
                    for illust in picked:
                        artist_counts[illust.artist_id] = \
                            artist_counts.get(illust.artist_id, 0) + 1
                    more = select_illusts(
                        items, count - len(picked), allow_r18=allow_r18,
                        min_bookmarks=min_bookmarks, today=today,
                        seen_ids=seen_ids, exclude_ids=exclude_set,
                        match_keywords=keywords_to_match,
                        default_source=source, force_r18=force_r18,
                        artist_counts=artist_counts, stats=stats)
                    picked.extend(more)
                    logger.info(
                        "%s 搜索档位=%s(%s) page=%d 返回=%d 条 耗时=%.1fs 累计选中=%d",
                        LOG_PREFIX, tier_name, mode or "default", page,
                        len(items), time.monotonic() - t0, len(picked))
                    for raw in items:
                        try:
                            seen_ids.add(int(raw.get("id")))
                        except (TypeError, ValueError):
                            pass
                    if len(items) < PAGE_SIZE:
                        break

        _run_tiers("hot")
        if not picked and stats and stats.get("filtered_mismatch", 0) > 0:
            logger.warning(
                "%s mode=hot 返回均不匹配标签 %r（已过滤 %d 条，样本：%s），"
                "改用默认排序重试",
                LOG_PREFIX, keywords_to_match,
                stats["filtered_mismatch"], " | ".join(sample_tags))
            seen_ids = set(exclude_set)
            _run_tiers("")
        logger.info("%s 搜索完成 选中=%d 张 ids=%s 总耗时=%.1fs",
                    LOG_PREFIX, len(picked), [i.id for i in picked],
                    time.monotonic() - started)
        return picked

    def check_token(self) -> str:
        """探活：搜一个常见词 1 页，能拿到结果说明 token 有效。"""
        items = self.search_page("丛雨", 1)
        return f"正常（探活搜索返回 {len(items)} 条）"

    def download_image(self, illust: Illust,
                       image_size: str = "large") -> tuple[bytes, str]:
        """经图片代理下载图片字节，返回 (字节, 扩展名)。

        默认下 large（master1200，画质足够且快很多）；image_size=
        original 时优先原图。每个 host 超时 IMAGE_HOST_TIMEOUT，
        整张图总预算 IMAGE_TOTAL_BUDGET（含代理回退），慢速滴流
        也会被截止时间掐断，不会无限挂。
        """
        if image_size == "original":
            sources = (illust.original_url, illust.image_url)
        else:
            sources = (illust.image_url, illust.original_url)
        candidates: list[str] = []
        for url in sources:
            for cand in proxy_image_urls(url):
                if cand not in candidates:
                    candidates.append(cand)
        deadline = time.monotonic() + IMAGE_TOTAL_BUDGET
        last_error: Exception | None = None
        for url in candidates:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                last_error = ShareMoeError(
                    f"单图下载超过总预算 {IMAGE_TOTAL_BUDGET:.0f}s")
                break
            host = urllib.parse.urlparse(url).netloc
            t0 = time.monotonic()
            try:
                req = urllib.request.Request(url, headers={
                    "User-Agent": USER_AGENT,
                    "Referer": "https://pixivic.com/",
                })
                timeout = min(IMAGE_HOST_TIMEOUT, remaining)
                chunks: list[bytes] = []
                total = 0
                with self._opener.open(req, timeout=timeout) as resp:
                    while True:
                        if time.monotonic() > deadline:
                            raise ShareMoeError("单图下载总预算超时")
                        chunk = resp.read(256 * 1024)
                        if not chunk:
                            break
                        total += len(chunk)
                        if total > MAX_IMAGE_BYTES:
                            raise ShareMoeError("图片过大，跳过")
                        chunks.append(chunk)
                data = b"".join(chunks)
                if not data:
                    continue
                if not _is_valid_image_bytes(data):
                    raise ShareMoeError("代理返回非有效图片内容")
                ext = Path(urllib.parse.urlparse(url).path).suffix.lower()
                if ext not in (".jpg", ".jpeg", ".png", ".gif", ".webp"):
                    ext = ".jpg"
                logger.info(
                    "%s 下载完成 id=%d host=%s size=%.1fKB 耗时=%.1fs",
                    LOG_PREFIX, illust.id, host, len(data) / 1024,
                    time.monotonic() - t0)
                self.download_urls[illust.id] = url
                return data, ext
            except Exception as exc:  # noqa: BLE001 - 换下一个代理候选
                last_error = exc
                logger.warning(
                    "%s 下载失败 id=%d host=%s 耗时=%.1fs err=%s",
                    LOG_PREFIX, illust.id, host,
                    time.monotonic() - t0, exc)
        raise ShareMoeError(
            f"图片下载失败：{last_error}{proxy_error_hint(self.proxy)}")



# ------------------------------------------------------------ RangPic 图床
class RangPicError(RuntimeError):
    """RangPic 上传失败（未配置/登录失败/无直链等）。"""


_IMAGE_EXTENSIONS = (".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".avif")
_LINKS_EMBED_KEYS = ("markdown", "html", "bbcode")
_EMBED_URL_RES = (
    re.compile(r"\[img\]\s*([^\[\s]+?)\s*\[/img\]", re.IGNORECASE),
    re.compile(r"!\[[^\]]*\]\(\s*([^)\s]+)"),
    re.compile(r"""src\s*=\s*["']([^"']+)["']""", re.IGNORECASE),
)


def _iter_dicts(node: Any):
    """深度优先遍历响应里的所有 dict（兼容 results[].image.links 等嵌套）。"""
    if isinstance(node, dict):
        yield node
        for value in node.values():
            yield from _iter_dicts(value)
    elif isinstance(node, (list, tuple)):
        for item in node:
            yield from _iter_dicts(item)


def _unwrap_embed_url(value: str) -> str:
    text = value.strip()
    for pattern in _EMBED_URL_RES:
        match = pattern.search(text)
        if match:
            return match.group(1).strip()
    return text


def _validate_direct_url(candidate: str, base_url: str, *, strict_ext: bool) -> str:
    """校验并补全直链候选；相对路径用 base_url 拼完整。只认直链：
    路径含 /i/ 或带图片扩展名，页面链接不冒充；strict_ext 更严。"""
    url = _unwrap_embed_url(candidate)
    if not url or any(ch.isspace() for ch in url):
        return ""
    if url.startswith("//"):
        scheme = urllib.parse.urlsplit(base_url).scheme or "http"
        url = f"{scheme}:{url}"
    elif not url.lower().startswith(("http://", "https://")):
        if not base_url:
            return ""
        url = urllib.parse.urljoin(base_url.rstrip("/") + "/", url)
    path_part = urllib.parse.urlsplit(url).path.lower()
    if path_part.endswith(_IMAGE_EXTENSIONS):
        return url
    if not strict_ext and "/i/" in path_part:
        return url
    return ""


def extract_direct_url(payload: Any, base_url: str = "") -> str:
    """从 RangPic 上传响应递归挖掘图片直链；找不到返回空串。

    兼容真实响应 {"results":[{"image":{"links":{"bbcode":"[img]/i/..[/img]"}}}]}
    及 links.direct / direct_url 等变体（移植自 forum_poster 插件）。
    """
    dicts = list(_iter_dicts(payload))
    if not dicts:
        return ""
    for node in dicts:
        for key in ("direct", "direct_url"):
            value = node.get(key)
            if isinstance(value, str):
                url = _validate_direct_url(value, base_url, strict_ext=False)
                if url:
                    return url
    for node in dicts:
        links = node.get("links")
        if not isinstance(links, dict):
            continue
        for key in (*_LINKS_EMBED_KEYS, "url"):
            value = links.get(key)
            if isinstance(value, str):
                url = _validate_direct_url(value, base_url, strict_ext=False)
                if url:
                    return url
    for node in dicts:
        for key in ("url", "image_url"):
            value = node.get(key)
            if isinstance(value, str):
                url = _validate_direct_url(value, base_url, strict_ext=True)
                if url:
                    return url
    return ""


class RangPicClient:
    """自建 RangPic 图床最小客户端（纯标准库）。Token 模式带
    Authorization: Bearer；账号密码模式先 POST /api/auth/login
    拿会话 Cookie。同步阻塞 IO，调用方用 asyncio.to_thread。"""

    def __init__(self, settings: Settings, timeout: float = 30.0,
                 proxy: ProxyConfig | None = None, *, expires_hours: int = 0):
        self.settings = settings
        self.expires_hours = expires_hours
        self.timeout = timeout
        # 图床多半自建/内网：默认直连，仅 rangpic_use_proxy 时走代理。
        self.proxy = proxy if settings.rangpic_use_proxy else None
        self._opener = build_opener(
            self.proxy,
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        self._logged_in = False

    def _request(self, request: urllib.request.Request) -> bytes:
        try:
            with self._opener.open(request, timeout=self.timeout) as resp:
                raw = resp.read()
                if resp.headers.get("Content-Encoding") == "gzip":
                    raw = gzip.decompress(raw)
                return raw
        except urllib.error.HTTPError as exc:
            raise RangPicError(f"图床请求失败 HTTP {exc.code}") from exc
        except Exception as exc:  # noqa: BLE001
            hint = (proxy_error_hint(self.proxy)
                    if self.settings.rangpic_use_proxy else "")
            raise RangPicError(f"图床请求失败：{exc}{hint}") from exc

    @staticmethod
    def _parse_payload(raw: bytes) -> Any:
        try:
            return json.loads(raw.decode("utf-8", "replace"))
        except ValueError:
            return None

    def _ensure_login(self) -> None:
        settings = self.settings
        if settings.rangpic_token or self._logged_in:
            return
        payload = json.dumps({
            "username": settings.rangpic_username,
            "password": settings.rangpic_password,
        }).encode("utf-8")
        request = urllib.request.Request(
            f"{settings.rangpic_base_url}/api/auth/login",
            data=payload,
            headers={"Content-Type": "application/json",
                     "User-Agent": USER_AGENT},
            method="POST")
        data = self._parse_payload(self._request(request))
        if isinstance(data, dict) and data.get("success") is False:
            raise RangPicError("图床登录失败，请检查账号密码")
        self._logged_in = True

    def upload_bytes(self, data: bytes, filename: str, *, expires_hours: int | None = None) -> str:
        """上传一张图，返回直链；失败抛 RangPicError。"""
        settings = self.settings
        if not settings.rangpic_configured:
            raise RangPicError(
                "RangPic 图床未配置：需填 rangpic_base_url，并填 "
                "rangpic_token 或 rangpic_username/rangpic_password")
        self._ensure_login()
        boundary = f"----sharemoe-search-{uuid.uuid4().hex}"
        content_type = (mimetypes.guess_type(filename)[0]
                        or "application/octet-stream")
        if expires_hours is None:
            expires_hours = self.expires_hours
        fields = {"privacy": "public", "expires_hours": str(expires_hours)}  # 0=不过期
        chunks: list[bytes] = []
        for name, value in fields.items():
            chunks.append((
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
                f"{value}\r\n").encode("utf-8"))
        chunks.append((
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="file"; '
            f'filename="{filename}"\r\n'
            f"Content-Type: {content_type}\r\n\r\n").encode("utf-8"))
        chunks.append(data)
        chunks.append(f"\r\n--{boundary}--\r\n".encode("utf-8"))
        headers = {
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "User-Agent": USER_AGENT,
            "Accept": "application/json",
            "Accept-Encoding": "gzip",
        }
        if settings.rangpic_token:
            headers["Authorization"] = f"Bearer {settings.rangpic_token}"
        request = urllib.request.Request(
            f"{settings.rangpic_base_url}/api/upload",
            data=b"".join(chunks), headers=headers, method="POST")
        raw = self._request(request)
        payload = self._parse_payload(raw)
        if isinstance(payload, dict) and payload.get("status") is False:
            raise RangPicError(
                f"图床拒绝上传：{payload.get('message') or '未知原因'}")
        url = extract_direct_url(payload, settings.rangpic_base_url)
        if not url:
            raise RangPicError("图床上传响应里没有直链，按失败处理")
        return url


def resolve_r18_link(illust: Illust, data: bytes, ext: str,
                     client: RangPicClient | None) -> tuple[str, str]:
    """R18 图分流：上传图床返回 (直链, "")；未配置/失败返回
    ("", 标注原因)。调用方绝不因失败回退直发图片。"""
    if client is None:
        return "", "⚠️ R18 图床未配置，未直发（见原帖链接）"
    try:
        return client.upload_bytes(data, f"pixiv_{illust.id}{ext}"), ""
    except Exception as exc:  # noqa: BLE001
        return "", f"⚠️ R18 图床上传失败，未直发：{exc}（见原帖链接）"


class SeenHistory:
    """持久化记录每个会话+关键词已发过的作品 ID，避免重复搜同一关键词时反复发相同图。"""

    def __init__(self, path: Path, max_per_key: int = MAX_HISTORY_PER_KEY):
        self._path = path
        self._max_per_key = max_per_key
        self._lock = threading.Lock()
        self._data: dict[str, dict[str, list[int]]] = self._load()

    @staticmethod
    def _norm(keyword: str) -> str:
        return re.sub(r"\s+", " ", (keyword or "").strip()).lower()

    def _load(self) -> dict[str, dict[str, list[int]]]:
        try:
            if not self._path.exists():
                return {}
            raw = json.loads(self._path.read_text("utf-8"))
            if not isinstance(raw, dict):
                return {}
            cleaned: dict[str, dict[str, list[int]]] = {}
            for sess, kw_map in raw.items():
                if not isinstance(sess, str) or not isinstance(kw_map, dict):
                    continue
                inner: dict[str, list[int]] = {}
                for kw, ids in kw_map.items():
                    if isinstance(kw, str) and isinstance(ids, list):
                        parsed_ids: list[int] = []
                        for x in ids:
                            try:
                                parsed_ids.append(int(x))
                            except (TypeError, ValueError):
                                continue
                        if parsed_ids:
                            inner[kw] = parsed_ids
                if inner:
                    cleaned[sess] = inner
            return cleaned
        except Exception:  # noqa: BLE001
            logger.warning("%s 读取历史去重文件失败，将重新创建。", LOG_PREFIX)
            return {}

    def _save_locked(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._data, ensure_ascii=False), "utf-8")
        tmp.replace(self._path)

    def get(self, session: str, keyword: str) -> set[int]:
        kw = self._norm(keyword)
        if not session or not kw:
            return set()
        with self._lock:
            return set(self._data.get(session, {}).get(kw, ()))

    def add(self, session: str, keyword: str, illust_ids: list[int]) -> None:
        kw = self._norm(keyword)
        if not session or not kw or not illust_ids:
            return
        with self._lock:
            sess_map = self._data.setdefault(session, {})
            existing = sess_map.setdefault(kw, [])
            seen = set(existing)
            changed = False
            for iid in illust_ids:
                if iid not in seen:
                    existing.append(iid)
                    seen.add(iid)
                    changed = True
            if len(existing) > self._max_per_key:
                sess_map[kw] = existing[-self._max_per_key:]
                changed = True
            if changed:
                self._save_locked()

    def clear(self, session: str, keyword: str = "") -> int:
        if not session:
            return 0
        with self._lock:
            sess_map = self._data.get(session)
            if not sess_map:
                return 0
            kw = self._norm(keyword)
            if kw:
                removed = len(sess_map.pop(kw, ()))
                if not sess_map:
                    self._data.pop(session, None)
            else:
                removed = sum(len(v) for v in sess_map.values())
                self._data.pop(session, None)
            if removed:
                self._save_locked()
            return removed


DEFAULT_TAG_ALIASES: dict[str, str] = {
    # 作品名
    "原神": "原神",
    "星穹铁道": "崩壊スターレイル",
    "崩坏星穹铁道": "崩壊スターレイル",
    "崩铁": "崩壊スターレイル",
    "绝区零": "ゼンレスゾーンゼロ",
    "鸣潮": "鳴潮",
    "蔚蓝档案": "ブルーアーカイブ",
    "碧蓝档案": "ブルーアーカイブ",
    "明日方舟": "アークナイツ",
    "千恋万花": "千恋*万花",
    "东方": "東方Project",
    "东方project": "東方Project",
    "初音未来": "初音ミク",
    # 常见角色
    "丛雨": "ムラサメ(千恋*万花)",
    "芳乃": "朝武芳乃",
    "茉子": "常陸茉子",
    "蕾娜": "レナ・リヒテナウアー",
    "木偶": "サンドローネ",
    "桑多涅": "サンドローネ",
    "流萤": "ホタル(スターレイル)",
    "卡芙卡": "カフカ(スターレイル)",
    "银狼": "銀狼",
    "花火": "花火(スターレイル)",
    "知更鸟": "ロビン(スターレイル)",
    "黄泉": "黄泉(スターレイル)",
    "三月七": "三月なのか",
    "黑塔": "ヘルタ",
    "阮梅": "ルアン・メェイ",
    "砂金": "アベンチュリン",
    "雷电将军": "雷電将軍",
    "芙宁娜": "フリーナ",
    "纳西妲": "ナヒーダ",
    "胡桃": "胡桃(原神)",
    "甘雨": "甘雨(原神)",
    "神里绫华": "神里綾華",
    "宵宫": "宵宮(原神)",
    "八重神子": "八重神子",
    "刻晴": "刻晴",
    "钟离": "鍾離",
    "今汐": "今汐",
    "长离": "長離",
    "椿": "ツバキ(鳴潮)",
    "守岸人": "ショアキーパー",
    "艾莲": "エレン・ジョー",
    "星见雅": "星見雅",
    "爱丽丝": "天童アリス",
    "白子": "砂狼シロコ",
    "日奈": "空崎ヒナ",
    "阿米娅": "アーミヤ(アークナイツ)",
    "博丽灵梦": "博麗霊夢",
    "雾雨魔理沙": "霧雨魔理沙",
    # 常见服饰/元素
    "巫女服": "巫女",
    "白丝": "白タイツ",
    "黑丝": "黒タイツ",
    "双马尾": "ツインテール",
    "猫耳": "猫耳",
    "兔女郎": "バニーガール",
    "泳装": "水着",
    "婚纱": "ウェディングドレス",
    "和服": "和服",
    "校服": "制服",
    "女仆": "メイド",
}

DANBOORU_FALLBACK_ALIASES: dict[str, str] = {
    "巨乳": "large_breasts",
    "贫乳": "flat_chest",
    "白丝": "white_thighhighs",
    "黑丝": "black_thighhighs",
    "丝袜": "thighhighs",
    "巫女服": "miko",
    "兔女郎": "playboy_bunny",
    "泳装": "swimsuit",
    "猫耳": "cat_ears",
    "双马尾": "twintails",
    "女仆": "maid",
    "丛雨": "murasame_(senren_banka)",
    "芙宁娜": "furina_(genshin_impact)",
    "雷电将军": "raiden_shogun",
    "纳西妲": "nahida_(genshin_impact)",
    "胡桃": "hu_tao_(genshin_impact)",
    "甘雨": "ganyu_(genshin_impact)",
    "刻晴": "keqing_(genshin_impact)",
    "木偶": "sandrone_(genshin_impact)",
    "桑多涅": "sandrone_(genshin_impact)",
    "流萤": "firefly_(honkai:_star_rail)",
    "卡芙卡": "kafka_(honkai:_star_rail)",
    "银狼": "silver_wolf_(honkai:_star_rail)",
    "花火": "sparkle_(honkai:_star_rail)",
    "知更鸟": "robin_(honkai:_star_rail)",
    "黄泉": "acheron_(honkai:_star_rail)",
    "今汐": "jinhsi_(wuthering_waves)",
    "长离": "changli_(wuthering_waves)",
    "守岸人": "shorekeeper_(wuthering_waves)",
    "星见雅": "hoshimi_miyabi",
    "艾莲": "ellen_joe",
    "爱丽丝": "alice_(blue_archive)",
    "白子": "shiroko_(blue_archive)",
    "日奈": "hina_(blue_archive)",
    "初音未来": "hatsune_miku",
}

_AI_REFUSAL_WORDS = ("抱歉", "无法", "不能", "请问", "对不起", "sorry", "cannot")


def _clean_ai_tag_response(raw: str) -> str:
    """清洗大模型返回的 Pixiv 搜索 Tag，异常输出返回空串。"""
    text = (raw or "").strip()
    if not text:
        return ""
    first_line = text.splitlines()[0].strip()
    first_line = re.sub(r"^(?:tag[s]?|关键词|结果|输出)\s*[:：]\s*", "",
                        first_line, flags=re.IGNORECASE)
    first_line = first_line.strip("`\"'「」【】[]# ")
    first_line = re.sub(r"#([^\s#]+)", r"\1", first_line)
    first_line = re.sub(r"\s+", " ", first_line).strip()
    if not first_line or len(first_line) > 60:
        return ""
    low = first_line.lower()
    if any(w in low for w in _AI_REFUSAL_WORDS):
        return ""
    if any(ch in first_line for ch in ("。", "！", "？", "，", "\n")):
        return ""
    return first_line


class TagResolver:
    """本地对照表（内置 + tag_aliases.json）与 AI 结果缓存。"""

    def __init__(self, path: Path, defaults: dict[str, str] | None = None):
        self._path = path
        self._lock = threading.Lock()
        self._defaults = {
            self._norm(k): v.strip()
            for k, v in (defaults or DEFAULT_TAG_ALIASES).items()
            if k.strip() and v.strip()
        }
        self._custom: dict[str, str] = self._load_or_init()
        self._ai_cache: dict[str, str] = {}

    @staticmethod
    def _norm(text: str) -> str:
        return re.sub(r"\s+", " ", (text or "").strip()).lower()

    def _load_or_init(self) -> dict[str, str]:
        try:
            if not self._path.exists():
                self._path.parent.mkdir(parents=True, exist_ok=True)
                self._path.write_text(
                    json.dumps(DEFAULT_TAG_ALIASES, ensure_ascii=False, indent=2),
                    "utf-8",
                )
                return {}
            raw = json.loads(self._path.read_text("utf-8"))
            if not isinstance(raw, dict):
                return {}
            return {
                self._norm(str(k)): str(v).strip()
                for k, v in raw.items()
                if str(k).strip() and str(v).strip()
            }
        except Exception:  # noqa: BLE001
            logger.warning("%s 读取 tag_aliases.json 失败，仅使用内置对照表。", LOG_PREFIX)
            return {}

    def _save_custom_locked(self) -> None:
        merged = dict(DEFAULT_TAG_ALIASES)
        merged.update(self._custom)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(".tmp")
        tmp.write_text(json.dumps(merged, ensure_ascii=False, indent=2), "utf-8")
        tmp.replace(self._path)

    def _lookup_locked(self, token: str) -> str:
        norm = self._norm(token)
        if norm in self._custom:
            return self._custom[norm]
        return self._defaults.get(norm, "")

    def resolve_local(self, keyword: str) -> tuple[str, bool, dict[str, str]]:
        """返回 (本地映射结果, 是否整句精确命中, 部分命中的对照字典)。"""
        norm = self._norm(keyword)
        if not norm:
            return "", False, {}
        with self._lock:
            exact = self._lookup_locked(norm)
            if exact:
                return exact, True, {norm: exact}
            parts = norm.split(" ")
            if len(parts) > 1:
                mapped_parts: list[str] = []
                hints: dict[str, str] = {}
                all_hit = True
                for part in parts:
                    hit = self._lookup_locked(part)
                    if hit:
                        hints[part] = hit
                        # 多词组合时去掉括号歧义后缀提高检索召回，如 胡桃(原神) -> 胡桃
                        mapped_parts.append(re.sub(r"\([^)]*\)$", "", hit).strip() or hit)
                    else:
                        all_hit = False
                        mapped_parts.append(part)
                return (" ".join(mapped_parts) if all_hit else ""), False, hints
            return "", False, {}

    def get_ai_cache(self, keyword: str) -> str:
        norm = self._norm(keyword)
        with self._lock:
            return self._ai_cache.get(norm, "")

    def set_ai_cache(self, keyword: str, resolved: str) -> None:
        norm = self._norm(keyword)
        if not norm or not resolved:
            return
        with self._lock:
            if len(self._ai_cache) >= 200:
                self._ai_cache.clear()
            self._ai_cache[norm] = resolved

    def set_alias(self, alias: str, tag: str) -> None:
        key = self._norm(alias)
        val = tag.strip()
        if not key or not val:
            return
        with self._lock:
            self._custom[key] = val
            self._ai_cache.pop(key, None)
            self._save_custom_locked()

    def remove_alias(self, alias: str) -> bool:
        key = self._norm(alias)
        if not key:
            return False
        with self._lock:
            removed = key in self._custom or key in self._defaults
            self._custom.pop(key, None)
            self._defaults.pop(key, None)
            self._ai_cache.pop(key, None)
            if removed:
                self._save_custom_locked()
            return removed


# --------------------------------------------------------------------- 插件
@register(PLUGIN_NAME, "hexbkyoma",
          "直接调用虾萌 ShareMoe 接口搜 Pixiv 图，结果发回聊天框",
          PLUGIN_VERSION)
class ShareMoeSearchPlugin(Star):
    # Optional host guard; standalone calls are always current.
    interaction_current = staticmethod(lambda: True)

    def __init__(self, context: Context, config: AstrBotConfig | None = None,
                 *, data_dir: Path | None = None):
        super().__init__(context, config)
        self.config = config if config is not None else {}
        self._data_dir = data_dir or (
            Path(get_astrbot_plugin_data_path()) / PLUGIN_NAME)
        self._bg_tasks: set[asyncio.Task] = set()
        self._history = SeenHistory(self._data_dir / "seen_history.json")
        self._tag_resolver = TagResolver(self._data_dir / "tag_aliases.json")

    async def initialize(self) -> None:
        settings = self._settings()
        try:
            proxy = settings.proxy_config()
            proxy_text = proxy.display if proxy else "直连"
        except ShareMoeError as exc:
            proxy_text = f"配置错误（{exc}）"
        logger.info("虾萌搜图插件已启动：token %s，代理 %s，图床%s。",
                    "已配置" if settings.configured else "未配置",
                    proxy_text,
                    "走代理" if settings.rangpic_use_proxy else "直连")
        if not settings.configured:
            logger.warning(
                "请在 WebUI 插件配置填写 sharemoe_token"
                "（获取方法见插件 README）。")

    def _get_bg_tasks(self) -> set[asyncio.Task]:
        tasks = getattr(self, "_bg_tasks", None)
        if tasks is None:
            tasks = set()
            self._bg_tasks = tasks
        return tasks

    def _get_history(self) -> SeenHistory:
        hist = getattr(self, "_history", None)
        if hist is None:
            hist = SeenHistory(self._data_dir / "seen_history.json")
            self._history = hist
        return hist

    def _get_tag_resolver(self) -> TagResolver:
        resolver = getattr(self, "_tag_resolver", None)
        if resolver is None:
            resolver = TagResolver(self._data_dir / "tag_aliases.json")
            self._tag_resolver = resolver
        return resolver

    def _get_context(self):
        return getattr(self, "context", None)
    def _settings(self) -> Settings:
        settings = Settings.from_config(self.config)
        host = getattr(self, '_shared_host', None)
        return host.share_settings(settings) if host else settings

    def _allowed(self, settings: Settings, event: AstrMessageEvent) -> bool:
        if not settings.allowed_user_ids:
            return True
        try:
            sender = str(event.get_sender_id())
        except Exception:
            sender = ""
        return sender in settings.allowed_user_ids

    # ---------------------------------------------------------------- 命令
    @filter.command("搜图", alias={"pixiv_search", "sharemoe_search"})
    async def search(self, event: AstrMessageEvent):
        """搜图 <关键词> [数量]：经虾萌 ShareMoe 搜 Pixiv 图。"""
        event.stop_event()
        settings = self._settings()
        if not self._allowed(settings, event):
            yield event.plain_result("这个功能只对主人开放哦。")
            return
        if not settings.configured:
            yield event.plain_result(
                "虾萌 token 还没配置，请先在插件配置里填 sharemoe_token"
                "（获取方法见插件 README）。")
            return
        try:
            settings.proxy_config()
        except ShareMoeError as exc:
            yield event.plain_result(f"代理配置有误：{exc}")
            return
        keyword, count = parse_search_command(
            event.get_message_str() or "", settings.default_count)
        if not keyword:
            yield event.plain_result(
                "用法：搜图 <关键词> [数量]，比如「搜图 丛雨 3张」")
            return
        clean_keyword, has_r18_flag = extract_r18_flag(keyword)
        if has_r18_flag:
            if not settings.allow_r18:
                yield event.plain_result(
                    "当前插件未开启 allow_r18，无法搜 R18 图"
                    "（开启后将切 Danbooru rating:e 并传图床回直链）。")
                return
            if not clean_keyword:
                yield event.plain_result(
                    "请在 R18 后加上关键词，比如「搜图 芙宁娜 R18」")
                return
        use_danbooru = bool(
            has_r18_flag and settings.allow_r18 and settings.r18_use_danbooru)
        logger.info("%s 收到搜图指令 keyword=%r count=%d image_size=%s "
                    "danbooru_r18=%s",
                    LOG_PREFIX, keyword, count, settings.image_size,
                    use_danbooru)
        # 先在事件循环上启动后台搜图任务，再 yield 确认消息：
        # 若其他插件（如 meme_manager / proactive_chat）在 result_decorate 或
        # after_message_sent 阶段调用 stop_event()，框架不会再继续推进当前
        # async generator，放在 yield 之后的代码将永远不会被执行。
        session = event.unified_msg_origin
        bridge = getattr(self, '_image_bridge', None)
        batch = bridge.begin(event) if bridge else None
        bg_task = asyncio.create_task(
            self._run_search_with_watchdog(session, settings, keyword, count, batch))
        bg_tasks = self._get_bg_tasks()
        bg_tasks.add(bg_task)
        bg_task.add_done_callback(bg_tasks.discard)
        tip = "（Danbooru R18 模式，将走图床回直链）" if use_danbooru else ""
        yield event.plain_result(
            f"收到，主人。丛雨去虾萌找「{keyword}」了（{count} 张）{tip}，稍等。")
        await bg_task

    async def _run_search_with_watchdog(
        self, session: str, settings: Settings, keyword: str, count: int, batch=None
    ) -> None:
        stage = {"text": "搜索虾萌接口", "batch": batch}
        task = asyncio.create_task(
            self._do_search(session, settings, keyword, count, stage))
        try:
            await asyncio.wait_for(asyncio.shield(task),
                                   timeout=OVERALL_WATCHDOG)
        except asyncio.TimeoutError:
            logger.warning("%s 搜图超过 %.0fs 未完成，当前阶段：%s",
                           LOG_PREFIX, OVERALL_WATCHDOG, stage["text"])
            await self._send_text(
                session,
                f"主人，搜图有点慢，还在「{stage['text']}」这一步，"
                "没卡死，继续等我一下；日志搜 "
                f"{LOG_PREFIX} 可看进度。")
            await task
        except Exception:  # noqa: BLE001 - _do_search 内部已兜底回复
            logger.exception("%s 搜图任务异常。", LOG_PREFIX)

    async def _get_llm_provider(self, session: str):
        ctx = self._get_context()
        if not session or ctx is None:
            return None
        get_async = getattr(ctx, "get_using_provider_async", None)
        if callable(get_async):
            try:
                return await get_async(umo=session)
            except TypeError:
                return await get_async(session)
            except Exception:  # noqa: BLE001
                logger.debug("%s 获取异步 LLM Provider 失败。", LOG_PREFIX, exc_info=True)
        get_sync = getattr(ctx, "get_using_provider", None)
        if callable(get_sync):
            try:
                return get_sync(session)
            except Exception:  # noqa: BLE001
                logger.debug("%s 获取 LLM Provider 失败。", LOG_PREFIX, exc_info=True)
        return None

    async def _resolve_search_keyword(
        self, session: str, settings: Settings, keyword: str,
        target_source: str = "pixiv",
    ) -> tuple[str, str]:
        """将用户输入转为适合 Pixiv/Danbooru 搜索的 Tag，返回 (搜索词, 来源标签)。"""
        resolver = self._get_tag_resolver()
        if target_source == "danbooru":
            norm_kw = TagResolver._norm(keyword)
            cache_key = f"danbooru::{norm_kw}"
            if settings.enable_ai_tag:
                cached = resolver.get_ai_cache(cache_key)
                if cached:
                    return cached, ("AI" if cached != keyword else "")
                provider = await self._get_llm_provider(session)
                if provider is not None:
                    prompt = (
                        "你是 Danbooru 搜图关键词转换助手。请把用户输入转换成最适合在 "
                        "Danbooru 搜索的 1~2 个英文标准 Tag（全小写、单词间用下划线 `_`，"
                        "多个 Tag 用空格分隔，不要加 # 号和 rating:e，不要输出中文或日文）。\n"
                        "规则：\n"
                        "1. 角色常见写法如：furina_(genshin_impact)、sandrone_(genshin_impact)、"
                        "firefly_(honkai:_star_rail)、murasame_(senren_banka)、"
                        "hu_tao_(genshin_impact)、raiden_shogun；"
                        "若不确定括号后缀可直接输出核心英文角色名（如 furina、sandrone、murasame）。\n"
                        "2. 属性/服饰词用 Danbooru 标准英文（如 large_breasts、white_thighhighs、"
                        "black_thighhighs、miko、swimsuit、cat_ears）。\n"
                        "3. 保持精简（1~2 个核心 Tag），仅输出最终英文 Tag 这一行，不要任何解释、引号或标点。"
                        f"\n\n用户输入：{keyword}"
                    )
                    try:
                        resp = await asyncio.wait_for(
                            provider.text_chat(prompt=prompt),
                            timeout=AI_TAG_TIMEOUT,
                        )
                        raw_text = getattr(resp, "completion_text", "") if resp else ""
                        cleaned = _clean_ai_tag_response(raw_text).lower()
                        cleaned = re.sub(r"\brating:[eqsg]\b", "", cleaned).strip()
                        if cleaned and re.search(r"[a-z0-9]", cleaned):
                            resolver.set_ai_cache(cache_key, cleaned)
                            logger.info("%s Danbooru AI Tag 转换 %r -> %r",
                                        LOG_PREFIX, keyword, cleaned)
                            return cleaned, ("AI" if cleaned != keyword else "")
                    except Exception as exc:  # noqa: BLE001
                        logger.warning("%s Danbooru AI Tag 转换失败 keyword=%r err=%s",
                                       LOG_PREFIX, keyword, exc)
            parts = norm_kw.split(" ")
            mapped = [DANBOORU_FALLBACK_ALIASES.get(p, p) for p in parts if p]
            fallback = " ".join(mapped) if mapped else keyword
            return fallback, ("对照表" if fallback != keyword else "")

        local_hit, exact_hit, partial_hints = resolver.resolve_local(keyword)
        if exact_hit and local_hit:
            label = "对照表" if local_hit != keyword else ""
            return local_hit, label
        if settings.enable_ai_tag:
            cached = resolver.get_ai_cache(keyword)
            if cached:
                return cached, ("AI" if cached != keyword else "")
            provider = await self._get_llm_provider(session)
            if provider is not None:
                hint_line = ""
                if partial_hints:
                    pairs = ", ".join(f"{k}->{v}" for k, v in partial_hints.items())
                    hint_line = f"\n参考词汇映射：{pairs}"
                prompt = (
                    "你是 Pixiv（P站）搜图关键词转换助手。请把用户输入转换成最适合在 "
                    "Pixiv/ShareMoe 搜索的 1~3 个核心 Tag（优先用 P站最常见、出图最多的日文或英文标准 Tag，"
                    "空格分隔，不要加 # 号和括号解释）。\n"
                    "规则：\n"
                    "1. 如果用户输入包含作品名+角色名，且角色名在 P站足够唯一（如 サンドローネ、ホタル、フリーナ），"
                    "优先直接输出标准角色名（或 作品简称+角色名，例如「原神 サンドローネ」或「サンドローネ」），"
                    "如果用户写的作品名与角色实际所属作品不符（例如把原神木偶写成星穹铁道木偶），按角色真实作品理解并直接输出角色标准 Tag。\n"
                    "2. 保留核心服饰/属性词（如 白タイツ、巫女、水着、猫耳）。\n"
                    "3. 如果原词本身已经是合适的高频 Tag（如 雷電将軍、miku），直接输出规范形式。\n"
                    "4. 仅输出最终搜索词这一行，不要任何解释、引号或标点。"
                    f"{hint_line}\n\n用户输入：{keyword}"
                )
                try:
                    resp = await asyncio.wait_for(
                        provider.text_chat(prompt=prompt),
                        timeout=AI_TAG_TIMEOUT,
                    )
                    raw_text = getattr(resp, "completion_text", "") if resp else ""
                    cleaned = _clean_ai_tag_response(raw_text)
                    if cleaned:
                        resolver.set_ai_cache(keyword, cleaned)
                        logger.info("%s AI Tag 转换 %r -> %r",
                                    LOG_PREFIX, keyword, cleaned)
                        return cleaned, ("AI" if cleaned != keyword else "")
                except Exception as exc:  # noqa: BLE001
                    logger.warning("%s AI Tag 转换失败，回退本地对照/原词 keyword=%r err=%s",
                                   LOG_PREFIX, keyword, exc)
        if local_hit:
            label = "对照表" if local_hit != keyword else ""
            return local_hit, label
        return keyword, ""

    async def _do_search(self, session_or_event: Any, settings: Settings, keyword: str,
                         count: int, stage: dict) -> None:
        session = (session_or_event if isinstance(session_or_event, str)
                   else getattr(session_or_event, "unified_msg_origin", ""))
        proxy = settings.proxy_config()
        client = ShareMoeClient(settings.sharemoe_token, proxy=proxy)
        clean_keyword, has_r18_flag = extract_r18_flag(keyword)
        use_danbooru = bool(
            has_r18_flag and settings.allow_r18 and settings.r18_use_danbooru
            and clean_keyword)
        target_source = "danbooru" if use_danbooru else "pixiv"
        base_kw = clean_keyword if use_danbooru else keyword

        stage["text"] = "分析搜图 Tag"
        resolved_tag, tag_source = await self._resolve_search_keyword(
            session, settings, base_kw, target_source=target_source)
        if use_danbooru:
            search_keyword = (
                resolved_tag if "rating:" in resolved_tag.lower()
                else f"{resolved_tag} rating:e")
        else:
            search_keyword = resolved_tag

        stage["text"] = "搜索虾萌接口"
        history = self._get_history()
        exclude_ids = history.get(session, keyword)
        stats: dict = {}
        match_kws = ([resolved_tag] if use_danbooru
                     else ([resolved_tag] if resolved_tag == keyword
                           else [resolved_tag, keyword]))
        try:
            illusts = await asyncio.to_thread(
                client.search, search_keyword, count,
                allow_r18=settings.allow_r18,
                min_bookmarks=settings.min_bookmarks, stats=stats,
                exclude_ids=exclude_ids, match_keywords=match_kws,
                source=target_source, force_r18=use_danbooru)
            # Danbooru 带括号后缀如 furina_(genshin_impact) 没搜到时，尝试去后缀再搜一次
            if use_danbooru and not illusts and not stats.get("_history_hits"):
                simplified = re.sub(r"_\([^)]*\)", "", resolved_tag).strip()
                if simplified and simplified != resolved_tag:
                    logger.info("%s Danbooru Tag %r 无结果，简化为 %r 重试",
                                LOG_PREFIX, resolved_tag, simplified)
                    resolved_tag = simplified
                    search_keyword = f"{simplified} rating:e"
                    stats = {}
                    illusts = await asyncio.to_thread(
                        client.search, search_keyword, count,
                        allow_r18=settings.allow_r18,
                        min_bookmarks=settings.min_bookmarks, stats=stats,
                        exclude_ids=exclude_ids, match_keywords=[simplified],
                        source="danbooru", force_r18=True)
            # Pixiv 若转换后的 Tag 搜不到且不是被去重历史全跳过，自动回退原始关键词再搜一次
            elif (not use_danbooru and not illusts and search_keyword != keyword
                    and not stats.get("_history_hits")):
                logger.info("%s Tag %r 无结果，回退原关键词 %r 重试",
                            LOG_PREFIX, search_keyword, keyword)
                stats = {}
                illusts = await asyncio.to_thread(
                    client.search, keyword, count,
                    allow_r18=settings.allow_r18,
                    min_bookmarks=settings.min_bookmarks, stats=stats,
                    exclude_ids=exclude_ids, match_keywords=[keyword])
                search_keyword = keyword
                tag_source = ""
        except ShareMoeError as exc:
            logger.warning("%s 搜索失败 keyword=%r err=%s",
                           LOG_PREFIX, keyword, exc)
            if exc.auth:
                await self._send_text(
                    session,
                    "虾萌 token 失效了，主人。重新登录 pixivic.com 后"
                    "按 README 取新 token 填回插件配置。")
            else:
                await self._send_text(session, f"搜图失败：{exc}")
            return
        except Exception as exc:  # noqa: BLE001
            logger.exception("%s 虾萌搜图异常。", LOG_PREFIX)
            await self._send_text(session, f"搜图失败：{exc}")
            return
        if not illusts:
            hint = ""
            if not settings.allow_r18 and stats.get("filtered_r18"):
                hint = ("（有成人向结果被 allow_r18 关闭过滤，"
                        "开启后 R18 图会传图床回直链）")
            skipped_hist = len(stats.get("_history_hits", ()))
            mismatch = stats.get("filtered_mismatch", 0)
            if skipped_hist > 0:
                await self._send_text(
                    session,
                    f"「{keyword}」没有未发过的新图了（已跳过 {skipped_hist} 张发过的图），"
                    f"换个关键词试试，或发送「重置搜图记录 {keyword}」清空去重历史。{hint}")
            elif mismatch > 0:
                await self._send_text(
                    session,
                    f"虾萌接口虽返回了结果，但都不包含「{search_keyword}」标签（已过滤 {mismatch} 条无关图），"
                    f"可能该关键词在虾萌被限制或需要换个写法。{hint}")
            else:
                await self._send_text(
                    session,
                    f"「{keyword}」没找到合适的图（近期热门、已排除 AI），"
                    f"换个关键词试试。{hint}")
            return

        # 先发清单（不被下载阻塞），R18 直链上传后补发。
        stage["text"] = "发送清单"
        notes: dict[int, str] = {}
        for illust in illusts:
            if illust.is_r18:
                notes[illust.id] = (
                    "R18 图床直链稍后补发…"
                    if settings.rangpic_configured
                    else "⚠️ R18 图床未配置，未直发（见原帖链接）")
        manifest = format_manifest(keyword, illusts, {}, notes)
        if use_danbooru:
            src_note = f"[{tag_source}]" if tag_source else ""
            manifest += f"\n（Danbooru R18 模式{src_note}：「{keyword}」→「{search_keyword}」）"
        elif tag_source and search_keyword != keyword:
            manifest += f"\n（Tag 转换[{tag_source}]：「{keyword}」→「{search_keyword}」）"
        manifest += f"\n（图片规格：{settings.image_size}，下载中…）"
        if not settings.allow_r18 and stats.get("filtered_r18"):
            manifest += ("\n（另有成人向结果被 allow_r18 关闭过滤，"
                         "开启后 R18 图会传图床回直链）")
        batch = stage.get('batch')
        if batch:
            manifest += '\n可按清单编号编辑已发送的普通图片：改图3 描述 / 梦羽改图2 描述。'
        await self._send_text(session, manifest)
        logger.info("%s 清单已发送 keyword=%r 共 %d 张，开始并发下载",
                    LOG_PREFIX, keyword, len(illusts))

        # 并发下载（最多 5 张并行）。
        stage["text"] = f"下载图片（{len(illusts)} 张并发）"
        semaphore = asyncio.Semaphore(5)

        async def fetch(illust):
            async with semaphore:
                logger.info("%s 开始下载 id=%d title=%r",
                            LOG_PREFIX, illust.id, illust.title)
                return await asyncio.to_thread(
                    client.download_image, illust, settings.image_size)

        results = await asyncio.gather(
            *(fetch(i) for i in illusts), return_exceptions=True)

        out_dir = self._data_dir / "downloads" / uuid.uuid4().hex[:12]
        out_dir.mkdir(parents=True, exist_ok=True)
        image_items: list[tuple[int, Illust, Path, bytes]] = []
        r18_jobs: list[tuple[Illust, bytes, str]] = []
        failures: list[str] = []
        sent_ids: list[int] = []
        try:
            for number, (illust, result) in enumerate(zip(illusts, results), 1):
                if isinstance(result, Exception):
                    logger.warning("%s id=%d 下载最终失败：%s",
                                   LOG_PREFIX, illust.id, result)
                    failures.append(f"{illust.title}：下载失败（{result}）")
                    continue
                data, ext = result
                if illust.is_r18:
                    if settings.rangpic_configured:
                        r18_jobs.append((illust, data, ext))
                    continue
                path = out_dir / f"pixiv_{illust.id}{ext}"
                path.write_bytes(data)
                image_items.append((number, illust, path, data))

            # 先发非 R18 图，每成功发送一张立即记录去重历史。
            stage["text"] = "发送图片"
            is_real_sender = (
                getattr(self._send_image, "__func__", None)
                is ShareMoeSearchPlugin._send_image
            )
            for idx, (number, illust, path, data) in enumerate(image_items):
                if idx > 0 and is_real_sender:
                    await asyncio.sleep(0.6)
                send_res = await self._send_image(session, path)
                if send_res is False:
                    failures.append(
                        f"{illust.title}：图片发送失败（平台上传异常，可稍后再试）")
                else:
                    sent_ids.append(illust.id)
                    if batch:
                        self._image_bridge.sent(batch, number, data, client.download_urls.get(illust.id, ''),
                                                title=illust.title)
            logger.info("%s 图片发送完成 %d/%d 张",
                        LOG_PREFIX, len(sent_ids), len(image_items))
        finally:
            shutil.rmtree(out_dir, ignore_errors=True)

        # R18 并发上传图床（每张独立 client，避免 Cookie 会话竞态），
        # 直链补发一条。
        if r18_jobs:
            stage["text"] = "上传 R18 图到图床"
            logger.info("%s 开始上传 R18 图 %d 张到 RangPic",
                        LOG_PREFIX, len(r18_jobs))

            async def upload(job):
                illust, data, ext = job
                t0 = time.monotonic()
                host = getattr(self, '_shared_host', None)
                client = host.client() if host else RangPicClient(settings, proxy=proxy)
                link, note = await asyncio.to_thread(resolve_r18_link, illust, data, ext, client)
                logger.info("%s R18 上传 id=%d 耗时=%.1fs 结果=%s",
                            LOG_PREFIX, illust.id,
                            time.monotonic() - t0,
                            "成功" if link else note)
                return illust, link, note

            uploaded = await asyncio.gather(
                *(upload(j) for j in r18_jobs), return_exceptions=True)
            lines = ["R18 图床直链："]
            r18_sent_ids: list[int] = []
            for item in uploaded:
                if isinstance(item, Exception):
                    lines.append(f"⚠️ 上传异常：{item}")
                    continue
                illust, link, note = item
                if link:
                    r18_sent_ids.append(illust.id)
                lines.append(
                    f"{illust.title}：{link}" if link
                    else f"{illust.title}：{note}")
            send_txt_res = await self._send_text(session, "\n".join(lines))
            if send_txt_res is not False:
                sent_ids.extend(r18_sent_ids)

        if sent_ids:
            history.add(session, keyword, sent_ids)

        if failures:
            await self._send_text(
                session, "以下图片未能发送：\n" + "\n".join(failures))
        stage["text"] = "完成"
        logger.info("%s 搜图全流程完成 keyword=%r 发图=%d R18=%d 失败=%d",
                    LOG_PREFIX, keyword, len(image_items),
                    len(r18_jobs), len(failures))

    @filter.command("重置搜图记录", alias={"清空搜图记录", "reset_pixiv_history"})
    async def reset_history(self, event: AstrMessageEvent):
        """重置搜图记录 [关键词]：清空当前会话的已发图去重历史。"""
        event.stop_event()
        settings = self._settings()
        if not self._allowed(settings, event):
            yield event.plain_result("这个功能只对主人开放哦。")
            return
        body = (event.get_message_str() or "").strip()
        for prefix in ("重置搜图记录", "清空搜图记录",
                       "/重置搜图记录", "/清空搜图记录",
                       "/reset_pixiv_history", "reset_pixiv_history"):
            if body.startswith(prefix):
                body = body[len(prefix):].strip(" :：")
                break
        removed = self._get_history().clear(event.unified_msg_origin, body)
        if body:
            msg = (f"已清空「{body}」的去重记录（共 {removed} 张）。"
                   if removed else f"「{body}」本来就没有去重记录。")
        else:
            msg = (f"已清空本会话所有关键词的去重记录（共 {removed} 张）。"
                   if removed else "本会话本来就没有去重记录。")
        yield event.plain_result(msg)

    @filter.command("添加tag", alias={"add_tag"})
    async def add_tag_alias(self, event: AstrMessageEvent):
        """添加tag <中文别名> => <P站Tag>：扩充本地 Tag 对照表。"""
        event.stop_event()
        settings = self._settings()
        if not self._allowed(settings, event):
            yield event.plain_result("这个功能只对主人开放哦。")
            return
        body = (event.get_message_str() or "").strip()
        for prefix in ("添加tag", "/添加tag", "add_tag", "/add_tag"):
            if body.startswith(prefix):
                body = body[len(prefix):].strip(" :：")
                break
        m = re.match(r"^(.+?)\s*(?:=>|->|=|＝)\s*(.+)$", body)
        if not m:
            yield event.plain_result(
                "用法：添加tag <中文别名> => <P站Tag>\n"
                "例如：添加tag 木偶 => サンドローネ")
            return
        alias, target = m.group(1).strip(), m.group(2).strip()
        self._get_tag_resolver().set_alias(alias, target)
        yield event.plain_result(f"已添加 Tag 对照：「{alias}」→「{target}」")

    @filter.command("删除tag", alias={"del_tag"})
    async def remove_tag_alias(self, event: AstrMessageEvent):
        """删除tag <中文别名>：从本地 Tag 对照表移除。"""
        event.stop_event()
        settings = self._settings()
        if not self._allowed(settings, event):
            yield event.plain_result("这个功能只对主人开放哦。")
            return
        body = (event.get_message_str() or "").strip()
        for prefix in ("删除tag", "/删除tag", "del_tag", "/del_tag"):
            if body.startswith(prefix):
                body = body[len(prefix):].strip(" :：")
                break
        if not body:
            yield event.plain_result("用法：删除tag <中文别名>")
            return
        ok = self._get_tag_resolver().remove_alias(body)
        yield event.plain_result(
            f"已删除 Tag 对照：「{body}」" if ok else f"对照表里没有「{body}」。")

    @filter.command("搜图状态", alias={"pixiv_status", "sharemoe_status"})
    async def status(self, event: AstrMessageEvent):
        event.stop_event()
        settings = self._settings()
        proxy = None
        proxy_error = ""
        try:
            proxy = settings.proxy_config()
        except ShareMoeError as exc:
            proxy_error = str(exc)
        if proxy_error:
            proxy_line = f"代理：配置错误（{proxy_error}）"
        elif proxy:
            proxy_line = f"代理：已配置 {proxy.display}（搜索/下图走代理）"
        else:
            proxy_line = "代理：未配置（直连）"
        lines = ["虾萌搜图状态",
                 f"token：{'已配置' if settings.configured else '未配置'}",
                 proxy_line,
                 f"默认张数：{settings.default_count}，"
                 f"收藏门槛：{settings.min_bookmarks}，"
                 f"成人向：{'允许（传图床回直链）' if settings.allow_r18 else '跳过'}",
                 f"图片规格：{settings.image_size}（large 快 / original 原图）",
                 f"Tag 智能转换：{'开启（本地对照表 + AstrBot AI）' if settings.enable_ai_tag else '仅本地对照表'}",
                 f"R18 Danbooru 模式：{'开启（关键词带 R18 切 Danbooru rating:e）' if settings.r18_use_danbooru else '关闭'}",
                 f"RangPic 图床：{'已配置' if settings.rangpic_configured else '未配置'}"
                 + (f"（{settings.rangpic_base_url}，"
                    f"{'走代理' if settings.rangpic_use_proxy else '直连'}）"
                    if settings.rangpic_base_url else "")]
        if settings.configured and not proxy_error:
            client = ShareMoeClient(settings.sharemoe_token, proxy=proxy)
            try:
                result = await asyncio.to_thread(client.check_token)
                lines.append(f"虾萌接口：{result}")
            except ShareMoeError as exc:
                lines.append(f"虾萌接口：{exc}"
                             + ("（请重新获取 token）" if exc.auth else ""))
            except Exception as exc:  # noqa: BLE001
                lines.append(f"虾萌接口：连接失败（{exc}）"
                             f"{proxy_error_hint(proxy)}")
        yield event.plain_result("\n".join(lines))

    # ---------------------------------------------------------------- 发送
    async def _send_text(self, session: str, text: str) -> bool:
        if not session or not self.interaction_current():
            return False
        chain = MessageChain()
        chain.chain = [Plain(text)] if Plain else []
        try:
            await self.context.send_message(session, chain)
            return True
        except Exception:  # noqa: BLE001
            logger.exception("虾萌搜图文字发送失败。")
            return False

    async def _send_image(self, session: str, path: Path,
                          retries: int = 1) -> bool:
        if not session or CompImage is None:
            return False
        for attempt in range(retries + 1):
            if not self.interaction_current():
                return False
            try:
                image = CompImage.fromFileSystem(str(path))
            except Exception:
                image = CompImage(file=str(path))
            chain = MessageChain()
            chain.chain = [image]
            try:
                await self.context.send_message(session, chain)
                return True
            except Exception:  # noqa: BLE001
                if attempt < retries:
                    logger.warning("%s 图片发送失败，1.5s 后重试第 %d 次。",
                                   LOG_PREFIX, attempt + 1)
                    await asyncio.sleep(1.5)
                else:
                    logger.exception("虾萌搜图图片发送失败。")
        return False

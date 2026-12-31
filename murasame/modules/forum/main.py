"""AstrBot 论坛热帖截图推送插件（上传接口 + 文件夹监听）。

链路（v1.8.0 起唯一链路）：巡查任务把截图（一帖一张，命名
forum_<来源>_YYYYMMDD_HHMM_序号ofNN.jpg）通过主人自建上传接口
（POST multipart 多个 file 字段）上传到 NAS，服务器保存到 /photos
对应目录并给文件名加时间戳前缀（如
20261212_111459_631_forum_xhs_20261212_1251_01of05.jpg，原名保留在
后面）；本插件定时扫描 watch_dir（指向该目录），解析带前缀的保存名
凑批推送，推完移入归档。标题/tag 清单不能单独上传（接口只收图片），
发送方把每条标题+tag 以 JPEG COM 段（UTF-8，标记头
FORUM-POSTER-TEXT\n）嵌入对应图片，插件读出来拼推送文字；实况图/
原帖附带行嵌在第一张图 COM 末尾，推送时收集到正文末尾。首次成功
扫描只建立基线，已有图只登记、不推送、不移动——先装插件、填
watch_dir、绑定，再开始上传新图。

约定文件名（兼容服务器时间戳前缀）：
    forum_<来源>_<YYYYMMDD>_<HHMM>_<序号>of<总张数>.png|.jpg
    例如 forum_nga_20261211_1451_01of05.png、forum_xhh_20261211_1451_01of01.png

- 来源 nga = NGA 晴风村，xhh = 小黑盒情投一盒，xhs = 小红书，ins = Instagram，其他来源原样显示；
- 同一批次（来源 + 日期 + 时间相同）的图凑齐总张数后一起推送，
  超过 batch_wait_minutes 还没凑齐就先推已有的，并注明缺哪张；
- 不符合命名约定的图只要带配置的前缀，也会作为单图批次推送。

防重复与防旧图：文件以「文件名 + 大小 + 修改时间」标识防重复，
修改时间超过 max_age_hours 的图永不推送；同批已推序号
（index_already_pushed）不重推，重复上传同一批也不会重复推送。

推送模式：push_mode=image 直接发图片（默认）；push_mode=link 先把
每张图上传到自建 RangPic 图床，再只发标题/tag + 直链的文字清单。

纯文字清单（v1.9.0）：监听目录里形如 forum_<来源>_YYYYMMDD_HHMM.txt
（兼容上传时间戳前缀）的文件按标题+链接清单推送纯文字消息，内容每条
「序号. 标题」一行、下一行原帖链接；防重/基线/安静时段/退避/归档
与图片批次一致，NGA/小黑盒不再截图时走这条。

推送目标：在目标会话里发送「绑定论坛推送」，插件记下该会话的
unified_msg_origin，之后用 context.send_message 主动推送。
未绑定会话时新图只攒着，不推送。
个别平台不支持主动消息，绑定后请先用一张测试图验证。
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import codecs
import gzip
import http.cookiejar
import json
import mimetypes
import os
import re
import shutil
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.star import Context, Star, register

try:
    from astrbot.api.message_components import Image as CompImage
    from astrbot.api.message_components import Node, Nodes, Plain
except Exception:  # pragma: no cover - 旧版/测试环境无此模块时合并转发不可用
    CompImage = Node = Nodes = Plain = None  # type: ignore

try:
    from astrbot.core.utils.astrbot_path import get_astrbot_plugin_data_path
except Exception:  # pragma: no cover - 兼容测试或旧版 AstrBot

    def get_astrbot_plugin_data_path() -> str:
        return str(Path.cwd() / "data" / "plugin_data")


try:  # 工具箱内以 modules.forum.main 加载
    from .push_queue import (
        PushQueueStore,
        public_record as _push_public_record,
        validate_push_payload,
    )
except ImportError:  # 独立版插件 / 测试按文件加载 main.py 时同目录加载
    import importlib.util as _importlib_util
    import sys as _sys

    _push_queue_spec = _importlib_util.spec_from_file_location(
        "forum_push_queue", Path(__file__).resolve().parent / "push_queue.py"
    )
    _push_queue_mod = _importlib_util.module_from_spec(_push_queue_spec)
    _sys.modules[_push_queue_spec.name] = _push_queue_mod
    _push_queue_spec.loader.exec_module(_push_queue_mod)
    PushQueueStore = _push_queue_mod.PushQueueStore
    _push_public_record = _push_queue_mod.public_record
    validate_push_payload = _push_queue_mod.validate_push_payload

PLUGIN_NAME = "astrbot_plugin_forum_poster"
PLUGIN_VERSION = "1.15.0"
# 清单文字单条消息上限（字符）；更长的清单按行拆成多条顺序发送。
MAX_BODY_CHARS = 1500
# 图片发送分段上限：主人微信实测 1125x12486 整图可正常收到，阈值放宽
# 到 12000px，单帖图通常不切段；更高才纵向切段防平台静默丢弃。
MAX_SEGMENT_HEIGHT = 12000
SEGMENT_JPEG_QUALITY = 85
SINGLE_JPEG_QUALITY = 88

SOURCE_LABELS = {
    "nga": "NGA 晴风村",
    "xhh": "小黑盒 情投一盒",
    "xiaoheihe": "小黑盒 情投一盒",
    "xhs": "小红书",
    "xiaohongshu": "小红书",
    "ins": "Instagram",
    "instagram": "Instagram",
    "nanplus": "南+ 茶馆",
    "bilibili": "B站",
    "harmony": "开源鸿蒙",
    "x": "X",
}

# forum_nga_20261211_1351_01of02.jpg
FILENAME_RE = re.compile(
    r"^(?P<prefix>.+?)_(?P<source>[a-z0-9]+)_(?P<date>\d{8})_(?P<time>\d{4})"
    r"_(?P<index>\d{1,2})of(?P<total>\d{1,2})\.(?:jpg|jpeg|png|webp)$",
    re.IGNORECASE,
)

IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp"}
# 纯文字清单：forum_<来源>_YYYYMMDD_HHMM.txt（兼容上传时间戳前缀），
# 内容每条「序号. 标题」一行、下一行原帖链接，插件只发纯文字推送。
TEXT_FILENAME_RE = re.compile(
    r"^(?P<prefix>.+?)_(?P<source>[a-z0-9]+)_(?P<date>\d{8})_(?P<time>\d{4})\.txt$",
    re.IGNORECASE,
)
# 南+ gofile 归档文件（只归档存放，绝不推微信、不进 forum_ 批次）。
# 新格式：[<前缀>]nanplus_gofile_<tid>.<YYYY-MM-DD>.<base64url>.<原文件名>
NANPLUS_GOFILE_NEW_RE = re.compile(
    r"nanplus_gofile_(\d+)\.(\d{4}-\d{2}-\d{2})\.([^.]*)\.(.+)$"
)
# 旧格式：[<前缀>]nanplus_gofile_<tid>_<原文件名>
NANPLUS_GOFILE_OLD_RE = re.compile(r"nanplus_gofile_(\d+)_(.+)$")
NANPLUS_GOFILE_STABILITY_SECONDS = 10.0
NANPLUS_GOFILE_ERROR_SUPPRESS_SECONDS = 3600.0
_GOFILE_B64_CHARS_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_GOFILE_ILLEGAL_CHARS_RE = re.compile(r'[\\/:*?"<>|\x00-\x1f\x7f]')
_GOFILE_MAX_SEGMENT_LEN = 64
# 部分落盘名去掉时间戳和扩展名后，主名恰好截在第 80 个字符。
_GOFILE_CLIPPED_STEM_LEN = 80
STATE_RETENTION_DAYS = 14
MAX_ATTEMPTS = 5


# --------------------------------------------------------------------- utils
def _as_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "on", "是", "开", "启用"}:
        return True
    if text in {"0", "false", "no", "off", "否", "关", "禁用"}:
        return False
    return default


def _as_int(value: Any, default: int, minimum: int, maximum: int) -> int:
    try:
        number = int(float(str(value).strip()))
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, number))


def _as_str(value: Any, default: str = "") -> str:
    if value is None:
        return default
    return str(value).strip()


def parse_iso_time(raw: Any) -> datetime | None:
    """解析 state.json 里存的 ISO 时间，统一转成 aware UTC。"""
    text = _as_str(raw)
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def parse_quiet_hours(raw: str) -> tuple[int, int] | None:
    """解析 ``23-8`` / ``23:00-08:00``，返回 (开始小时, 结束小时)。"""
    text = (raw or "").strip()
    if not text:
        return None
    match = re.match(r"^(\d{1,2})(?::\d{2})?\s*[-~]\s*(\d{1,2})(?::\d{2})?$", text)
    if not match:
        return None
    start, end = int(match.group(1)), int(match.group(2))
    if not (0 <= start <= 23 and 0 <= end <= 23) or start == end:
        return None
    return start, end


def in_quiet_hours(quiet: tuple[int, int] | None, now: datetime) -> bool:
    if quiet is None:
        return False
    start, end = quiet
    hour = now.hour
    if start < end:
        return start <= hour < end
    return hour >= start or hour < end


@dataclass(frozen=True)
class ParsedName:
    source: str
    batch_key: str
    batch_label: str
    date: str
    index: int
    total: int


# 上传接口保存名的时间戳前缀：20261212_111459_631_forum_xhs_...jpg
_UPLOAD_TIMESTAMP_PREFIX_RE = re.compile(r"^\d{8}_\d{6}_\d+_")


def strip_upload_timestamp_prefix(filename: str) -> str:
    """去掉上传接口给保存名加的时间戳前缀，还原约定文件名。"""
    return _UPLOAD_TIMESTAMP_PREFIX_RE.sub("", filename or "", count=1)


def name_matches_prefix(filename: str, prefix: str) -> bool:
    """文件名（或去掉时间戳前缀后）是否以配置前缀开头。"""
    if not prefix:
        return True
    lowered = (filename or "").lower()
    wanted = prefix.lower()
    return lowered.startswith(wanted) or strip_upload_timestamp_prefix(
        lowered
    ).startswith(wanted)


def parse_filename(filename: str, prefix: str) -> ParsedName | None:
    """按约定解析文件名；不符合约定返回 None（调用方按单图处理）。

    兼容上传接口的保存名（时间戳前缀 + 约定名），批次 key 与原名一致。
    """
    candidate = strip_upload_timestamp_prefix(filename or "")
    match = FILENAME_RE.match(candidate)
    if not match:
        return None
    if prefix and not candidate.lower().startswith(prefix.lower()):
        return None
    source = match.group("source").lower()
    date, clock = match.group("date"), match.group("time")
    index, total = int(match.group("index")), int(match.group("total"))
    if total < 1 or index < 1 or index > total:
        return None
    label = SOURCE_LABELS.get(source, source.upper())
    batch_label = f"{label} · {date[4:6]}-{date[6:8]} {clock[:2]}:{clock[2:]}"
    return ParsedName(
        source=source,
        batch_key=f"{source}_{date}_{clock}",
        batch_label=batch_label,
        date=date,
        index=index,
        total=total,
    )


@dataclass(frozen=True)
class ParsedTextName:
    source: str
    batch_key: str
    batch_label: str
    date: str


def parse_text_filename(filename: str, prefix: str) -> ParsedTextName | None:
    """解析纯文字清单文件名 forum_<来源>_YYYYMMDD_HHMM.txt。

    兼容上传接口保存名（时间戳前缀 + 约定名，如
    20261215_130358_193_forum_xhh_20261215_1259.txt）。
    """
    candidate = strip_upload_timestamp_prefix(filename or "")
    match = TEXT_FILENAME_RE.match(candidate)
    if not match:
        return None
    if prefix and not candidate.lower().startswith(prefix.lower()):
        return None
    source = match.group("source").lower()
    date, clock = match.group("date"), match.group("time")
    label = SOURCE_LABELS.get(source, source.upper())
    return ParsedTextName(
        source=source,
        batch_key=f"{source}_{date}_{clock}",
        batch_label=f"{label} · {date[4:6]}-{date[6:8]} {clock[:2]}:{clock[2:]}",
        date=date,
    )


# ------------------------------------------------------------------ settings
@dataclass(frozen=True)
class Settings:
    enabled: bool = True
    # 监听目录（必填）：上传服务 /photos 在 NAS 上对应的实际目录。
    watch_dir: str = ""
    archive_dir: str = ""
    poll_interval_seconds: int = 60
    prefix: str = "forum_"
    batch_wait_minutes: int = 10
    max_age_hours: int = 72
    quiet_hours: str = ""
    # 合并转发推送（实验）：整批装进一个合并转发框发送，失败回退逐条。
    merged_forward: bool = False
    # ---- 推送模式与自建图床 ----
    # image = 直接发图片（默认）；link = 上传自建 RangPic 后只发直链文字。
    push_mode: str = "image"
    # 自建 RangPic 图床地址，如 http://1.2.3.4:17777（占位示例，不要硬编码真实地址）。
    image_host_base_url: str = ""
    # API Token（优先）；无 Token 时用账号密码登录换会话 Cookie。
    image_host_token: str = ""
    image_host_username: str = ""
    image_host_password: str = ""
    # 上传过期小时数，默认 72 小时；0 = 不过期（原样传给图床）。
    image_host_expires_hours: int = 72
    image_host_privacy: str = "public"
    # ---- 作者订阅（回复数字关注） ----
    author_subscribe_enabled: bool = True
    # 数字回复有效时间窗（小时）：只认最近一批推送后此窗内的回复。
    author_subscribe_window_hours: int = 24
    # 同步接口令牌（secret）：Muse 轮询作者订阅队列时在
    # X-Subscribe-Token 头里带；留空则接口只认 AstrBot 登录身份。
    subscribe_sync_token: str = ""
    # 推送中转 API 令牌（secret）：Muse POST 推送时在 X-Push-Token
    # 头里带；留空则推送接口一律拒绝（不允许无令牌推送）。
    push_api_token: str = ""
    # 内部字段：插件数据目录，不来自配置。
    data_dir: Path | None = None

    @classmethod
    def from_config(
        cls, config: Any, data_dir: Path | None = None
    ) -> "Settings":
        data: dict[str, Any] = config if isinstance(config, dict) else {}
        # prefix 是新配置名，兼容旧版 filename_prefix。
        prefix = _as_str(data.get("prefix")) or _as_str(data.get("filename_prefix"))
        # 旧版本配置残留的已移除字段直接忽略，不报错。
        return cls(
            enabled=_as_bool(data.get("enabled"), True),
            watch_dir=_as_str(data.get("watch_dir")),
            archive_dir=_as_str(data.get("archive_dir")),
            poll_interval_seconds=_as_int(
                data.get("poll_interval_seconds"), 60, 5, 3600
            ),
            prefix=prefix or "forum_",
            batch_wait_minutes=_as_int(data.get("batch_wait_minutes"), 10, 0, 180),
            max_age_hours=_as_int(data.get("max_age_hours"), 72, 1, 720),
            quiet_hours=_as_str(data.get("quiet_hours")),
            merged_forward=_as_bool(data.get("merged_forward"), False),
            push_mode=(
                "link"
                if _as_str(data.get("push_mode"), "image").lower() == "link"
                else "image"
            ),
            image_host_base_url=_as_str(data.get("image_host_base_url")).rstrip("/"),
            image_host_token=_as_str(data.get("image_host_token")),
            image_host_username=_as_str(data.get("image_host_username")),
            image_host_password=_as_str(data.get("image_host_password")),
            image_host_expires_hours=_as_int(
                data.get("image_host_expires_hours"), 72, 0, 87600
            ),
            image_host_privacy=_as_str(data.get("image_host_privacy")) or "public",
            author_subscribe_enabled=_as_bool(
                data.get("author_subscribe_enabled"), True
            ),
            author_subscribe_window_hours=_as_int(
                data.get("author_subscribe_window_hours"), 24, 1, 168
            ),
            subscribe_sync_token=_as_str(data.get("subscribe_sync_token")),
            push_api_token=_as_str(data.get("push_api_token")),
            data_dir=data_dir,
        )

    @property
    def is_link_mode(self) -> bool:
        return self.push_mode == "link"

    @property
    def image_host_configured(self) -> bool:
        # 自建 RangPic 需地址 + 凭据（Token 或账号密码）。
        return bool(
            self.image_host_base_url
            and (
                self.image_host_token
                or (self.image_host_username and self.image_host_password)
            )
        )

    @property
    def image_host_label(self) -> str:
        return "自建RangPic图床"

    @property
    def configured(self) -> bool:
        return bool(self.watch_dir)

    @property
    def watch_path(self) -> Path:
        return Path(self.watch_dir).expanduser()

    @property
    def archive_path(self) -> Path:
        """归档目录：留空时用监听目录下 archive。"""
        if self.archive_dir:
            return Path(self.archive_dir).expanduser()
        return self.watch_path / "archive"


# --------------------------------------------------------------------- state
class StateStore:
    """state.json 持久化：绑定会话、已见文件、基线与上次扫描结果。"""

    def __init__(self, path: Path):
        self.path = path
        self.data: dict[str, Any] = {
            "version": 2,
            "baseline_done": False,
            "baseline_dir": "",
            "bound_umos": [],
            "seen": {},
            "last_poll_at": "",
            "last_error": "",
            "last_pending": 0,
            "last_pending_batches": 0,
            # 最近一次推送结果：{at, ok, label, batches, images, segments, error}
            "last_push_result": {},
        }
        self.load()

    def load(self) -> None:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(raw, dict):
            return
        if raw.get("version") != 2:
            # 从图床版（v1）升级：保留绑定会话，已见记录作废并重新建基线，
            # 避免把监听目录里已有的图当新图补推。
            if isinstance(raw.get("bound_umos"), list):
                self.data["bound_umos"] = raw["bound_umos"]
            return
        # 只读当前版本认识的键；旧 state 里的已移除字段残留数据
        # 直接忽略，下次 save 时自然清掉。
        for key in self.data:
            if key in raw:
                self.data[key] = raw[key]
        if not isinstance(self.data.get("seen"), dict):
            self.data["seen"] = {}
        if not isinstance(self.data.get("bound_umos"), list):
            self.data["bound_umos"] = []
        if not isinstance(self.data.get("last_push_result"), dict):
            self.data["last_push_result"] = {}

    def save(self) -> None:
        self._prune()
        payload = json.dumps(self.data, ensure_ascii=False, separators=(",", ":"))
        if payload == getattr(self, "_last_payload", None):
            return  # 无变化不写盘，避免每轮扫描都落盘卡顿
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".json.tmp")
            tmp.write_text(payload, encoding="utf-8")
            os.replace(tmp, self.path)
            self._last_payload = payload
        except OSError:
            logger.exception("论坛推送插件保存状态失败：%s", self.path)

    def _prune(self) -> None:
        # 文件移走后记录保留一段时间（批次凑齐判断与防重复都要用），
        # 超过保留期再清理，避免 state.json 无限增长。
        cutoff = datetime.now(timezone.utc) - timedelta(days=STATE_RETENTION_DAYS)
        for store_name in ("seen",):
            store = self.data.get(store_name) or {}
            for key in list(store):
                record = store[key] if isinstance(store[key], dict) else {}
                first_seen = parse_iso_time(
                    record.get("first_seen_at") or record.get("pushed_at"))
                if first_seen is not None and first_seen < cutoff:
                    del store[key]

    @property
    def seen(self) -> dict[str, Any]:
        return self.data["seen"]

    @property
    def bound_umos(self) -> list[str]:
        return self.data["bound_umos"]


class AuthorSubscribeStore:
    """author_subscriptions.json：作者编号映射、订阅库与同步队列。

    - batches：最近推送批次的编号→作者映射（保留最近 30 批）；
    - authors：已订阅作者（author_id 为主键，status active/unfollowed）；
    - queue：待 Muse 同步的订阅事件，ack 后标记已同步。
    """

    MAX_BATCHES = 30

    def __init__(self, path: Path):
        self.path = path
        self.data: dict[str, Any] = {"batches": {}, "authors": {}, "queue": []}
        self.load()

    def load(self) -> None:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(raw, dict):
            return
        for key in self.data:
            if isinstance(raw.get(key), type(self.data[key])):
                self.data[key] = raw[key]

    def save(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".json.tmp")
            tmp.write_text(
                json.dumps(self.data, ensure_ascii=False, indent=1),
                encoding="utf-8",
            )
            os.replace(tmp, self.path)
        except OSError:
            logger.exception("作者订阅数据保存失败：%s", self.path)

    def record_batch(
        self, batch_key: str, mapping: dict[str, dict[str, str]], now: datetime
    ) -> None:
        if not mapping:
            return
        self.data["batches"][batch_key] = {
            "pushed_at": now.isoformat(),
            "items": mapping,
        }
        while len(self.data["batches"]) > self.MAX_BATCHES:
            oldest = min(
                self.data["batches"],
                key=lambda k: self.data["batches"][k].get("pushed_at", ""),
            )
            del self.data["batches"][oldest]
        self.save()

    def latest_batch(self) -> tuple[str, dict[str, Any]] | None:
        if not self.data["batches"]:
            return None
        key = max(
            self.data["batches"],
            key=lambda k: self.data["batches"][k].get("pushed_at", ""),
        )
        return key, self.data["batches"][key]

    def subscribe(
        self, numbers: list[str], umo: str, now: datetime
    ) -> tuple[list[str], list[str]] | None:
        """按最近一批映射订阅；编号不全在映射里返回 None（不处理）。

        返回 (新关注作者名, 已关注作者名)。同时写同步队列。
        """
        latest = self.latest_batch()
        if latest is None:
            return None
        batch_key, batch = latest
        items = batch.get("items") or {}
        if not numbers or any(n not in items for n in numbers):
            return None
        added: list[str] = []
        already: list[str] = []
        subscribed: list[dict[str, str]] = []
        for number in numbers:
            info = items[number]
            author_id = info["author_id"]
            name = info.get("author_name") or author_id
            existing = self.data["authors"].get(author_id)
            if existing and existing.get("status") == "active":
                existing["select_count"] = int(existing.get("select_count") or 1) + 1
                already.append(name)
            else:
                record = existing or {}
                record.update(
                    {
                        "author_id": author_id,
                        "author_name": info.get("author_name", ""),
                        "profile_url": info.get("profile_url", ""),
                        "status": "active",
                        "selected_at": now.isoformat(),
                        "source_note_id": info.get("note_id", ""),
                        "select_count": int(record.get("select_count") or 0) + 1,
                    }
                )
                self.data["authors"][author_id] = record
                added.append(name)
            subscribed.append({"number": number, **info})
        self.data["queue"].append(
            {
                "id": uuid.uuid4().hex,
                "created_at": now.isoformat(),
                "umo": umo,
                "batch_key": batch_key,
                "numbers": numbers,
                "authors": subscribed,
                "acked": False,
            }
        )
        self.save()
        return added, already


# --------------------------------------------------------------------- files
@dataclass(frozen=True)
class LocalFile:
    path: Path
    name: str
    size: int
    mtime: float

    @property
    def key(self) -> str:
        """文件标识：文件名 + 大小 + 修改时间。"""
        return f"{self.name}|{self.size}|{self.mtime:.3f}"


def scan_watch_dir(settings: Settings) -> list[LocalFile]:
    """扫描监听目录顶层符合前缀的图片（忽略 .tmp- 与隐藏文件）。"""
    return scan_image_dir(settings, settings.watch_path)


def scan_image_dir(settings: Settings, watch: Path) -> list[LocalFile]:
    """扫描监听目录顶层符合前缀的图片。

    上传接口保存名带时间戳前缀（如 20261212_111459_631_forum_xhs_…），
    去掉前缀后符合前缀的同样收。
    """
    if not watch.is_dir():
        raise FileNotFoundError(f"目录不存在或不是文件夹：{watch}")
    prefix = settings.prefix.lower()
    files: list[LocalFile] = []
    for entry in sorted(watch.iterdir(), key=lambda p: p.name):
        name = entry.name
        if name.startswith(".") or name.lower().startswith(".tmp-"):
            continue
        if is_nanplus_gofile_filename(name):
            continue
        if entry.suffix.lower() not in IMAGE_SUFFIXES:
            continue
        if not name_matches_prefix(name, prefix):
            continue
        try:
            if not entry.is_file():
                continue
            stat = entry.stat()
        except OSError:
            continue
        if stat.st_size <= 0:
            continue
        files.append(
            LocalFile(path=entry, name=name, size=stat.st_size, mtime=stat.st_mtime)
        )
    return files


def scan_text_dir(settings: Settings, watch: Path | None = None) -> list[LocalFile]:
    """扫描监听目录顶层的纯文字清单 txt（约定命名，含时间戳前缀保存名）。"""
    watch = watch if watch is not None else settings.watch_path
    if not watch.is_dir():
        raise FileNotFoundError(f"目录不存在或不是文件夹：{watch}")
    files: list[LocalFile] = []
    for entry in sorted(watch.iterdir(), key=lambda p: p.name):
        name = entry.name
        if name.startswith(".") or name.lower().startswith(".tmp-"):
            continue
        if is_nanplus_gofile_filename(name):
            continue
        if entry.suffix.lower() != ".txt":
            continue
        if parse_text_filename(name, settings.prefix) is None:
            continue
        try:
            if not entry.is_file():
                continue
            stat = entry.stat()
        except OSError:
            continue
        if stat.st_size <= 0:
            continue
        files.append(
            LocalFile(path=entry, name=name, size=stat.st_size, mtime=stat.st_mtime)
        )
    return files


# -------------------------------------------------------------------- batches
@dataclass
class Batch:
    key: str
    label: str
    total: int
    items: dict[int, LocalFile] = field(default_factory=dict)
    pushed_indices: set[int] = field(default_factory=set)
    oldest_first_seen: datetime | None = None

    @property
    def missing(self) -> list[int]:
        have = set(self.items) | self.pushed_indices
        return [i for i in range(1, self.total + 1) if i not in have]

    @property
    def complete(self) -> bool:
        return not self.missing


def select_batches(
    files: list[LocalFile],
    state: StateStore,
    settings: Settings,
    now: datetime,
) -> tuple[list[Batch], int, int]:
    """从扫描结果里挑出待推送批次；顺带更新 state 的已见记录。

    返回 (可推送批次, 待推送图片数, 待推送批次数)。未凑齐且未超等待
    时间的批次不返回，但计入待推送数。调用方负责在处理完后 state.save()。
    """
    max_age_seconds = settings.max_age_hours * 3600
    now_ts = now.timestamp()
    batches: dict[str, Batch] = {}
    pending_images = 0

    # 已推送并移走的文件不在目录里，但批次凑齐判断需要知道哪些组已推过。
    for record in state.seen.values():
        if not isinstance(record, dict) or record.get("status") != "pushed":
            continue
        parsed = parse_filename(_as_str(record.get("filename")), settings.prefix)
        if parsed is None:
            continue
        batch = batches.setdefault(
            parsed.batch_key,
            Batch(key=parsed.batch_key, label=parsed.batch_label, total=parsed.total),
        )
        batch.total = max(batch.total, parsed.total)
        batch.pushed_indices.add(parsed.index)

    for local in files:
        record = state.seen.get(local.key)
        if record is None:
            record = {
                "filename": local.name,
                "size": local.size,
                "mtime": local.mtime,
                "first_seen_at": now.isoformat(),
                "status": "pending",
                "attempts": 0,
            }
            state.seen[local.key] = record
        status = record.get("status")
        if status in {"baseline", "failed", "skipped", "pushed"}:
            continue
        if now_ts - local.mtime > max_age_seconds:
            record["status"] = "skipped"
            record["skip_reason"] = "too_old"
            continue

        parsed = parse_filename(local.name, settings.prefix)
        if parsed is None:
            key, label, index, total = f"single_{local.key}", "论坛热帖", 1, 1
        else:
            key, label = parsed.batch_key, parsed.batch_label
            index, total = parsed.index, parsed.total
        batch = batches.setdefault(key, Batch(key=key, label=label, total=total))
        batch.total = max(batch.total, total)
        first_seen = parse_iso_time(record.get("first_seen_at")) or now
        if batch.oldest_first_seen is None or first_seen < batch.oldest_first_seen:
            batch.oldest_first_seen = first_seen
        if index in batch.pushed_indices:
            # 同一组已推过（例如超时推送后迟到的同名文件），不再重复推。
            record["status"] = "skipped"
            record["skip_reason"] = "index_already_pushed"
            continue
        batch.items[index] = local
        pending_images += 1

    pending_batches = sum(1 for b in batches.values() if b.items)
    ready: list[Batch] = []
    wait = timedelta(minutes=settings.batch_wait_minutes)
    for batch in batches.values():
        if not batch.items:
            continue
        waited = (
            batch.oldest_first_seen is not None
            and now - batch.oldest_first_seen >= wait
        )
        if batch.complete or waited:
            ready.append(batch)
    ready.sort(key=lambda b: (b.oldest_first_seen or now, b.key))
    return ready, pending_images, pending_batches



# ------------------------------------------------------------ 纯文字清单
@dataclass
class TextList:
    """一份待推送的纯文字清单（标题+链接，不带图）。"""

    local: LocalFile
    parsed: ParsedTextName
    body_text: str
    entry_count: int

    @property
    def label(self) -> str:
        return self.parsed.batch_label

    def as_batch(self) -> Batch:
        """借 Batch 结构复用退避/失败记录（单文件批次）。"""
        return Batch(
            key=self.parsed.batch_key,
            label=self.parsed.batch_label,
            total=1,
            items={1: self.local},
        )


def count_text_entries(body_text: str) -> int:
    """按「序号. 标题」行数统计清单条目数。"""
    return sum(
        1
        for line in clean_body_titles(body_text)
        if _NUMBERED_LINE_RE.match(line)
    )


_SOURCE_ICONS = {"nga": "🏛️", "xhh": "🎮", "xiaoheihe": "🎮", "nanplus": "🍵", "bilibili": "📺", "harmony": "🌀", "x": "🐦"}
_NUMBER_EMOJI = ["0️⃣","1️⃣","2️⃣","3️⃣","4️⃣","5️⃣","6️⃣","7️⃣","8️⃣","9️⃣","🔟"]


def build_text_list_text(parsed: ParsedTextName, body_text: str, *, links: list[str] | None = None) -> str:
    """拼纯文字清单推送文字（卡片版）：图标标题 + 分隔线 + 每条空行分隔。

    清单格式不变（序号. 标题 / 链接行 / （总结）行），只改微信呈现：
    总结去掉全角括号加💬，链接加🔗，条目间空一行便于扫读。
    """
    lines = clean_body_titles(body_text)
    entries: list[dict] = []
    extras: list[str] = []
    for line in lines:
        m = _NUMBERED_LINE_RE.match(line)
        if m:
            entries.append({"title": m.group(1).strip(), "link": "", "summary": ""})
        elif entries and re.fullmatch(r"https?://\S+", line.strip()):
            entries[-1]["link"] = line.strip()
        elif entries and line.startswith("（") and line.endswith("）"):
            entries[-1]["summary"] = line[1:-1].strip()
        elif line:
            extras.append(line)
    icon = _SOURCE_ICONS.get(parsed.source, "📰")
    header = f"{icon} {parsed.batch_label} · {len(entries)}条"
    out = [header, "━━━━━━━━"]
    for i, e in enumerate(entries, 1):
        if links is not None:
            # 与实际发送编号对齐，缺链不能让后续帖子前移。
            links.append(e["link"])
        num = _NUMBER_EMOJI[i] if i < len(_NUMBER_EMOJI) else f"{i}."
        out.append(f"{num} {e['title']}")
        if e["summary"]:
            out.append(f"💬 {e['summary']}")
        if e["link"]:
            out.append(f"🔗 {e['link']}")
        out.append("")
    out.extend(extras)
    return "\n".join(out).rstrip("\n")



def build_push_text(source: str, title: str, body: str) -> str:
    """推送中转 API 的纯文本渲染：与 txt 清单同一套 B 卡片版式。

    body 是「序号. 标题 / 链接 / （总结）」清单格式时走
    build_text_list_text（标题作卡片头）；普通多行文本则图标标题 +
    分隔线 + 正文原样，不做清洗改写。
    """
    if count_text_entries(body) > 0:
        parsed = ParsedTextName(
            source=source, batch_key="", batch_label=title, date=""
        )
        return build_text_list_text(parsed, body)
    icon = _SOURCE_ICONS.get(source, "📰")
    return f"{icon} {title}\n━━━━━━━━\n{body.strip()}"


# ------------------------------------------------- 小红书原图落盘拼接推送
# 原图组：xhs=小红书、xraw=X 巡查，巡查侧只传原图+说明 txt，
# 插件拼接压缩后推微信（2026-12-19 主人定 X 也走此路）。
XHS_RAW_RE = re.compile(
    r"^(?P<source>xhs|xraw)_(?P<batch>\d{8}_\d{4})_(?P<note>[A-Za-z0-9]+)_(?P<idx>\d{1,2})"
    r"\.(?:jpg|jpeg|png|webp)$", re.IGNORECASE)
XHS_SIDECAR_RE = re.compile(
    r"^(?P<source>xhs|xraw)_(?P<batch>\d{8}_\d{4})_(?P<note>[A-Za-z0-9]+)\.txt$", re.IGNORECASE)
RAW_SOURCE_LABELS = {"xhs": "小红书", "xraw": "🐦 X"}


def scan_xhs_raw(settings: Settings) -> list[dict]:
    """扫描小红书原图组：xhs_<批次>_<笔记ID>_<序号>.图 + 同名 .txt 说明。

    说明 txt（标题/tag/链接各一行）最后上传，作为整组到齐信号；
    无说明且最新文件超过 10 分钟也视为到齐（兼容旧上传）。
    """
    watch = settings.watch_path
    groups: dict[str, dict] = {}
    if not watch.is_dir():
        return []
    for entry in sorted(watch.iterdir(), key=lambda p: p.name):
        name = strip_upload_timestamp_prefix(entry.name)
        m = XHS_RAW_RE.match(name)
        sm = XHS_SIDECAR_RE.match(name)
        try:
            if not entry.is_file():
                continue
            stat = entry.stat()
        except OSError:
            continue
        if m:
            key = f"{m.group('source')}_{m.group('batch')}_{m.group('note')}"
            g = groups.setdefault(key, {"key": key, "source": m.group("source"),
                "batch": m.group("batch"),
                "note": m.group("note"), "images": [], "sidecar": None, "newest": 0.0})
            g["images"].append((int(m.group("idx")), LocalFile(
                path=entry, name=entry.name, size=stat.st_size, mtime=stat.st_mtime)))
            g["newest"] = max(g["newest"], stat.st_mtime)
        elif sm:
            key = f"{sm.group('source')}_{sm.group('batch')}_{sm.group('note')}"
            g = groups.setdefault(key, {"key": key, "source": sm.group("source"),
                "batch": sm.group("batch"),
                "note": sm.group("note"), "images": [], "sidecar": None, "newest": 0.0})
            g["sidecar"] = LocalFile(path=entry, name=entry.name,
                size=stat.st_size, mtime=stat.st_mtime)
    ready = []
    now_ts = datetime.now(timezone.utc).timestamp()
    for g in groups.values():
        if not g["images"]:
            continue
        g["images"] = [lf for _, lf in sorted(g["images"])]
        if g["sidecar"] is not None or now_ts - g["newest"] > 600:
            ready.append(g)
    return ready


def stitch_xhs_images(images: list[LocalFile], out: Path) -> Path | None:
    """把一组原图纵向拼接并压缩成一张 JPEG（宽统一≤1000，quality 85）。"""
    image_mod = _load_pillow()
    if image_mod is None:
        return None
    try:
        imgs = []
        for lf in images:
            with image_mod.open(lf.path) as im:
                im.load()
                imgs.append(im.convert("RGB"))
        width = min(min(i.width for i in imgs), 1000)
        resized = []
        for im in imgs:
            if im.width != width:
                resized.append(im.resize((width, max(1, round(im.height * width / im.width)))))
            else:
                resized.append(im)
        total_h = sum(i.height for i in resized)
        canvas = image_mod.new("RGB", (width, total_h), (255, 255, 255))
        y = 0
        for im in resized:
            canvas.paste(im, (0, y)); y += im.height
        out.parent.mkdir(parents=True, exist_ok=True)
        tmp = out.with_suffix(".jpg.tmp")
        # 压缩到 ≤700KB 方便微信发送：quality 85 起逐档降，最低 60。
        for quality in (85, 80, 75, 70, 65, 60):
            canvas.save(tmp, format="JPEG", quality=quality, optimize=True)
            if tmp.stat().st_size <= 700 * 1024:
                break
        os.replace(tmp, out)
        return out
    except Exception:
        logger.exception("小红书原图拼接失败：%s", out.name)
        return None



# ---------------------------------------------------- 南+ gofile 文件归档
@dataclass(frozen=True)
class ParsedNanplusGofile:
    tid: str
    is_new: bool
    date: str = ""
    title: str = ""
    subdirs: tuple[str, ...] = ()
    original_name: str = ""
    truncated: bool = False


def is_nanplus_gofile_filename(filename: str) -> bool:
    """是否命中南+ gofile 命名（新格式或旧格式，含时间戳前缀）。"""
    name = filename or ""
    return bool(
        NANPLUS_GOFILE_NEW_RE.search(name)
        or NANPLUS_GOFILE_OLD_RE.search(name)
    )


def _sanitize_gofile_segment(segment: str) -> str:
    """清洗南+ gofile 帖子标题或子目录段，防止非法字符与路径穿越。"""
    if not segment or segment.strip() in {"", ".", ".."}:
        return ""
    cleaned = _GOFILE_ILLEGAL_CHARS_RE.sub("_", segment)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    if cleaned in {"", ".", ".."}:
        return ""
    if len(cleaned) > _GOFILE_MAX_SEGMENT_LEN:
        cleaned = cleaned[:_GOFILE_MAX_SEGMENT_LEN].strip(" .")
    if cleaned in {"", ".", ".."}:
        return ""
    return cleaned


def _sanitize_gofile_filename(name: str) -> str:
    """校验并清洗原文件名，保留空格与多点，杜绝路径分隔符与 . / ..。"""
    cleaned = (name or "").replace("\x00", "")
    cleaned = re.sub(r"[\\/]", "_", cleaned).strip("\r\n")
    if not cleaned or cleaned in {".", ".."}:
        raise ValueError("原文件名为空或非法")
    return cleaned


def _decode_nanplus_gofile_b64(
    b64_part: str, *, allow_truncated: bool = False
) -> tuple[str, tuple[str, ...], bool]:
    """解码路径，返回帖子标题、子目录和是否有不完整的编码尾部。"""
    if not b64_part:
        raise ValueError("base64url 为空")
    if not _GOFILE_B64_CHARS_RE.fullmatch(b64_part):
        raise ValueError("base64url 包含非法字符")
    # 余下的单个 Base64 字符只有 6 位，无法还原一个字节。
    dangling = allow_truncated and len(b64_part) % 4 == 1
    if dangling:
        b64_part = b64_part[:-1]
    padded = b64_part + "=" * (-len(b64_part) % 4)
    try:
        raw = base64.urlsafe_b64decode(padded.encode("ascii"))
    except (binascii.Error, ValueError) as exc:
        raise ValueError(f"base64url 解码失败：{exc}") from exc
    try:
        # 非最终块允许末尾有未完成的码点，内部非法字节仍严格报错。
        decoded, consumed = codecs.utf_8_decode(raw, "strict", not allow_truncated)
    except UnicodeDecodeError as exc:
        raise ValueError(f"UTF-8 解码失败：{exc}") from exc
    segments = [
        cleaned
        for part in decoded.split("/")
        if (cleaned := _sanitize_gofile_segment(part))
    ]
    if not segments:
        raise ValueError("解码后无有效帖子标题")
    return segments[0], tuple(segments[1:]), dangling or consumed < len(raw)


def parse_nanplus_gofile_filename(filename: str) -> ParsedNanplusGofile | None:
    """解析南+ gofile 文件名（新格式优先于旧格式）。

    命中新格式但解码/校验失败时抛出 ValueError，调用方应留原地并记录原因。
    """
    name = filename or ""
    new_match = NANPLUS_GOFILE_NEW_RE.search(name)
    if new_match:
        tid, date_str, b64_part, orig_raw = new_match.groups()
        try:
            datetime.strptime(date_str, "%Y-%m-%d")
        except ValueError as exc:
            raise ValueError(f"日期格式无效：{date_str}") from exc
        # 仅在已知截断边界且只剩扩展名时尝试恢复，不能放宽普通文件的校验。
        clipped_stem = (
            len(new_match.group(0).rsplit(".", 1)[0]) == _GOFILE_CLIPPED_STEM_LEN
            and re.fullmatch(r"[A-Za-z0-9]+", orig_raw) is not None
        )
        title, subdirs, incomplete = _decode_nanplus_gofile_b64(
            b64_part, allow_truncated=clipped_stem
        )
        # 刚好截在完整字符之后的图片也不能归档成无后缀的「jpg」。
        truncated = incomplete or (clipped_stem and f".{orig_raw.lower()}" in IMAGE_SUFFIXES)
        orig_name = _sanitize_gofile_filename(name if truncated else orig_raw)
        return ParsedNanplusGofile(
            tid=tid,
            is_new=True,
            date=date_str,
            title=title,
            subdirs=subdirs,
            original_name=orig_name,
            truncated=truncated,
        )
    old_match = NANPLUS_GOFILE_OLD_RE.search(name)
    if old_match:
        tid, orig_raw = old_match.groups()
        orig_name = _sanitize_gofile_filename(orig_raw)
        return ParsedNanplusGofile(
            tid=tid,
            is_new=False,
            original_name=orig_name,
        )
    return None


def _nanplus_gofile_target(
    parsed: ParsedNanplusGofile, archive_root: Path
) -> Path:
    nanplus_root = archive_root / "nanplus_gofile"
    if parsed.is_new:
        # 不同帖子可能有相同的标题前缀，截断时用 tid 区分。
        title = f"{parsed.title}…_{parsed.tid}" if parsed.truncated else parsed.title
        folder_name = f"{title}_{parsed.date}"
        target = nanplus_root.joinpath(
            folder_name, *parsed.subdirs, parsed.original_name
        )
    else:
        target = nanplus_root / parsed.tid / parsed.original_name
    resolved_root = nanplus_root.resolve()
    resolved_target = target.resolve()
    if (
        not resolved_target.is_relative_to(resolved_root)
        or resolved_target == resolved_root
    ):
        raise ValueError("目标路径越界")
    return target


def _resolve_unique_target(target: Path) -> Path:
    """目标已存在时按「主名 (1).扩展名」递增避让，绝不覆盖。"""
    if not target.exists() and not target.is_symlink():
        return target
    stem = target.stem
    suffix = target.suffix
    parent = target.parent
    counter = 1
    while True:
        candidate = parent / f"{stem} ({counter}){suffix}"
        if not candidate.exists() and not candidate.is_symlink():
            return candidate
        counter += 1


def _move_gofile_preserving(src: Path, target: Path) -> Path:
    """安全移动文件：绝不覆盖，同盘 rename，跨盘回退复制+删除。"""
    target.parent.mkdir(parents=True, exist_ok=True)
    dest = _resolve_unique_target(target)
    try:
        os.rename(src, dest)
    except FileExistsError:
        dest = _resolve_unique_target(target)
        os.rename(src, dest)
    except OSError:
        dest = _resolve_unique_target(target)
        tmp = dest.parent / f".tmp-{uuid.uuid4().hex}{dest.suffix}"
        try:
            shutil.copyfile(src, tmp)
            os.replace(tmp, dest)
            src.unlink()
        except Exception:
            tmp.unlink(missing_ok=True)
            raise
    return dest


def _record_gofile_error(
    error_cache: dict[str, tuple[float, str]] | None,
    seen_err_keys: set[str],
    entry: Path,
    stat: os.stat_result,
    now_ts: float,
    message_prefix: str,
    reason: str,
) -> None:
    err_key = f"{entry}|{stat.st_size}|{stat.st_mtime:.3f}"
    seen_err_keys.add(err_key)
    should_log = True
    if error_cache is not None:
        prev = error_cache.get(err_key)
        if (
            prev is not None
            and prev[1] == reason
            and now_ts - prev[0] < NANPLUS_GOFILE_ERROR_SUPPRESS_SECONDS
        ):
            should_log = False
        else:
            error_cache[err_key] = (now_ts, reason)
    if should_log:
        logger.warning("%s：%s（原因：%s）", message_prefix, entry.name, reason)


def archive_nanplus_gofile_files(
    settings: Settings,
    now_ts: float,
    error_cache: dict[str, tuple[float, str]] | None = None,
) -> int:
    """归档监听目录顶层及旧版 <tid> 积压目录里的南+ gofile 文件。

    只归档存放，绝不推微信、不受 quiet_hours 与基线影响。
    """
    watch = settings.watch_path
    if not watch.is_dir():
        raise FileNotFoundError(f"目录不存在或不是文件夹：{watch}")
    archive_root = settings.archive_path
    nanplus_root = archive_root / "nanplus_gofile"
    seen_err_keys: set[str] = set()
    archived = 0

    def process_entry(entry: Path, *, allow_old: bool) -> bool:
        name = entry.name
        if name.startswith(".") or name.lower().startswith(".tmp-"):
            return False
        if allow_old:
            if not is_nanplus_gofile_filename(name):
                return False
        elif not NANPLUS_GOFILE_NEW_RE.search(name):
            return False
        try:
            if not entry.is_file():
                return False
            stat = entry.stat()
        except OSError:
            return False
        if now_ts - stat.st_mtime < NANPLUS_GOFILE_STABILITY_SECONDS:
            return False
        try:
            parsed = parse_nanplus_gofile_filename(name)
        except ValueError as exc:
            _record_gofile_error(
                error_cache,
                seen_err_keys,
                entry,
                stat,
                now_ts,
                "南+ gofile 解码失败，保留原文件",
                str(exc),
            )
            return False
        if parsed is None or (not allow_old and not parsed.is_new):
            return False
        try:
            target = _nanplus_gofile_target(parsed, archive_root)
            final_dest = _move_gofile_preserving(entry, target)
        except ValueError as exc:
            _record_gofile_error(
                error_cache,
                seen_err_keys,
                entry,
                stat,
                now_ts,
                "南+ gofile 归档路径校验失败，保留原文件",
                str(exc),
            )
            return False
        except OSError as exc:
            logger.warning(
                "南+ gofile 归档移动失败：%s（tid=%s，原因：%s）",
                name,
                parsed.tid,
                exc,
            )
            return False
        try:
            rel_target = final_dest.relative_to(archive_root).as_posix()
        except ValueError:
            rel_target = final_dest.name
        note = "" if parsed.is_new else "（旧格式）"
        if parsed.truncated:
            note = "（文件名截断，保留落盘名）"
        logger.info(
            "南+ gofile 归档成功%s：tid=%s，目标=%s",
            note,
            parsed.tid,
            rel_target,
        )
        return True

    for entry in sorted(watch.iterdir(), key=lambda p: p.name):
        if process_entry(entry, allow_old=True):
            archived += 1

    if nanplus_root.is_dir():
        for subdir in sorted(nanplus_root.iterdir(), key=lambda p: p.name):
            if not subdir.is_dir() or not subdir.name.isdigit():
                continue
            for entry in sorted(subdir.iterdir(), key=lambda p: p.name):
                if process_entry(entry, allow_old=False):
                    archived += 1
            try:
                if not any(subdir.iterdir()):
                    subdir.rmdir()
            except OSError:
                pass

    if error_cache is not None:
        for key in list(error_cache):
            if key not in seen_err_keys:
                del error_cache[key]
    return archived


def scan_all(settings: Settings):
    """一次遍历监听目录，同时分出 forum 图 / txt 清单 / 小红书原图组。"""
    watch = settings.watch_path
    if not watch.is_dir():
        raise FileNotFoundError(f"目录不存在或不是文件夹：{watch}")
    prefix = settings.prefix.lower()
    images: list[LocalFile] = []
    texts: list[LocalFile] = []
    groups: dict[str, dict] = {}
    for entry in sorted(watch.iterdir(), key=lambda p: p.name):
        name = entry.name
        if name.startswith(".") or name.lower().startswith(".tmp-"):
            continue
        if is_nanplus_gofile_filename(name):
            continue
        suffix = entry.suffix.lower()
        if suffix not in IMAGE_SUFFIXES and suffix != ".txt":
            continue
        try:
            if not entry.is_file():
                continue
            stat = entry.stat()
        except OSError:
            continue
        if stat.st_size <= 0:
            continue
        lf = LocalFile(path=entry, name=name, size=stat.st_size, mtime=stat.st_mtime)
        stripped = strip_upload_timestamp_prefix(name)
        m = XHS_RAW_RE.match(stripped)
        sm = XHS_SIDECAR_RE.match(stripped)
        if m or sm:
            mm = m or sm
            key = f"{mm.group('source')}_{mm.group('batch')}_{mm.group('note')}"
            g = groups.setdefault(key, {"key": key, "source": mm.group("source"),
                "batch": mm.group("batch"),
                "note": mm.group("note"), "images": [], "sidecar": None, "newest": 0.0})
            if m:
                g["images"].append((int(m.group("idx")), lf))
                g["newest"] = max(g["newest"], stat.st_mtime)
            else:
                g["sidecar"] = lf
            continue
        if suffix in IMAGE_SUFFIXES and name_matches_prefix(name, prefix):
            images.append(lf)
        elif suffix == ".txt" and parse_text_filename(name, settings.prefix) is not None:
            texts.append(lf)
    ready = []
    now_ts = datetime.now(timezone.utc).timestamp()
    for g in groups.values():
        if not g["images"]:
            continue
        g["images"] = [lf for _, lf in sorted(g["images"])]
        if g["sidecar"] is not None or now_ts - g["newest"] > 600:
            ready.append(g)
    return images, texts, ready

def select_text_lists(
    files: list[LocalFile],
    state: StateStore,
    settings: Settings,
    now: datetime,
) -> list[TextList]:
    """从扫描到的 txt 里挑出待推送的纯文字清单；顺带更新已见记录。

    基线/已推送/失败/跳过状态不推；超龄不推；同批次（来源+日期+时间）
    已推送过的清单不重推（重复上传同一清单防重）；无有效条目的清单
    标记跳过。调用方负责处理完后 state.save()。
    """
    max_age_seconds = settings.max_age_hours * 3600
    now_ts = now.timestamp()
    pushed_keys: set[str] = set()
    for record in state.seen.values():
        if not isinstance(record, dict) or record.get("status") != "pushed":
            continue
        parsed = parse_text_filename(
            _as_str(record.get("filename")), settings.prefix
        )
        if parsed is not None:
            pushed_keys.add(parsed.batch_key)

    ready: list[TextList] = []
    for local in files:
        parsed = parse_text_filename(local.name, settings.prefix)
        if parsed is None:
            continue
        record = state.seen.get(local.key)
        if record is None:
            record = {
                "filename": local.name,
                "size": local.size,
                "mtime": local.mtime,
                "first_seen_at": now.isoformat(),
                "status": "pending",
                "attempts": 0,
            }
            state.seen[local.key] = record
        if record.get("status") in {"baseline", "failed", "skipped", "pushed"}:
            continue
        if parsed.batch_key in pushed_keys:
            record["status"] = "skipped"
            record["skip_reason"] = "text_list_already_pushed"
            continue
        if now_ts - local.mtime > max_age_seconds:
            record["status"] = "skipped"
            record["skip_reason"] = "too_old"
            continue
        try:
            body_text = local.path.read_text(
                encoding="utf-8-sig", errors="replace"
            )
        except OSError as exc:
            logger.warning("纯文字清单读取失败，下一轮重试：%s（%s）", local.name, exc)
            continue
        entry_count = count_text_entries(body_text)
        if entry_count == 0:
            record["status"] = "skipped"
            record["skip_reason"] = "empty_text_list"
            logger.warning("纯文字清单无有效条目，跳过：%s", local.name)
            continue
        ready.append(
            TextList(
                local=local,
                parsed=parsed,
                body_text=body_text,
                entry_count=entry_count,
            )
        )
    ready.sort(key=lambda t: t.local.name)
    return ready


# ------------------------------------------------- JPEG COM 标题/tag 清单
# 上传接口只收图片，清单 txt 会被拒；发送方把每条标题+tag 嵌入对应
# 图片的 JPEG COM 段（UTF-8），插件文件夹模式读出来拼推送文字。
IMAGE_TEXT_MARKER = b"FORUM-POSTER-TEXT\n"
_APPENDIX_PREFIXES = ("实况图附带", "原帖附带", "关注提示")
# 作者编号映射行（机器可读，不展示）：发送方把「编号→作者」JSON 嵌在
# 第一张图 COM 末尾，插件推送成功后存档，用户在绑定会话回复纯数字
# 即可订阅对应作者。旧批次没有此行时不报错、数字回复不处理。
AUTHOR_MAP_PREFIX = "作者映射："
# 兼容纯数字回复及明确订阅指令，供工具箱构建层提取。
AUTHOR_REPLY_RE = r"^\s*(?:关注作者\s*)?(\d{1,2}(?:[\s,，、]+\d{1,2})*)\s*$"
_NUMBERED_LINE_RE = re.compile(r"^\d{1,2}\s*[.、)]\s*(.+)$")


def extract_image_text(path: Path) -> str:
    """读 JPEG COM 段里的 FORUM-POSTER-TEXT 清单文本；无则返回空串。

    只读文件前 512KB（COM 段在 SOI 后的头部），不整文件读入大图；
    非 JPEG、段结构异常、读不到都返回空串，不抛错。
    """
    try:
        with Path(path).open("rb") as handle:
            data = handle.read(512 * 1024)
    except OSError:
        return ""
    if len(data) < 4 or data[0] != 0xFF or data[1] != 0xD8:
        return ""
    pos = 2
    while pos + 4 <= len(data):
        if data[pos] != 0xFF:
            return ""
        marker = data[pos + 1]
        # 跳过填充的 0xFF
        while marker == 0xFF and pos + 2 < len(data):
            pos += 1
            marker = data[pos + 1]
        if marker in (0xD8, 0xD9, 0x01) or 0xD0 <= marker <= 0xD7:
            pos += 2
            continue
        if marker == 0xDA:  # SOS，之后是图像数据，头部结束
            return ""
        length = int.from_bytes(data[pos + 2 : pos + 4], "big")
        if length < 2 or pos + 2 + length > len(data):
            return ""
        payload = data[pos + 4 : pos + 2 + length]
        if marker == 0xFE and payload.startswith(IMAGE_TEXT_MARKER):
            text = payload[len(IMAGE_TEXT_MARKER) :].decode(
                "utf-8", "replace"
            )
            return text.strip("\x00").strip()
        pos += 2 + length
    return ""


def batch_body_from_images(batch: Batch) -> str:
    """按序号从每张图的 COM 清单组装推送正文（文件夹模式）。

    每张图 COM 第一行是标题，输出「序号. 标题」（已带编号不重复加），
    后续行（tag 等）原样跟上；以「实况图附带」/「原帖附带」开头的行
    收集到正文末尾。无 COM 的图跳过文字。全部无清单时返回空串，
    推送退回只有批次标题的旧行为。
    """
    lines: list[str] = []
    appendix: list[str] = []
    for index in sorted(batch.items):
        text = extract_image_text(batch.items[index].path)
        if not text:
            continue
        entry_lines: list[str] = []
        for raw_line in text.splitlines():
            line = raw_line.strip()
            if not line or line.startswith(AUTHOR_MAP_PREFIX):
                continue
            if line.startswith(_APPENDIX_PREFIXES):
                appendix.append(line)
            else:
                entry_lines.append(line)
        if not entry_lines:
            continue
        title = entry_lines[0]
        if _NUMBERED_LINE_RE.match(title):
            lines.append(title)
        else:
            lines.append(f"{index}. {title}")
        lines.extend(entry_lines[1:])
    # 附带行置末尾，「关注提示」恒定最后一行。
    appendix.sort(key=lambda line: line.startswith("关注提示"))
    lines.extend(appendix)
    return "\n".join(lines)


def parse_author_map_line(line: str) -> dict[str, dict[str, str]]:
    """解析「作者映射：{json}」行，返回 {编号: {author_id, ...}}。

    格式不合法/缺 author_id 的条目直接丢弃，绝不抛错（旧批次无映射
    或映射损坏时数字回复不处理即可）。
    """
    text = (line or "").strip()
    if not text.startswith(AUTHOR_MAP_PREFIX):
        return {}
    try:
        payload = json.loads(text[len(AUTHOR_MAP_PREFIX) :].strip())
    except (ValueError, TypeError):
        return {}
    if not isinstance(payload, dict):
        return {}
    result: dict[str, dict[str, str]] = {}
    for number, info in payload.items():
        if not isinstance(info, dict):
            continue
        author_id = _as_str(info.get("author_id"))
        if not str(number).isdigit() or not author_id:
            continue
        result[str(number)] = {
            "note_id": _as_str(info.get("note_id")),
            "author_id": author_id,
            "author_name": _as_str(info.get("author_name")),
            "profile_url": _as_str(info.get("profile_url")),
            "title": _as_str(info.get("title")),
        }
    return result


def batch_author_map_from_images(batch: Batch) -> dict[str, dict[str, str]]:
    """从批次图片 COM 清单里提取作者编号映射（通常在第一张图）。"""
    for index in sorted(batch.items):
        text = extract_image_text(batch.items[index].path)
        for raw_line in text.splitlines():
            mapping = parse_author_map_line(raw_line)
            if mapping:
                return mapping
    return {}


# ------------------------------------------------------- image send parts
@dataclass(frozen=True)
class SendPart:
    """一张待发送图片（原图，或超高图切出的一段 JPEG）。"""

    path: Path
    index: int  # 批次内组号
    segment: int  # 段号（从 1 起）
    segment_total: int
    width: int = 0
    height: int = 0

    @property
    def key(self) -> str:
        return f"{self.index}:{self.segment}of{self.segment_total}:{self.path.name}"


def _load_pillow() -> Any | None:
    """懒加载 Pillow；缺失返回 None，调用方回退原图直发，绝不崩插件。"""
    try:
        from PIL import Image

        return Image
    except Exception:  # noqa: BLE001 - 可选依赖，任何导入问题都回退
        return None


def prepare_send_parts(
    source: Path, segments_dir: Path, index: int
) -> list[SendPart]:
    """把一张图准备成可发送的段：超高切段、统一转 JPEG 压缩。

    高度 > MAX_SEGMENT_HEIGHT 时纵向切成每段 ≤ 上限的 JPEG
    （quality 85）；否则整图转 JPEG（quality 88）。宽度不变、不拉伸，
    原图不动，段文件存 segments_dir，命名 <原名>_seg<段号>of<总段数>.jpg，
    已生成且不旧于原图的段直接复用（重试不重复编码、段名稳定）。
    Pillow 不可用或图片无法解码时回退原图直发并记日志。
    """
    image_mod = _load_pillow()
    if image_mod is None:
        logger.warning(
            "Pillow 不可用，论坛图 %s 回退原图直发（超高图可能被平台丢弃，"
            "建议安装 Pillow）。",
            source.name,
        )
        return [SendPart(path=source, index=index, segment=1, segment_total=1)]
    try:
        with image_mod.open(source) as image:
            image.load()
            width, height = image.size
            if width <= 0 or height <= 0:
                raise ValueError(f"图片尺寸异常：{width}x{height}")
            total = (height + MAX_SEGMENT_HEIGHT - 1) // MAX_SEGMENT_HEIGHT
            quality = SEGMENT_JPEG_QUALITY if total > 1 else SINGLE_JPEG_QUALITY
            segments_dir.mkdir(parents=True, exist_ok=True)
            source_mtime = source.stat().st_mtime
            parts: list[SendPart] = []
            for segment in range(1, total + 1):
                y0 = (segment - 1) * MAX_SEGMENT_HEIGHT
                y1 = min(height, y0 + MAX_SEGMENT_HEIGHT)
                target = (
                    segments_dir
                    / f"{source.stem}_seg{segment:02d}of{total:02d}.jpg"
                )
                reusable = (
                    target.is_file()
                    and target.stat().st_size > 0
                    and target.stat().st_mtime >= source_mtime
                )
                if not reusable:
                    crop = image.crop((0, y0, width, y1))
                    if crop.mode in {"RGBA", "LA"} or (
                        crop.mode == "P" and "transparency" in crop.info
                    ):
                        rgba = crop.convert("RGBA")
                        background = image_mod.new(
                            "RGB", rgba.size, (255, 255, 255)
                        )
                        background.paste(rgba, mask=rgba.split()[-1])
                        crop = background
                    elif crop.mode != "RGB":
                        crop = crop.convert("RGB")
                    tmp = target.with_suffix(".jpg.tmp")
                    crop.save(tmp, format="JPEG", quality=quality, optimize=True)
                    os.replace(tmp, target)
                parts.append(
                    SendPart(
                        path=target,
                        index=index,
                        segment=segment,
                        segment_total=total,
                        width=width,
                        height=y1 - y0,
                    )
                )
            if total > 1:
                logger.info(
                    "论坛图 %s 为 %dx%d 超高图，已切成 %d 段 JPEG 发送。",
                    source.name,
                    width,
                    height,
                    total,
                )
            return parts
    except Exception as exc:  # noqa: BLE001 - 解码/编码失败回退原图
        logger.warning(
            "论坛图 %s 分段/压缩失败（%s），回退原图直发。", source.name, exc
        )
        return [SendPart(path=source, index=index, segment=1, segment_total=1)]


def split_body_chunks(
    text: str, limit: int = MAX_BODY_CHARS
) -> list[str]:
    """把正文清单按行拆成不超过 limit 字符的文字消息（超长行硬拆）。"""
    chunks: list[str] = []
    current = ""
    for line in (text or "").strip().splitlines():
        while len(line) > limit:
            if current:
                chunks.append(current)
                current = ""
            chunks.append(line[:limit])
            line = line[limit:]
        candidate = f"{current}\n{line}" if current else line
        if len(candidate) > limit and current:
            chunks.append(current)
            current = line
        else:
            current = candidate
    if current.strip():
        chunks.append(current)
    return chunks


# 旧格式正文清洗：URL、（回复114）/（评论150）/（点赞3）计数、重复标题行。
_BODY_URL_RE = re.compile(r"https?://\S+")
_BODY_COUNT_RE = re.compile(r"[（(]\s*(?:回复|评论|点赞)\s*\d+\s*[)）]")
_BODY_HEADER_RE = re.compile(
    r"^(?:NGA\s*晴风村|小黑盒\s*情投一盒)\s*[·・\-—].*"
    r"(?:热门新帖|热帖).*\d+\s*条$"
)


def clean_body_titles(body_text: str) -> list[str]:
    """把清单文字清洗成纯标题清单（防御旧格式）。

    每行删掉 URL 和「（回复114）」类计数括号（标题本身的其他括号
    保留），删掉形如「NGA 晴风村 · 2026-12-11 14:36 热门新帖 5 条」
    的重复标题行，去掉空行，
    保留原有编号与顺序。
    """
    titles: list[str] = []
    for raw_line in (body_text or "").splitlines():
        if raw_line.strip().startswith(AUTHOR_MAP_PREFIX):
            continue
        # 小红书 LIVE 实况图 / Instagram 原帖附带行保留原帖链接（图片拿不到，靠链接看）。
        if ("实况图" in raw_line or "原帖附带" in raw_line) and "http" in raw_line:
            line = re.sub(r"\s+", " ", raw_line).strip(" \t-—·")
            if line:
                titles.append(line)
            continue
        # 独立一行的原帖链接保留（标题行后紧跟网址的格式）；标题行内嵌的旧格式链接仍清洗。
        if re.fullmatch(r"https?://\S+", raw_line.strip()):
            titles.append(raw_line.strip())
            continue
        line = _BODY_URL_RE.sub("", raw_line)
        line = _BODY_COUNT_RE.sub("", line)
        line = re.sub(r"\s+", " ", line).strip(" \t-—·")
        if not line:
            continue
        if _BODY_HEADER_RE.match(line):
            continue
        titles.append(line)
    return titles


def build_intro_text(batch: Batch, body_text: str = "") -> str:
    """合并批次标题与标题清单为一条文字消息（v1.2.2 推送格式）。

    第一行如「NGA 晴风村 · 12-11 14:36 热帖（共 5 张）」，
    缺张提示紧随其后，下面每行一个帖子标题；没有正文时只有标题行。
    """
    header = f"{batch.label} 热帖"
    if batch.total > 1:
        unit = "条" if batch.key.split("_")[0] in ("nga", "xhh", "xiaoheihe") else "张"
        header += f"（共 {batch.total} {unit}）"
    lines = [header]
    if batch.missing:
        lines.append(
            f"⚠️ 第 {'、'.join(str(i) for i in batch.missing)} 张"
            "还没到，先推已有的。"
        )
    lines.extend(clean_body_titles(body_text))
    return "\n".join(lines)



# ------------------------------------------------------------ image host
class ImageHostError(RuntimeError):
    """图床上传失败（配置缺失/登录失败/无直链等），整批退避重试。"""


# 只认直链（点开直接是图片本身），页面链接不冒充。
_IMAGE_EXTENSIONS = (".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".avif")
# links 字典里除 direct 外可提取直链的键（值可能是 bbcode/markdown/html）。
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
    """从 bbcode [img]..[/img] / markdown ![](..) / html src=".." 提取 URL。"""
    text = value.strip()
    for pattern in _EMBED_URL_RES:
        match = pattern.search(text)
        if match:
            return match.group(1).strip()
    return text


def _validate_direct_url(candidate: str, base_url: str, *, strict_ext: bool) -> str:
    """校验并补全直链候选；不合规返回空串。

    相对路径（如 /i/xxxx.jpg）用图床 base_url 拼成完整直链。
    直链判定：路径含 /i/ 或带图片扩展名；strict_ext 时（泛型
    url/image_url 字段）只认图片扩展名，页面链接（如 /image/<id>）
    不冒充直链。
    """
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
    """从图床上传响应里提取图片直链；找不到返回空串（视为失败）。

    递归挖掘任意嵌套层级，兼容真实 RangPic 响应
    ``{"results": [{"image": {"links": {"bbcode": "[img]/i/..[/img]"}}}]}``
    以及 links.direct / data.links.direct / direct_url 等变体；
    links 里的 markdown/html/bbcode 嵌入代码也提取其中 URL。
    相对路径用 base_url（图床地址）拼成完整直链。只认直链：
    路径含 /i/ 或带图片扩展名，页面链接（如 /image/<id>）不冒充；
    泛型 url/image_url 字段更严，只认图片扩展名。
    """
    dicts = list(_iter_dicts(payload))
    if not dicts:
        return ""
    # 1) direct / direct_url 字段（任意层级，含 results[].image.links.direct）
    for node in dicts:
        for key in ("direct", "direct_url"):
            value = node.get(key)
            if isinstance(value, str):
                url = _validate_direct_url(value, base_url, strict_ext=False)
                if url:
                    return url
    # 2) links 字典里的 markdown/html/bbcode/url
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
    # 3) 泛型 url / image_url 字段：只认图片扩展名
    for node in dicts:
        for key in ("url", "image_url"):
            value = node.get(key)
            if isinstance(value, str):
                url = _validate_direct_url(value, base_url, strict_ext=True)
                if url:
                    return url
    return ""


def _response_summary(raw: bytes, secrets: tuple[str, ...] = ()) -> str:
    """响应摘要（截断 + 抹掉凭据），只用于日志/错误记录。"""
    text = raw.decode("utf-8", "replace").strip()
    for secret in secrets:
        if secret:
            text = text.replace(secret, "***")
    text = re.sub(
        r'(?i)("(?:token|password|authorization)"\s*:\s*")[^"]*(")',
        r"\1***\2",
        text,
    )
    # 上限放宽到 2000：真实响应 results[].image.links 在靠后位置，
    # 截太短日志里看不到 links 全貌、无法定位解析问题。
    return text[:2000] if text else "（空响应）"


class ImageHostClient:
    """自建 RangPic 图床客户端（仅标准库 urllib），一批图共用一个实例。

    Token 模式带 Authorization: Bearer；账号密码模式先
    POST /api/auth/login 拿会话 Cookie 并复用，上传带
    expires_hours 与 privacy。

    瞬时网络失败（连接被重置、超时、断开、HTTP 429/5xx）单张
    自动重试最多 3 次（间隔 1s/3s），仍失败才抛 ImageHostError
    让整批退避；内容审核类明确拒绝（4xx/业务失败）不重试。
    只认直链，拿不到直链抛 ImageHostError，不发半截清单。
    同步阻塞 IO，调用方放线程执行器。
    """

    _UA = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/130.0 Safari/537.36"
    )
    _RETRY_DELAYS = (1.0, 3.0)

    def __init__(self, settings: Settings, timeout: float = 30.0, *, opener=None):
        self.settings = settings
        self.timeout = timeout
        self._opener = opener or urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar())
        )
        self._logged_in = False

    def _secrets(self) -> tuple[str, ...]:
        return (self.settings.image_host_token, self.settings.image_host_password)

    def _request(self, request: urllib.request.Request) -> bytes:
        """发请求并读响应；瞬时失败自动重试，明确拒绝直接抛错。"""
        last_error: ImageHostError | None = None
        for attempt in range(len(self._RETRY_DELAYS) + 1):
            if attempt:
                time.sleep(self._RETRY_DELAYS[attempt - 1])
            try:
                with self._opener.open(request, timeout=self.timeout) as response:
                    raw = response.read()
                    if response.headers.get("Content-Encoding") == "gzip":
                        raw = gzip.decompress(raw)
                    return raw
            except urllib.error.HTTPError as exc:
                try:
                    body = exc.read()
                except Exception:  # noqa: BLE001
                    body = b""
                error = ImageHostError(
                    f"图床请求失败 HTTP {exc.code}："
                    f"{_response_summary(body, self._secrets())}"
                )
                error.status = exc.code  # type: ignore[attr-defined]
                # 429/5xx 是瞬时问题可重试；其余 4xx（含审核拒绝）
                # 重试无益，交给上层处理。
                if exc.code != 429 and exc.code < 500:
                    raise error from exc
                last_error = error
            except Exception as exc:  # noqa: BLE001 - 连接重置/超时/断开等
                last_error = ImageHostError(f"图床请求失败：{exc}")
        assert last_error is not None
        raise last_error

    @staticmethod
    def _multipart(
        fields: dict[str, str], path: Path
    ) -> tuple[bytes, str]:
        boundary = f"----forum-poster-{uuid.uuid4().hex}"
        content_type = (
            mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        )
        chunks: list[bytes] = []
        for name, value in fields.items():
            chunks.append(
                (
                    f"--{boundary}\r\n"
                    f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
                    f"{value}\r\n"
                ).encode("utf-8")
            )
        chunks.append(
            (
                f"--{boundary}\r\n"
                'Content-Disposition: form-data; name="file"; '
                f'filename="{path.name}"\r\n'
                f"Content-Type: {content_type}\r\n\r\n"
            ).encode("utf-8")
        )
        chunks.append(path.read_bytes())
        chunks.append(f"\r\n--{boundary}--\r\n".encode("utf-8"))
        return b"".join(chunks), boundary

    def _post_multipart(
        self,
        url: str,
        fields: dict[str, str],
        path: Path,
        headers: dict[str, str] | None = None,
    ) -> bytes:
        body, boundary = self._multipart(fields, path)
        all_headers = {
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "User-Agent": self._UA,
            "Accept": "application/json",
            "Accept-Encoding": "gzip",
        }
        if headers:
            all_headers.update(headers)
        request = urllib.request.Request(
            url, data=body, headers=all_headers, method="POST"
        )
        return self._request(request)

    @staticmethod
    def _parse_payload(raw: bytes) -> Any:
        try:
            return json.loads(raw.decode("utf-8", "replace"))
        except ValueError:
            return None

    def _direct_url_or_raise(self, raw: bytes, base_url: str) -> str:
        payload = self._parse_payload(raw)
        # 业务层明确失败（审核拦截/超限等）：带上图床原话，不重试。
        if isinstance(payload, dict) and payload.get("status") is False:
            message = _as_str(payload.get("message")) or _response_summary(
                raw, self._secrets()
            )
            raise ImageHostError(f"图床拒绝上传：{message}")
        url = extract_direct_url(payload, base_url)
        if not url:
            raise ImageHostError(
                "图床上传响应里没有直链（links.url/direct 等），按失败处理："
                + _response_summary(raw, self._secrets())
            )
        return url

    # ---- 自建 RangPic ----
    def _ensure_login(self) -> None:
        settings = self.settings
        if settings.image_host_token or self._logged_in:
            return
        payload = json.dumps(
            {
                "username": settings.image_host_username,
                "password": settings.image_host_password,
            }
        ).encode("utf-8")
        request = urllib.request.Request(
            f"{settings.image_host_base_url}/api/auth/login",
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        raw = self._request(request)
        data = self._parse_payload(raw)
        if isinstance(data, dict) and data.get("success") is False:
            raise ImageHostError(
                "图床登录失败：" + _response_summary(raw, self._secrets())
            )
        self._logged_in = True

    def _upload_rangpic(self, path: Path) -> str:
        settings = self.settings
        if not settings.image_host_configured:
            raise ImageHostError(
                "自建图床未配置：link 模式需填 image_host_base_url，并填 "
                "image_host_token 或 image_host_username/image_host_password"
            )
        self._ensure_login()
        fields = {
            "privacy": settings.image_host_privacy or "public",
            # 72 小时过期（默认）；0=不过期，原样传给图床。
            "expires_hours": str(settings.image_host_expires_hours),
        }
        headers: dict[str, str] = {}
        if settings.image_host_token:
            headers["Authorization"] = f"Bearer {settings.image_host_token}"
        raw = self._post_multipart(
            f"{settings.image_host_base_url}/api/upload", fields, path, headers
        )
        return self._direct_url_or_raise(raw, settings.image_host_base_url)

    def upload(self, path: Path) -> str:
        """上传一张图到自建 RangPic，返回直链；失败抛 ImageHostError。"""
        return self._upload_rangpic(path)


# 旧名兼容（v1.4.x 测试/外部引用）。
RangPicClient = ImageHostClient

_NUMBERED_TITLE_RE = re.compile(r"^(\d{1,2})\s*[.、)]\s*(.+)$")


def build_link_text(
    batch: Batch, body_text: str, urls: dict[int, str]
) -> str:
    """link 模式清单：批次标题 + 每条标题/点评后跟图床直链。

    编号标题按编号配直链；无编号标题按顺序配；点评等续行跟在
    所属条目下、直链之前；实况图/原帖附带行保留原样放末尾；
    正文没提到的图在末尾按序号补直链，保证每张直链恰好出现一次。
    """
    header = f"{batch.label} 热帖"
    if batch.total > 1:
        header += f"（共 {batch.total} 张）"
    lines = [header]
    if batch.missing:
        lines.append(
            f"⚠️ 第 {'、'.join(str(i) for i in batch.missing)} 张"
            "还没到，先推已有的。"
        )
    appendix: list[str] = []
    # 条目缓冲：[index|None, [行...]]，flush 时在末尾补直链。
    current: list[Any] | None = None
    used: set[int] = set()
    sequential = sorted(urls)

    def flush() -> None:
        nonlocal current
        if current is None:
            return
        index, item_lines = current
        lines.extend(item_lines)
        if index is not None and index in urls and index not in used:
            lines.append(urls[index])
            used.add(index)
        current = None

    for line in clean_body_titles(body_text):
        if ("实况图" in line or "原帖附带" in line) and "http" in line:
            appendix.append(line)
            continue
        match = _NUMBERED_TITLE_RE.match(line)
        if match:
            flush()
            current = [int(match.group(1)), [line]]
            continue
        if current is not None and (
            "点评" in line[:12] or current[1][-1].endswith(("：", ":"))
        ):
            current[1].append(line)
            continue
        # 无编号标题：按顺序配下一张未用直链。
        flush()
        nxt = next((i for i in sequential if i not in used), None)
        current = [nxt, [line]]
        if nxt is not None:
            # 先占位，避免后续无编号标题重复配同一张；flush 时才记 used，
            # 这里用 used 占位并在 flush 前保持一致。
            used.add(nxt)
            current[0] = nxt
            # flush 里会因已 used 而跳过补链，改为直接在此后处理：
            lines.extend(current[1])
            lines.append(urls[nxt])
            current = None
    flush()
    for index in sequential:
        if index not in used:
            lines.append(f"{index}. {urls[index]}")
            used.add(index)
    lines.extend(appendix)
    return "\n".join(lines)


def build_merged_chain(
    intro_text: str, image_paths: list[Path], sender_name: str = "丛雨"
) -> MessageChain | None:
    """把清单文字+图片装成一个合并转发（Nodes）消息链。

    AstrBot 的 Nodes 原本面向 QQ/OneBot；微信适配器是否支持取决于
    适配器实现，不支持时发送会失败或被拆开，调用方需回退逐条发送。
    组件不可用（旧版 AstrBot）时返回 None。
    """
    if Node is None or Nodes is None or Plain is None or CompImage is None:
        return None
    nodes = [Node(uin=10000, name=sender_name, content=[Plain(intro_text)])]
    for path in image_paths:
        try:
            image = CompImage.fromFileSystem(str(path))
        except Exception:
            image = CompImage(file=str(path))
        nodes.append(Node(uin=10000, name=sender_name, content=[image]))
    chain = MessageChain()
    chain.chain = [Nodes(nodes=nodes)]
    return chain


# --------------------------------------------------------------------- plugin
@register(
    PLUGIN_NAME,
    "hexbkyoma",
    "监听本地文件夹，把论坛热帖截图主动推送到绑定会话",
    PLUGIN_VERSION,
)
class ForumPosterPlugin(Star):
    """扫描监听目录新图，并主动推送到绑定会话。"""

    def __init__(
        self,
        context: Context,
        config: AstrBotConfig | None = None,
        *,
        data_dir: Path | None = None,
    ):
        super().__init__(context, config)
        self.config = config if config is not None else {}
        self._data_dir = data_dir or (
            Path(get_astrbot_plugin_data_path()) / PLUGIN_NAME
        )
        self.state = StateStore(self._data_dir / "state.json")
        self.author_store = AuthorSubscribeStore(
            self._data_dir / "author_subscriptions.json"
        )
        self.push_store = PushQueueStore(self._data_dir / "push_queue.json")
        self._push_lock = asyncio.Lock()
        self._web_api_registered = False
        # 测试注入点：可替换图床上传（settings, path) -> 直链；生产为 None。
        self._image_host_uploader: Callable | None = None
        self._poll_task: asyncio.Task[None] | None = None
        self._poll_lock = asyncio.Lock()
        self._closing = False
        self._gofile_decode_errors: dict[str, tuple[float, str]] = {}

    # ------------------------------------------------------------- lifecycle
    async def initialize(self) -> None:
        self._closing = False
        self._register_subscribe_web_api()
        if self._poll_task is None or self._poll_task.done():
            self._poll_task = asyncio.create_task(
                self._poll_loop(), name="forum_poster_poll"
            )
        settings = self._settings()
        logger.info(
            "论坛热帖推送插件已启动：监听目录=%s，扫描=%d 秒，"
            "前缀=%s，已绑定会话=%d，基线=%s。",
            settings.watch_dir or "未配置",
            settings.poll_interval_seconds,
            settings.prefix,
            len(self.state.bound_umos),
            "已建立" if self.state.data.get("baseline_done") else "未建立",
        )
        if not settings.configured:
            logger.warning(
                "论坛热帖推送插件尚未配置 watch_dir，请在 WebUI 插件配置中填写"
                "监听文件夹的实际路径。"
            )

    async def terminate(self) -> None:
        self._closing = True
        if self._poll_task is not None and not self._poll_task.done():
            self._poll_task.cancel()
            await asyncio.gather(self._poll_task, return_exceptions=True)
        self._poll_task = None
        logger.info("论坛热帖推送插件已停止。")

    # ---------------------------------------------------------------- config
    def _settings(self) -> Settings:
        # 每次读取都重新解析，WebUI 改配置后无需重载插件。
        settings = Settings.from_config(self.config, data_dir=self._data_dir)
        host = getattr(self, '_shared_host', None)
        return host.forum_settings(settings) if host else settings

    # -------------------------------------------------------------- commands
    @filter.command("绑定论坛推送", alias={"forum_bind"})
    async def bind(self, event: AstrMessageEvent):
        """把当前会话绑定为论坛热帖推送目标。"""
        event.stop_event()
        umo = event.unified_msg_origin
        if umo not in self.state.bound_umos:
            self.state.bound_umos.append(umo)
            self.state.save()
            message = "✅ 已绑定本会话为论坛热帖推送目标，有新图会自动推过来。"
        else:
            message = "本会话已经绑定过了，有新图会自动推过来。"
        yield event.plain_result(message)
        # 绑定后立即查一轮，把攒着的待推送图发出去。
        asyncio.create_task(self.poll_once(force=True))

    @filter.command("解绑论坛推送", alias={"forum_unbind"})
    async def unbind(self, event: AstrMessageEvent):
        """取消当前会话的论坛热帖推送绑定。"""
        event.stop_event()
        umo = event.unified_msg_origin
        if umo in self.state.bound_umos:
            self.state.bound_umos.remove(umo)
            self.state.save()
            self._notify_nga_list(umo, ())
            yield event.plain_result("已解绑本会话，不再推送论坛热帖图。")
        else:
            yield event.plain_result("本会话还没有绑定过论坛推送。")

    @filter.command("论坛推送状态", alias={"forum_status"})
    async def status(self, event: AstrMessageEvent):
        """查看监听目录、绑定与上次扫描状态。"""
        event.stop_event()
        settings = self._settings()
        seen = self.state.seen
        pushed = sum(1 for r in seen.values() if r.get("status") == "pushed")
        bound_line = f"绑定会话：{len(self.state.bound_umos)} 个" + (
            "（本会话已绑定）"
            if event.unified_msg_origin in self.state.bound_umos
            else ""
        )
        pending_line = (
            f"已推送：{pushed} 张，"
            f"待推送：{self.state.data.get('last_pending_batches', 0)} 批 / "
            f"{self.state.data.get('last_pending', 0)} 张"
        )
        lines = [
            "论坛热帖推送状态",
            f"监听目录：{settings.watch_dir or '未配置'}",
            f"归档目录：{settings.archive_path if settings.configured else '未配置'}",
            f"扫描：每 {settings.poll_interval_seconds} 秒，"
            f"前缀 {settings.prefix}，"
            f"批次等待 {settings.batch_wait_minutes} 分钟",
            bound_line,
            f"基线：{'已建立' if self.state.data.get('baseline_done') else '未建立（首次扫描后建立）'}",
            pending_line,
            *self._push_status_lines(settings),
            f"上次扫描：{self.state.data.get('last_poll_at') or '尚未扫描'}",
        ]
        if self.state.data.get("last_error"):
            lines.append(f"最近错误：{self.state.data['last_error']}")
        if settings.quiet_hours:
            lines.append(f"安静时段：{settings.quiet_hours}")
        yield event.plain_result("\n".join(lines))

    @filter.command("立即检查论坛图", alias={"forum_check"})
    async def check_now(self, event: AstrMessageEvent):
        """立即检查一次监听目录（加「强制」可绕过安静时段与失败退避）。"""
        event.stop_event()
        text = (event.get_message_str() or "").strip()
        force = "强制" in text or "force" in text.lower()
        result = await self.poll_once(force=force)
        yield event.plain_result(result)

    # -------------------------------------------------------- 作者订阅
    @filter.regex(AUTHOR_REPLY_RE)
    async def author_subscribe_reply(self, event: AstrMessageEvent):
        """绑定会话回复「关注作者1 3」或纯数字「1 3」订阅对应作者。

        防误触发：只认绑定会话、编号列表、最近一批推送在时间窗内、
        且编号全部在该批作者映射里；任一不满足就静默放行不处理。
        """
        settings = self._settings()
        if not settings.author_subscribe_enabled:
            return
        if event.unified_msg_origin not in self.state.bound_umos:
            return
        latest = self.author_store.latest_batch()
        if latest is None:
            return
        pushed_at = parse_iso_time(latest[1].get("pushed_at"))
        now = datetime.now(timezone.utc)
        if pushed_at is None or now - pushed_at > timedelta(
            hours=settings.author_subscribe_window_hours
        ):
            return
        match = re.fullmatch(AUTHOR_REPLY_RE, event.get_message_str() or "")
        if not match:
            return
        numbers = re.findall(r"\d{1,2}", match[1])
        # 去重保序
        numbers = list(dict.fromkeys(str(int(n)) for n in numbers))
        result = self.author_store.subscribe(
            numbers, event.unified_msg_origin, now
        )
        if result is None:
            return
        event.stop_event()
        added, already = result
        parts = []
        if added:
            parts.append("已关注：" + "、".join(added))
        if already:
            parts.append("已在关注列表：" + "、".join(already))
        parts.append("后续巡查会优先推送这些作者的新作品。")
        yield event.plain_result("\n".join(parts))

    @filter.command("作者订阅列表", alias={"forum_authors"})
    async def author_list(self, event: AstrMessageEvent):
        """查看已订阅作者。"""
        event.stop_event()
        authors = [
            a
            for a in self.author_store.data["authors"].values()
            if a.get("status") == "active"
        ]
        if not authors:
            yield event.plain_result(
                "还没有订阅作者。推送后回复「关注作者1 3」即可关注对应作者。"
            )
            return
        lines = [f"已订阅作者（{len(authors)} 位）："]
        lines.extend(
            f"- {a.get('author_name') or a.get('author_id')}" for a in authors
        )
        lines.append("取消关注：发「取消关注作者 昵称」。")
        yield event.plain_result("\n".join(lines))

    @filter.command("取消关注作者", alias={"forum_unfollow_author"})
    async def author_unfollow(self, event: AstrMessageEvent):
        """按昵称或作者 ID 取消订阅。"""
        event.stop_event()
        text = (event.get_message_str() or "").strip()
        target = re.sub(r"^/?取消关注作者\s*", "", text).strip()
        if not target:
            yield event.plain_result("用法：取消关注作者 昵称")
            return
        for author_id, record in self.author_store.data["authors"].items():
            if record.get("status") != "active":
                continue
            if target in (author_id, record.get("author_name")):
                record["status"] = "unfollowed"
                self.author_store.save()
                yield event.plain_result(
                    f"已取消关注：{record.get('author_name') or author_id}"
                )
                return
        yield event.plain_result(f"订阅列表里没有「{target}」。")

    # ---------------------------------------------- 作者订阅同步 Web API
    def _register_subscribe_web_api(self) -> None:
        """注册作者订阅同步接口（Muse 经 AstrBot 后台轮询）。

        工具箱内插件名是 astrbot_plugin_murasame，独立版是
        astrbot_plugin_forum_poster，两个前缀都尝试注册，失败忽略。
        外层由 AstrBot 后台鉴权（登录身份或 OpenAPI Key），handler
        内再校验配置的同步令牌（配置了才校验）。
        """
        if self._web_api_registered:
            return
        register = getattr(self.context, "register_web_api", None)
        if register is None:
            return
        for plugin_name in ("astrbot_plugin_murasame", PLUGIN_NAME):
            for route, handler, methods, desc in (
                (
                    f"/{plugin_name}/forum/author-subscriptions",
                    self._web_author_subscriptions,
                    ["GET"],
                    "论坛推送作者订阅同步",
                ),
                (
                    f"/{plugin_name}/forum/author-subscriptions/ack",
                    self._web_author_subscriptions_ack,
                    ["POST"],
                    "论坛推送作者订阅同步确认",
                ),
                (
                    f"/{plugin_name}/forum/push",
                    self._web_push_create,
                    ["POST"],
                    "推送中转：入队一条推送",
                ),
                (
                    f"/{plugin_name}/forum/push",
                    self._web_push_list,
                    ["GET"],
                    "推送中转：最近推送记录",
                ),
                (
                    f"/{plugin_name}/forum/push/<push_id>",
                    self._web_push_detail,
                    ["GET"],
                    "推送中转：单条推送状态",
                ),
            ):
                try:
                    register(route, handler, methods, desc)
                except Exception:  # noqa: BLE001 - 前缀不合规时跳过
                    logger.debug("论坛推送 Web API 注册失败：%s", route)
        self._web_api_registered = True

    def _subscribe_api_authorized(self) -> bool:
        settings = self._settings()
        try:
            from astrbot.api.web import request
        except Exception:  # noqa: BLE001
            return False
        if settings.subscribe_sync_token:
            import hmac

            provided = ""
            try:
                provided = request.headers.get("X-Subscribe-Token", "") or ""
            except Exception:  # noqa: BLE001
                provided = ""
            return hmac.compare_digest(provided, settings.subscribe_sync_token)
        return bool(getattr(request, "username", None))

    async def _web_author_subscriptions(self):
        if not self._subscribe_api_authorized():
            return {"status": "error", "message": "未授权"}
        queue = [
            item for item in self.author_store.data["queue"] if not item.get("acked")
        ]
        return {
            "status": "ok",
            "data": {
                "authors": self.author_store.data["authors"],
                "queue": queue,
            },
        }

    async def _web_author_subscriptions_ack(self):
        if not self._subscribe_api_authorized():
            return {"status": "error", "message": "未授权"}
        try:
            from astrbot.api.web import request

            body = await request.json()
        except Exception:  # noqa: BLE001
            body = None
        ids = set((body or {}).get("ids") or [])
        acked = 0
        for item in self.author_store.data["queue"]:
            if item.get("id") in ids and not item.get("acked"):
                item["acked"] = True
                acked += 1
        if acked:
            self.author_store.save()
        return {"status": "ok", "data": {"acked": acked}}

    # ---------------------------------------------- 推送中转 Web API
    def _push_api_authorized(self) -> bool:
        """推送接口令牌校验：未配置 push_api_token 时一律拒绝。"""
        settings = self._settings()
        if not settings.push_api_token:
            return False
        try:
            from astrbot.api.web import request
        except Exception:  # noqa: BLE001
            return False
        import hmac

        try:
            provided = request.headers.get("X-Push-Token", "") or ""
        except Exception:  # noqa: BLE001
            provided = ""
        return hmac.compare_digest(provided, settings.push_api_token)

    async def _web_push_create(self):
        """POST /forum/push：入队一条推送（幂等键去重）。"""
        if not self._push_api_authorized():
            return {"status": "error", "message": "未授权"}, 403
        try:
            from astrbot.api.web import request

            body = await request.json()
        except Exception:  # noqa: BLE001
            body = None
        fields, error = validate_push_payload(body)
        if fields is None:
            return {"status": "error", "message": error}, 400
        record, duplicate = self.push_store.enqueue(fields)
        if not duplicate:
            logger.info(
                "推送中转入队：%s《%s》id=%s",
                record["source"],
                record["title"],
                record["id"],
            )
            # 立即尝试发送一轮，不等下个扫描周期；静默/退避/未绑定
            # 时 worker 内部会自行攒着。
            asyncio.create_task(self.process_push_queue())
        data = _push_public_record(record, include_body=False)
        data["duplicate"] = duplicate
        return {"status": "ok", "data": data}, (200 if duplicate else 201)

    async def _web_push_list(self):
        """GET /forum/push?source=xxx&limit=20：最近推送记录。"""
        if not self._push_api_authorized():
            return {"status": "error", "message": "未授权"}, 403
        source = ""
        limit = 20
        try:
            from astrbot.api.web import request

            source = _as_str(request.query.get("source", ""))
            limit = _as_int(request.query.get("limit", 20), 20, 1, 100)
        except Exception:  # noqa: BLE001 - 参数读不到时用默认值
            pass
        items = [
            _push_public_record(record, include_body=False)
            for record in self.push_store.list_recent(source, limit)
        ]
        return {"status": "ok", "data": {"items": items, "count": len(items)}}

    async def _web_push_detail(self, push_id: str = ""):
        """GET /forum/push/<id>：单条推送状态（含正文）。"""
        if not self._push_api_authorized():
            return {"status": "error", "message": "未授权"}, 403
        record = self.push_store.get(push_id)
        if record is None:
            return {"status": "error", "message": "记录不存在"}, 404
        return {"status": "ok", "data": _push_public_record(record)}

    async def process_push_queue(self) -> int:
        """发送 worker：把到期 queued 推送发到所有绑定会话。

        复用纯文字清单的发送路径（B 卡片版渲染 + 按行分段 +
        context.send_message 逐会话发送，逐会话/逐段记送达）。
        安静时段内不发、未绑定会话时不发（都不消耗尝试次数）；
        发送失败按 1/5/15/60 分钟退避，最多尝试 12 次后 failed。
        返回本轮成功发送的条数。由 poll 循环周期调用，入队时
        也会立即触发一轮；_push_lock 防并发重入。
        """
        if self._push_lock.locked():
            return 0
        async with self._push_lock:
            settings = self._settings()
            if not settings.enabled:
                return 0
            now = datetime.now(timezone.utc)
            due = self.push_store.due_records(now)
            if not due:
                return 0
            if not self.state.bound_umos:
                return 0
            quiet = parse_quiet_hours(settings.quiet_hours)
            if in_quiet_hours(quiet, datetime.now()):
                return 0
            sent_count = 0
            for record in due:
                if await self._send_push_record(record):
                    sent_count += 1
            return sent_count

    async def _send_push_record(self, record: dict) -> bool:
        """发送一条队列记录；失败记退避/上限，返回是否已送达。"""
        now = datetime.now(timezone.utc)
        self.push_store.mark_sending(record, now)
        chunks = split_body_chunks(
            build_push_text(record["source"], record["title"], record["body"])
        )
        already_sent = set(record.get("sent_umos") or [])
        error = ""
        for umo in list(self.state.bound_umos):
            if umo in already_sent:
                continue
            sent_parts = record.setdefault("sent_parts", {})
            done = set(sent_parts.get(umo) or [])
            for chunk_index, chunk in enumerate(chunks):
                if chunk_index in done:
                    continue
                try:
                    sent = await self.context.send_message(
                        umo, MessageChain().message(chunk)
                    )
                except Exception as exc:  # noqa: BLE001 - 退避后重试
                    logger.exception(
                        "推送中转发送失败：%s《%s》-> %s",
                        record["source"],
                        record["title"],
                        umo,
                    )
                    error = f"发送失败：{exc}"
                    break
                if sent is False:
                    error = f"发送失败：平台实例未找到（会话 {umo}）"
                    break
                done.add(chunk_index)
                sent_parts[umo] = sorted(done)
                self.push_store.save()
            if error:
                break
            sent_umos = record.setdefault("sent_umos", [])
            if umo not in sent_umos:
                sent_umos.append(umo)
            self.push_store.save()
        if error:
            status = self.push_store.mark_attempt_failed(
                record, error, datetime.now(timezone.utc)
            )
            logger.warning(
                "推送中转《%s》第 %d 次发送失败（%s）：%s",
                record["title"],
                record["attempts"],
                status,
                error,
            )
            return False
        self.push_store.mark_sent(record, datetime.now(timezone.utc))
        self._record_push_result(
            ok=True, label=f"推送中转·{record['title']}", batches=1, images=0
        )
        self.state.save()
        logger.info(
            "推送中转已送达：%s《%s》到 %d 个会话。",
            record["source"],
            record["title"],
            len(self.state.bound_umos),
        )
        return True

    @filter.command("测试合并转发", alias={"forum_test_merged"})
    async def test_merged(self, event: AstrMessageEvent):
        """发一条合并转发测试消息，验证当前平台适配器是否支持。"""
        event.stop_event()
        settings = self._settings()
        # 找一张最近归档的图当测试图片，没有就只发文字节点。
        image_paths: list[Path] = []
        archive = settings.archive_path
        if archive.is_dir():
            candidates = sorted(
                (
                    f
                    for f in archive.rglob("*")
                    if f.is_file() and f.suffix.lower() in IMAGE_SUFFIXES
                ),
                key=lambda f: f.stat().st_mtime,
                reverse=True,
            )
            if candidates:
                image_paths = [candidates[0]]
        chain = build_merged_chain(
            "合并转发测试 · 这是第一条（清单文字）\n"
            "如果你看到的是一个可点开的聊天记录框，说明适配器支持合并转发；"
            "如果看到逐条消息或没收到，说明不支持，请保持 merged_forward 关闭。",
            image_paths,
        )
        if chain is None:
            yield event.plain_result(
                "当前 AstrBot 版本没有合并转发组件（Nodes），无法测试。"
            )
            return
        try:
            sent = await self.context.send_message(
                event.unified_msg_origin, chain
            )
        except Exception as exc:  # noqa: BLE001
            yield event.plain_result(
                f"合并转发发送失败（适配器大概率不支持）：{exc}"
            )
            return
        if sent is False:
            yield event.plain_result(
                "合并转发未发送：没找到本会话对应的平台实例。"
            )
            return
        yield event.plain_result(
            "已发送合并转发测试。看到聊天记录框=支持，可在插件配置开启 "
            "merged_forward；看到逐条/乱码/没收到=不支持，保持关闭即可。"
        )

    # ---------------------------------------------------------------- polling
    async def _poll_loop(self) -> None:
        await asyncio.sleep(5)
        while not self._closing:
            settings = self._settings()
            try:
                if settings.enabled:
                    await self.poll_once()
                    await self.process_push_queue()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - 单轮失败不能终止轮询
                logger.exception("论坛热帖推送扫描异常。")
            try:
                await asyncio.sleep(max(5, settings.poll_interval_seconds))
            except asyncio.CancelledError:
                raise

    async def poll_once(self, *, force: bool = False) -> str:
        """扫描一轮：建基线/选批次、归档并推送。返回摘要。"""
        if self._poll_lock.locked():
            return "上一轮检查还没结束，稍后再试。"
        async with self._poll_lock:
            return await self._poll_once_locked(force=force)

    async def _poll_once_locked(self, *, force: bool) -> str:
        settings = self._settings()
        if not settings.enabled:
            return "插件已在配置中关闭。"
        if not settings.configured:
            return "watch_dir 还没配置，请先在 WebUI 插件配置中填写监听目录。"
        now = datetime.now(timezone.utc)
        try:
            loop = asyncio.get_running_loop()
            gofile_archived = await loop.run_in_executor(
                None,
                archive_nanplus_gofile_files,
                settings,
                now.timestamp(),
                self._gofile_decode_errors,
            )
            files, text_files, xhs_all = await loop.run_in_executor(
                None, scan_all, settings)
        except OSError as exc:
            self.state.data["last_poll_at"] = now.isoformat()
            self.state.data["last_error"] = str(exc)
            self.state.save()
            logger.warning("论坛热帖推送扫描监听目录失败：%s", exc)
            return f"❌ 扫描监听目录失败：{exc}"

        self.state.data["last_poll_at"] = now.isoformat()
        self.state.data["last_error"] = ""

        baseline_dir = str(settings.watch_path)
        if (
            not self.state.data.get("baseline_done")
            or self.state.data.get("baseline_dir") != baseline_dir
        ):
            count = self._build_baseline(files + text_files, now)
            self.state.data["baseline_done"] = True
            self.state.data["baseline_dir"] = baseline_dir
            self.state.data["last_pending"] = 0
            self.state.data["last_pending_batches"] = 0
            self.state.save()
            logger.info("论坛热帖推送基线已建立：已有 %d 个文件不推送。", count)
            return (
                f"基线已建立：监听目录里已有的 {count} 个论坛文件不会推送，"
                "之后的新图/新清单才会推。"
            )

        self._cleanup_pushed_files(files + text_files, settings)
        batches, pending, pending_batches = select_batches(
            files, self.state, settings, now
        )
        text_lists = select_text_lists(text_files, self.state, settings, now)
        xhs_groups = [
            g for g in xhs_all
            if (self.state.seen.get(g["key"]) or {}).get("status") != "pushed"
        ]
        pending += len(xhs_groups)
        pending_batches += len(xhs_groups)
        pending_entries = sum(t.entry_count for t in text_lists)
        pending_total = pending + pending_entries
        pending_batches_total = pending_batches + len(text_lists)
        self.state.data["last_pending"] = pending_total
        self.state.data["last_pending_batches"] = pending_batches_total
        self.state.save()

        if pending_total == 0:
            if gofile_archived:
                return f"没有新的论坛图（已归档 {gofile_archived} 个南+ gofile 文件）。"
            return "没有新的论坛图。"
        if not self.state.bound_umos:
            return (
                f"有 {pending_batches_total} 批 / {pending_total} 条新内容待推送，"
                "但还没有绑定会话，先发「绑定论坛推送」。"
            )
        quiet = parse_quiet_hours(settings.quiet_hours)
        if not force and in_quiet_hours(quiet, datetime.now()):
            return (
                f"有 {pending_batches_total} 批 / {pending_total} 条新内容，"
                f"安静时段（{settings.quiet_hours}）内先攒着。"
            )
        if not batches and not text_lists and not xhs_groups:
            return f"有 {pending} 张新图，批次还没凑齐，等下一轮再推。"

        pushed_batches = 0
        pushed_images = 0
        failed_batches = 0
        deferred = 0
        for text_list in text_lists:
            batch = text_list.as_batch()
            if not force and self._batch_in_backoff(batch, now):
                deferred += 1
                continue
            ok, count = await self._push_text_list(text_list, settings)
            if ok:
                pushed_batches += 1
                pushed_images += count
            else:
                failed_batches += 1
                self._record_push_failure(batch, settings, now)
        for batch in batches:
            if not force and self._batch_in_backoff(batch, now):
                deferred += 1
                continue
            author_map = batch_author_map_from_images(batch)
            ok, count = await self._push_batch(
                batch, settings, body_text=batch_body_from_images(batch)
            )
            if ok:
                pushed_batches += 1
                pushed_images += count
                if author_map and settings.author_subscribe_enabled:
                    self.author_store.record_batch(
                        batch.key, author_map, datetime.now(timezone.utc)
                    )
            else:
                failed_batches += 1
                self._record_push_failure(batch, settings, now)
        for group in xhs_groups:
            grec = self.state.seen.get(group["key"]) or {}
            retry_at = parse_iso_time(grec.get("next_retry_at"))
            if not force and retry_at is not None and retry_at > now:
                deferred += 1
                continue
            ok = await self._push_xhs_group(group, settings)
            if ok:
                pushed_batches += 1
                pushed_images += 1
            else:
                failed_batches += 1
                grec = self.state.seen.setdefault(group["key"], {})
                attempts = int(grec.get("push_attempts") or 0) + 1
                grec["push_attempts"] = attempts
                backoff = min(settings.poll_interval_seconds * (2 ** attempts), 3600)
                grec["next_retry_at"] = (now + timedelta(seconds=backoff)).isoformat()
                self.state.save()
        # 只有真正尝试过推送才更新最近结果；整批都在退避等待时
        # 不要覆盖上次的失败记录，更不能记成成功。
        if pushed_batches or failed_batches:
            self._record_push_result(
                ok=failed_batches == 0,
                label="本轮巡查",
                batches=pushed_batches,
                images=pushed_images,
                error=(
                    f"{failed_batches} 批推送失败，下一轮重试"
                    if failed_batches
                    else ""
                ),
            )
            if failed_batches:
                self.state.data["last_error"] = (
                    f"{failed_batches} 批论坛图推送失败，下一轮重试"
                )
        # 推送后刷新待推送数，避免状态里还显示已推的批次。
        remaining = max(0, pending_total - pushed_images)
        self.state.data["last_pending"] = remaining
        self.state.data["last_pending_batches"] = max(
            0, pending_batches_total - pushed_batches
        )
        self.state.save()
        if pushed_batches:
            return f"✅ 已推送 {pushed_batches} 批、共 {pushed_images} 条论坛热帖。"
        if deferred and deferred == len(batches) + len(text_lists) + len(xhs_groups):
            return "有新图但上次推送失败、还在退避等待中，稍后自动重试（「立即检查论坛图 强制」可立即重试）。"
        return "有新图但推送失败，详情看 AstrBot 日志，退避后下一轮自动重试。"

    def _record_push_result(
        self,
        *,
        ok: bool,
        label: str,
        batches: int | None = None,
        images: int = 0,
        segments: int = 0,
        error: str = "",
    ) -> None:
        self.state.data["last_push_result"] = {
            "at": datetime.now(timezone.utc).isoformat(),
            "ok": bool(ok),
            "label": label,
            "batches": batches,
            "images": images,
            "segments": segments,
            "error": error,
        }

    def _push_status_lines(self, settings: Settings) -> list[str]:
        """状态命令附加行：待推送、最近推送结果、退避批次。"""
        mode_text = "图床链接" if settings.is_link_mode else "图片"
        host_text = settings.image_host_label + (
            "" if settings.image_host_configured else "·未配置"
        )
        lines = [
            f"推送模式：{mode_text}（{host_text}）",
            f"待推送：{self.state.data.get('last_pending_batches', 0)} 批 / "
            f"{self.state.data.get('last_pending', 0)} 张",
        ]
        result = self.state.data.get("last_push_result") or {}
        if isinstance(result, dict) and result.get("at"):
            at = parse_iso_time(result.get("at"))
            at_text = (
                at.astimezone().strftime("%m-%d %H:%M") if at else "未知时间"
            )
            if result.get("ok"):
                detail = f"成功 {result.get('batches') or 1} 批"
                if result.get("images"):
                    detail += f" / {result['images']} 张"
                if result.get("segments"):
                    detail += f"（{result['segments']} 段）"
                lines.append(
                    f"最近推送：{at_text} {detail}"
                    f"（{result.get('label') or ''}）"
                )
            else:
                lines.append(
                    f"最近推送：{at_text} 失败"
                    f"（{result.get('label') or ''}）"
                    + (f"：{result['error']}" if result.get("error") else "")
                )
        else:
            lines.append("最近推送：暂无记录")
        now = datetime.now(timezone.utc)
        backoff: dict[str, tuple[str, datetime]] = {}
        for record in self.state.seen.values():
            if not isinstance(record, dict) or record.get("status") != "pending":
                continue
            retry_at = parse_iso_time(record.get("next_retry_at"))
            if retry_at is None or retry_at <= now:
                continue
            parsed = parse_filename(
                _as_str(record.get("filename")), settings.prefix
            ) or parse_text_filename(
                _as_str(record.get("filename")), settings.prefix
            )
            key = parsed.batch_key if parsed else _as_str(record.get("filename"))
            label = parsed.batch_label if parsed else key
            if key not in backoff or retry_at < backoff[key][1]:
                backoff[key] = (label, retry_at)
        if backoff:
            items = sorted(backoff.values(), key=lambda item: item[1])[:3]
            desc = "；".join(
                f"{label}，下次重试 {retry_at.astimezone().strftime('%m-%d %H:%M')}"
                for label, retry_at in items
            )
            lines.append(f"退避中：{len(backoff)} 批（{desc}）")
        else:
            lines.append("退避中：无")
        return lines

    def _batch_in_backoff(self, batch: Batch, now: datetime) -> bool:
        for local in batch.items.values():
            record = self.state.seen.get(local.key) or {}
            retry_at = parse_iso_time(record.get("next_retry_at"))
            if retry_at is not None and retry_at > now:
                return True
        return False

    def _record_push_failure(
        self, batch: Batch, settings: Settings, now: datetime
    ) -> None:
        """推送失败：记失败次数并指数退避，避免死循环刷屏。"""
        for local in batch.items.values():
            record = self.state.seen.get(local.key)
            if record is not None:
                attempts = int(record.get("push_attempts") or 0) + 1
                record["push_attempts"] = attempts
                backoff = min(
                    settings.poll_interval_seconds * (2**attempts), 3600
                )
                record["next_retry_at"] = (
                    now + timedelta(seconds=backoff)
                ).isoformat()
        self.state.data["last_error"] = f"推送失败：{batch.label}，退避后重试"
        self.state.save()
        logger.warning("论坛图批次 %s 推送失败，退避后重试。", batch.label)

    def _build_baseline(self, files: list[LocalFile], now: datetime) -> int:
        """首次扫描：已有文件只登记为基线，不推送、不移动。"""
        count = 0
        for local in files:
            record = self.state.seen.get(local.key)
            if record is not None and record.get("status") == "pushed":
                continue
            self.state.seen[local.key] = {
                "filename": local.name,
                "size": local.size,
                "mtime": local.mtime,
                "first_seen_at": now.isoformat(),
                "status": "baseline",
                "attempts": 0,
            }
            count += 1
        return count

    def _cleanup_pushed_files(
        self, files: list[LocalFile], settings: Settings
    ) -> None:
        """已推送但上次没移走成功的文件，顺手移入归档。"""
        for local in files:
            record = self.state.seen.get(local.key)
            if record and record.get("status") == "pushed":
                if local.name.lower().endswith(".txt"):
                    try:
                        local.path.unlink(missing_ok=True)
                    except OSError:
                        logger.exception("删除已推送 txt 失败：%s", local.path)
                else:
                    self._move_to_archive(local, settings)

    # ---------------------------------------------------------------- pushing
    def _archive_target(self, local: LocalFile, settings: Settings) -> Path:
        parsed = parse_filename(local.name, settings.prefix) or parse_text_filename(
            local.name, settings.prefix
        )
        if parsed is not None:
            date = parsed.date
            day = f"{date[:4]}-{date[4:6]}-{date[6:8]}"
        else:
            day = datetime.fromtimestamp(local.mtime).strftime("%Y-%m-%d")
        return settings.archive_path / day / local.name

    def _archive_copy(self, local: LocalFile, settings: Settings) -> Path:
        """把图片复制到 archive_dir/<日期>/，返回归档路径。"""
        target = self._archive_target(local, settings)
        if target.is_file() and target.stat().st_size == local.size:
            return target
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_suffix(target.suffix + ".tmp")
        shutil.copyfile(local.path, tmp)
        os.replace(tmp, target)
        return target

    def _move_to_archive(self, local: LocalFile, settings: Settings) -> bool:
        """把监听目录里的原文件移入归档（覆盖归档副本，避免重复占空间）。"""
        target = self._archive_target(local, settings)
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            try:
                os.replace(local.path, target)
            except OSError:
                shutil.move(str(local.path), str(target))
        except OSError:
            logger.exception("论坛图移入归档失败：%s -> %s", local.path, target)
            return False
        return True

    async def _push_batch_link(
        self,
        batch: Batch,
        settings: Settings,
        body_text: str,
        paths: dict[int, Path],
    ) -> tuple[bool, int]:
        """link 模式：逐张上传图床拿直链，再发文字清单（标题+点评+直链）。

        上传全部成功才发清单，任一失败整批返回失败走退避
        （下一轮重试），不发半截链接清单；已上传
        成功的直链记进 state（image_host_url），重试不重复上传。
        逐会话送达沿用 intro 分片记录，防重复发送。
        """
        loop = asyncio.get_running_loop()
        host = getattr(self, '_shared_host', None)
        client = None
        urls: dict[int, str] = {}
        for index in sorted(paths):
            local = batch.items[index]
            record = self.state.seen.setdefault(local.key, {})
            cached = _as_str(record.get("image_host_url"))
            if cached:
                urls[index] = cached
                continue
            try:
                if self._image_host_uploader is not None:
                    url = await loop.run_in_executor(
                        None, self._image_host_uploader, settings, paths[index]
                    )
                else:
                    if client is None:
                        client = host.forum_client(settings) if host else ImageHostClient(settings)
                    url = await loop.run_in_executor(
                        None, client.upload, paths[index]
                    )
            except Exception as exc:  # noqa: BLE001 - 上传失败整批退避
                logger.warning(
                    "论坛图 %s 上传图床失败，整批下一轮重试：%s",
                    local.name,
                    exc,
                )
                self._record_push_result(
                    ok=False,
                    label=batch.label,
                    error=f"图床上传失败（{local.name}）：{exc}",
                )
                self.state.data["last_error"] = (
                    f"图床上传失败（{local.name}）：{exc}"
                )
                self.state.save()
                return False, 0
            if not _as_str(url):
                self._record_push_result(
                    ok=False,
                    label=batch.label,
                    error=f"图床上传未返回直链（{local.name}）",
                )
                self.state.save()
                return False, 0
            urls[index] = _as_str(url)
            record["image_host_url"] = urls[index]
            self.state.save()
            logger.info(
                "论坛图 %s 已上传%s（直链，%s）。",
                local.name,
                settings.image_host_label,
                f"{settings.image_host_expires_hours} 小时过期"
                if settings.image_host_expires_hours > 0
                else "不过期",
            )

        chunks = split_body_chunks(build_link_text(batch, body_text, urls))

        def recorded_umos(field_name: str) -> set[str]:
            result: set[str] | None = None
            for local in batch.items.values():
                record = self.state.seen.get(local.key, {})
                sent_umos = set(record.get(field_name) or [])
                result = sent_umos if result is None else result & sent_umos
            return result or set()

        def mark_recorded(field_name: str, umo: str) -> None:
            for local in batch.items.values():
                record = self.state.seen.get(local.key)
                if record is not None:
                    umos = record.setdefault(field_name, [])
                    if umo not in umos:
                        umos.append(umo)
            self.state.save()

        already_sent = recorded_umos("pushed_umos")
        for umo in list(self.state.bound_umos):
            if umo in already_sent:
                continue
            intro_done = (
                umo in recorded_umos("intro_sent_umos")
                or umo in recorded_umos("body_sent_umos")
                or umo in recorded_umos("header_sent_umos")
            )
            if not intro_done:
                for chunk_index, chunk in enumerate(chunks):
                    done_chunks: set[int] | None = None
                    for local in batch.items.values():
                        record = self.state.seen.get(local.key, {})
                        sent_parts = record.get("intro_sent_parts") or {}
                        done = set(sent_parts.get(umo) or [])
                        done_chunks = (
                            done if done_chunks is None else done_chunks & done
                        )
                    if done_chunks and chunk_index in done_chunks:
                        continue
                    try:
                        sent = await self.context.send_message(
                            umo, MessageChain().message(chunk)
                        )
                    except Exception as exc:  # noqa: BLE001
                        logger.exception(
                            "向 %s 推送论坛图床链接清单失败：%s",
                            umo,
                            batch.label,
                        )
                        self._record_push_result(
                            ok=False,
                            label=batch.label,
                            error=f"图床链接清单发送失败：{exc}",
                        )
                        self.state.save()
                        return False, 0
                    if sent is False:
                        logger.warning(
                            "未找到会话 %s 对应的平台实例，论坛图床链接"
                            "清单未推送：%s。",
                            umo,
                            batch.label,
                        )
                        self._record_push_result(
                            ok=False,
                            label=batch.label,
                            error=(
                                "图床链接清单发送失败：平台实例未找到"
                                f"（会话 {umo}）"
                            ),
                        )
                        self.state.save()
                        return False, 0
                    for local in batch.items.values():
                        record = self.state.seen.get(local.key)
                        if record is not None:
                            sent_parts = record.setdefault(
                                "intro_sent_parts", {}
                            )
                            done = sent_parts.setdefault(umo, [])
                            if chunk_index not in done:
                                done.append(chunk_index)
                    self.state.save()
                mark_recorded("intro_sent_umos", umo)
                mark_recorded("body_sent_umos", umo)
                mark_recorded("header_sent_umos", umo)
            mark_recorded("pushed_umos", umo)

        now = datetime.now(timezone.utc).isoformat()
        for local in batch.items.values():
            record = self.state.seen.get(local.key)
            if record is not None:
                record["status"] = "pushed"
                record["pushed_at"] = now
                record.pop("next_retry_at", None)
        self._record_push_result(
            ok=True, label=batch.label, batches=1, images=len(paths)
        )
        self.state.save()
        for local in batch.items.values():
            self._move_to_archive(local, settings)
        logger.info(
            "已推送论坛图床链接：%s，%d 张到 %d 个会话。",
            batch.label,
            len(paths),
            len(self.state.bound_umos),
        )
        return True, len(paths)

    def _notify_nga_list(self, umo, links, label=""):
        callback = getattr(self, "on_nga_list", None)
        if callback:
            try:
                try:
                    callback(umo, links, label=label)
                except TypeError:
                    callback(umo, links)
            except Exception as exc:
                # 可选联动失败不应导致已推送清单重发。
                logger.warning("NGA 清单联动失败：%s", type(exc).__name__)

    async def _push_text_list(
        self, text_list: TextList, settings: Settings
    ) -> tuple[bool, int]:
        """推送一份纯文字清单（标题+链接）到所有绑定会话。

        逐会话逐段记录送达（intro_sent_parts/pushed_umos），中途失败
        重试只补没发成功的；全部成功后标记 pushed 并移入归档，失败
        不归档、文件留在监听目录等退避重试。
        """
        local = text_list.local
        record = self.state.seen.setdefault(local.key, {})
        links = [] if text_list.parsed.source == "nga" else None
        chunks = split_body_chunks(
            build_text_list_text(text_list.parsed, text_list.body_text, links=links)
        )
        already_sent = set(record.get("pushed_umos") or [])
        for umo in list(self.state.bound_umos):
            if umo in already_sent:
                continue
            sent_parts = record.setdefault("intro_sent_parts", {})
            done = set(sent_parts.get(umo) or [])
            for chunk_index, chunk in enumerate(chunks):
                if chunk_index in done:
                    continue
                try:
                    sent = await self.context.send_message(
                        umo, MessageChain().message(chunk)
                    )
                except Exception as exc:  # noqa: BLE001 - 推送失败下一轮重试
                    logger.exception(
                        "向 %s 推送纯文字清单失败：%s", umo, text_list.label
                    )
                    self._record_push_result(
                        ok=False,
                        label=text_list.label,
                        error=f"纯文字清单发送失败：{exc}",
                    )
                    self.state.save()
                    return False, 0
                if sent is False:
                    logger.warning(
                        "未找到会话 %s 对应的平台实例，纯文字清单未推送：%s。",
                        umo,
                        text_list.label,
                    )
                    self._record_push_result(
                        ok=False,
                        label=text_list.label,
                        error=f"纯文字清单发送失败：平台实例未找到（会话 {umo}）",
                    )
                    self.state.save()
                    return False, 0
                done.add(chunk_index)
                sent_parts[umo] = sorted(done)
                self.state.save()
            pushed_umos = record.setdefault("pushed_umos", [])
            if umo not in pushed_umos:
                pushed_umos.append(umo)
            self.state.save()

            if links is not None:
                self._notify_nga_list(umo, tuple(links), label=text_list.label)

        record["status"] = "pushed"
        record["pushed_at"] = datetime.now(timezone.utc).isoformat()
        record.pop("next_retry_at", None)
        self._record_push_result(
            ok=True,
            label=text_list.label,
            batches=1,
            images=text_list.entry_count,
        )
        self.state.save()
        # 主人 2026-12-18 定：txt 清单推送完成后直接删除，不归档。
        try:
            local.path.unlink(missing_ok=True)
        except OSError:
            logger.exception("删除已推送 txt 清单失败：%s", local.path)
        logger.info(
            "已推送纯文字清单：%s，共 %d 条到 %d 个会话。",
            text_list.label,
            text_list.entry_count,
            len(self.state.bound_umos),
        )
        return True, text_list.entry_count


    async def _push_xhs_group(self, group: dict, settings: Settings) -> bool:
        """小红书原图组：拼接压缩后推微信（标题/tag 文字 + 拼接图）。

        原图保留在监听目录（NAS 存档），说明 txt 推送后删除；
        state 以组 key 记 pushed 防重推，逐会话记录送达。
        """
        record = self.state.seen.setdefault(group["key"], {})
        title = tag = url = ""
        sidecar = group.get("sidecar")
        if sidecar is not None:
            try:
                lines = sidecar.path.read_text(encoding="utf-8", errors="ignore").splitlines()
                title = lines[0].strip() if lines else ""
                tag = lines[1].strip() if len(lines) > 1 else ""
                url = lines[2].strip() if len(lines) > 2 else ""
            except OSError:
                pass
        batch = group["batch"]
        source = group.get("source", "xhs")
        label = (f"{RAW_SOURCE_LABELS.get(source, source)} · "
                 f"{batch[4:6]}-{batch[6:8]} {batch[9:11]}:{batch[11:13]}")
        out = settings.archive_path / f"{source}_stitched" / f"{group['key']}_stitched.jpg"
        loop = asyncio.get_running_loop()
        stitched = await loop.run_in_executor(
            None, stitch_xhs_images, group["images"], out)
        if stitched is None:
            logger.warning("原图组拼接失败，跳过本组：%s", group["key"])
            return False
        parts = await loop.run_in_executor(
            None, prepare_send_parts, stitched,
            settings.archive_path / "segments", 1)
        text_lines = [label]
        if title:
            text_lines.append(title)
        if tag:
            text_lines.append(tag)
        if url:
            text_lines.append(url)
        already = set(record.get("pushed_umos") or [])
        for umo in list(self.state.bound_umos):
            if umo in already:
                continue
            try:
                sent = await self.context.send_message(
                    umo, MessageChain().message("\n".join(text_lines)))
                if sent is False:
                    return False
                for part in parts:
                    sent = await self.context.send_message(
                        umo, MessageChain().file_image(str(part.path)))
                    if sent is False:
                        return False
            except Exception:
                logger.exception("原图组拼接图推送失败：%s -> %s", group["key"], umo)
                return False
            pushed = record.setdefault("pushed_umos", [])
            if umo not in pushed:
                pushed.append(umo)
            self.state.save()
        record["status"] = "pushed"
        record["pushed_at"] = datetime.now(timezone.utc).isoformat()
        self.state.save()
        if sidecar is not None:
            try:
                sidecar.path.unlink(missing_ok=True)
            except OSError:
                logger.exception("删除原图组说明 txt 失败：%s", sidecar.path)
        # 原图移入 archive/xhs_raw/<日期>/ 保留，监听目录不堆积、扫描更快
        day = f"{batch[:4]}-{batch[4:6]}-{batch[6:8]}"
        raw_dir = settings.archive_path / f"{source}_raw" / day
        try:
            raw_dir.mkdir(parents=True, exist_ok=True)
            for lf in group["images"]:
                try:
                    os.replace(lf.path, raw_dir / lf.name)
                except OSError:
                    shutil.move(str(lf.path), str(raw_dir / lf.name))
        except OSError:
            logger.exception("原图组原图移入归档失败：%s", group["key"])
        logger.info("已推送原图组拼接图：%s（原图 %d 张已归档）。",
                    group["key"], len(group["images"]))
        return True

    async def _push_batch(
        self, batch: Batch, settings: Settings, body_text: str = ""
    ) -> tuple[bool, int]:
        """归档一批图并逐条推送到所有绑定会话；全部成功后移走原文件。

        发送顺序（v1.2.2）：批次标题与标题清单合并成一条文字消息
        （只列标题/tag，清单里的链接/计数会被清洗；过长按行拆多条）→
        每张图单独一条顺序发送（一帖一图）。高度 >12000px 才切成
        ≤12000px 的 JPEG 段、普通图转 JPEG 压缩（Pillow 缺失/解码
        失败回退原图），避免整批塞一条消息或超大图被平台静默丢弃。
        逐会话逐段记录送达（intro/delivered_parts），中途失败重试
        只补没发成功的，不重复发已成功的文字/图/段。
        """
        paths: dict[int, Path] = {}
        for index in sorted(batch.items):
            local = batch.items[index]
            record = self.state.seen.get(local.key, {})
            try:
                paths[index] = self._archive_copy(local, settings)
            except OSError as exc:
                attempts = int(record.get("attempts") or 0) + 1
                record["attempts"] = attempts
                if attempts >= MAX_ATTEMPTS:
                    record["status"] = "failed"
                    logger.error(
                        "论坛图 %s 归档失败 %d 次，放弃：%s",
                        local.name,
                        attempts,
                        exc,
                    )
                else:
                    logger.warning(
                        "论坛图 %s 归档失败（第 %d 次），下一轮重试：%s",
                        local.name,
                        attempts,
                        exc,
                    )
                self._record_push_result(
                    ok=False, label=batch.label, error=f"归档失败：{exc}"
                )
                self.state.save()
                return False, 0

        # link 模式：上传图床只发直链文字，不分段/不发图，
        # merged_forward 在 link 模式下忽略。
        if settings.is_link_mode:
            return await self._push_batch_link(batch, settings, body_text, paths)

        # 图片分段/压缩是 CPU+IO，放线程执行器，不阻塞事件循环。
        segments_dir = settings.archive_path / "segments"
        loop = asyncio.get_running_loop()
        all_parts: list[SendPart] = []
        for index in sorted(paths):
            parts = await loop.run_in_executor(
                None, prepare_send_parts, paths[index], segments_dir, index
            )
            all_parts.extend(parts)

        intro_chunks = split_body_chunks(build_intro_text(batch, body_text))

        def recorded_umos(field_name: str) -> set[str]:
            """批次内所有文件都记录过送达的会话（交集）。"""
            result: set[str] | None = None
            for local in batch.items.values():
                record = self.state.seen.get(local.key, {})
                sent_umos = set(record.get(field_name) or [])
                result = sent_umos if result is None else result & sent_umos
            return result or set()

        def mark_recorded(field_name: str, umo: str) -> None:
            for local in batch.items.values():
                record = self.state.seen.get(local.key)
                if record is not None:
                    umos = record.setdefault(field_name, [])
                    if umo not in umos:
                        umos.append(umo)
            self.state.save()

        async def send_text(umo: str, text: str, what: str) -> bool:
            try:
                sent = await self.context.send_message(
                    umo, MessageChain().message(text)
                )
            except Exception as exc:  # noqa: BLE001 - 推送失败下一轮重试
                logger.exception(
                    "向 %s 推送论坛%s失败：%s", umo, what, batch.label
                )
                self._record_push_result(
                    ok=False, label=batch.label, error=f"{what}发送失败：{exc}"
                )
                self.state.save()
                return False
            if sent is False:
                logger.warning(
                    "未找到会话 %s 对应的平台实例，论坛%s未推送：%s。"
                    "请检查绑定会话是否还有效。",
                    umo,
                    what,
                    batch.label,
                )
                self._record_push_result(
                    ok=False,
                    label=batch.label,
                    error=f"{what}发送失败：平台实例未找到（会话 {umo}）",
                )
                self.state.save()
                return False
            return True

        already_sent = recorded_umos("pushed_umos")
        batch_failed = False
        for umo in list(self.state.bound_umos):
            if umo in already_sent:
                continue
            # 0) 合并转发模式（实验，配置 merged_forward 开启时）：
            #    整批装进一个合并转发框一次发送；失败回退下面的逐条发送。
            #    只在该会话还没收到任何一部分时尝试，避免重复。
            if settings.merged_forward:
                intro_already = (
                    umo in recorded_umos("intro_sent_umos")
                    or umo in recorded_umos("body_sent_umos")
                    or umo in recorded_umos("header_sent_umos")
                )
                any_part_done = any(
                    (self.state.seen.get(local.key, {}).get("delivered_parts") or {}).get(umo)
                    for local in batch.items.values()
                )
                if not intro_already and not any_part_done:
                    merged_chain = build_merged_chain(
                        "\n".join(intro_chunks),
                        [part.path for part in all_parts],
                    )
                    merged_sent = False
                    if merged_chain is not None:
                        try:
                            result = await self.context.send_message(
                                umo, merged_chain
                            )
                            merged_sent = result is not False
                        except Exception:  # noqa: BLE001
                            logger.exception(
                                "合并转发推送失败，回退逐条发送：%s", batch.label
                            )
                    if merged_sent:
                        mark_recorded("intro_sent_umos", umo)
                        mark_recorded("body_sent_umos", umo)
                        mark_recorded("header_sent_umos", umo)
                        for part in all_parts:
                            local = batch.items[part.index]
                            record = self.state.seen.setdefault(local.key, {})
                            delivered = record.setdefault("delivered_parts", {})
                            done = set(delivered.get(umo) or [])
                            delivered[umo] = sorted(done | {part.key})
                        self.state.save()
                        mark_recorded("pushed_umos", umo)
                        logger.info(
                            "已合并转发推送：%s 到 %s。", batch.label, umo
                        )
                        continue
                    logger.warning(
                        "合并转发未成功（适配器可能不支持），逐条发送：%s",
                        batch.label,
                    )
            # 1) 批次标题 + 标题清单合并一条文字（过长拆条，逐条记录；
            #    兼容旧版 body/header 送达记录，升级前已发过的不重发）
            intro_done = (
                umo in recorded_umos("intro_sent_umos")
                or umo in recorded_umos("body_sent_umos")
                or umo in recorded_umos("header_sent_umos")
            )
            if not intro_done:
                for chunk_index, chunk in enumerate(intro_chunks):
                    done_chunks: set[int] | None = None
                    for local in batch.items.values():
                        record = self.state.seen.get(local.key, {})
                        sent_parts = record.get("intro_sent_parts") or {}
                        done = set(sent_parts.get(umo) or [])
                        done_chunks = (
                            done if done_chunks is None else done_chunks & done
                        )
                    if done_chunks and chunk_index in done_chunks:
                        continue
                    if not await send_text(umo, chunk, "热帖清单文字"):
                        return False, 0
                    for local in batch.items.values():
                        record = self.state.seen.get(local.key)
                        if record is not None:
                            sent_parts = record.setdefault(
                                "intro_sent_parts", {}
                            )
                            done = sent_parts.setdefault(umo, [])
                            if chunk_index not in done:
                                done.append(chunk_index)
                    self.state.save()
                mark_recorded("intro_sent_umos", umo)
                # 同步旧字段，降级回旧版也不会重发清单/标题。
                mark_recorded("body_sent_umos", umo)
                mark_recorded("header_sent_umos", umo)
            # 2) 每张图/每段单独一条顺序发送，逐段记录送达。
            # 单张失败（例如被平台单独拒绝）不挡后面的图：记下失败段
            # 继续发其余的，整批仍算失败走退避，下一轮只重试失败段。
            failed_parts: list[str] = []
            for part in all_parts:
                local = batch.items[part.index]
                record = self.state.seen.get(local.key)
                if record is None:
                    record = {}
                    self.state.seen[local.key] = record
                delivered = record.setdefault("delivered_parts", {})
                done_parts = set(delivered.get(umo) or [])
                if part.key in done_parts:
                    continue
                try:
                    part_size = part.path.stat().st_size
                except OSError:
                    part_size = 0
                dimensions = (
                    f"{part.width}x{part.height}"
                    if part.width and part.height
                    else "尺寸未知（原图）"
                )
                logger.info(
                    "发送论坛图 %s（张 %d/%d，段 %d/%d，%s，%d 字节）-> %s",
                    part.path.name,
                    part.index,
                    batch.total,
                    part.segment,
                    part.segment_total,
                    dimensions,
                    part_size,
                    umo,
                )
                try:
                    sent = await self.context.send_message(
                        umo, MessageChain().file_image(str(part.path))
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.exception(
                        "向 %s 推送论坛图 %s（段 %d/%d）失败：%s",
                        umo,
                        part.path.name,
                        part.segment,
                        part.segment_total,
                        batch.label,
                    )
                    self._record_push_result(
                        ok=False,
                        label=batch.label,
                        error=f"图片 {part.path.name} 发送失败：{exc}",
                    )
                    self.state.save()
                    failed_parts.append(part.path.name)
                    continue
                if sent is False:
                    logger.warning(
                        "未找到会话 %s 对应的平台实例，论坛图 %s 未推送：%s。"
                        "请检查绑定会话是否还有效。",
                        umo,
                        part.path.name,
                        batch.label,
                    )
                    self._record_push_result(
                        ok=False,
                        label=batch.label,
                        error=(
                            f"图片 {part.path.name} 发送失败："
                            f"平台实例未找到（会话 {umo}）"
                        ),
                    )
                    self.state.save()
                    failed_parts.append(part.path.name)
                    continue
                delivered[umo] = sorted(done_parts | {part.key})
                self.state.save()
                logger.info(
                    "已发送论坛图 %s（段 %d/%d）-> %s",
                    part.path.name,
                    part.segment,
                    part.segment_total,
                    umo,
                )
            if failed_parts:
                batch_failed = True
                logger.warning(
                    "论坛图批次 %s 有 %d 张发送失败（%s），其余已发，"
                    "退避后只重试失败的。",
                    batch.label,
                    len(failed_parts),
                    "、".join(failed_parts),
                )
                continue
            mark_recorded("pushed_umos", umo)

        if batch_failed:
            self.state.save()
            return False, 0

        now = datetime.now(timezone.utc).isoformat()
        for local in batch.items.values():
            record = self.state.seen.get(local.key)
            if record is not None:
                record["status"] = "pushed"
                record["pushed_at"] = now
                record.pop("next_retry_at", None)
        self._record_push_result(
            ok=True,
            label=batch.label,
            batches=1,
            images=len(paths),
            segments=len(all_parts),
        )
        self.state.save()
        # 全部绑定会话都推送成功后，把原文件移入归档覆盖副本。
        for local in batch.items.values():
            self._move_to_archive(local, settings)
        logger.info(
            "已推送论坛图：%s，%d 张（%d 段）到 %d 个会话。",
            batch.label,
            len(paths),
            len(all_parts),
            len(self.state.bound_umos),
        )
        return True, len(paths)

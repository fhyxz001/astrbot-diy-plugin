"""AstrBot 论坛热帖截图推送插件（邮件版，兼容本地文件夹监听）。

默认链路（source_mode=email）：外部巡查任务把论坛帖子截图（一帖一张）作为
邮件附件发到指定邮箱；本插件用 IMAP（仅标准库 imaplib + email）定时
轮询主题匹配且在年龄窗口内的邮件（已读未读都拉，靠 Message-ID
去重），下载符合约定的附件，归档并通过 AstrBot 主动消息推送到
已绑定的会话。推送成功后才把邮件标记已读（可配置推送后删除）。

邮件协议约定（发送方遵守）：
    主题：[forum-poster] nga 20261211_1451 01of05   （小黑盒写 xhh）
    附件：forum_nga_20261211_1451_01of05.png … 05of05.png
          （一帖一张图，附件数 = 帖子数；也兼容 .jpg 等图片扩展名）
    正文：纯文本，只列帖子标题（每行一个，可带编号），不要回复数和
          原帖链接。推送时与批次标题合并成一条文字消息，旧格式正文
          里的链接/计数会被清洗掉。一封邮件可带同批全部附件，也可拆多封。

兼容链路（source_mode=folder，v1.1.0 行为）：巡查任务把截图按约定命名
放进 NAS 本地共享文件夹，本插件定时扫描该文件夹推送，推完移入归档。
文件夹模式下上传方应先传 ``.tmp-<文件名>`` 再改名为正式名，插件忽略
``.tmp-`` 开头和隐藏文件，避免读到传一半的文件。

约定文件名（两种模式相同）：
    forum_<来源>_<YYYYMMDD>_<HHMM>_<序号>of<总张数>.png|.jpg
    例如 forum_nga_20261211_1451_01of05.png、forum_xhh_20261211_1451_01of01.png

- 来源 nga = NGA 晴风村，xhh = 小黑盒情投一盒，其他来源原样显示；
- 同一批次（来源 + 日期 + 时间相同）的图凑齐总张数后一起推送，
  超过 batch_wait_minutes 还没凑齐就先推已有的，并注明缺哪张；
- 不符合命名约定的图只要带配置的前缀，也会作为单图批次推送
  （邮件模式下附件同样按此规则过滤）。

防重复与防旧图：
- 邮件模式搜索主题含前缀、日期在 max_age_hours 窗口内的邮件，
  已读未读都拉（主人自己先读过邮件也不影响推送），以 Message-ID +
  附件文件名在 state.json 去重，已推送/已终局跳过的不重推；
  邮件 Date 超过 max_age_hours 的不推送。
- 文件夹模式首次成功扫描只建立基线，已有的图只登记、不推送、不移动；
  文件以「文件名 + 大小 + 修改时间」标识防重复，修改时间超过
  max_age_hours 的图永不推送。

推送目标：在目标会话里发送「绑定论坛推送」，插件记下该会话的
unified_msg_origin，之后用 context.send_message 主动推送。
未绑定会话时新图只攒着，不推送，邮件也不标记已读。
个别平台不支持主动消息，绑定后请先用一张测试图验证。
"""

from __future__ import annotations

import asyncio
import email
import email.header
import email.policy
import email.utils
import hashlib
import imaplib
import json
import os
import re
import shutil
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.star import Context, Star, register

try:
    from astrbot.core.utils.astrbot_path import get_astrbot_plugin_data_path
except Exception:  # pragma: no cover - 兼容测试或旧版 AstrBot

    def get_astrbot_plugin_data_path() -> str:
        return str(Path.cwd() / "data" / "plugin_data")


PLUGIN_NAME = "astrbot_plugin_forum_poster"
PLUGIN_VERSION = "1.2.2"
# 邮件正文单条文字消息上限（字符）；更长的清单按行拆成多条顺序发送。
MAX_BODY_CHARS = 1500
# 同一批次多封邮件正文合并后的总上限，防止异常正文无限膨胀。
MAX_BODY_TOTAL_CHARS = 12000
# 图片发送分段上限：主人微信实测 1125x12486 整图可正常收到，阈值放宽
# 到 12000px，单帖图通常不切段；更高才纵向切段防平台静默丢弃。
MAX_SEGMENT_HEIGHT = 12000
SEGMENT_JPEG_QUALITY = 85
SINGLE_JPEG_QUALITY = 88
# 单轮最多拉取的未读邮件数，防止邮箱积压时一轮拉爆。
MAX_EMAILS_PER_POLL = 50

SOURCE_LABELS = {
    "nga": "NGA 晴风村",
    "xhh": "小黑盒情投一盒",
    "xiaoheihe": "小黑盒情投一盒",
}

# forum_nga_20261211_1351_01of02.jpg
FILENAME_RE = re.compile(
    r"^(?P<prefix>.+?)_(?P<source>[a-z0-9]+)_(?P<date>\d{8})_(?P<time>\d{4})"
    r"_(?P<index>\d{1,2})of(?P<total>\d{1,2})\.(?:jpg|jpeg|png|webp)$",
    re.IGNORECASE,
)

IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp"}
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


def parse_filename(filename: str, prefix: str) -> ParsedName | None:
    """按约定解析文件名；不符合约定返回 None（调用方按单图处理）。"""
    match = FILENAME_RE.match(filename or "")
    if not match:
        return None
    if prefix and not filename.lower().startswith(prefix.lower()):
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


# ------------------------------------------------------------------ settings
@dataclass(frozen=True)
class Settings:
    enabled: bool = True
    # email = IMAP 轮询邮箱（默认）；folder = v1.1.0 本地文件夹监听。
    source_mode: str = "email"
    watch_dir: str = ""
    archive_dir: str = ""
    poll_interval_seconds: int = 60
    prefix: str = "forum_"
    batch_wait_minutes: int = 10
    max_age_hours: int = 72
    quiet_hours: str = ""
    # ---- 邮件模式（通用 IMAP，默认值按 QQ 邮箱给出，可改其他服务商）----
    imap_host: str = "imap.qq.com"
    imap_port: int = 993
    imap_ssl: bool = True
    imap_username: str = ""
    # 邮箱授权码 / 应用专用密码，不是邮箱登录密码（见 README）。
    imap_password: str = ""
    imap_folder: str = "INBOX"
    # 只收这个发件人的邮件；留空不限制（强烈建议填发送方邮箱）。
    sender_filter: str = ""
    subject_prefix: str = "[forum-poster]"
    mark_seen_after_push: bool = True
    delete_after_push: bool = False
    # 附件下载目录；留空用插件数据目录下的 inbox 子目录。
    download_dir: str = ""
    max_attachment_mb: int = 20
    # 内部字段：插件数据目录，用于解析 download_dir 默认值，不来自配置。
    data_dir: Path | None = None

    @classmethod
    def from_config(
        cls, config: Any, data_dir: Path | None = None
    ) -> "Settings":
        data: dict[str, Any] = config if isinstance(config, dict) else {}
        # prefix 是新配置名，兼容旧版 filename_prefix。
        prefix = _as_str(data.get("prefix")) or _as_str(data.get("filename_prefix"))
        mode = _as_str(data.get("source_mode"), "email").lower()
        if mode not in {"email", "folder"}:
            mode = "email"
        return cls(
            enabled=_as_bool(data.get("enabled"), True),
            source_mode=mode,
            watch_dir=_as_str(data.get("watch_dir")),
            archive_dir=_as_str(data.get("archive_dir")),
            poll_interval_seconds=_as_int(
                data.get("poll_interval_seconds"), 60, 5, 3600
            ),
            prefix=prefix or "forum_",
            batch_wait_minutes=_as_int(data.get("batch_wait_minutes"), 10, 0, 180),
            max_age_hours=_as_int(data.get("max_age_hours"), 72, 1, 720),
            quiet_hours=_as_str(data.get("quiet_hours")),
            imap_host=_as_str(data.get("imap_host")) or "imap.qq.com",
            imap_port=_as_int(data.get("imap_port"), 993, 1, 65535),
            imap_ssl=_as_bool(data.get("imap_ssl"), True),
            imap_username=_as_str(data.get("imap_username")),
            imap_password=_as_str(data.get("imap_password")),
            imap_folder=_as_str(data.get("imap_folder")) or "INBOX",
            sender_filter=_as_str(data.get("sender_filter")),
            subject_prefix=_as_str(data.get("subject_prefix"))
            or "[forum-poster]",
            mark_seen_after_push=_as_bool(
                data.get("mark_seen_after_push"), True
            ),
            delete_after_push=_as_bool(data.get("delete_after_push"), False),
            download_dir=_as_str(data.get("download_dir")),
            max_attachment_mb=_as_int(data.get("max_attachment_mb"), 20, 1, 200),
            data_dir=data_dir,
        )

    @property
    def is_email(self) -> bool:
        return self.source_mode == "email"

    @property
    def configured(self) -> bool:
        if self.is_email:
            return bool(self.imap_host and self.imap_username and self.imap_password)
        return bool(self.watch_dir)

    @property
    def watch_path(self) -> Path:
        return Path(self.watch_dir).expanduser()

    @property
    def download_path(self) -> Path:
        """邮件附件下载目录：留空用插件数据目录下的 inbox。"""
        if self.download_dir:
            return Path(self.download_dir).expanduser()
        base = self.data_dir or (Path.cwd() / "data" / "plugin_data" / PLUGIN_NAME)
        return base / "inbox"

    @property
    def archive_path(self) -> Path:
        """归档目录：留空时文件夹模式用监听目录下 archive，
        邮件模式用下载目录下 archive。"""
        if self.archive_dir:
            return Path(self.archive_dir).expanduser()
        if self.is_email:
            return self.download_path / "archive"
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
            # 邮件去重：key = Message-ID|附件文件名。
            "email_seen": {},
            # 邮件正文暂存：batch_key -> {text, first_seen_at}，推送后删除。
            "email_bodies": {},
            "last_poll_at": "",
            "last_error": "",
            "last_pending": 0,
            "last_pending_batches": 0,
            "last_email_unread": 0,
            "last_email_matched": 0,
            # 上次 IMAP 搜索诊断：[{method, status, hits}] 与一句话摘要，
            # 状态命令展示，方便看出卡在 SUBJECT 空结果还是文件夹不对。
            "last_search_diagnostics": [],
            "last_search_summary": "",
            # 已终局处理完的邮件 Message-ID（已推送/超龄/无可推附件），
            # 轮询时只查邮件头即可跳过，不重复拉全文附件。
            "email_settled_ids": {},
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
        for key in self.data:
            if key in raw:
                self.data[key] = raw[key]
        if not isinstance(self.data.get("seen"), dict):
            self.data["seen"] = {}
        if not isinstance(self.data.get("bound_umos"), list):
            self.data["bound_umos"] = []
        if not isinstance(self.data.get("email_seen"), dict):
            self.data["email_seen"] = {}
        if not isinstance(self.data.get("email_bodies"), dict):
            self.data["email_bodies"] = {}
        if not isinstance(self.data.get("last_push_result"), dict):
            self.data["last_push_result"] = {}
        if not isinstance(self.data.get("email_settled_ids"), dict):
            self.data["email_settled_ids"] = {}

    def save(self) -> None:
        self._prune()
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".json.tmp")
            tmp.write_text(
                json.dumps(self.data, ensure_ascii=False, indent=1),
                encoding="utf-8",
            )
            os.replace(tmp, self.path)
        except OSError:
            logger.exception("论坛推送插件保存状态失败：%s", self.path)

    def _prune(self) -> None:
        # 文件移走后记录保留一段时间（批次凑齐判断与防重复都要用），
        # 超过保留期再清理，避免 state.json 无限增长。
        cutoff = datetime.now(timezone.utc) - timedelta(days=STATE_RETENTION_DAYS)
        for store_name in (
            "seen",
            "email_seen",
            "email_bodies",
            "email_settled_ids",
        ):
            store = self.data.get(store_name) or {}
            for key in list(store):
                record = store[key] if isinstance(store[key], dict) else {}
                first_seen = parse_iso_time(record.get("first_seen_at"))
                if first_seen is not None and first_seen < cutoff:
                    del store[key]

    @property
    def seen(self) -> dict[str, Any]:
        return self.data["seen"]

    @property
    def email_seen(self) -> dict[str, Any]:
        return self.data["email_seen"]

    @property
    def email_bodies(self) -> dict[str, Any]:
        return self.data["email_bodies"]

    @property
    def bound_umos(self) -> list[str]:
        return self.data["bound_umos"]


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
    """扫描某目录顶层符合前缀的图片（监听目录 / 邮件下载目录共用）。"""
    if not watch.is_dir():
        raise FileNotFoundError(f"目录不存在或不是文件夹：{watch}")
    prefix = settings.prefix.lower()
    files: list[LocalFile] = []
    for entry in sorted(watch.iterdir(), key=lambda p: p.name):
        name = entry.name
        if name.startswith(".") or name.lower().startswith(".tmp-"):
            continue
        if entry.suffix.lower() not in IMAGE_SUFFIXES:
            continue
        if not name.lower().startswith(prefix):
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


# ---------------------------------------------------------------------- email
@dataclass(frozen=True)
class EmailAttachment:
    filename: str
    data: bytes

    @property
    def size(self) -> int:
        return len(self.data)


@dataclass(frozen=True)
class ParsedEmail:
    uid: str
    message_id: str
    subject: str
    sender: str
    date: datetime | None
    body: str
    attachments: tuple[EmailAttachment, ...] = ()

    @property
    def dedup_id(self) -> str:
        """去重标识：优先 Message-ID，缺失时用主题+日期+发件人哈希。"""
        if self.message_id:
            return self.message_id
        seed = f"{self.subject}|{self.sender}|{self.date}"
        return "no-msgid-" + hashlib.sha256(seed.encode()).hexdigest()[:24]


def _decode_header(raw: Any) -> str:
    if raw is None:
        return ""
    try:
        return str(email.header.make_header(email.header.decode_header(str(raw))))
    except Exception:  # noqa: BLE001 - 头解码失败就用原文
        return str(raw)


def _part_text(part: Any) -> str:
    payload = part.get_payload(decode=True)
    if payload is None:
        raw = part.get_payload()
        return raw if isinstance(raw, str) else ""
    charset = part.get_content_charset() or "utf-8"
    try:
        return payload.decode(charset, errors="replace")
    except (LookupError, UnicodeDecodeError):
        return payload.decode("utf-8", errors="replace")


def parse_email_bytes(raw: bytes, uid: str = "") -> ParsedEmail:
    """解析一封邮件的原始字节：主题/发件人/Date/纯文本正文/附件。"""
    msg = email.message_from_bytes(raw, policy=email.policy.compat32)
    subject = _decode_header(msg.get("Subject")).strip()
    sender = _decode_header(msg.get("From")).strip()
    message_id = _as_str(msg.get("Message-ID")).strip("<> ")
    date = None
    raw_date = msg.get("Date")
    if raw_date:
        try:
            date = email.utils.parsedate_to_datetime(str(raw_date))
        except (TypeError, ValueError):
            date = None
        if date is not None:
            if date.tzinfo is None:
                date = date.replace(tzinfo=timezone.utc)
            date = date.astimezone(timezone.utc)

    body = ""
    attachments: list[EmailAttachment] = []
    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_maintype() == "multipart":
                continue
            filename = part.get_filename()
            disposition = _as_str(part.get("Content-Disposition")).lower()
            if filename or "attachment" in disposition:
                data = part.get_payload(decode=True) or b""
                name = Path(_decode_header(filename)).name.strip()
                if name:
                    attachments.append(EmailAttachment(filename=name, data=data))
            elif part.get_content_type() == "text/plain" and not body:
                body = _part_text(part)
    else:
        if msg.get_content_type() == "text/plain":
            body = _part_text(msg)
    return ParsedEmail(
        uid=str(uid),
        message_id=message_id,
        subject=subject,
        sender=sender,
        date=date,
        body=body.strip(),
        attachments=tuple(attachments),
    )


def email_filter_reason(
    parsed: ParsedEmail, settings: Settings, now: datetime
) -> str | None:
    """邮件级过滤：返回跳过原因，None 表示通过。

    subject_mismatch / sender_mismatch 的邮件不是发给插件的，
    调用方不要标记已读；too_old 是终局跳过。
    """
    if settings.subject_prefix:
        if settings.subject_prefix.lower() not in parsed.subject.lower():
            return "subject_mismatch"
    if settings.sender_filter:
        want = settings.sender_filter.strip().lower()
        addr = email.utils.parseaddr(parsed.sender)[1].lower()
        if want != addr and want not in parsed.sender.lower():
            return "sender_mismatch"
    if parsed.date is not None:
        age = now - parsed.date
        if age > timedelta(hours=settings.max_age_hours):
            return "too_old"
    return None


def attachment_skip_reason(
    attachment: EmailAttachment, settings: Settings
) -> str | None:
    """附件级过滤：只收 prefix 开头的图片，超大小跳过。"""
    name = attachment.filename
    if name.startswith(".") or name.lower().startswith(".tmp-"):
        return "hidden"
    if Path(name).suffix.lower() not in IMAGE_SUFFIXES:
        return "not_image"
    if settings.prefix and not name.lower().startswith(settings.prefix.lower()):
        return "prefix_mismatch"
    if attachment.size <= 0:
        return "empty"
    if attachment.size > settings.max_attachment_mb * 1024 * 1024:
        return "too_large"
    return None


def _connect_imap(settings: Settings, factory: Callable | None = None) -> Any:
    """建立 IMAP 连接并登录（阻塞 IO，调用方放线程执行器）。"""
    if factory is not None:
        client = factory(settings)
    elif settings.imap_ssl:
        client = imaplib.IMAP4_SSL(settings.imap_host, settings.imap_port)
    else:
        client = imaplib.IMAP4(settings.imap_host, settings.imap_port)
        # 明文端口尽量升级 STARTTLS，服务器不支持就继续明文。
        try:
            client.starttls()
        except Exception:  # noqa: BLE001
            logger.warning("IMAP 服务器不支持 STARTTLS，将使用明文连接。")
    client.login(settings.imap_username, settings.imap_password)
    # QQ 邮箱等服务商要求客户端先发 ID 命令表明身份，否则后续操作
    # 可能被判 Unsafe Login；不支持 ID 的服务器忽略即可。
    try:
        client._simple_command(
            "ID",
            '("name" "astrbot_plugin_forum_poster" "version" "%s")'
            % PLUGIN_VERSION,
        )
    except Exception:  # noqa: BLE001
        pass
    return client


def _imap_ok(typ: Any, what: str) -> None:
    if str(typ).upper() != "OK":
        raise RuntimeError(f"IMAP {what} 失败：{typ}")


_IMAP_MONTHS = [
    "Jan", "Feb", "Mar", "Apr", "May", "Jun",
    "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
]


def imap_since_date(settings: Settings, now: datetime | None = None) -> str:
    """SINCE 搜索日期：max_age_hours 窗口往前推并留 1 天余量。

    IMAP 日期格式 dd-Mon-yyyy（英文月，如 11-Dec-2026）；本地再按
    邮件 Date 精确过滤年龄，余量用来覆盖时区与服务器日期粒度差异。
    """
    moment = now or datetime.now(timezone.utc)
    cutoff = moment - timedelta(hours=settings.max_age_hours, days=1)
    return f"{cutoff.day:02d}-{_IMAP_MONTHS[cutoff.month - 1]}-{cutoff.year}"


def _extract_message_id(header_bytes: bytes) -> str:
    try:
        msg = email.message_from_bytes(header_bytes)
    except Exception:  # noqa: BLE001
        return ""
    # 与 ParsedEmail.dedup_id 一致去掉尖括号，settled 集合才能对上。
    return _as_str(msg.get("Message-ID")).strip("<> ")


def format_search_diagnostics(diagnostics: list[dict[str, Any]]) -> str:
    """把搜索诊断拼成一句话，如 SUBJECT+SINCE 命中0封 → SINCE 命中5封。"""
    parts: list[str] = []
    for entry in diagnostics or []:
        if not isinstance(entry, dict):
            continue
        method = _as_str(entry.get("method")) or "?"
        if str(entry.get("status", "")).upper() == "OK":
            parts.append(f"{method} 命中{int(entry.get('hits') or 0)}封")
        else:
            parts.append(f"{method} 被拒绝")
    return " → ".join(parts)


def _search_uids(
    client: Any,
    settings: Settings,
    since: str,
    diagnostics: list[dict[str, Any]],
) -> tuple[list[str], str]:
    """按兜底链搜索 UID，返回 (uids, 实际使用的方法标签)。

    策略：先 SUBJECT+SINCE；返回 OK 但 0 封（疑似 QQ 对带方括号
    主题的 SUBJECT 搜索匹配不到）或被拒绝时，自动再搜只 SINCE
    （不带 SUBJECT、不带 UNSEEN，已读未读都算），本地按主题前缀+
    发件人+Date 过滤；只 SINCE 也被拒绝时退回 UNSEEN 本地过滤。
    每种搜索的方法/状态/命中数记入 diagnostics 并打日志。
    """

    def attempt(label: str, criteria: list[str]) -> tuple[bool, list[str]]:
        typ, data = client.uid("search", None, *criteria)
        ok = str(typ).upper() == "OK"
        uids: list[str] = []
        if ok and data and data[0]:
            raw = data[0]
            text = raw.decode() if isinstance(raw, bytes) else str(raw)
            uids = text.split()
        diagnostics.append(
            {"method": label, "status": str(typ), "hits": len(uids)}
        )
        if ok:
            logger.info("IMAP 搜索 %s：命中 %d 封。", label, len(uids))
        else:
            logger.warning(
                "IMAP 搜索 %s 被服务器拒绝（%s），走兜底条件。", label, typ
            )
        return ok, uids

    if settings.subject_prefix:
        ok, uids = attempt(
            "SUBJECT+SINCE",
            ["SUBJECT", f'"{settings.subject_prefix}"', "SINCE", since],
        )
        if ok and uids:
            return uids, "SUBJECT+SINCE"
        if ok:
            logger.info(
                "IMAP SUBJECT+SINCE 返回 OK 但命中 0 封，"
                "自动改搜只 SINCE 本地过滤（主题方括号匹配兜底）。"
            )
    ok, uids = attempt("SINCE", ["SINCE", since])
    if ok:
        return uids, "SINCE"
    ok, uids = attempt("UNSEEN", ["UNSEEN"])
    if ok:
        return uids, "UNSEEN"
    raise RuntimeError("IMAP 搜索论坛邮件失败：SUBJECT/SINCE/UNSEEN 均被拒绝")


def fetch_matching_emails_sync(
    settings: Settings,
    factory: Callable | None = None,
    *,
    settled_message_ids: set[str] | None = None,
    now: datetime | None = None,
    search_diagnostics: list[dict[str, Any]] | None = None,
) -> list[ParsedEmail]:
    """搜索主题匹配且在年龄窗口内的邮件并拉取全文（已读未读都拉）。

    核心修复（v1.2.1）：不再只搜 UNSEEN——主人自己先读过邮件时插件
    照样能拉到推送，防重复靠 Message-ID + 附件文件名去重。
    搜索兜底链（_search_uids）：SUBJECT+SINCE 返回 OK 但 0 封或被
    拒绝时自动改搜只 SINCE 本地过滤（QQ 对带方括号主题的 SUBJECT
    搜索可能匹配不到）；SINCE 也被拒绝时退回 UNSEEN 本地过滤。
    宽搜索（SINCE/UNSEEN）先只拉邮件头按主题/发件人/Date 本地
    过滤，非论坛邮件不下载全文、不动它。已终局处理完的邮件
    （settled_message_ids）只查邮件头就跳过，不重复下载大附件。
    BODY.PEEK 不改变已读状态。search_diagnostics 若传入，会被填入
    每种搜索的方法/状态/命中数，供状态命令展示。
    """
    settled = settled_message_ids or set()
    diagnostics = search_diagnostics if search_diagnostics is not None else []
    moment = now or datetime.now(timezone.utc)
    client = _connect_imap(settings, factory)
    try:
        typ, _ = client.select(settings.imap_folder)
        _imap_ok(typ, f"选择文件夹 {settings.imap_folder}")
        since = imap_since_date(settings, moment)
        uids, method = _search_uids(client, settings, since, diagnostics)
        # 只拉最近的若干封，避免积压时一轮拉爆；旧的下一轮再处理。
        uids = uids[-MAX_EMAILS_PER_POLL:]
        broad = method in {"SINCE", "UNSEEN"}
        parsed_list: list[ParsedEmail] = []
        for uid in uids:
            if settled or broad:
                # 先只拉邮件头：已终局的跳过全文（附件可能好几 MB）；
                # 宽搜索时先本地过滤，非论坛邮件不下载全文、不动它。
                try:
                    htyp, hdata = client.uid(
                        "fetch",
                        uid,
                        "(BODY.PEEK[HEADER.FIELDS "
                        "(MESSAGE-ID FROM SUBJECT DATE)])",
                    )
                except Exception:  # noqa: BLE001 - 头拉取失败就走全文
                    htyp, hdata = "NO", []
                header_bytes = b""
                if str(htyp).upper() == "OK" and hdata:
                    for item in hdata:
                        if isinstance(item, tuple) and len(item) >= 2:
                            if isinstance(item[1], (bytes, bytearray)):
                                header_bytes = bytes(item[1])
                                break
                if header_bytes:
                    message_id = _extract_message_id(header_bytes)
                    if message_id and message_id in settled:
                        continue
                    if broad:
                        header_parsed = parse_email_bytes(
                            header_bytes, uid=uid
                        )
                        reason = email_filter_reason(
                            header_parsed, settings, moment
                        )
                        if reason in {
                            "subject_mismatch",
                            "sender_mismatch",
                        }:
                            continue  # 不是发给插件的邮件，不动它
                        if reason == "too_old":
                            # 交回无附件的存根，调用方终局标已读/settled，
                            # 不必为超龄邮件下载大附件。
                            parsed_list.append(header_parsed)
                            continue
            typ, msg_data = client.uid("fetch", uid, "(BODY.PEEK[])")
            if str(typ).upper() != "OK" or not msg_data:
                logger.warning("拉取邮件 UID=%s 失败：%s", uid, typ)
                continue
            raw_bytes = b""
            for item in msg_data:
                if isinstance(item, tuple) and len(item) >= 2:
                    if isinstance(item[1], (bytes, bytearray)):
                        raw_bytes = bytes(item[1])
                        break
            if not raw_bytes:
                logger.warning("邮件 UID=%s 内容为空，跳过。", uid)
                continue
            parsed_list.append(parse_email_bytes(raw_bytes, uid=uid))
        return parsed_list
    finally:
        try:
            client.logout()
        except Exception:  # noqa: BLE001
            pass


# 兼容旧名（v1.2.0 及以前只搜未读，v1.2.1 起已读未读都拉）。
fetch_unread_emails_sync = fetch_matching_emails_sync

def mark_emails_sync(
    settings: Settings,
    uids: list[str],
    *,
    mark_seen: bool,
    delete: bool,
    factory: Callable | None = None,
) -> None:
    """把指定 UID 的邮件标记已读 / 删除（阻塞 IO，放线程执行器）。"""
    uids = [u for u in dict.fromkeys(uids) if u]
    if not uids or (not mark_seen and not delete):
        return
    client = _connect_imap(settings, factory)
    try:
        typ, _ = client.select(settings.imap_folder)
        _imap_ok(typ, f"选择文件夹 {settings.imap_folder}")
        for uid in uids:
            if mark_seen or delete:
                typ, _ = client.uid("store", uid, "+FLAGS", r"(\Seen)")
                _imap_ok(typ, f"标记已读 UID={uid}")
            if delete:
                typ, _ = client.uid("store", uid, "+FLAGS", r"(\Deleted)")
                _imap_ok(typ, f"标记删除 UID={uid}")
        if delete:
            client.expunge()
    finally:
        try:
            client.logout()
        except Exception:  # noqa: BLE001
            pass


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


# ------------------------------------------------------------ email bodies
def merged_email_body(record: Any) -> str:
    """把同一批次多封邮件的正文按附件组号顺序拼成完整清单（去重）。"""
    if not isinstance(record, dict):
        return ""
    parts = record.get("parts")
    texts: list[str] = []
    if isinstance(parts, list) and parts:
        ordered = sorted(
            (p for p in parts if isinstance(p, dict)),
            key=lambda p: (int(p.get("index") or 0) or 999),
        )
        for part in ordered:
            text = _as_str(part.get("text"))
            if text and text not in texts:
                texts.append(text)
    elif _as_str(record.get("text")):
        texts.append(_as_str(record.get("text")))
    return "\n".join(texts)[:MAX_BODY_TOTAL_CHARS]


def record_email_body(
    state: StateStore,
    batch_key: str,
    index: int,
    text: str,
    message_id: str,
    now: datetime,
) -> None:
    """暂存一封邮件的正文到批次记录；同批多封按组号拼接、同文去重。"""
    text = (text or "").strip()
    if not text:
        return
    record = state.email_bodies.get(batch_key)
    if not isinstance(record, dict):
        record = {"parts": [], "first_seen_at": now.isoformat()}
        state.email_bodies[batch_key] = record
    parts = record.setdefault("parts", [])
    if not isinstance(parts, list):
        parts = []
        record["parts"] = parts
    if not parts and _as_str(record.get("text")):
        # 兼容 v1.2.0 只存 text 的旧记录。
        parts.append(
            {"index": 0, "text": _as_str(record.get("text")), "message_id": ""}
        )
    if any(
        isinstance(p, dict) and _as_str(p.get("text")) == text for p in parts
    ):
        record["text"] = merged_email_body(record)
        return
    parts.append(
        {
            "index": int(index or 0),
            "text": text[:MAX_BODY_TOTAL_CHARS],
            "message_id": message_id or "",
        }
    )
    record.setdefault("first_seen_at", now.isoformat())
    record["text"] = merged_email_body(record)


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
    """把邮件正文清洗成纯标题清单（防御旧格式）。

    每行删掉 URL 和「（回复114）」类计数括号（标题本身的其他括号
    保留），删掉形如「NGA 晴风村 · 2026-12-11 14:36 热门新帖 5 条」
    的重复标题行（同批多封合并时每封首行都可能有），去掉空行，
    保留原有编号与顺序。
    """
    titles: list[str] = []
    for raw_line in (body_text or "").splitlines():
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

    第一行如「🖼️ NGA 晴风村 · 12-11 14:36 热帖（共 5 张）」，
    缺张提示紧随其后，下面每行一个帖子标题；没有正文时只有标题行。
    """
    header = f"🖼️ {batch.label} 热帖"
    if batch.total > 1:
        header += f"（共 {batch.total} 张）"
    lines = [header]
    if batch.missing:
        lines.append(
            f"⚠️ 第 {'、'.join(str(i) for i in batch.missing)} 张"
            "还没到，先推已有的。"
        )
    lines.extend(clean_body_titles(body_text))
    return "\n".join(lines)


# --------------------------------------------------------------------- plugin
@register(
    PLUGIN_NAME,
    "hexbkyoma",
    "IMAP 轮询邮箱（或监听本地文件夹），把论坛热帖截图主动推送到绑定会话",
    PLUGIN_VERSION,
)
class ForumPosterPlugin(Star):
    """轮询邮箱附件 / 扫描监听目录新图，并主动推送到绑定会话。"""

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
        # 测试注入点：可替换为假 IMAP 工厂；生产环境为 None 用 imaplib。
        self._imap_factory: Callable | None = None
        self._poll_task: asyncio.Task[None] | None = None
        self._poll_lock = asyncio.Lock()
        self._closing = False

    # ------------------------------------------------------------- lifecycle
    async def initialize(self) -> None:
        self._closing = False
        if self._poll_task is None or self._poll_task.done():
            self._poll_task = asyncio.create_task(
                self._poll_loop(), name="forum_poster_poll"
            )
        settings = self._settings()
        if settings.is_email:
            logger.info(
                "论坛热帖推送插件已启动（邮件模式）：IMAP=%s:%d 文件夹=%s，"
                "轮询=%d 秒，前缀=%s，已绑定会话=%d。",
                settings.imap_host or "未配置",
                settings.imap_port,
                settings.imap_folder,
                settings.poll_interval_seconds,
                settings.prefix,
                len(self.state.bound_umos),
            )
            if not settings.configured:
                logger.warning(
                    "论坛热帖推送插件尚未配置 IMAP（imap_host / imap_username / "
                    "imap_password 授权码），请在 WebUI 插件配置中填写。"
                )
        else:
            logger.info(
                "论坛热帖推送插件已启动（文件夹模式）：监听目录=%s，扫描=%d 秒，"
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
        return Settings.from_config(self.config, data_dir=self._data_dir)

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
            yield event.plain_result("已解绑本会话，不再推送论坛热帖图。")
        else:
            yield event.plain_result("本会话还没有绑定过论坛推送。")

    @filter.command("论坛推送状态", alias={"forum_status"})
    async def status(self, event: AstrMessageEvent):
        """查看来源模式、绑定与上次轮询状态。"""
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
        if settings.is_email:
            email_pending = sum(
                1
                for r in self.state.email_seen.values()
                if isinstance(r, dict) and r.get("status") == "pending"
            )
            lines = [
                "🖼️ 论坛热帖推送状态（邮件模式）",
                f"邮箱：{settings.imap_username or '未配置'}"
                f"（{settings.imap_host or '未配置'}:{settings.imap_port}"
                f"{' SSL' if settings.imap_ssl else ''}，"
                f"文件夹 {settings.imap_folder}）",
                f"发件人过滤：{settings.sender_filter or '未设置（建议填写）'}，"
                f"主题前缀：{settings.subject_prefix}",
                f"下载目录：{settings.download_path}，"
                f"归档目录：{settings.archive_path}",
                f"轮询：每 {settings.poll_interval_seconds} 秒，"
                f"附件前缀 {settings.prefix}，"
                f"批次等待 {settings.batch_wait_minutes} 分钟",
                bound_line,
                pending_line + f"，未处理附件记录：{email_pending} 个",
                *self._push_status_lines(settings),
                f"上次轮询匹配邮件：{self.state.data.get('last_email_matched', self.state.data.get('last_email_unread', 0))} 封（已读未读都拉，去重防重推）",
                "上次搜索方式/命中数："
                + (
                    _as_str(self.state.data.get("last_search_summary"))
                    or format_search_diagnostics(
                        self.state.data.get("last_search_diagnostics") or []
                    )
                    or "尚未搜索"
                ),
                f"上次轮询：{self.state.data.get('last_poll_at') or '尚未轮询'}",
            ]
        else:
            lines = [
                "🖼️ 论坛热帖推送状态（文件夹模式）",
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
        """立即检查一次邮箱/监听目录（加「强制」可绕过安静时段与失败退避）。"""
        event.stop_event()
        text = (event.get_message_str() or "").strip()
        force = "强制" in text or "force" in text.lower()
        result = await self.poll_once(force=force)
        yield event.plain_result(result)

    # ---------------------------------------------------------------- polling
    async def _poll_loop(self) -> None:
        await asyncio.sleep(5)
        while not self._closing:
            settings = self._settings()
            try:
                if settings.enabled:
                    await self.poll_once()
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
        if settings.is_email:
            return await self._poll_email_locked(settings, force=force)
        if not settings.configured:
            return "watch_dir 还没配置，请先在 WebUI 插件配置中填写监听目录。"
        now = datetime.now(timezone.utc)
        try:
            files = scan_watch_dir(settings)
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
            count = self._build_baseline(files, now)
            self.state.data["baseline_done"] = True
            self.state.data["baseline_dir"] = baseline_dir
            self.state.data["last_pending"] = 0
            self.state.data["last_pending_batches"] = 0
            self.state.save()
            logger.info("论坛热帖推送基线已建立：已有 %d 张图不推送。", count)
            return (
                f"基线已建立：监听目录里已有的 {count} 张论坛图不会推送，"
                "之后的新图才会推。"
            )

        self._cleanup_pushed_files(files, settings)
        batches, pending, pending_batches = select_batches(
            files, self.state, settings, now
        )
        self.state.data["last_pending"] = pending
        self.state.data["last_pending_batches"] = pending_batches
        self.state.save()

        if pending == 0:
            return "没有新的论坛图。"
        if not self.state.bound_umos:
            return (
                f"有 {pending_batches} 批 / {pending} 张新图待推送，"
                "但还没有绑定会话，先发「绑定论坛推送」。"
            )
        quiet = parse_quiet_hours(settings.quiet_hours)
        if not force and in_quiet_hours(quiet, datetime.now()):
            return (
                f"有 {pending_batches} 批 / {pending} 张新图，"
                f"安静时段（{settings.quiet_hours}）内先攒着。"
            )
        if not batches:
            return f"有 {pending} 张新图，批次还没凑齐，等下一轮再推。"

        pushed_batches = 0
        pushed_images = 0
        failed_batches = 0
        for batch in batches:
            ok, count = await self._push_batch(batch, settings)
            if ok:
                pushed_batches += 1
                pushed_images += count
            else:
                failed_batches += 1
        if batches:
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
        remaining = max(0, pending - pushed_images)
        self.state.data["last_pending"] = remaining
        self.state.data["last_pending_batches"] = max(
            0, pending_batches - pushed_batches
        )
        self.state.save()
        if pushed_batches:
            return f"✅ 已推送 {pushed_batches} 批、共 {pushed_images} 张论坛图。"
        return "有新图但推送失败，详情看 AstrBot 日志，下一轮会自动重试。"

    # ------------------------------------------------------------ email mode
    async def _run_imap(self, func: Callable, *args: Any, **kwargs: Any) -> Any:
        """IMAP 是阻塞 IO，放线程执行器跑，不阻塞 AstrBot 事件循环。"""
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, lambda: func(*args, **kwargs))

    async def _mark_emails(
        self, settings: Settings, uids: list[str]
    ) -> None:
        """推送成功（或终局跳过）后标记已读 / 删除；失败只记日志。"""
        if not uids:
            return
        if not settings.mark_seen_after_push and not settings.delete_after_push:
            return
        try:
            await self._run_imap(
                mark_emails_sync,
                settings,
                uids,
                mark_seen=settings.mark_seen_after_push,
                delete=settings.delete_after_push,
                factory=self._imap_factory,
            )
        except Exception as exc:  # noqa: BLE001 - 标已读失败下轮靠去重兜底
            logger.warning("标记邮件已读/删除失败（UID=%s）：%s", uids, exc)
            self.state.data["last_error"] = f"标记邮件已读失败：{exc}"
            self.state.save()

    def _save_attachment(
        self,
        settings: Settings,
        parsed: ParsedEmail,
        attachment: EmailAttachment,
        now: datetime,
    ) -> LocalFile:
        """把附件落到下载目录，mtime 设为邮件 Date（年龄过滤一致）。"""
        download = settings.download_path
        download.mkdir(parents=True, exist_ok=True)
        target = download / attachment.filename
        if not (target.is_file() and target.stat().st_size == attachment.size):
            tmp = target.with_suffix(target.suffix + ".tmp")
            tmp.write_bytes(attachment.data)
            os.replace(tmp, target)
        mtime = (parsed.date or now).timestamp()
        os.utime(target, (mtime, mtime))
        local = LocalFile(
            path=target, name=attachment.filename, size=attachment.size, mtime=mtime
        )
        # 预登记 seen 记录并关联邮件，推送后据此标已读；保留已有状态。
        record = self.state.seen.get(local.key)
        if record is None:
            record = {
                "filename": local.name,
                "size": local.size,
                "mtime": local.mtime,
                "first_seen_at": now.isoformat(),
                "status": "pending",
                "attempts": 0,
            }
            self.state.seen[local.key] = record
        record["email_uid"] = parsed.uid
        record["message_id"] = parsed.dedup_id
        return local

    async def _poll_email_locked(
        self, settings: Settings, *, force: bool
    ) -> str:
        if not settings.configured:
            return (
                "IMAP 还没配置完整，请在 WebUI 插件配置中填写 imap_username"
                "（邮箱地址）和 imap_password（授权码，不是邮箱密码）；"
                "QQ 邮箱默认 imap.qq.com:993 SSL。"
            )
        now = datetime.now(timezone.utc)
        search_diagnostics: list[dict[str, Any]] = []
        try:
            emails = await self._run_imap(
                fetch_matching_emails_sync,
                settings,
                factory=self._imap_factory,
                settled_message_ids=self._settled_message_ids(),
                now=now,
                search_diagnostics=search_diagnostics,
            )
        except Exception as exc:  # noqa: BLE001 - 登录/连接失败不崩插件
            self.state.data["last_poll_at"] = now.isoformat()
            self.state.data["last_error"] = f"IMAP 拉取失败：{exc}"
            if search_diagnostics:
                self.state.data["last_search_diagnostics"] = (
                    search_diagnostics
                )
                self.state.data["last_search_summary"] = (
                    format_search_diagnostics(search_diagnostics)
                )
            self.state.save()
            logger.warning("论坛热帖推送 IMAP 拉取失败：%s", exc)
            return f"❌ IMAP 拉取失败：{exc}（详情看「论坛推送状态」与日志）"

        self.state.data["last_poll_at"] = now.isoformat()
        self.state.data["last_error"] = ""
        self.state.data["last_email_unread"] = len(emails)
        self.state.data["last_email_matched"] = len(emails)
        self.state.data["last_search_diagnostics"] = search_diagnostics
        self.state.data["last_search_summary"] = format_search_diagnostics(
            search_diagnostics
        )

        terminal_uids: list[str] = []  # 终局跳过/已处理完，可标已读
        downloaded = 0
        for parsed in emails:
            reason = email_filter_reason(parsed, settings, now)
            if reason in {"subject_mismatch", "sender_mismatch"}:
                continue  # 不是发给插件的邮件，不动它
            if reason == "too_old":
                logger.info(
                    "跳过超龄论坛邮件（%s，%s），不推送。", parsed.subject, parsed.date
                )
                for att in parsed.attachments:
                    key = f"{parsed.dedup_id}|{att.filename}"
                    self.state.email_seen[key] = {
                        "filename": att.filename,
                        "message_id": parsed.dedup_id,
                        "uid": parsed.uid,
                        "first_seen_at": now.isoformat(),
                        "status": "skipped",
                        "skip_reason": "too_old",
                    }
                terminal_uids.append(parsed.uid)
                self._mark_email_settled(parsed.dedup_id, now)
                continue

            valid = 0
            settled = 0  # 已推送/已跳过的附件数
            for att in parsed.attachments:
                skip = attachment_skip_reason(att, settings)
                key = f"{parsed.dedup_id}|{att.filename}"
                if skip is not None:
                    logger.info(
                        "跳过邮件附件 %s（%s，%d 字节）。",
                        att.filename,
                        skip,
                        att.size,
                    )
                    self.state.email_seen[key] = {
                        "filename": att.filename,
                        "message_id": parsed.dedup_id,
                        "uid": parsed.uid,
                        "first_seen_at": now.isoformat(),
                        "status": "skipped",
                        "skip_reason": skip,
                    }
                    settled += 1
                    continue
                valid += 1
                record = self.state.email_seen.get(key)
                if isinstance(record, dict) and record.get("status") in {
                    "pushed",
                    "skipped",
                }:
                    settled += 1
                    continue  # Message-ID+文件名去重，不重复下载/推送
                try:
                    self._save_attachment(settings, parsed, att, now)
                except OSError as exc:
                    logger.warning("保存邮件附件 %s 失败：%s", att.filename, exc)
                    self.state.data["last_error"] = f"保存附件失败：{exc}"
                    continue
                downloaded += 1
                if not isinstance(record, dict):
                    self.state.email_seen[key] = {
                        "filename": att.filename,
                        "message_id": parsed.dedup_id,
                        "uid": parsed.uid,
                        "first_seen_at": now.isoformat(),
                        "status": "pending",
                        "attempts": 0,
                    }
                # 正文按批次暂存：同批多封邮件按组号拼接、去重，
                # 推送时先发完整清单文字（标题+链接）。
                if parsed.body:
                    parsed_name = parse_filename(att.filename, settings.prefix)
                    batch_key = (
                        parsed_name.batch_key
                        if parsed_name is not None
                        else f"single_{att.filename}"
                    )
                    record_email_body(
                        self.state,
                        batch_key,
                        parsed_name.index if parsed_name is not None else 1,
                        parsed.body,
                        parsed.dedup_id,
                        now,
                    )
            if valid == 0 or settled == len(parsed.attachments):
                # 没有可推附件，或全部已处理完：终局，记 settled 后
                # 下轮只查邮件头跳过，并标已读免得反复拉。
                terminal_uids.append(parsed.uid)
                self._mark_email_settled(parsed.dedup_id, now)
        self.state.save()
        await self._mark_emails(settings, terminal_uids)

        # 已下载附件按文件夹模式同一套批次逻辑凑齐/等待/推送。
        try:
            settings.download_path.mkdir(parents=True, exist_ok=True)
            files = scan_image_dir(settings, settings.download_path)
        except OSError as exc:
            self.state.data["last_error"] = str(exc)
            self.state.save()
            return f"❌ 扫描附件下载目录失败：{exc}"
        self._cleanup_pushed_files(files, settings)
        batches, pending, pending_batches = select_batches(
            files, self.state, settings, now
        )
        self.state.data["last_pending"] = pending
        self.state.data["last_pending_batches"] = pending_batches
        self.state.save()

        if pending == 0:
            return "邮箱里没有新的论坛图。"
        if not self.state.bound_umos:
            return (
                f"邮箱里有 {pending_batches} 批 / {pending} 张新图待推送，"
                "但还没有绑定会话，先发「绑定论坛推送」。邮件暂不标已读。"
            )
        quiet = parse_quiet_hours(settings.quiet_hours)
        if not force and in_quiet_hours(quiet, datetime.now()):
            return (
                f"邮箱里有 {pending_batches} 批 / {pending} 张新图，"
                f"安静时段（{settings.quiet_hours}）内先攒着，邮件暂不标已读。"
            )
        if not batches:
            return f"邮箱里有 {pending} 张新图，批次还没凑齐，等下一轮再推。"

        pushed_batches = 0
        pushed_images = 0
        failed_batches = 0
        deferred = 0
        for batch in batches:
            if not force and self._batch_in_backoff(batch, now):
                deferred += 1
                continue
            body = merged_email_body(self.state.email_bodies.get(batch.key))
            ok, count = await self._push_batch(batch, settings, body_text=body)
            if ok:
                pushed_batches += 1
                pushed_images += count
                self.state.email_bodies.pop(batch.key, None)
                await self._after_email_batch_pushed(settings, batch, now)
            else:
                failed_batches += 1
                self._record_email_push_failure(batch, settings, now)
        if pushed_batches or failed_batches:
            self._record_push_result(
                ok=failed_batches == 0,
                label="本轮巡查",
                batches=pushed_batches,
                images=pushed_images,
                error=(
                    f"{failed_batches} 批推送失败，邮件未标已读，退避重试"
                    if failed_batches
                    else ""
                ),
            )
        self.state.data["last_pending"] = max(0, pending - pushed_images)
        self.state.data["last_pending_batches"] = max(
            0, pending_batches - pushed_batches
        )
        self.state.save()
        if pushed_batches:
            return f"✅ 已推送 {pushed_batches} 批、共 {pushed_images} 张论坛图。"
        if deferred and deferred == len(batches):
            return "有新图但上次推送失败、还在退避等待中，稍后自动重试（「立即检查论坛图 强制」可立即重试）。"
        return "有新图但推送失败，邮件未标已读，退避后下一轮自动重试。"

    def _settled_message_ids(self) -> set[str]:
        """已终局处理完的邮件 Message-ID 集合（拉取时跳过全文）。"""
        settled = set(self.state.data.get("email_settled_ids") or {})
        by_message: dict[str, list[str]] = {}
        for record in self.state.email_seen.values():
            if not isinstance(record, dict):
                continue
            message_id = _as_str(record.get("message_id"))
            if message_id:
                by_message.setdefault(message_id, []).append(
                    _as_str(record.get("status"))
                )
        for message_id, statuses in by_message.items():
            if statuses and all(
                status in {"pushed", "skipped"} for status in statuses
            ):
                settled.add(message_id)
        return settled

    def _mark_email_settled(self, message_id: str, now: datetime) -> None:
        if not message_id:
            return
        store = self.state.data.setdefault("email_settled_ids", {})
        if message_id not in store:
            store[message_id] = {"first_seen_at": now.isoformat()}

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
        lines = [
            f"待推送：{self.state.data.get('last_pending_batches', 0)} 批 / "
            f"{self.state.data.get('last_pending', 0)} 张"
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

    def _record_email_push_failure(
        self, batch: Batch, settings: Settings, now: datetime
    ) -> None:
        """推送失败：不标已读，记失败次数并指数退避，避免死循环刷屏。"""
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
            for email_record in self.state.email_seen.values():
                if (
                    isinstance(email_record, dict)
                    and email_record.get("filename") == local.name
                    and email_record.get("status") == "pending"
                ):
                    email_record["attempts"] = (
                        int(email_record.get("attempts") or 0) + 1
                    )
        self.state.data["last_error"] = f"推送失败：{batch.label}，退避后重试"
        self.state.save()
        logger.warning("论坛图批次 %s 推送失败，邮件不标已读，退避后重试。", batch.label)

    async def _after_email_batch_pushed(
        self, settings: Settings, batch: Batch, now: datetime
    ) -> None:
        """批次推送成功后更新邮件去重记录；一封邮件附件全推完才标已读。"""
        pushed_uids: set[str] = set()
        for local in batch.items.values():
            record = self.state.seen.get(local.key) or {}
            message_id = _as_str(record.get("message_id"))
            uid = _as_str(record.get("email_uid"))
            if message_id:
                key = f"{message_id}|{local.name}"
                email_record = self.state.email_seen.get(key)
                if isinstance(email_record, dict):
                    email_record["status"] = "pushed"
                    email_record["pushed_at"] = now.isoformat()
            if uid:
                pushed_uids.add(uid)
        # 同一封邮件还有未推附件（如分属不同批次还没凑齐）时先不标。
        ready_uids: list[str] = []
        for uid in pushed_uids:
            still_pending = any(
                isinstance(r, dict)
                and r.get("uid") == uid
                and r.get("status") == "pending"
                for r in self.state.email_seen.values()
            )
            if not still_pending:
                ready_uids.append(uid)
                for record in self.state.email_seen.values():
                    if (
                        isinstance(record, dict)
                        and record.get("uid") == uid
                        and record.get("message_id")
                    ):
                        self._mark_email_settled(
                            _as_str(record.get("message_id")), now
                        )
        self.state.save()
        await self._mark_emails(settings, ready_uids)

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
                self._move_to_archive(local, settings)

    # ---------------------------------------------------------------- pushing
    def _archive_target(self, local: LocalFile, settings: Settings) -> Path:
        parsed = parse_filename(local.name, settings.prefix)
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

    async def _push_batch(
        self, batch: Batch, settings: Settings, body_text: str = ""
    ) -> tuple[bool, int]:
        """归档一批图并逐条推送到所有绑定会话；全部成功后移走原文件。

        发送顺序（v1.2.2）：批次标题与标题清单合并成一条文字消息
        （只列标题，旧正文里的链接/计数会被清洗；过长按行拆多条）→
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
        for umo in list(self.state.bound_umos):
            if umo in already_sent:
                continue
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
            # 2) 每张图/每段单独一条顺序发送，逐段记录送达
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
                    return False, 0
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
                    return False, 0
                delivered[umo] = sorted(done_parts | {part.key})
                self.state.save()
                logger.info(
                    "已发送论坛图 %s（段 %d/%d）-> %s",
                    part.path.name,
                    part.segment,
                    part.segment_total,
                    umo,
                )
            mark_recorded("pushed_umos", umo)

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

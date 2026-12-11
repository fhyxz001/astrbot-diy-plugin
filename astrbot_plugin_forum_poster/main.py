"""AstrBot 论坛热帖截图推送插件（本地文件夹监听版）。

链路：外部巡查任务把拼好的论坛帖子截图按约定命名，经 WebDAV（frp 映射）
上传到 NAS 的共享文件夹；本插件定时扫描 NAS 本地同一文件夹，发现新图后
归档并通过 AstrBot 主动消息推送到已绑定的会话，推送成功后把原文件
移入归档目录。

约定文件名（上传方遵守）：
    forum_<来源>_<YYYYMMDD>_<HHMM>_<序号>of<总组数>.jpg
    例如 forum_nga_20261211_1351_01of02.jpg、forum_xhh_20261211_1351_01of01.jpg

- 来源 nga = NGA 晴风村，xhh = 小黑盒情投一盒，其他来源原样显示；
- 同一批次（来源 + 日期 + 时间相同）的图凑齐总组数后一起推送，
  超过 batch_wait_minutes 还没凑齐就先推已有的，并注明缺组；
- 不符合命名约定的图只要带配置的前缀，也会作为单图批次推送；
- 上传方应先传 ``.tmp-<文件名>`` 再改名为正式名，插件忽略 ``.tmp-``
  开头和隐藏文件，避免读到传一半的文件。

防重复与防旧图：
- 首次成功扫描只建立基线，文件夹里已有的图只登记、不推送、不移动；
- 文件以「文件名 + 大小 + 修改时间」标识，已推送记录持久化在插件
  数据目录的 state.json，重启不重推；
- 修改时间超过 max_age_hours 的图永不推送。

推送目标：在目标会话里发送「绑定论坛推送」，插件记下该会话的
unified_msg_origin，之后用 context.send_message 主动推送。
未绑定会话时新图只攒在监听目录里，不推送也不移动。
个别平台不支持主动消息，绑定后请先用一张测试图验证。
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.star import Context, Star, register

try:
    from astrbot.core.utils.astrbot_path import get_astrbot_plugin_data_path
except Exception:  # pragma: no cover - 兼容测试或旧版 AstrBot

    def get_astrbot_plugin_data_path() -> str:
        return str(Path.cwd() / "data" / "plugin_data")


PLUGIN_NAME = "astrbot_plugin_forum_poster"
PLUGIN_VERSION = "1.1.0"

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
    watch_dir: str = ""
    archive_dir: str = ""
    poll_interval_seconds: int = 60
    prefix: str = "forum_"
    batch_wait_minutes: int = 10
    max_age_hours: int = 72
    quiet_hours: str = ""

    @classmethod
    def from_config(cls, config: Any) -> "Settings":
        data: dict[str, Any] = config if isinstance(config, dict) else {}
        # prefix 是新配置名，兼容旧版 filename_prefix。
        prefix = _as_str(data.get("prefix")) or _as_str(data.get("filename_prefix"))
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
        )

    @property
    def configured(self) -> bool:
        return bool(self.watch_dir)

    @property
    def watch_path(self) -> Path:
        return Path(self.watch_dir).expanduser()

    @property
    def archive_path(self) -> Path:
        """归档目录：留空时用监听目录下的 archive 子目录。"""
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
        seen = self.data.get("seen") or {}
        for key in list(seen):
            first_seen = parse_iso_time((seen[key] or {}).get("first_seen_at"))
            if first_seen is not None and first_seen < cutoff:
                del seen[key]

    @property
    def seen(self) -> dict[str, Any]:
        return self.data["seen"]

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
    watch = settings.watch_path
    if not watch.is_dir():
        raise FileNotFoundError(f"监听目录不存在或不是文件夹：{watch}")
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


# --------------------------------------------------------------------- plugin
@register(
    PLUGIN_NAME,
    "hexbkyoma",
    "监听 NAS 本地文件夹，把论坛热帖截图主动推送到绑定会话",
    PLUGIN_VERSION,
)
class ForumPosterPlugin(Star):
    """扫描监听目录新图（forum_ 前缀）并主动推送到绑定会话。"""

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
        logger.info(
            "论坛热帖推送插件已启动：监听目录=%s，扫描=%d 秒，前缀=%s，"
            "已绑定会话=%d，基线=%s。",
            settings.watch_dir or "未配置",
            settings.poll_interval_seconds,
            settings.prefix,
            len(self.state.bound_umos),
            "已建立" if self.state.data.get("baseline_done") else "未建立",
        )
        if not settings.configured:
            logger.warning(
                "论坛热帖推送插件尚未配置 watch_dir，请在 WebUI 插件配置中填写"
                "NAS 上 WebDAV 共享文件夹的实际路径。"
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
        return Settings.from_config(self.config)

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
        """查看监听目录、绑定与上次扫描状态。"""
        event.stop_event()
        settings = self._settings()
        seen = self.state.seen
        pushed = sum(1 for r in seen.values() if r.get("status") == "pushed")
        lines = [
            "🖼️ 论坛热帖推送状态",
            f"监听目录：{settings.watch_dir or '未配置'}",
            f"归档目录：{settings.archive_path if settings.configured else '未配置'}",
            f"扫描：每 {settings.poll_interval_seconds} 秒，"
            f"前缀 {settings.prefix}，"
            f"批次等待 {settings.batch_wait_minutes} 分钟",
            f"绑定会话：{len(self.state.bound_umos)} 个"
            + (
                "（本会话已绑定）"
                if event.unified_msg_origin in self.state.bound_umos
                else ""
            ),
            f"基线：{'已建立' if self.state.data.get('baseline_done') else '未建立（首次扫描后建立）'}",
            f"已推送：{pushed} 张，"
            f"待推送：{self.state.data.get('last_pending_batches', 0)} 批 / "
            f"{self.state.data.get('last_pending', 0)} 张",
            f"上次扫描：{self.state.data.get('last_poll_at') or '尚未扫描'}",
        ]
        if self.state.data.get("last_error"):
            lines.append(f"上次错误：{self.state.data['last_error']}")
        if settings.quiet_hours:
            lines.append(f"安静时段：{settings.quiet_hours}")
        yield event.plain_result("\n".join(lines))

    @filter.command("立即检查论坛图", alias={"forum_check"})
    async def check_now(self, event: AstrMessageEvent):
        """立即扫描一次监听目录（加「强制」可绕过安静时段）。"""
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
        for batch in batches:
            ok, count = await self._push_batch(batch, settings)
            if ok:
                pushed_batches += 1
                pushed_images += count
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
        self, batch: Batch, settings: Settings
    ) -> tuple[bool, int]:
        """归档一批图并推送到所有绑定会话；全部成功后移走原文件。"""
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
                self.state.save()
                return False, 0

        header = f"🖼️ {batch.label} 热帖"
        if batch.total > 1:
            header += f"（共 {batch.total} 组）"
        if batch.missing:
            header += (
                f"\n⚠️ 第 {'、'.join(str(i) for i in batch.missing)} 组"
                "还没到，先推已有的。"
            )
        chain = MessageChain().message(header)
        for index in sorted(paths):
            chain = chain.file_image(str(paths[index]))

        # 多会话时逐个记录已送达的会话，中途失败重试不会重复推给已收到的。
        already_sent: set[str] | None = None
        for local in batch.items.values():
            record = self.state.seen.get(local.key, {})
            sent_umos = set(record.get("pushed_umos") or [])
            already_sent = (
                sent_umos if already_sent is None else already_sent & sent_umos
            )
        for umo in list(self.state.bound_umos):
            if already_sent and umo in already_sent:
                continue
            try:
                sent = await self.context.send_message(umo, chain)
            except Exception:  # noqa: BLE001 - 推送失败下一轮重试
                logger.exception("向 %s 推送论坛图失败：%s", umo, batch.label)
                self.state.save()
                return False, 0
            if sent is False:
                logger.warning(
                    "未找到会话 %s 对应的平台实例，论坛图未推送：%s。"
                    "请检查绑定会话是否还有效。",
                    umo,
                    batch.label,
                )
                self.state.save()
                return False, 0
            for local in batch.items.values():
                record = self.state.seen.get(local.key)
                if record is not None:
                    pushed_umos = record.setdefault("pushed_umos", [])
                    if umo not in pushed_umos:
                        pushed_umos.append(umo)
            self.state.save()

        now = datetime.now(timezone.utc).isoformat()
        for local in batch.items.values():
            record = self.state.seen.get(local.key)
            if record is not None:
                record["status"] = "pushed"
                record["pushed_at"] = now
        self.state.save()
        # 全部绑定会话都推送成功后，把原文件移入归档覆盖副本。
        for local in batch.items.values():
            self._move_to_archive(local, settings)
        logger.info(
            "已推送论坛图：%s，%d 张到 %d 个会话。",
            batch.label,
            len(paths),
            len(self.state.bound_umos),
        )
        return True, len(paths)

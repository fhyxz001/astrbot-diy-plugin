"""AstrBot 论坛热帖截图推送插件。

链路：外部巡查任务把拼好的论坛帖子截图按约定命名上传到自建 RangPic
（咸鱼图床），本插件定时轮询图床的图片列表接口，发现新图后下载归档到
NAS 本地，再通过 AstrBot 主动消息推送到已绑定的会话。

约定文件名（上传方遵守）：
    forum_<来源>_<YYYYMMDD>_<HHMM>_<序号>of<总组数>.jpg
    例如 forum_nga_20261211_1351_01of02.jpg、forum_xhh_20261211_1351_01of01.jpg

- 来源 nga = NGA 晴风村，xhh = 小黑盒情投一盒，其他来源原样显示；
- 同一批次（来源 + 日期 + 时间相同）的图凑齐总组数后一起推送，
  超过 batch_wait_minutes 还没凑齐就先推已有的，并注明缺组；
- 不符合命名约定的图只要带配置的前缀，也会作为单图批次推送。

图床接口（与 astrbot-rank-poster 的 image_host.py 一致）：
- 登录：POST /api/auth/login，JSON {username, password}，会话 Cookie；
- 列表：GET /api/my/images?page=1&limit=50，返回 items 数组，
  每项含 id / filename / created_at / expires_at / links.direct / sha256。

防重复与防旧图：
- 首次成功轮询只建立基线，不推送图床里已有的图；
- 已推送图片 id 持久化在插件数据目录的 state.json，重启不重推；
- 已过 expires_at 或创建时间超过 max_age_hours 的图永不推送
  （图床过期后记录可能仍留在列表里，必须自己过滤）。

推送目标：在目标会话里发送「绑定论坛推送」，插件记下该会话的
unified_msg_origin，之后用 context.send_message 主动推送。
个别平台不支持主动消息，绑定后请先用一张测试图验证。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit, urlunsplit

import aiohttp

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.star import Context, Star, register

try:
    from astrbot.core.utils.astrbot_path import get_astrbot_plugin_data_path
except Exception:  # pragma: no cover - 兼容测试或旧版 AstrBot

    def get_astrbot_plugin_data_path() -> str:
        return str(Path.cwd() / "data" / "plugin_data")


PLUGIN_NAME = "astrbot_plugin_forum_poster"
PLUGIN_VERSION = "1.0.0"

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

STATE_RETENTION_DAYS = 14
MAX_DOWNLOAD_ATTEMPTS = 5
MAX_LIST_PAGES = 5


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


def normalize_base_url(raw: str) -> str:
    """补全协议并去掉末尾斜杠，``1.2.3.4:17777`` -> ``http://1.2.3.4:17777``。"""
    text = (raw or "").strip()
    if not text:
        return ""
    if not text.startswith(("http://", "https://")):
        text = "http://" + text
    try:
        parts = urlsplit(text)
    except ValueError:
        return ""
    if not parts.netloc:
        return ""
    return urlunsplit(
        (parts.scheme, parts.netloc, parts.path.rstrip("/"), "", "")
    ).rstrip("/")


def parse_iso_time(raw: Any) -> datetime | None:
    """解析图床返回的 ISO 时间（带 Z），统一转成 aware UTC。"""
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
        index=index,
        total=total,
    )


# ------------------------------------------------------------------ settings
@dataclass(frozen=True)
class Settings:
    enabled: bool = True
    image_host_url: str = ""
    username: str = ""
    password: str = ""
    filename_prefix: str = "forum_"
    poll_interval_minutes: int = 5
    batch_wait_minutes: int = 10
    max_age_hours: int = 72
    list_limit: int = 50
    archive_enabled: bool = True
    archive_dir: str = ""
    quiet_hours: str = ""
    request_timeout: int = 30

    @classmethod
    def from_config(cls, config: Any) -> "Settings":
        data: dict[str, Any] = config if isinstance(config, dict) else {}
        return cls(
            enabled=_as_bool(data.get("enabled"), True),
            image_host_url=normalize_base_url(_as_str(data.get("image_host_url"))),
            username=_as_str(data.get("image_host_username")),
            password=_as_str(data.get("image_host_password")),
            filename_prefix=_as_str(data.get("filename_prefix"), "forum_") or "forum_",
            poll_interval_minutes=_as_int(data.get("poll_interval_minutes"), 5, 1, 180),
            batch_wait_minutes=_as_int(data.get("batch_wait_minutes"), 10, 0, 180),
            max_age_hours=_as_int(data.get("max_age_hours"), 72, 1, 720),
            list_limit=_as_int(data.get("list_limit"), 50, 10, 200),
            archive_enabled=_as_bool(data.get("archive_enabled"), True),
            archive_dir=_as_str(data.get("archive_dir")),
            quiet_hours=_as_str(data.get("quiet_hours")),
            request_timeout=_as_int(data.get("request_timeout"), 30, 5, 300),
        )

    @property
    def configured(self) -> bool:
        return bool(self.image_host_url and self.username and self.password)

    @property
    def signature(self) -> tuple[str, str, str]:
        return (self.image_host_url, self.username, self.password)


# --------------------------------------------------------------------- state
class StateStore:
    """state.json 持久化：绑定会话、已见图片、基线与上次轮询结果。"""

    def __init__(self, path: Path):
        self.path = path
        self.data: dict[str, Any] = {
            "version": 1,
            "baseline_done": False,
            "bound_umos": [],
            "seen": {},
            "last_poll_at": "",
            "last_error": "",
            "last_pending": 0,
        }
        self.load()

    def load(self) -> None:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if isinstance(raw, dict):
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
        cutoff = datetime.now(timezone.utc) - timedelta(days=STATE_RETENTION_DAYS)
        seen = self.data.get("seen") or {}
        for image_id in list(seen):
            first_seen = parse_iso_time((seen[image_id] or {}).get("first_seen_at"))
            if first_seen is not None and first_seen < cutoff:
                del seen[image_id]

    @property
    def seen(self) -> dict[str, Any]:
        return self.data["seen"]

    @property
    def bound_umos(self) -> list[str]:
        return self.data["bound_umos"]


# -------------------------------------------------------------------- client
class ImageHostError(Exception):
    """图床请求失败，message 可直接展示。"""


class RangPicClient:
    """RangPic 登录 + 图片列表 + 下载，逻辑与 rank-poster 的上传端对齐。"""

    def __init__(self, session: aiohttp.ClientSession, settings: Settings):
        self.session = session
        self.settings = settings
        self._logged_in = False

    async def _login(self) -> None:
        settings = self.settings
        try:
            async with self.session.post(
                f"{settings.image_host_url}/api/auth/login",
                json={"username": settings.username, "password": settings.password},
                timeout=aiohttp.ClientTimeout(total=settings.request_timeout),
            ) as response:
                body = (await response.text()).strip()
                status = response.status
        except Exception as exc:  # noqa: BLE001 - 统一转成可展示错误
            raise ImageHostError(f"连接图床失败：{exc}") from exc
        if status != 200:
            raise ImageHostError(f"图床登录失败（HTTP {status}）：{body[:180]}")
        self._logged_in = True

    async def _get_json(self, url: str) -> dict[str, Any]:
        """带会话 GET JSON；401 时重新登录重试一次。"""
        for attempt in range(2):
            if not self._logged_in:
                await self._login()
            try:
                async with self.session.get(
                    url,
                    timeout=aiohttp.ClientTimeout(
                        total=self.settings.request_timeout
                    ),
                ) as response:
                    status = response.status
                    body = (await response.text()).strip()
            except Exception as exc:  # noqa: BLE001
                raise ImageHostError(f"连接图床失败：{exc}") from exc
            if status == 401 and attempt == 0:
                self._logged_in = False
                continue
            if status != 200:
                raise ImageHostError(f"图床返回 HTTP {status}：{body[:180]}")
            try:
                data = json.loads(body)
            except ValueError as exc:
                raise ImageHostError(f"图床返回格式无法解析：{body[:180]}") from exc
            if not isinstance(data, dict):
                raise ImageHostError("图床返回格式异常：顶层不是对象")
            return data
        raise ImageHostError("图床登录会话失效")  # pragma: no cover

    async def list_images(self) -> list[dict[str, Any]]:
        """拉取图片列表（创建时间倒序），必要时翻页。"""
        settings = self.settings
        items: list[dict[str, Any]] = []
        page = 1
        while page <= MAX_LIST_PAGES:
            url = (
                f"{settings.image_host_url}/api/my/images"
                f"?page={page}&limit={settings.list_limit}"
            )
            data = await self._get_json(url)
            batch = data.get("items")
            if not isinstance(batch, list):
                raise ImageHostError("图床列表响应缺少 items 数组")
            items.extend(item for item in batch if isinstance(item, dict))
            total = data.get("total")
            if (
                not batch
                or not isinstance(total, int)
                or len(items) >= total
                or len(batch) < settings.list_limit
            ):
                break
            page += 1
        return items

    async def download(self, url: str) -> bytes:
        if not self._logged_in:
            await self._login()
        try:
            async with self.session.get(
                url,
                timeout=aiohttp.ClientTimeout(total=self.settings.request_timeout),
            ) as response:
                if response.status != 200:
                    raise ImageHostError(f"下载图片失败（HTTP {response.status}）")
                return await response.read()
        except ImageHostError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise ImageHostError(f"下载图片失败：{exc}") from exc


# -------------------------------------------------------------------- batches
@dataclass
class Batch:
    key: str
    label: str
    total: int
    items: dict[int, dict[str, Any]] = field(default_factory=dict)
    pushed_indices: set[int] = field(default_factory=set)
    oldest_first_seen: datetime | None = None

    @property
    def missing(self) -> list[int]:
        have = set(self.items) | self.pushed_indices
        return [i for i in range(1, self.total + 1) if i not in have]

    @property
    def complete(self) -> bool:
        return not self.missing


def _item_filename(item: dict[str, Any]) -> str:
    return _as_str(item.get("filename")) or _as_str(item.get("original_name"))


def _item_direct_url(item: dict[str, Any], base_url: str) -> str:
    links = item.get("links") if isinstance(item.get("links"), dict) else {}
    direct = _as_str(links.get("direct")) or _as_str(item.get("url"))
    if not direct:
        return ""
    if direct.startswith(("http://", "https://")):
        return direct
    return urljoin(base_url + "/", direct.lstrip("/"))


def select_batches(
    items: list[dict[str, Any]],
    state: StateStore,
    settings: Settings,
    now: datetime,
) -> tuple[list[Batch], int]:
    """从列表里挑出待推送批次；顺带更新 state 的已见记录。

    返回 (可推送批次, 待推送图片数)。未凑齐且未超等待时间的批次不返回，
    但计入待推送数。调用方负责在处理完后 state.save()。
    """
    prefix = settings.filename_prefix.lower()
    max_age = timedelta(hours=settings.max_age_hours)
    batches: dict[str, Batch] = {}
    pending_images = 0

    for item in items:
        filename = _item_filename(item)
        image_id = _as_str(item.get("id"))
        if not image_id or not filename.lower().startswith(prefix):
            continue
        created_at = parse_iso_time(item.get("created_at"))
        expires_at = parse_iso_time(item.get("expires_at"))
        record = state.seen.get(image_id)
        if record is None:
            record = {
                "filename": filename,
                "first_seen_at": now.isoformat(),
                "status": "pending",
                "attempts": 0,
            }
            state.seen[image_id] = record
        status = record.get("status")
        if status in {"baseline", "failed", "skipped"}:
            continue
        if expires_at is not None and expires_at <= now:
            if status != "pushed":
                record["status"] = "skipped"
                record["skip_reason"] = "expired"
            continue
        if created_at is not None and now - created_at > max_age:
            if status != "pushed":
                record["status"] = "skipped"
                record["skip_reason"] = "too_old"
            continue

        parsed = parse_filename(filename, settings.filename_prefix)
        if parsed is None:
            key, label, index, total = f"single_{image_id}", "论坛热帖", 1, 1
        else:
            key, label = parsed.batch_key, parsed.batch_label
            index, total = parsed.index, parsed.total
        batch = batches.setdefault(key, Batch(key=key, label=label, total=total))
        batch.total = max(batch.total, total)
        first_seen = parse_iso_time(record.get("first_seen_at")) or now
        if batch.oldest_first_seen is None or first_seen < batch.oldest_first_seen:
            batch.oldest_first_seen = first_seen
        if status == "pushed":
            batch.pushed_indices.add(index)
        else:
            batch.items[index] = item
            pending_images += 1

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
    return ready, pending_images


# --------------------------------------------------------------------- plugin
@register(
    PLUGIN_NAME,
    "hexbkyoma",
    "轮询 RangPic 图床，把论坛热帖截图主动推送到绑定会话",
    PLUGIN_VERSION,
)
class ForumPosterPlugin(Star):
    """轮询图床新图（forum_ 前缀）并主动推送到绑定会话。"""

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
        self._session: aiohttp.ClientSession | None = None
        self._client: RangPicClient | None = None
        self._client_signature: tuple[str, str, str] | None = None
        self._client_override: Any = None  # 测试注入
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
            "论坛热帖推送插件已启动：图床=%s，轮询=%d 分钟，前缀=%s，"
            "已绑定会话=%d，基线=%s。",
            settings.image_host_url or "未配置",
            settings.poll_interval_minutes,
            settings.filename_prefix,
            len(self.state.bound_umos),
            "已建立" if self.state.data.get("baseline_done") else "未建立",
        )
        if not settings.configured:
            logger.warning(
                "论坛热帖推送插件尚未配置图床地址/账号/密码，"
                "请在 WebUI 插件配置中填写。"
            )

    async def terminate(self) -> None:
        self._closing = True
        if self._poll_task is not None and not self._poll_task.done():
            self._poll_task.cancel()
            await asyncio.gather(self._poll_task, return_exceptions=True)
        self._poll_task = None
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None
        self._client = None
        logger.info("论坛热帖推送插件已停止。")

    # ---------------------------------------------------------------- config
    def _settings(self) -> Settings:
        # 每次读取都重新解析，WebUI 改配置后无需重载插件。
        return Settings.from_config(self.config)

    def _get_client(self, settings: Settings) -> Any:
        if self._client_override is not None:
            return self._client_override
        if self._client is None or self._client_signature != settings.signature:
            if self._session is None or self._session.closed:
                self._session = aiohttp.ClientSession(
                    headers={"User-Agent": f"AstrBot-ForumPoster/{PLUGIN_VERSION}"},
                    cookie_jar=aiohttp.CookieJar(unsafe=True),
                    # 图床是直连地址，不走系统代理，避免被代理拦截。
                    trust_env=False,
                )
            self._client = RangPicClient(self._session, settings)
            self._client_signature = settings.signature
        else:
            self._client.settings = settings
        return self._client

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
        """查看图床配置、绑定与上次轮询状态。"""
        event.stop_event()
        settings = self._settings()
        seen = self.state.seen
        pushed = sum(1 for r in seen.values() if r.get("status") == "pushed")
        lines = [
            "🖼️ 论坛热帖推送状态",
            f"图床：{settings.image_host_url or '未配置'}"
            f"（账号：{settings.username or '未配置'}，"
            f"密码：{'已填' if settings.password else '未填'}）",
            f"轮询：每 {settings.poll_interval_minutes} 分钟，"
            f"前缀 {settings.filename_prefix}，"
            f"批次等待 {settings.batch_wait_minutes} 分钟",
            f"绑定会话：{len(self.state.bound_umos)} 个"
            + ("（本会话已绑定）" if event.unified_msg_origin in self.state.bound_umos else ""),
            f"基线：{'已建立' if self.state.data.get('baseline_done') else '未建立（首次轮询后建立）'}",
            f"已推送：{pushed} 张，待推送：{self.state.data.get('last_pending', 0)} 张",
            f"上次轮询：{self.state.data.get('last_poll_at') or '尚未轮询'}",
        ]
        if self.state.data.get("last_error"):
            lines.append(f"上次错误：{self.state.data['last_error']}")
        if settings.quiet_hours:
            lines.append(f"安静时段：{settings.quiet_hours}")
        yield event.plain_result("\n".join(lines))

    @filter.command("立即检查论坛图", alias={"forum_check"})
    async def check_now(self, event: AstrMessageEvent):
        """立即轮询一次图床（加「强制」可绕过安静时段）。"""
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
                logger.exception("论坛热帖推送轮询异常。")
            interval = max(60, settings.poll_interval_minutes * 60)
            try:
                await asyncio.sleep(interval)
            except asyncio.CancelledError:
                raise

    async def poll_once(self, *, force: bool = False) -> str:
        """轮询一轮：拉列表、建基线/选批次、下载归档并推送。返回摘要。"""
        if self._poll_lock.locked():
            return "上一轮检查还没结束，稍后再试。"
        async with self._poll_lock:
            return await self._poll_once_locked(force=force)

    async def _poll_once_locked(self, *, force: bool) -> str:
        settings = self._settings()
        if not settings.enabled:
            return "插件已在配置中关闭。"
        if not settings.configured:
            return "图床地址/账号/密码还没配置好，请先在 WebUI 插件配置中填写。"
        now = datetime.now(timezone.utc)
        try:
            items = await self._get_client(settings).list_images()
        except ImageHostError as exc:
            self.state.data["last_poll_at"] = now.isoformat()
            self.state.data["last_error"] = str(exc)
            self.state.save()
            logger.warning("论坛热帖推送拉取图床列表失败：%s", exc)
            return f"❌ 拉取图床列表失败：{exc}"

        self.state.data["last_poll_at"] = now.isoformat()
        self.state.data["last_error"] = ""

        if not self.state.data.get("baseline_done"):
            count = self._build_baseline(items, settings, now)
            self.state.data["baseline_done"] = True
            self.state.data["last_pending"] = 0
            self.state.save()
            logger.info("论坛热帖推送基线已建立：已有 %d 张图不推送。", count)
            return f"基线已建立：图床里已有的 {count} 张论坛图不会推送，之后的新图才会推。"

        batches, pending = select_batches(items, self.state, settings, now)
        self.state.data["last_pending"] = pending
        self.state.save()

        if pending == 0:
            return "没有新的论坛图。"
        if not self.state.bound_umos:
            return f"有 {pending} 张新图待推送，但还没有绑定会话，先发「绑定论坛推送」。"
        quiet = parse_quiet_hours(settings.quiet_hours)
        if not force and in_quiet_hours(quiet, datetime.now()):
            return f"有 {pending} 张新图，安静时段（{settings.quiet_hours}）内先攒着。"
        if not batches:
            return f"有 {pending} 张新图，批次还没凑齐，等下一轮再推。"

        pushed_batches = 0
        pushed_images = 0
        for batch in batches:
            ok, count = await self._push_batch(batch, settings)
            if ok:
                pushed_batches += 1
                pushed_images += count
        self.state.save()
        if pushed_batches:
            return f"✅ 已推送 {pushed_batches} 批、共 {pushed_images} 张论坛图。"
        return "有新图但推送失败，详情看 AstrBot 日志，下一轮会自动重试。"

    def _build_baseline(
        self, items: list[dict[str, Any]], settings: Settings, now: datetime
    ) -> int:
        prefix = settings.filename_prefix.lower()
        count = 0
        for item in items:
            filename = _item_filename(item)
            image_id = _as_str(item.get("id"))
            if not image_id or not filename.lower().startswith(prefix):
                continue
            if image_id not in self.state.seen:
                self.state.seen[image_id] = {
                    "filename": filename,
                    "first_seen_at": now.isoformat(),
                    "status": "baseline",
                    "attempts": 0,
                }
                count += 1
        return count

    # ---------------------------------------------------------------- pushing
    async def _push_batch(
        self, batch: Batch, settings: Settings
    ) -> tuple[bool, int]:
        """下载一批图、归档并推送到所有绑定会话。全部成功才标记已推送。"""
        paths: dict[int, Path] = {}
        for index in sorted(batch.items):
            item = batch.items[index]
            image_id = _as_str(item.get("id"))
            record = self.state.seen.get(image_id, {})
            try:
                paths[index] = await self._download_and_archive(item, settings)
            except ImageHostError as exc:
                attempts = int(record.get("attempts") or 0) + 1
                record["attempts"] = attempts
                if attempts >= MAX_DOWNLOAD_ATTEMPTS:
                    record["status"] = "failed"
                    logger.error(
                        "论坛图 %s 下载失败 %d 次，放弃：%s",
                        _item_filename(item),
                        attempts,
                        exc,
                    )
                else:
                    logger.warning(
                        "论坛图 %s 下载失败（第 %d 次），下一轮重试：%s",
                        _item_filename(item),
                        attempts,
                        exc,
                    )
                self.state.save()
                return False, 0

        header = f"🖼️ {batch.label} 热帖"
        if batch.total > 1:
            header += f"（共 {batch.total} 组）"
        if batch.missing:
            header += f"\n⚠️ 第 {'、'.join(str(i) for i in batch.missing)} 组还没到，先推已有的。"
        chain = MessageChain().message(header)
        for index in sorted(paths):
            chain = chain.file_image(str(paths[index]))

        # 多会话时逐个记录已送达的会话，中途失败重试不会重复推给已收到的。
        already_sent: set[str] | None = None
        for item in batch.items.values():
            record = self.state.seen.get(_as_str(item.get("id")), {})
            sent_umos = set(record.get("pushed_umos") or [])
            already_sent = sent_umos if already_sent is None else already_sent & sent_umos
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
            for item in batch.items.values():
                record = self.state.seen.get(_as_str(item.get("id")))
                if record is not None:
                    pushed_umos = record.setdefault("pushed_umos", [])
                    if umo not in pushed_umos:
                        pushed_umos.append(umo)
            self.state.save()

        now = datetime.now(timezone.utc).isoformat()
        for item in batch.items.values():
            record = self.state.seen.get(_as_str(item.get("id")))
            if record is not None:
                record["status"] = "pushed"
                record["pushed_at"] = now
        self.state.save()
        logger.info(
            "已推送论坛图：%s，%d 张到 %d 个会话。",
            batch.label,
            len(paths),
            len(self.state.bound_umos),
        )
        return True, len(paths)

    async def _download_and_archive(
        self, item: dict[str, Any], settings: Settings
    ) -> Path:
        filename = Path(_item_filename(item)).name or f"{item.get('id')}.jpg"
        created = parse_iso_time(item.get("created_at")) or datetime.now(
            timezone.utc
        )
        if settings.archive_enabled:
            base = (
                Path(settings.archive_dir).expanduser()
                if settings.archive_dir
                else self._data_dir / "archive"
            )
        else:
            base = self._data_dir / "tmp"
        target = base / created.strftime("%Y-%m-%d") / filename
        expected_sha = _as_str(item.get("sha256")).lower()
        if target.is_file() and target.stat().st_size > 0:
            if not expected_sha or _sha256_file(target) == expected_sha:
                return target
        url = _item_direct_url(item, settings.image_host_url)
        if not url:
            raise ImageHostError(f"图片 {filename} 缺少直链")
        data = await self._get_client(settings).download(url)
        if not data:
            raise ImageHostError(f"图片 {filename} 下载为空")
        if expected_sha and hashlib.sha256(data).hexdigest() != expected_sha:
            raise ImageHostError(f"图片 {filename} 校验失败（sha256 不一致）")
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_suffix(target.suffix + ".tmp")
        tmp.write_bytes(data)
        os.replace(tmp, target)
        return target


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 256), b""):
            digest.update(chunk)
    return digest.hexdigest()

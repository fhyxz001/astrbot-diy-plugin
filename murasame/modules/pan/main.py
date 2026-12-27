from __future__ import annotations

import re
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, AsyncGenerator

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star
from astrbot.core.utils.session_waiter import SessionController, session_waiter

try:
    from .cloud115_client import (
        Cloud115Client,
        Cloud115Error,
        OfflineSubmitResult115,
        OfflineTaskResult115,
        TransferResult115,
    )
    from .pansou_client import (
        DEFAULT_CLOUD_TYPES,
        PanSouClient,
        PanSouError,
        PanSouResource,
        format_cloud_type,
    )
    from .text_encoding import repair_mojibake
except ImportError:  # pragma: no cover - fallback for direct script execution
    from cloud115_client import (
        Cloud115Client,
        Cloud115Error,
        OfflineSubmitResult115,
        OfflineTaskResult115,
        TransferResult115,
    )
    from pansou_client import (
        DEFAULT_CLOUD_TYPES,
        PanSouClient,
        PanSouError,
        PanSouResource,
        format_cloud_type,
    )
    from text_encoding import repair_mojibake

# Matches natural phrases like:
# "用盘搜找一下 流浪地球", "帮我用盘搜搜一下三体", "盘搜找一下 庆余年"
NATURAL_SEARCH_PATTERN = (
    r"^(?:请|帮我|帮忙)?(?:用\s*盘搜|盘搜(?=一下|下|找|搜|查))"
    r"(?:一下|下)?\s*(?:找一下|找下|找找|搜一下|搜下|搜搜|搜索|查一下|查下|找|搜|查)"
    r"\s*[:：]?\s*(.+)$"
)
NATURAL_SEARCH_RE = re.compile(NATURAL_SEARCH_PATTERN)
OFFLINE_LINK_PATTERN = (
    r"(?i)(?:magnet:\?[^\s<>\"']+"
    r"|ed2k://\|file\|[^|\r\n]+\|\d+\|[0-9a-f]{32}\|(?:[^|\r\n]*\|)*/?"
    r"|ed2k://\|[^\s<>\"']+)"
)
OFFLINE_LINK_RE = re.compile(OFFLINE_LINK_PATTERN)
_OFFLINE_CMD_PREFIX_RE = re.compile(
    r"^/?(?:offline|离线下载|离线|云上传)\b", re.IGNORECASE
)
_COMMAND_PREFIX_RE = re.compile(r"^/?(?:pansou|盘搜)\b\s*[:：]?\s*", re.IGNORECASE)
_CANCEL_WORDS = frozenset({"取消", "退出", "算了", "不用了", "cancel", "exit", "quit", "q"})


@dataclass(frozen=True, slots=True)
class TargetDirEntry:
    """Configured 115 destination folder entry."""

    label: str
    target: str


def parse_dir_entry(raw: str) -> TargetDirEntry | None:
    """Parse a directory entry ('path', 'cid', or 'alias|path') into TargetDirEntry."""
    text = repair_mojibake((raw or "").strip())
    if not text:
        return None

    if "|" in text:
        alias, target = text.split("|", 1)
        alias = repair_mojibake(alias.strip())
        target = repair_mojibake(target.strip())
        if not target:
            return None
        return TargetDirEntry(label=alias or target, target=target)

    label = "/ (根目录)" if text in ("/", "0") else text
    return TargetDirEntry(label=label, target=text)


def get_configured_dirs(config: Any) -> list[TargetDirEntry]:
    """Read configured 115 target directories, supporting single or multiple entries."""
    raw_dirs = config.get("target_dirs")
    candidates: list[str] = []

    if isinstance(raw_dirs, (list, tuple)):
        candidates.extend(str(item) for item in raw_dirs)
    elif isinstance(raw_dirs, str) and raw_dirs.strip():
        candidates.extend(re.split(r"[\r\n,，]+", raw_dirs))

    if not candidates:
        legacy_dir = config.get("target_dir")
        if isinstance(legacy_dir, str) and legacy_dir.strip():
            candidates.append(legacy_dir)

    entries: list[TargetDirEntry] = []
    seen_targets: set[str] = set()
    for raw in candidates:
        parsed = parse_dir_entry(raw)
        if parsed and parsed.target not in seen_targets:
            seen_targets.add(parsed.target)
            entries.append(parsed)

    if not entries:
        entries.append(TargetDirEntry(label="/盘搜转存", target="/盘搜转存"))
    return entries


def get_configured_cloud_types(config: Any) -> list[str]:
    """Read cloud_types filter from config, defaulting to ['115', 'magnet']."""
    raw = config.get("cloud_types")
    candidates: list[str] = []

    if isinstance(raw, (list, tuple)):
        candidates.extend(str(item) for item in raw)
    elif isinstance(raw, str) and raw.strip():
        candidates.extend(re.split(r"[\r\n,，\s]+", raw))

    result: list[str] = []
    seen: set[str] = set()
    for item in candidates:
        ct = item.strip().lower()
        if ct and ct not in seen:
            seen.add(ct)
            result.append(ct)
    return result or list(DEFAULT_CLOUD_TYPES)


def parse_dir_choice(text: str, dirs: list[TargetDirEntry]) -> TargetDirEntry:
    """Parse user reply for selecting a target directory."""
    cleaned = repair_mojibake((text or "").strip())
    if not cleaned:
        raise ValueError(f"请输入目录序号（1~{len(dirs)}），或回复「取消」退出。")

    if cleaned.isdigit():
        idx = int(cleaned)
        if 1 <= idx <= len(dirs):
            return dirs[idx - 1]
        raise ValueError(
            f"目录序号 {idx} 超出范围，请输入 1~{len(dirs)} 之间的数字，或回复「取消」退出。"
        )

    if cleaned.startswith("/"):
        return TargetDirEntry(label=cleaned, target=cleaned)

    raise ValueError(
        f"未识别到有效目录，请回复序号 1~{len(dirs)} 或以 `/` 开头的自定义路径，回复「取消」退出。"
    )


def extract_natural_keyword(message: str) -> str:
    """Extract search keyword from a natural-language trigger sentence."""
    match = NATURAL_SEARCH_RE.match((message or "").strip())
    if not match:
        return ""
    return match.group(1).strip()


def extract_command_keyword(message: str) -> str:
    """Extract search keyword from a /pansou or /盘搜 command message."""
    text = _COMMAND_PREFIX_RE.sub("", (message or "").strip(), count=1).strip()
    text = re.sub(r"^(?:找一下|找下|搜一下|搜下|搜索|查一下|查下)\s*", "", text).strip()
    return text


def extract_offline_links(text: str) -> list[str]:
    """Extract deduplicated magnet and ed2k links from a message."""
    links: list[str] = []
    seen: set[str] = set()
    for match in OFFLINE_LINK_RE.finditer(text or ""):
        link = match.group(0).strip().rstrip(".,;，。；)）]】")
        if link and link not in seen:
            seen.add(link)
            links.append(link)
    return links


def is_cancel_command(text: str) -> bool:
    """Return True if the user replied with a cancellation word."""
    return (text or "").strip().lower() in _CANCEL_WORDS


def parse_selection(text: str, total: int) -> list[int]:
    """Parse user-selected 1-based indices (supports single or multi-select)."""
    cleaned = (text or "").strip()
    if not cleaned:
        raise ValueError(f"请输入序号（1~{total}），或回复「取消」退出。")

    tokens = [tok for tok in re.split(r"[\s,，、;；]+", cleaned) if tok]
    if not tokens or any(not tok.isdigit() for tok in tokens):
        raise ValueError(f"未识别到有效序号，请输入 1~{total} 的数字（支持空格或逗号分隔多个），或回复「取消」退出。")

    indices: list[int] = []
    seen: set[int] = set()
    for tok in tokens:
        idx = int(tok)
        if idx < 1 or idx > total:
            raise ValueError(f"序号 {idx} 超出范围，请输入 1~{total} 之间的数字。")
        if idx not in seen:
            seen.add(idx)
            indices.append(idx)
    return indices


def format_search_results(
    keyword: str,
    items: list[PanSouResource],
    timeout_sec: int,
    show_source: bool = True,
) -> str:
    """Format PanSou search results into a numbered message for display and selection."""
    lines = [f"🔍 为你找到 {len(items)} 条资源（关键词：{keyword}）：", ""]
    for item in items:
        type_label = format_cloud_type(
            item.cloud_type or ("115" if item.is_115_share else "")
        )
        pwd_part = f"  提取码: {item.password}" if item.password else ""
        lines.append(f"{item.index}. [{type_label}] {item.title}")
        lines.append(f"   🔗 {item.url}{pwd_part}")
        if show_source and (item.source or item.datetime):
            meta_parts: list[str] = []
            if item.source:
                meta_parts.append(f"来源: {item.source}")
            if item.datetime:
                meta_parts.append(f"时间: {item.datetime[:19].replace('T', ' ')}")
            lines.append(f"   📌 {' | '.join(meta_parts)}")

    lines.append("")
    has_transferable = any(item.is_115_transferable for item in items)
    all_transferable = all(item.is_115_transferable for item in items)
    if has_transferable:
        if all_transferable:
            lines.append(
                f"👉 请在 {timeout_sec} 秒内回复序号转存/云上传到 115（如 `1`，支持多选如 `1 2`），回复「取消」退出。"
            )
        else:
            lines.append(
                f"👉 如需将其中 115 / 磁力 / ed2k 资源转存到 115，请在 {timeout_sec} 秒内回复对应序号（如 `1`，支持多选如 `1 2`），回复「取消」退出。"
            )
    else:
        lines.append("ℹ️ 本次结果暂不包含可直接转存到 115 的分享或离线链接，请直接复制上方链接使用。")
    return "\n".join(lines)


def format_dir_prompt(
    selected_count: int,
    dirs: list[TargetDirEntry],
    timeout_sec: int,
    header: str | None = None,
    *, instruction: str | None = None,
) -> str:
    """Format configured 115 directories for interactive user selection."""
    title = header or f"📁 请选择要转存到的 115 目录（已选 {selected_count} 项资源）："
    lines = [title, ""]
    for idx, entry in enumerate(dirs, start=1):
        label = repair_mojibake(entry.label)
        target = repair_mojibake(entry.target)
        if label != target:
            lines.append(f"{idx}. {label} ({target})")
        else:
            lines.append(f"{idx}. {label}")

    lines.append("")
    lines.append(
        instruction or f"👉 请在 {timeout_sec} 秒内回复目录序号（如 `1`），或直接输入以 `/` 开头的自定义路径，回复「取消」退出。"
    )
    return "\n".join(lines)


def format_offline_results(
    result: OfflineSubmitResult115,
    target_label: str,
) -> str:
    """Format 115 offline download submission results."""
    display_dir = target_label.strip() or "/ (根目录)"
    lines = [
        f"☁️ 115 云上传任务提交结果（目标目录：{display_dir}，CID `{result.target_cid}`）：",
        "",
    ]
    for idx, task in enumerate(result.tasks, start=1):
        if task.success:
            lines.append(f"✅ [{idx}] {task.name}")
        else:
            lines.append(f"❌ [{idx}] {task.name}\n   失败原因：{task.error}")
    return "\n".join(lines)


@dataclass(slots=True)
class TransferOutcome:
    """Result for a single user-selected resource during 115 transfer/upload."""

    item: PanSouResource
    share_result: TransferResult115 | None = None
    offline_result: OfflineTaskResult115 | None = None
    target_cid: str = ""
    error: str = ""
    skipped_reason: str = ""


def format_transfer_results(
    outcomes: list[TransferOutcome],
    target_label: str,
) -> str:
    """Format 115 transfer and offline upload outcomes into a clear summary message."""
    display_dir = target_label.strip() or "/ (根目录)"
    lines = [f"📦 115 网盘处理结果（目标目录：{display_dir}）：", ""]
    for outcome in outcomes:
        item = outcome.item
        if outcome.skipped_reason:
            type_label = format_cloud_type(item.cloud_type)
            lines.append(
                f"⏭️ [{item.index}] [{type_label}] {item.title}\n"
                f"   {outcome.skipped_reason}"
            )
        elif outcome.share_result is not None:
            res = outcome.share_result
            lines.append(
                f"✅ [{item.index}] {res.share_title or item.title}\n"
                f"   已转存 {res.item_count} 个项目到目录 CID `{res.target_cid}`"
            )
        elif outcome.offline_result is not None:
            task = outcome.offline_result
            if task.success:
                lines.append(
                    f"✅ [{item.index}] {task.name or item.title}\n"
                    f"   已提交 115 云上传到目录 CID `{outcome.target_cid}`"
                )
            else:
                lines.append(
                    f"❌ [{item.index}] {task.name or item.title}\n"
                    f"   云上传失败：{task.error}"
                )
        else:
            lines.append(f"❌ [{item.index}] {item.title}\n   失败原因：{outcome.error}")
    return "\n".join(lines)


@dataclass
class RoutedSelection:
    dirs: list[TargetDirEntry]
    timeout: int
    items: list[PanSouResource] | None = None
    selected: list[PanSouResource] | None = None
    links: list[str] | None = None
    expires: float = 0

    def prompt(self, header=None):
        return format_dir_prompt(
            len(self.selected or self.links or []), self.dirs, self.timeout, header,
            instruction=f"👉 请在 {self.timeout} 秒内回复目录序号或「目录 /自定义路径」，回复「取消」退出。",
        )


class Pansou115Plugin(Star):
    """AstrBot plugin for searching 115 resources via PanSou and saving to 115 Cloud."""

    def __init__(self, context: Context, config: AstrBotConfig) -> None:
        super().__init__(context)
        self.config = config
        self._pansou_client: PanSouClient | None = None
        self._pansou_cfg_key: tuple[str, str, str, str, int] | None = None
        # Standalone installs keep the AstrBot waiter. The toolbox dispatches
        # only focused replies so a waiter cannot consume another command.
        self.use_routed_selection = False
        self._selections = OrderedDict()

    @staticmethod
    def _selection_key(event):
        return event.unified_msg_origin, str(event.get_sender_id())

    def clear_selection(self, event):
        self._selections.pop(self._selection_key(event), None)

    def _abort_selection(self, event, state):
        if state and self._selections.get(self._selection_key(event)) is state:
            self.clear_selection(event)

    def _begin_selection(self, event, dirs, timeout):
        if not self.use_routed_selection:
            return None
        self.clear_selection(event)
        state = RoutedSelection(dirs, timeout)
        self._selections[self._selection_key(event)] = state
        if len(self._selections) > 1024:
            self._selections.popitem(last=False)
        return state

    async def run_transfer(self, items, directory, *, event=None):
        center = getattr(self, 'download_center', None)
        try:
            outcomes = await self._transfer_selected(items, directory.target)
            if center and event is not None:
                for outcome in outcomes:
                    item = outcome.item
                    if outcome.skipped_reason:
                        continue
                    rid = ('share', item.share_code) if item.is_115_share else ('offline', item.url)
                    if outcome.share_result is not None:
                        center.record_submitted(
                            event, 'pan', rid, outcome.share_result.share_title or item.title,
                            state='已完成', note=f'已转存 {outcome.share_result.item_count} 项', ended=True,
                        )
                    elif outcome.offline_result is not None:
                        ok = outcome.offline_result.success
                        center.record_submitted(
                            event, 'pan', rid, outcome.offline_result.name or item.title,
                            state='已提交' if ok else '失败',
                            note='已提交 115 离线' if ok else (outcome.offline_result.error or '云上传失败'),
                            ended=not ok,
                        )
                    elif outcome.error:
                        center.record_submitted(
                            event, 'pan', rid, item.title, state='失败', note=outcome.error[:80], ended=True,
                        )
            return format_transfer_results(outcomes, directory.label)
        except Cloud115Error as exc:
            return f"❌ 115 转存失败：{exc}"
        except Exception as exc:
            logger.error("115 transfer failed: %s", type(exc).__name__)
            return "❌ 转存结果未确认，请检查 115 网盘。"

    async def handle_selection(self, event, text):
        state = self._selections.get(self._selection_key(event))
        if state is None:
            return
        text = text.strip()
        path = re.fullmatch(r"目录\s+(/[^\r\n]*)", text)
        cancel = is_cancel_command(text)
        if not (cancel or path or re.fullmatch(r"[0-9][0-9 ,，、;；]*", text)):
            return
        if not state.expires and not cancel:
            return
        event.stop_event()
        if cancel or time.monotonic() >= state.expires:
            self.clear_selection(event)
            yield event.plain_result("已取消盘搜操作。" if cancel else "盘搜选择已过期，请重新发起。")
            return
        try:
            if state.selected is None and state.items:
                if path:
                    raise ValueError("请先选择资源序号。")
                chosen = [state.items[n - 1] for n in parse_selection(text, len(state.items))]
                if not any(item.is_115_transferable for item in chosen):
                    raise ValueError("请选择 115 分享或 magnet/ed2k 离线链接。")
                state.selected = chosen
                if len(state.dirs) > 1:
                    state.expires = time.monotonic() + state.timeout
                    yield event.plain_result(state.prompt())
                    return
                directory = state.dirs[0]
            else:
                directory = parse_dir_choice(path[1] if path else text, state.dirs)
        except ValueError:
            tip = "目录序号或「目录 /自定义路径」" if state.selected or state.links else "可转存的资源序号"
            yield event.plain_result(f"请选择有效的{tip}，或回复「取消」。")
            return
        self.clear_selection(event)  # consume before network I/O
        if state.links:
            try:
                result = await self._submit_offline_links(state.links, directory.target)
                center = getattr(self, 'download_center', None)
                if center:
                    for link, task in zip(state.links, result.tasks):
                        center.record_submitted(
                            event, 'pan', ('offline', link), task.name or '115 离线任务',
                            state='已提交' if task.success else '失败',
                            note='已提交 115 离线' if task.success else (task.error or '云上传失败'),
                            ended=not task.success,
                        )
                reply = format_offline_results(result, directory.label)
            except Cloud115Error as exc:
                reply = f"❌ 115 云上传失败：{exc}"
            except Exception as exc:
                logger.error("115 offline upload failed: %s", type(exc).__name__)
                reply = "❌ 云上传结果未确认，请检查 115 网盘。"
        else:
            reply = await self.run_transfer(state.selected, directory, event=event)
        yield event.plain_result(reply)

    async def terminate(self) -> None:
        """Release cached HTTP client resources when AstrBot unloads the plugin."""
        if self._pansou_client is not None:
            await self._pansou_client.close()
            self._pansou_client = None

    def _get_int_config(self, key: str, default: int, minimum: int = 1) -> int:
        raw = self.config.get(key, default)
        try:
            return max(minimum, int(raw))
        except (TypeError, ValueError):
            return default

    async def _get_pansou_client(self) -> PanSouClient:
        url = str(self.config.get("pansou_url", "") or "").strip()
        username = str(self.config.get("pansou_username", "") or "").strip()
        password = str(self.config.get("pansou_password", "") or "")
        token = str(self.config.get("pansou_token", "") or "").strip()
        req_timeout = self._get_int_config("request_timeout", 20, minimum=3)

        cfg_key = (url, username, password, token, req_timeout)
        if self._pansou_client is not None and self._pansou_cfg_key == cfg_key:
            return self._pansou_client

        if self._pansou_client is not None:
            await self._pansou_client.close()

        client = PanSouClient(
            base_url=url,
            username=username,
            password=password,
            token=token,
            timeout=req_timeout,
        )
        self._pansou_client = client
        self._pansou_cfg_key = cfg_key
        return client

    def _create_115_client(self) -> Cloud115Client:
        cookie = str(self.config.get("cookie_115", "") or "")
        req_timeout = self._get_int_config("request_timeout", 20, minimum=3)
        return Cloud115Client(cookie=cookie, timeout=req_timeout)

    @filter.regex(NATURAL_SEARCH_PATTERN)
    async def on_natural_search(
        self, event: AstrMessageEvent
    ) -> AsyncGenerator[object, None]:
        """Handle natural-language search triggers like '用盘搜找一下xxx'."""
        keyword = extract_natural_keyword(event.message_str)
        if not keyword:
            yield event.plain_result("请告诉我要搜索的关键词，例如：用盘搜找一下 流浪地球")
            event.stop_event()
            return

        async for result in self._handle_search(event, keyword):
            yield result

    @filter.command("pansou", alias={"盘搜"})
    async def on_command_search(
        self, event: AstrMessageEvent
    ) -> AsyncGenerator[object, None]:
        """Handle slash command /盘搜 <关键词> or /pansou <关键词>."""
        keyword = extract_command_keyword(event.message_str)
        if not keyword:
            yield event.plain_result(
                "请提供搜索关键词，例如：/盘搜 流浪地球 或直接发送「用盘搜找一下 流浪地球」"
            )
            event.stop_event()
            return

        async for result in self._handle_search(event, keyword):
            yield result

    @filter.regex(OFFLINE_LINK_PATTERN)
    async def on_offline_links_message(
        self, event: AstrMessageEvent
    ) -> AsyncGenerator[object, None]:
        """Auto-detect copied magnet or ed2k links and upload them to 115 cloud."""
        if not bool(self.config.get("enable_offline_auto_detect", True)):
            return

        raw_text = (event.message_str or "").strip()
        if _OFFLINE_CMD_PREFIX_RE.match(raw_text):
            return

        links = extract_offline_links(raw_text)
        if not links:
            return

        async for result in self._handle_offline_upload(event, links):
            yield result

    @filter.command("offline", alias={"离线", "离线下载", "云上传"})
    async def on_offline_command(
        self, event: AstrMessageEvent
    ) -> AsyncGenerator[object, None]:
        """Handle explicit /离线 or /云上传 command with magnet or ed2k links."""
        links = extract_offline_links(event.message_str or "")
        if not links:
            yield event.plain_result(
                "请在指令后附上磁力链接（magnet:?...）或 ed2k 链接（ed2k://|...），也可以直接复制链接发送给我。"
            )
            event.stop_event()
            return

        async for result in self._handle_offline_upload(event, links):
            yield result

    @filter.command("pansou_status", alias={"盘搜状态", "115状态"})
    async def on_status(
        self, event: AstrMessageEvent
    ) -> AsyncGenerator[object, None]:
        """Verify PanSou connectivity, 115 cookie validity, and target folder."""
        lines = ["🔎 盘搜 115 插件状态检查：", ""]

        try:
            pansou = await self._get_pansou_client()
            ok, msg = await pansou.check_health()
            status_icon = "✅" if ok else "❌"
            lines.append(f"{status_icon} 盘搜服务 ({pansou.base_url})：{msg}")
        except PanSouError as exc:
            lines.append(f"❌ 盘搜服务：{exc}")

        cloud_types = get_configured_cloud_types(self.config)
        lines.append(f"🔎 搜索范围：{', '.join(cloud_types)}")

        dirs = get_configured_dirs(self.config)
        client_115: Cloud115Client | None = None
        try:
            client_115 = self._create_115_client()
            user = await client_115.check_login()
            vip_tag = " [VIP]" if user.is_vip else ""
            lines.append(f"✅ 115 账号：{user.user_name} (UID: {user.user_id}){vip_tag}")

            mode_desc = (
                "仅 1 个目录（选定资源后直接转存）"
                if len(dirs) == 1
                else f"共 {len(dirs)} 个目录（转存前将询问目标目录）"
            )
            lines.append(f"📁 转存策略：{mode_desc}")

            for idx, entry in enumerate(dirs, start=1):
                target = entry.target
                prefix = f"  {idx}. {entry.label}" if entry.label == target else f"  {idx}. {entry.label} ({target})"
                if target in ("", "/", "0"):
                    lines.append(f"{prefix} -> ✅ 根目录 (CID: 0)")
                elif target.isdigit():
                    lines.append(f"{prefix} -> ✅ CID {target}")
                else:
                    dir_cid = await client_115.get_dir_id_by_path(target)
                    if dir_cid:
                        lines.append(f"{prefix} -> ✅ CID {dir_cid}")
                    else:
                        lines.append(f"{prefix} -> ℹ️ 目录暂不存在，转存时自动创建")
        except Cloud115Error as exc:
            lines.append(f"❌ 115 账号/目录：{exc}")
        finally:
            if client_115 is not None:
                await client_115.close()

        yield event.plain_result("\n".join(lines))
        event.stop_event()

    async def _submit_offline_links(
        self,
        links: list[str],
        target_dir: str,
    ) -> OfflineSubmitResult115:
        """Submit magnet/ed2k links to 115 offline download."""
        client_115 = self._create_115_client()
        try:
            return await client_115.add_offline_urls(links, target_dir=target_dir)
        finally:
            await client_115.close()

    async def _handle_offline_upload(
        self, event: AstrMessageEvent, links: list[str]
    ) -> AsyncGenerator[object, None]:
        """Handle magnet/ed2k cloud upload, prompting for folder when > 1 configured."""
        dirs = get_configured_dirs(self.config)
        select_timeout = self._get_int_config("select_timeout", 60, minimum=10)
        state = self._begin_selection(event, dirs, select_timeout)
        try:
            client_check = self._create_115_client()
            await client_check.close()
        except Cloud115Error as exc:
            self._abort_selection(event, state)
            yield event.plain_result(f"❌ 115 云上传失败：{exc}")
            event.stop_event()
            return

        if state:
            if self._selections.get(self._selection_key(event)) is not state:
                return
            if len(dirs) > 1:
                state.links = links
                state.expires = time.monotonic() + select_timeout
                event.stop_event()
                yield event.plain_result(state.prompt(f"☁️ 检测到 {len(links)} 条离线链接，请选择要云上传到的 115 目录："))
                return
            self.clear_selection(event)

        if len(dirs) <= 1:
            chosen_dir = dirs[0]
            try:
                result = await self._submit_offline_links(links, chosen_dir.target)
                yield event.plain_result(format_offline_results(result, chosen_dir.label))
            except Cloud115Error as exc:
                yield event.plain_result(f"❌ 115 云上传失败：{exc}")
            except Exception as exc:  # pragma: no cover - defensive guard
                logger.error(f"Unexpected error during 115 offline upload: {exc}")
                yield event.plain_result(f"❌ 云上传过程发生异常：{exc}")
            finally:
                event.stop_event()
            return

        yield event.plain_result(
            format_dir_prompt(
                selected_count=len(links),
                dirs=dirs,
                timeout_sec=select_timeout,
                header=f"☁️ 检测到 {len(links)} 条离线链接，请选择要云上传到的 115 目录：",
            )
        )

        @session_waiter(timeout=select_timeout, record_history_chains=False)
        async def offline_dir_waiter(
            controller: SessionController, reply_event: AstrMessageEvent
        ) -> None:
            reply_text = (reply_event.message_str or "").strip()
            if is_cancel_command(reply_text):
                await reply_event.send(reply_event.plain_result("已取消本次云上传。"))
                controller.stop()
                return

            try:
                chosen_dir = parse_dir_choice(reply_text, dirs)
            except ValueError as exc:
                await reply_event.send(reply_event.plain_result(str(exc)))
                return

            try:
                result = await self._submit_offline_links(links, chosen_dir.target)
                await reply_event.send(
                    reply_event.plain_result(
                        format_offline_results(result, chosen_dir.label)
                    )
                )
            except Cloud115Error as exc:
                await reply_event.send(
                    reply_event.plain_result(f"❌ 115 云上传失败：{exc}")
                )
            except Exception as exc:  # pragma: no cover - defensive guard
                logger.error(f"Unexpected error during 115 offline upload: {exc}")
                await reply_event.send(
                    reply_event.plain_result(f"❌ 云上传过程发生异常：{exc}")
                )
            finally:
                controller.stop()

        try:
            await offline_dir_waiter(event)
        except TimeoutError:
            yield event.plain_result("⏱️ 等待选择目录超时，已自动取消本次云上传。")
        finally:
            event.stop_event()

    async def _transfer_selected(
        self,
        items: list[PanSouResource],
        target_dir: str,
    ) -> list[TransferOutcome]:
        """Transfer 115 shares and submit magnet/ed2k offline links to the target folder."""
        client_115 = self._create_115_client()
        outcome_map: dict[int, TransferOutcome] = {}
        try:
            target_cid = await client_115.resolve_or_create_dir(target_dir)
            offline_items: list[PanSouResource] = []

            for item in items:
                if item.is_115_share:
                    try:
                        res = await client_115.receive_share(
                            share_code=item.share_code,
                            receive_code=item.password,
                            target_dir=target_dir,
                            target_cid=target_cid,
                        )
                        outcome_map[item.index] = TransferOutcome(
                            item=item,
                            share_result=res,
                            target_cid=res.target_cid,
                        )
                    except Cloud115Error as exc:
                        outcome_map[item.index] = TransferOutcome(item=item, error=str(exc))
                elif item.is_offline_link:
                    offline_items.append(item)
                else:
                    outcome_map[item.index] = TransferOutcome(
                        item=item,
                        skipped_reason="非 115 分享或离线链接，已跳过转存",
                    )

            if offline_items:
                try:
                    offline_res = await client_115.add_offline_urls(
                        [it.url for it in offline_items],
                        target_dir=target_dir,
                        target_cid=target_cid,
                    )
                    for idx, item in enumerate(offline_items):
                        if idx < len(offline_res.tasks):
                            outcome_map[item.index] = TransferOutcome(
                                item=item,
                                offline_result=offline_res.tasks[idx],
                                target_cid=offline_res.target_cid,
                            )
                        else:
                            outcome_map[item.index] = TransferOutcome(
                                item=item,
                                error="115 未返回对应云上传任务结果",
                            )
                except Cloud115Error as exc:
                    for item in offline_items:
                        outcome_map[item.index] = TransferOutcome(item=item, error=str(exc))
        finally:
            await client_115.close()

        return [outcome_map[item.index] for item in items]

    async def _handle_search(
        self, event: AstrMessageEvent, keyword: str
    ) -> AsyncGenerator[object, None]:
        """Run PanSou search, display all results, and wait for user selection if transferable."""
        max_results = self._get_int_config("max_results", 10, minimum=1)
        select_timeout = self._get_int_config("select_timeout", 60, minimum=10)
        show_source = bool(self.config.get("show_source", True))
        cloud_types = get_configured_cloud_types(self.config)
        dirs = get_configured_dirs(self.config)
        state = self._begin_selection(event, dirs, select_timeout)

        try:
            pansou = await self._get_pansou_client()
            items = await pansou.search(
                keyword,
                max_results=max_results,
                cloud_types=cloud_types or None,
            )
        except PanSouError as exc:
            self._abort_selection(event, state)
            yield event.plain_result(f"❌ 盘搜搜索失败：{exc}")
            event.stop_event()
            return
        except Exception as exc:  # pragma: no cover - defensive guard
            self._abort_selection(event, state)
            logger.error(f"Unexpected error during PanSou search: {exc}")
            yield event.plain_result(f"❌ 搜索发生异常：{exc}")
            event.stop_event()
            return

        if state:
            if self._selections.get(self._selection_key(event)) is not state:
                return
            if any(item.is_115_transferable for item in items):
                state.items = items
                state.expires = time.monotonic() + select_timeout
            else:
                self.clear_selection(event)
            event.stop_event()
        if not items:
            yield event.plain_result(f"未在盘搜中找到「{keyword}」相关的资源。")
            event.stop_event()
            return

        yield event.plain_result(
            format_search_results(
                keyword=keyword,
                items=items,
                timeout_sec=select_timeout,
                show_source=show_source,
            )
        )

        if state or not any(item.is_115_transferable for item in items):
            event.stop_event()
            return

        selected_items: list[PanSouResource] | None = None

        async def _execute_transfer(
            reply_event: AstrMessageEvent,
            controller: SessionController,
            chosen_items: list[PanSouResource],
            chosen_dir: TargetDirEntry,
        ) -> None:
            try:
                reply = await self.run_transfer(chosen_items, chosen_dir)
                await reply_event.send(reply_event.plain_result(reply))
            finally:
                controller.stop()

        @session_waiter(timeout=select_timeout, record_history_chains=False)
        async def select_waiter(
            controller: SessionController, reply_event: AstrMessageEvent
        ) -> None:
            nonlocal selected_items
            reply_text = (reply_event.message_str or "").strip()
            if is_cancel_command(reply_text):
                await reply_event.send(reply_event.plain_result("已取消本次转存。"))
                controller.stop()
                return

            if selected_items is None:
                try:
                    indices = parse_selection(reply_text, len(items))
                except ValueError as exc:
                    await reply_event.send(reply_event.plain_result(str(exc)))
                    return

                chosen_items = [items[i - 1] for i in indices]
                if not any(item.is_115_transferable for item in chosen_items):
                    await reply_event.send(
                        reply_event.plain_result(
                            "所选资源不是 115 分享或 magnet/ed2k 离线链接，无法转存到 115 网盘。"
                            "请重新输入支持转存的序号，或回复「取消」退出。"
                        )
                    )
                    return

                if len(dirs) <= 1:
                    await _execute_transfer(reply_event, controller, chosen_items, dirs[0])
                    return

                selected_items = chosen_items
                await reply_event.send(
                    reply_event.plain_result(
                        format_dir_prompt(len(selected_items), dirs, select_timeout)
                    )
                )
                controller.keep(timeout=select_timeout, reset_timeout=True)
                return

            try:
                chosen_dir = parse_dir_choice(reply_text, dirs)
            except ValueError as exc:
                await reply_event.send(reply_event.plain_result(str(exc)))
                return

            await _execute_transfer(reply_event, controller, selected_items, chosen_dir)

        try:
            await select_waiter(event)
        except TimeoutError:
            yield event.plain_result("⏱️ 等待选择超时，已自动取消本次盘搜转存。")
        finally:
            event.stop_event()

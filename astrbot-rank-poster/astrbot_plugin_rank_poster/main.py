"""AstrBot 插件：排行榜海报（上传图床返回链接）+ 按序号提交到开放下载接口。

对话流程：

1. 用户发送触发词（默认 ``排行榜`` / ``榜单`` / ``海报`` / ``看榜`` / ``rank``），
   插件用相同参数**成对**请求海报图片接口和下载链接接口（先图后链接），保证序号一致。
2. 插件将海报（每页 3 组、共 30 张封面）上传到自建 RangPic 图床，发出海报链接并询问要下载哪个视频
   （回复 1-30，回复 0 表示结束/取消）。
3. 用户可以继续用 ``周榜`` / ``月榜`` / ``总榜`` 切换榜单，用 ``下一页`` /
   ``上一页`` / ``第2页`` 翻页（每次翻页同样成对请求两个接口）。
4. 用户回复序号后，插件把当前海报对应的链接逐条提交给服务端的
   ``POST /api/open/download``，并保留当前会话状态以支持继续选号或翻页；
   用户可回复 ``进度`` 或使用 ``/rankstatus`` 查询下载状态。
"""

from __future__ import annotations

import asyncio
import re
import time
from dataclasses import dataclass, field

import aiohttp

from astrbot.api import AstrBotConfig
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star

from .core.config import PluginSettings
from .core.image_host import ImageHostClient, ImageHostError
from .core.image_util import crop_page
from .core.layout import GROUPS_PER_PAGE, MAX_PAGE, PAGE_SIZE
from .core.open_download import (
    OpenDownloadClient,
    OpenDownloadError,
    build_target_path,
    format_file_size,
)
from .core.parsing import TYPE_LABELS, detect_page, detect_type, parse_selection
from .core.poster_api import RankPosterClient, RankPosterError

PLUGIN_NAME = "astrbot_plugin_rank_poster"
TASK_RETENTION_SECONDS = 3600.0
MAX_TRACKED_TASKS_PER_UMO = 20

_STATUS_WORDS = {
    "进度",
    "状态",
    "下载进度",
    "下载状态",
    "任务进度",
    "任务状态",
    "查进度",
    "查询进度",
    "status",
}


@dataclass
class SessionState:
    """一次海报推送后保存的会话快照。"""

    type_key: str
    page: int
    label: str
    items: dict[int, str]
    submitted: set[int] = field(default_factory=set)
    created_at: float = field(default_factory=time.time)

    @property
    def indices(self) -> list[int]:
        return sorted(self.items)

    @property
    def min_index(self) -> int:
        return min(self.items) if self.items else 0

    @property
    def max_index(self) -> int:
        return max(self.items) if self.items else 0


@dataclass
class TrackedTask:
    """已提交到开放下载服务的任务记录，用于后续查询进度。"""

    task_id: str
    number: int
    label: str
    path: str
    submitted_at: float = field(default_factory=time.time)


@dataclass
class Followup:
    """用户在“已发海报”状态下的一句话被解析成的动作。"""

    kind: str  # cancel / download / type / page / refresh / status
    type_key: str | None = None
    page: int | None = None
    numbers: tuple[int, ...] = ()
    select_all: bool = False


class RankPosterPlugin(Star):
    """排行榜海报：查询日/周/月/总榜海报上传图床，按序号提交下载并追踪进度。"""

    # Optional host guard; standalone calls are always current.
    interaction_current = staticmethod(lambda: True)

    def __init__(self, context: Context, config: AstrBotConfig | None = None):
        super().__init__(context, config)
        self.config = config if config is not None else {}
        self.settings = PluginSettings.from_config(self.config)
        self._session: aiohttp.ClientSession | None = None
        self._states: dict[str, SessionState] = {}
        self._recent_tasks: dict[str, list[TrackedTask]] = {}
        self._image_host_endpoints: dict[str, str] | None = None

    # ------------------------------------------------------------- lifecycle
    async def initialize(self) -> None:
        self.settings = PluginSettings.from_config(self.config)
        self._session = self._new_session()
        self.logger.info(
            "rank poster ready: server=%s open_download=%s",
            self.settings.server_url,
            f"{self.settings.server_url}/api/open/download",
        )

    async def terminate(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None

    # ---------------------------------------------------------------- config
    def _settings(self) -> PluginSettings:
        # 每次读取都重新解析，WebUI 改配置后无需重载插件。
        self.settings = PluginSettings.from_config(self.config)
        return self.settings

    def _new_session(self) -> aiohttp.ClientSession:
        settings = self.settings
        return aiohttp.ClientSession(
            headers={"User-Agent": settings.user_agent},
            timeout=aiohttp.ClientTimeout(total=settings.request_timeout, connect=15),
            cookie_jar=aiohttp.CookieJar(unsafe=True),
            # 榜单服务与图床通常是内网/直连地址，不走系统代理，避免被代理拦截。
            trust_env=False,
        )

    def _ensure_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = self._new_session()
        return self._session

    # --------------------------------------------------------------- handler
    @filter.event_message_type(filter.EventMessageType.ALL)
    async def on_message(self, event: AstrMessageEvent):
        """关键词触发 + 海报后的多轮选择。"""
        try:
            text = (event.get_message_str() or "").strip()
            if not text:
                return

            settings = self._settings()
            if not settings.enabled:
                return
            lowered_cmd = text.lstrip("/!！").lower()
            if lowered_cmd.startswith(("rankcheck", "rankstatus")):
                # 由 /rankcheck / /rankstatus 指令处理，避免重复响应。
                return

            umo = event.unified_msg_origin
            group = self._is_group(umo)
            if group:
                if not settings.allow_group:
                    return
                if settings.group_require_at and not getattr(event, "is_at_or_wake_command", False):
                    return

            state = self._get_state(self._state_key(event), settings)
            if state is not None:
                action = self._parse_followup(text, state, settings)
                if action is not None:
                    event.stop_event()
                    async for result in self._handle_followup(event, state, action, settings):
                        yield result
                    return

            if self._match_trigger(text, settings):
                event.stop_event()
                type_key = detect_type(text) or settings.default_type
                page = self._extract_initial_page(text, settings)
                async for result in self._show_rank(event, type_key, page, settings):
                    yield result
        except Exception:  # pragma: no cover - 防御性兜底
            self.logger.exception("rank poster handler failed")
            try:
                yield event.plain_result("❌ 插件处理消息时出错了，请查看 AstrBot 日志。")
            except Exception:
                pass

    @filter.command("rankcheck")
    async def rankcheck(self, event: AstrMessageEvent):
        """检查排行榜服务和开放下载接口是否可连接。"""
        event.stop_event()
        settings = self._settings()
        message = await self._build_check_message(settings)
        yield event.plain_result(message)

    @filter.command("rankstatus")
    async def rankstatus(self, event: AstrMessageEvent):
        """查询近期已提交下载任务的状态，或按 /rankstatus <task_id> 查询指定任务。"""
        event.stop_event()
        settings = self._settings()
        text = (event.get_message_str() or "").strip()
        match = re.match(r"^[/!！]?rankstatus(?:\s+([0-9a-zA-Z_-]+))?$", text, re.IGNORECASE)
        task_id = match.group(1) if match and match.group(1) else None
        message = await self._build_status_message(
            self._state_key(event), settings, task_id=task_id
        )
        yield event.plain_result(message)

    # ------------------------------------------------------------- follow-up
    def _parse_followup(self, text: str, state: SessionState, settings: PluginSettings) -> Followup | None:
        normalized = text.strip(" \t\r\n。.!！?？~～").lower()
        if normalized in _STATUS_WORDS:
            return Followup("status")

        selection = parse_selection(text)
        if selection.kind == "cancel":
            return Followup("cancel")

        type_key = detect_type(text)
        if type_key and selection.kind not in {"numbers", "all"}:
            page = 1
            hint = detect_page(text)
            if hint and hint.absolute:
                page = hint.absolute
            return Followup("type", type_key=type_key, page=page)

        hint = detect_page(text)
        if hint is not None:
            page = hint.absolute if hint.absolute else state.page + hint.delta
            return Followup("page", page=max(1, min(self._max_page(settings), page)))

        if selection.kind == "all":
            return Followup("download", select_all=True)
        if selection.kind == "numbers":
            return Followup("download", numbers=selection.numbers)

        if self._match_trigger(text, settings):
            return Followup("refresh")
        return None

    async def _handle_followup(self, event: AstrMessageEvent, state: SessionState, action: Followup, settings: PluginSettings):
        if action.kind == "cancel":
            self._states.pop(self._state_key(event), None)
            yield event.plain_result("👌 好的，已结束当前选号。")
            return

        if action.kind == "status":
            message = await self._build_status_message(self._state_key(event), settings)
            yield event.plain_result(message)
            return

        if action.kind == "download":
            async for result in self._start_download(event, state, action, settings):
                yield result
            return

        type_key = action.type_key or state.type_key
        page = 1 if action.kind == "refresh" else (action.page or 1)
        async for result in self._show_rank(event, type_key, page, settings):
            yield result

    async def _start_download(self, event: AstrMessageEvent, state: SessionState, action: Followup, settings: PluginSettings):
        umo = self._state_key(event)

        if action.select_all:
            chosen = state.indices
            missing: list[int] = []
        else:
            chosen = [number for number in action.numbers if number in state.items]
            missing = [number for number in action.numbers if number not in state.items]

        if missing:
            yield event.plain_result(
                f"⚠️ 序号 {', '.join(str(n) for n in missing)} 不在当前页"
                f"（{state.min_index}-{state.max_index}），已忽略。"
            )
        if not chosen:
            yield event.plain_result(
                f"请回复 {state.min_index}-{state.max_index} 之间的序号，或回复 0 结束。"
            )
            return

        already_submitted = [number for number in chosen if number in state.submitted]
        to_submit = [number for number in chosen if number not in state.submitted]
        if not to_submit:
            joined = ", ".join(str(n) for n in already_submitted)
            yield event.plain_result(
                f"ℹ️ 序号 {joined} 本轮已提交过，已跳过重复提交。\n"
                "可继续回复其他序号、翻页/切换榜单，回复「进度」查看状态，或回复 0 结束。"
            )
            return

        client = OpenDownloadClient(self._ensure_session(), settings)

        async def submit_one(number: int) -> tuple[int, dict | None, str | None]:
            url = state.items[number]
            target = build_target_path(
                settings.download_subdir, state.type_key, number, url
            )
            try:
                task = await client.submit(url, target)
            except OpenDownloadError as exc:
                self.logger.warning("submit #%s to open download failed: %s", number, exc)
                return number, None, str(exc)
            except Exception as exc:  # pragma: no cover - 防御性兜底
                self.logger.exception("submit #%s to open download failed unexpectedly", number)
                return number, None, f"未知错误：{exc}"
            self.logger.info(
                "submit #%s to open download: %s -> %s (task %s)",
                number,
                url,
                task.get("path") or target,
                task.get("task_id"),
            )
            return number, task, None

        results = await asyncio.gather(*(submit_one(number) for number in to_submit))
        submitted = [(number, task) for number, task, error in results if error is None]
        failures = [(number, error) for number, task, error in results if error is not None]

        if submitted:
            state.submitted.update(number for number, _ in submitted)
            self._record_tasks(
                umo,
                [
                    TrackedTask(
                        task_id=str(task.get("task_id") or ""),
                        number=number,
                        label=state.label,
                        path=str(task.get("path") or ""),
                    )
                    for number, task in submitted
                    if task and task.get("task_id")
                ],
            )
            center = getattr(self, 'download_center', None)
            if center:
                for number, task in submitted:
                    if not task:
                        continue
                    tid = str(task.get("task_id") or "")
                    url = state.items[number]
                    center.record_submitted(
                        event, 'rank', ('rank', url),
                        f"{state.label} #{number}",
                        state='排队中' if tid else '已提交',
                        note=str(task.get("path") or ""),
                        remote_id=tid,
                        server=settings.server_url,
                    )

        lines: list[str] = []
        if already_submitted:
            lines.append(
                f"ℹ️ 序号 {', '.join(str(n) for n in already_submitted)} 本轮已提交过，已跳过。"
            )
        if submitted:
            lines.append(f"✅ 已提交到下载服务 {len(submitted)} 个任务")
            for number, task in submitted:
                saved_path = task.get("path") or ""
                task_id = str(task.get("task_id") or "")[:8]
                suffix = f"（任务 {task_id}…）" if task_id else ""
                lines.append(f"· 序号 {number} → {saved_path}{suffix}")
            lines.append("服务端会在后台下载，可发送 /rankstatus 或回复「进度」查看下载结果。")
            lines.append("还可继续回复其他序号、翻页/切换榜单，或回复 0 结束。")
        for number, message in failures:
            lines.append(f"❌ 序号 {number} 提交失败：{message}")
        if not lines:
            lines.append("没有可提交的视频。")

        yield event.plain_result("\n".join(lines))

    # --------------------------------------------------------------- display
    async def _show_rank(self, event: AstrMessageEvent, type_key: str, page: int, settings: PluginSettings, note: str | None = None):
        if type_key not in TYPE_LABELS:
            type_key = settings.default_type
        page = max(1, min(self._max_page(settings), int(page or 1)))

        client = RankPosterClient(self._ensure_session(), settings)
        try:
            snapshot = await client.fetch(type_key, page * GROUPS_PER_PAGE)
        except RankPosterError as exc:
            self.logger.warning("fetch rank poster failed: %s", exc)
            yield event.plain_result(f"❌ 获取榜单失败：{exc}")
            return
        except Exception as exc:  # pragma: no cover - 意外错误也要给用户反馈
            self.logger.exception("unexpected error when fetching rank poster")
            yield event.plain_result(f"❌ 获取榜单时出现未知错误：{exc}")
            return

        low = (page - 1) * PAGE_SIZE + 1
        high = page * PAGE_SIZE
        page_items = {
            item.index: item.video_url
            for item in snapshot.items
            if low <= item.index <= high
        }
        if not page_items:
            if page > 1:
                yield event.plain_result(
                    f"📭 {snapshot.label} 第 {page} 页没有更多视频了，回复「上一页」返回。"
                )
            else:
                yield event.plain_result(f"📭 {snapshot.label} 暂时没有数据。")
            return

        try:
            display, cropped = crop_page(
                snapshot.image, snapshot.groups, page, count=snapshot.count
            )
        except Exception:  # pragma: no cover - Pillow 异常时退回原图
            display, cropped = snapshot.image, False

        host = getattr(self, '_shared_host', None)
        filename = f"rank_{type_key}_p{page}.jpg"
        try:
            if host:
                upload = await host.poster(display, filename, settings.image_host_expires_hours)
            else:
                host_client = ImageHostClient(
                    self._ensure_session(), settings, endpoints=self._image_host_endpoints
                )
                upload = await host_client.upload(display, filename=filename)
        except ImageHostError as exc:
            self.logger.warning("upload poster to image host failed: %s", exc)
            yield event.plain_result(f"❌ 上传海报到图床失败：{exc}")
            return
        except Exception as exc:  # pragma: no cover - 防御性兜底
            self.logger.exception("unexpected error when uploading poster")
            yield event.plain_result(f"❌ 上传海报时出现未知错误：{exc}")
            return

        state = SessionState(
            type_key=type_key,
            page=page,
            label=snapshot.label or TYPE_LABELS.get(type_key, type_key),
            items=dict(sorted(page_items.items())),
        )
        if not self.interaction_current():
            return
        self._states[self._state_key(event)] = state
        self._prune_states(settings)

        yield event.plain_result(
            self._build_prompt(
                state,
                settings,
                image_url=upload.url,
                cropped=cropped,
                is_group=self._is_group(event.unified_msg_origin),
                note=note,
            )
        )

    def _build_prompt(
        self,
        state: SessionState,
        settings: PluginSettings,
        *,
        image_url: str,
        cropped: bool,
        is_group: bool,
        note: str | None = None,
    ) -> str:
        lines = [
            f"📊 {state.label} · 第 {state.page} 页（序号 {state.min_index}-{state.max_index}，"
            f"共 {len(state.items)} 个视频）",
            f"🖼️ 海报链接：{image_url}",
        ]
        if note:
            lines.append(note)
        if state.page > 1 and not cropped:
            lines.append("（未能裁剪出本页 30 张，服务端返回的是整张多组拼图，请按上面的序号选择）")
        lines.extend(
            [
                "",
                "需要下载哪个视频？",
                f"· 单个：回复 {state.min_index}",
                "· 多个：回复 1,3,5",
                "· 查进度：回复 进度 或 /rankstatus",
                "· 结束：回复 0",
                "",
                "切换榜单：日榜 / 周榜 / 月榜 / 总榜",
                "翻页：下一页 / 上一页 / 第2页",
            ]
        )
        if is_group and settings.group_require_at:
            lines.append("提示：群聊里请 @我 之后再回复。")
        return "\n".join(lines)

    # ----------------------------------------------------------------- utils
    @staticmethod
    def _state_key(event: AstrMessageEvent) -> str:
        origin = event.unified_msg_origin
        if RankPosterPlugin._is_group(origin) and hasattr(event, 'get_sender_id'):
            return f'{origin}:{event.get_sender_id()}'
        return origin

    def _get_state(self, umo: str, settings: PluginSettings) -> SessionState | None:
        state = self._states.get(umo)
        if state is None:
            return None
        if time.time() - state.created_at > settings.state_ttl:
            self._states.pop(umo, None)
            return None
        return state

    def _prune_states(self, settings: PluginSettings) -> None:
        now = time.time()
        expired = [
            key
            for key, state in self._states.items()
            if now - state.created_at > settings.state_ttl
        ]
        for key in expired:
            self._states.pop(key, None)
        if len(self._states) > 500:
            oldest = sorted(self._states.items(), key=lambda item: item[1].created_at)
            for key, _ in oldest[: len(self._states) - 500]:
                self._states.pop(key, None)

    def _record_tasks(self, umo: str, tasks: list[TrackedTask]) -> None:
        if not tasks:
            return
        self._prune_tasks()
        bucket = self._recent_tasks.setdefault(umo, [])
        bucket.extend(tasks)
        if len(bucket) > MAX_TRACKED_TASKS_PER_UMO:
            self._recent_tasks[umo] = bucket[-MAX_TRACKED_TASKS_PER_UMO:]

    def _prune_tasks(self) -> None:
        now = time.time()
        for key in list(self._recent_tasks):
            kept = [
                task
                for task in self._recent_tasks[key]
                if now - task.submitted_at <= TASK_RETENTION_SECONDS
            ]
            if kept:
                self._recent_tasks[key] = kept[-MAX_TRACKED_TASKS_PER_UMO:]
            else:
                self._recent_tasks.pop(key, None)

    @staticmethod
    def _format_task_line(prefix: str, task: dict) -> str:
        status = str(task.get("status") or "").lower()
        size_text = format_file_size(task.get("size"))
        path = str(task.get("path") or "")
        error = str(task.get("error") or "").strip()
        if status == "success":
            size_part = f"（{size_text}）" if size_text else ""
            return f"✅ {prefix}：下载完成{size_part} → {path}"
        if status == "failed":
            reason = error or "未知错误"
            return f"❌ {prefix}：下载失败（{reason}）"
        if status == "running":
            return f"⬇️ {prefix}：正在下载中…"
        if status == "pending":
            return f"⏳ {prefix}：排队等待中…"
        return f"ℹ️ {prefix}：{status or '未知状态'}"

    async def _build_status_message(
        self, umo: str, settings: PluginSettings, task_id: str | None = None
    ) -> str:
        client = OpenDownloadClient(self._ensure_session(), settings)
        if task_id:
            try:
                task = await client.get_status(task_id)
                return self._format_task_line(f"任务 {task_id[:8]}…", task)
            except OpenDownloadError as exc:
                return f"❌ 查询任务 {task_id} 失败：{exc}"

        self._prune_tasks()
        tracked = self._recent_tasks.get(umo, [])
        if not tracked:
            return "📭 暂无近期提交的下载任务记录（服务端仅保留 1 小时内的任务）。"

        recent = tracked[-10:]

        async def query_one(item: TrackedTask) -> tuple[TrackedTask, dict | None, str | None]:
            try:
                data = await client.get_status(item.task_id)
                return item, data, None
            except OpenDownloadError as exc:
                return item, None, str(exc)

        results = await asyncio.gather(*(query_one(item) for item in recent))
        lines = [f"📥 最近 {len(results)} 个下载任务状态："]
        for item, task, err in results:
            prefix = f"{item.label} 序号 {item.number}（{item.task_id[:8]}…）"
            if task is not None:
                lines.append(self._format_task_line(prefix, task))
            else:
                lines.append(f"⚠️ {prefix}：{err}")
        return "\n".join(lines)

    def _extract_initial_page(self, text: str, settings: PluginSettings) -> int:
        hint = detect_page(text)
        max_page = self._max_page(settings)
        if hint is not None and hint.absolute:
            return max(1, min(max_page, hint.absolute))
        match = re.search(r"(?<![a-z])rank\b[^\d]{0,24}(\d{1,2})(?!\d)", text, re.IGNORECASE)
        if match:
            return max(1, min(max_page, int(match.group(1))))
        return 1

    @staticmethod
    def _max_page(settings: PluginSettings) -> int:
        """实际可选的最大页码：配置值与服务端 groups 上限取小。"""
        return max(1, min(settings.max_page, MAX_PAGE))

    def _match_trigger(self, text: str, settings: PluginSettings) -> bool:
        value = text.lower()
        for keyword in settings.trigger_keywords:
            keyword = keyword.strip()
            if not keyword:
                continue
            if keyword.isascii() and re.fullmatch(r"[a-z0-9_]+", keyword):
                if re.search(rf"(?<![a-z0-9]){re.escape(keyword)}(?![a-z0-9])", value):
                    return True
            elif keyword.lower() in value:
                return True
        return False

    @staticmethod
    def _is_group(umo: str) -> bool:
        return "group" in (umo or "").lower()

    async def _build_check_message(self, settings: PluginSettings) -> str:
        host = getattr(self, '_shared_host', None)
        target = ('公共 RangPic' if host.configured() else '公共 RangPic 未配置') if host else (
            f"{settings.image_host_url}（账号：{settings.image_host_username or '未配置'}）"
        )
        lines: list[str] = [
            f"⚙️ 开放下载：{settings.server_url}/api/open/download"
            f"（Key：{'已配置' if settings.open_download_key else '未配置'}；"
            f"子目录：{settings.download_subdir or '下载根目录'}）",
            f"🖼️ 海报图床：{target}（保留：{settings.image_host_expires_hours} 小时）",
        ]
        started = time.perf_counter()
        try:
            snapshot = await RankPosterClient(self._ensure_session(), settings).fetch(
                settings.default_type, GROUPS_PER_PAGE
            )
            cost = (time.perf_counter() - started) * 1000
            lines.append(f"✅ 榜单服务正常：{snapshot.label} {snapshot.count} 条（{cost:.0f} ms）")
        except Exception as exc:
            lines.append(f"❌ 榜单服务异常：{exc}")

        if not settings.open_download_key:
            lines.append("ℹ️ 未配置开放下载 Key。")
        else:
            try:
                await OpenDownloadClient(self._ensure_session(), settings).probe()
                lines.append("✅ 开放下载接口正常（Key 有效）")
            except Exception as exc:
                lines.append(f"❌ 开放下载接口异常：{exc}")
        return "\n".join(lines)

"""AstrBot 漫库速查插件（仅私聊可用）。"""

from __future__ import annotations

import asyncio
import math
import re
import time
from dataclasses import dataclass, field
from urllib.parse import urlsplit, urlunsplit

import aiohttp
from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, register

MANGA_COMMANDS = ("manga", "漫库", "漫画库", "搜漫")
MANGA_TRIGGER_RE = re.compile(r"本地漫画|漫画库|漫画列表")
PAIRED_QUOTE_RE = re.compile(
    r'《([^《》\n]{1,100})》|「([^「」\n]{1,100})」|『([^『』\n]{1,100})』|'
    r'“([^“”\n]{1,100})”|"([^"\n]{1,100})"|\'([^\'\n]{1,100})\''
)
NL_TAIL_RE = re.compile(
    r"(?:本地漫画库|本地漫画|漫画库|漫画列表)(?:里|中)?(?:有没有|有|包含|搜索|搜|找|查一下|查)?\s*(.+)"
)

_GENERIC_NL_WORDS = frozenset(
    {"什么", "哪些", "多少", "吗", "没有", "概览", "情况", "统计", "全部", "所有", "列表"}
)
_NEXT_PAGE_WORDS = frozenset({"下一页", "下页", "next"})
_PREV_PAGE_WORDS = frozenset({"上一页", "上页", "prev"})
_HELP_WORDS = frozenset({"帮助", "help", "?", "？"})
_REFRESH_WORDS = frozenset({"刷新", "refresh"})
_LIST_WORDS = frozenset({"全部", "排行", "列表", "all", "list"})

VIEW_CONTEXT_TTL = 600.0


@dataclass
class ViewContext:
    mode: str  # "search" | "list"
    keyword: str
    page: int
    updated_at: float = field(default_factory=time.time)
    titles: tuple[str, ...] = ()
    first: int = 1


@dataclass
class FolderCache:
    baseurl: str
    data: dict
    fetched_at: float


def safe_int(value: object, default: int = 0) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def human_size(num_bytes: object) -> str:
    """字节数转人类可读大小（对非数字输入安全降级）"""
    try:
        size = max(0.0, float(num_bytes or 0))
    except (TypeError, ValueError):
        return "0.00 B"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:.2f} {unit}"
        size /= 1024
    return f"{size:.2f} TB"


def folder_page(matches: list[dict], keyword: str, page: int, per_page: int) -> tuple[str, ViewContext]:
    """Build the same numbered snapshot for standalone and linked searches."""
    total_pages = max(1, math.ceil(len(matches) / per_page))
    page = max(1, min(total_pages, page))
    start = (page - 1) * per_page
    items = matches[start : start + per_page]
    titles = tuple(str(f.get("name") or "") for f in items)
    view = ViewContext("search" if keyword else "list", keyword, page, titles=titles, first=start + 1)
    if keyword:
        header = f"🔍 搜索「{keyword}」，共 {len(matches)} 个结果（第 {page}/{total_pages} 页）："
    else:
        header = f"📚 本地漫画库全部列表（第 {page}/{total_pages} 页，共 {len(matches)} 项）："
    lines = [header]
    for i, folder in enumerate(items, start + 1):
        extra = ""
        item_count = safe_int(folder.get("item_count"), 0)
        if item_count > 0:
            extra = f" · {item_count}册"
        corrupt = safe_int(folder.get("corrupt_count"), 0)
        if corrupt > 0:
            extra += f" · 坏包{corrupt}"
        lines.append(f"{i}. {folder.get('name')}（{human_size(folder.get('size_bytes'))}{extra}）")
    if total_pages > 1:
        lines.append("💡 回复「下一页」或「上一页」可翻页")
    return "\n".join(lines), view


def normalize_base_url(raw: object) -> str:
    """规范化接口地址，允许省略 http:// 前缀并去掉末尾斜杠。"""
    text = str(raw or "").strip()
    if not text:
        return ""
    if not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", text):
        text = f"http://{text}"
    try:
        parts = urlsplit(text)
    except ValueError:
        return ""
    if parts.scheme.lower() not in {"http", "https"} or not parts.netloc:
        return ""
    return urlunsplit((parts.scheme.lower(), parts.netloc, parts.path.rstrip("/"), "", ""))


def extract_nl_keyword(text: str) -> str:
    """从自然语言消息中提取搜索关键词（优先配对引号，其次常见问句后缀）。"""
    raw = (text or "").strip()
    if not raw:
        return ""

    quote_match = PAIRED_QUOTE_RE.search(raw)
    if quote_match:
        for group in quote_match.groups():
            if group and group.strip():
                return group.strip()

    nl_match = NL_TAIL_RE.search(raw)
    if not nl_match:
        return ""

    candidate = nl_match.group(1).strip()
    candidate = candidate.strip(" \t\r\n。.!！?？~～,，、")
    candidate = re.sub(r"^(?:的|里|中|关于)\s*", "", candidate)
    candidate = re.sub(r"(?:吗|呢|呀|啊|没有|吧)+$", "", candidate).strip()
    candidate = candidate.strip(" \t\r\n。.!！?？~～,，、")
    if not candidate or candidate in _GENERIC_NL_WORDS:
        return ""
    return candidate


def parse_search_args(raw_args: str) -> tuple[str, int]:
    """解析可选尾随页码（如 '电锯人 2' -> ('电锯人', 2)；单数字 '86' 保留为关键词）。"""
    text = (raw_args or "").strip()
    if not text:
        return "", 1

    page_match = re.search(r"(?:^|\s+)第?\s*(\d{1,3})\s*页$", text)
    if page_match:
        kw = text[: page_match.start()].strip()
        return kw, max(1, int(page_match.group(1)))

    parts = text.split()
    if len(parts) >= 2 and parts[-1].isdigit() and 1 <= int(parts[-1]) <= 200:
        return " ".join(parts[:-1]).strip(), int(parts[-1])
    return text, 1


def search_folders(folders: list[dict], keyword: str) -> list[dict]:
    """支持空格多词 AND 匹配，并按相关性（精确 > 前缀 > 短语 > 分词）与体积排序。"""
    tokens = [t.casefold() for t in (keyword or "").split() if t.strip()]
    if not tokens:
        return []
    full_kw = " ".join(tokens)
    compact_kw = "".join(tokens)

    scored: list[tuple[tuple[int, int, str], dict]] = []
    for folder in folders:
        if not isinstance(folder, dict):
            continue
        name = str(folder.get("name", ""))
        lowered = name.casefold()
        aliases = folder.get("aliases") or ()
        alias_texts = [str(a).casefold() for a in aliases if isinstance(a, str) and a.strip()]
        searchable = " ".join([lowered, *alias_texts]) if alias_texts else lowered
        if not all(tok in searchable for tok in tokens):
            continue

        compact_name = re.sub(r"\s+", "", lowered)
        if lowered == full_kw or compact_name == compact_kw or any(a == full_kw for a in alias_texts):
            rank = 0
        elif lowered.startswith(full_kw) or compact_name.startswith(compact_kw):
            rank = 1
        elif full_kw in lowered or compact_kw in compact_name:
            rank = 2
        elif any(full_kw in a for a in alias_texts):
            rank = 2
        else:
            rank = 3
        size_val = safe_int(folder.get("size_bytes"), 0)
        scored.append(((rank, -size_val, lowered), folder))

    scored.sort(key=lambda item: item[0])
    return [item[1] for item in scored]


HELP_TEXT = """📚 漫库速查（仅私聊可用）
/manga               查看漫画库概览与体积前 10
/manga <关键词> [页] 按名称搜索（支持空格多词，如 /manga 孤独 摇滚）
/manga 全部 [页]     分页浏览全部漫画（按体积排序）
/manga 刷新          强制刷新目录缓存并查看概览
/manga 帮助          查看本说明

也可以使用中文指令 /漫库、/漫画库、/搜漫。
搜索或浏览列表后，直接回复「下一页」/「上一页」即可翻页。"""


@register("astrbot_plugin_mangalib", "hexb", "漫库速查：私聊查询本地漫画库（禁止群聊）", "1.1.0")
class MangaPlugin(Star):
    # Optional host guard; standalone calls are always current.
    interaction_current = staticmethod(lambda: True)
    mangapilot = None
    _last_scan_triggered = False

    def __init__(self, context: Context, config: AstrBotConfig | None = None):
        super().__init__(context)
        self.config = config if config is not None else {}
        self._session: aiohttp.ClientSession | None = None
        self._cache: FolderCache | None = None
        self._cache_generation = 0
        self._views: dict[str, ViewContext] = {}

    async def terminate(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None
        self._cache = None
        self._views.clear()

    def _ensure_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession()
        return self._session

    def _cfg_int(self, key: str, default: int, minimum: int, maximum: int) -> int:
        try:
            val = int(self.config.get(key, default))
        except (TypeError, ValueError):
            val = default
        return max(minimum, min(maximum, val))

    def _cfg_bool(self, key: str, default: bool) -> bool:
        val = self.config.get(key, default)
        if isinstance(val, bool):
            return val
        if val is None:
            return default
        text = str(val).strip().lower()
        if text in {"1", "true", "yes", "on", "是", "开"}:
            return True
        if text in {"0", "false", "no", "off", "否", "关"}:
            return False
        return default

    @staticmethod
    def _is_private(event: AstrMessageEvent) -> bool:
        try:
            if hasattr(event, "is_private_chat"):
                return bool(event.is_private_chat())
        except Exception:
            pass
        try:
            if event.get_group_id():
                return False
        except Exception:
            pass
        umo = str(getattr(event, "unified_msg_origin", "") or "").lower()
        if "group" in umo:
            return False
        if "friend" in umo or "private" in umo:
            return True
        return False

    def _use_mangapilot(self) -> bool:
        return bool(self.mangapilot is not None and self.mangapilot.enabled_for("library"))

    async def refresh_after_download(self, title: str) -> int:
        """旧快照立即失效；启用 MangaPilot 时触发增量扫描；仅返回相似目录/系列数。"""
        self._cache_generation += 1
        self._cache = None
        self._last_scan_triggered = False
        if self._use_mangapilot():
            try:
                await self.mangapilot.trigger_scan(force=False)
                self._last_scan_triggered = True
            except Exception as exc:
                logger.warning("MangaPilot 增量扫描触发失败：%s", type(exc).__name__)
        data = await self._fetch_folders(force_refresh=True)
        return len(search_folders(data.get('folders') or [], title))

    async def _fetch_mangapilot_folders(self) -> dict:
        """从 MangaPilot API 读取书架系列与统计信息，转为兼容 folders 结构。"""
        stats = {}
        try:
            stats = await self.mangapilot.library_stats()
        except Exception as exc:
            logger.warning("MangaPilot 书架统计读取失败：%s", type(exc).__name__)

        folders: list[dict] = []
        page = 1
        per_page = 200
        while page <= 10:
            payload = await self.mangapilot.list_series(page=page, count=per_page, sort="size")
            items = payload.get("items") or []
            for item in items:
                if not isinstance(item, dict):
                    continue
                name = str(item.get("title") or item.get("title_zh") or "").strip()
                if not name:
                    continue
                raw_aliases = [item.get("title_zh"), item.get("title_ja"), item.get("title_en")]
                extra_aliases = item.get("aliases") or []
                if isinstance(extra_aliases, list):
                    raw_aliases.extend(extra_aliases)
                aliases = []
                seen = {name.casefold()}
                for alias in raw_aliases:
                    text = str(alias or "").strip()
                    if text and text.casefold() not in seen:
                        seen.add(text.casefold())
                        aliases.append(text)
                folders.append({
                    "name": name,
                    "size_bytes": safe_int(item.get("total_size"), 0),
                    "aliases": aliases,
                    "series_id": item.get("id"),
                    "item_count": safe_int(item.get("item_count"), 0),
                    "corrupt_count": safe_int(item.get("corrupt_count"), 0),
                    "duplicate_count": safe_int(item.get("duplicate_count"), 0),
                    "status": item.get("status") or "",
                    "source": "mangapilot",
                })
            total = safe_int(payload.get("total"), len(folders))
            if not items or len(folders) >= total or len(items) < per_page:
                break
            page += 1

        total_bytes = safe_int(stats.get("total_size"), sum(f["size_bytes"] for f in folders))
        return {
            "ok": True,
            "source": "mangapilot",
            "dir": "MangaPilot 书架",
            "count": safe_int(stats.get("series_count"), len(folders)),
            "item_count": safe_int(stats.get("item_count"), 0),
            "corrupt_count": safe_int(stats.get("corrupt_count"), 0),
            "duplicate_count": safe_int(stats.get("duplicate_count"), 0),
            "missing_count": safe_int(stats.get("missing_count"), 0),
            "total_bytes": total_bytes,
            "folders": folders,
        }

    async def _fetch_folders(self, *, force_refresh: bool = False) -> dict:
        """调用远程接口获取漫画库数据（支持 MangaPilot 与短时缓存）。"""
        cache_ttl = self._cfg_int("cache_ttl", 60, 0, 600)
        generation = self._cache_generation
        now = time.monotonic()

        if self._use_mangapilot():
            cache_key = f"mangapilot:{self.mangapilot.base_url()}"
            if (
                not force_refresh
                and cache_ttl > 0
                and self._cache is not None
                and self._cache.baseurl == cache_key
                and (now - self._cache.fetched_at) <= cache_ttl
            ):
                return self._cache.data
            data = await self._fetch_mangapilot_folders()
            if cache_ttl > 0 and generation == self._cache_generation:
                self._cache = FolderCache(baseurl=cache_key, data=data, fetched_at=now)
            return data

        baseurl = normalize_base_url(self.config.get("baseurl", ""))
        if not baseurl:
            raise RuntimeError("baseurl 未配置或格式无效，请先在插件配置页填写")

        if (
            not force_refresh
            and cache_ttl > 0
            and self._cache is not None
            and self._cache.baseurl == baseurl
            and (now - self._cache.fetched_at) <= cache_ttl
        ):
            return self._cache.data

        timeout_sec = self._cfg_int("request_timeout", 15, 5, 120)
        session = self._ensure_session()
        url = f"{baseurl}/api/folders"
        try:
            async with session.get(
                url,
                timeout=aiohttp.ClientTimeout(total=timeout_sec, connect=10),
            ) as resp:
                status = resp.status
                body = await resp.text()
        except asyncio.TimeoutError as e:
            raise RuntimeError(f"请求超时（{timeout_sec} 秒）") from e
        except aiohttp.ClientError as e:
            raise RuntimeError(f"无法连接服务 {baseurl}：{e}") from e

        if status >= 400:
            raise RuntimeError(f"接口返回 HTTP {status}")

        try:
            import json

            data = json.loads(body)
        except ValueError as e:
            raise RuntimeError("接口返回的不是合法 JSON") from e

        if not isinstance(data, dict) or not data.get("ok"):
            raise RuntimeError("接口返回数据异常（ok 不为 true）")

        # 下载之前发起的慢查询不能覆盖新快照。
        if cache_ttl > 0 and generation == self._cache_generation:
            self._cache = FolderCache(baseurl=baseurl, data=data, fetched_at=now)
        return data

    def _remember_view(self, umo: str, view: ViewContext) -> None:
        now = time.time()
        if not self.interaction_current():
            return
        if len(self._views) > 256:
            self._views = {
                k: v for k, v in self._views.items() if now - v.updated_at <= VIEW_CONTEXT_TTL
            }
        self._views[umo] = view

    async def _build_response_text(
        self,
        umo: str,
        *,
        mode: str = "overview",
        keyword: str = "",
        page: int = 1,
        force_refresh: bool = False,
    ) -> str:
        data = await self._fetch_folders(force_refresh=force_refresh)
        folders = data.get("folders") or []
        per_page = self._cfg_int("per_page", 20, 1, 50)

        if mode == "search" and keyword:
            matched = search_folders(folders, keyword)
            if not matched:
                return f"没有找到与「{keyword}」匹配的漫画"
            text, view = folder_page(matched, keyword, page, per_page)
            self._remember_view(umo, view)
            return text

        sorted_all = sorted(
            (f for f in folders if isinstance(f, dict)),
            key=lambda f: safe_int(f.get("size_bytes"), 0),
            reverse=True,
        )

        if mode == "list":
            if not sorted_all:
                return "📚 本地漫画库暂无数据"
            text, view = folder_page(sorted_all, "", page, per_page)
            self._remember_view(umo, view)
            return text

        # 概览模式
        top = sorted_all[:10]
        summary = f"共 {data.get('count', len(sorted_all))} 项 | 总大小：{human_size(data.get('total_bytes'))}"
        if data.get("source") == "mangapilot":
            item_count = safe_int(data.get("item_count"), 0)
            if item_count:
                summary += f" | 卷/话：{item_count}"
            issues = []
            for label, field in (("坏包", "corrupt_count"), ("重复", "duplicate_count"), ("缺失", "missing_count")):
                val = safe_int(data.get(field), 0)
                if val > 0:
                    issues.append(f"{label} {val}")
            if issues:
                summary += " | " + " · ".join(issues)
        lines = [
            "📚 本地漫画库",
            f"目录：{data.get('dir', '未知')}",
            summary,
            "",
            "体积最大前 10：",
        ]
        for i, f in enumerate(top, 1):
            lines.append(f"{i}. {f.get('name')}（{human_size(f.get('size_bytes'))}）")
        lines.append("")
        lines.append("提示：/manga <关键词> 搜索｜/manga 全部 浏览列表｜/manga 刷新 重拉数据")
        return "\n".join(lines)

    @staticmethod
    def _extract_command_body(text: str) -> str:
        cleaned = (text or "").strip().lstrip("/!！").strip()
        parts = cleaned.split(None, 1)
        if parts and parts[0].lower() in MANGA_COMMANDS:
            return parts[1].strip() if len(parts) > 1 else ""
        return cleaned

    @filter.command("manga", alias={"漫库", "漫画库", "搜漫"})
    async def manga(self, event: AstrMessageEvent):
        """查询本地漫画库（仅私聊可用）"""
        if not self._is_private(event):
            event.stop_event()
            yield event.plain_result("🔒 为保护本地目录隐私，漫画库查询禁止群聊使用，请私聊操作。")
            return

        event.stop_event()
        raw_body = self._extract_command_body(event.message_str)
        lowered = raw_body.lower()

        if lowered in _HELP_WORDS:
            yield event.plain_result(HELP_TEXT)
            return

        force_refresh = False
        mode = "overview"
        keyword = ""
        page = 1

        if lowered in _REFRESH_WORDS:
            force_refresh = True
        elif raw_body:
            head, parsed_page = parse_search_args(raw_body)
            if head.lower() in _LIST_WORDS or lowered in _LIST_WORDS:
                mode = "list"
                page = parsed_page
            else:
                mode = "search"
                keyword = head
                page = parsed_page

        try:
            reply = await self._build_response_text(
                event.unified_msg_origin,
                mode=mode,
                keyword=keyword,
                page=page,
                force_refresh=force_refresh,
            )
        except Exception as e:
            logger.error(f"[manga] 查询失败: {e}")
            reply = f"查询失败: {e}"
        yield event.plain_result(reply)

    @filter.event_message_type(filter.EventMessageType.ALL)
    async def handle_private_chat(self, event: AstrMessageEvent):
        """仅私聊生效：处理翻页与自然语言关键词查询，避免与指令重复及群聊误触。"""
        if not self._is_private(event):
            return

        text = (event.message_str or "").strip()
        if not text:
            return

        # 若是显式 /manga 等命令，交给 @filter.command("manga")，绝不重复触发。
        first_word = text.lstrip("/!！").strip().split(None, 1)[0].lower()
        if first_word in MANGA_COMMANDS:
            return

        umo = event.unified_msg_origin
        now = time.time()
        view = self._views.get(umo)
        if view is not None and now - view.updated_at <= VIEW_CONTEXT_TTL:
            low = text.strip(" \t\r\n。.!！?？").lower()
            if low in _NEXT_PAGE_WORDS or low in _PREV_PAGE_WORDS:
                event.stop_event()
                event.should_call_llm(False)
                target_page = view.page + 1 if low in _NEXT_PAGE_WORDS else max(1, view.page - 1)
                try:
                    reply = await self._build_response_text(
                        umo,
                        mode=view.mode,
                        keyword=view.keyword,
                        page=target_page,
                    )
                except Exception as e:
                    logger.error(f"[manga] 翻页查询失败: {e}")
                    reply = f"查询失败: {e}"
                yield event.plain_result(reply)
                return

        if not self._cfg_bool("enable_regex_trigger", True):
            return

        if MANGA_TRIGGER_RE.search(text):
            event.stop_event()
            event.should_call_llm(False)
            keyword = extract_nl_keyword(text)
            mode = "search" if keyword else "overview"
            try:
                reply = await self._build_response_text(umo, mode=mode, keyword=keyword, page=1)
            except Exception as e:
                logger.error(f"[manga] 自然语言查询失败: {e}")
                reply = f"查询失败: {e}"
            yield event.plain_result(reply)

    @filter.llm_tool("query_local_manga_library")
    async def llm_query_manga(
        self,
        event: AstrMessageEvent,
        keyword: str = "",
        page: int = 1,
        force_refresh: bool = False,
    ):
        """查询用户本地漫画库（支持概览、按关键词多词检索及分页）。仅在私聊中可用。

        Args:
            keyword(string): 可选漫画名称关键词（多个词用空格分隔）；留空则返回漫画库概览与体积前 10。
            page(number): 可选页码，从 1 开始，默认为 1。
            force_refresh(boolean): 是否强制刷新后端缓存，默认 false。
        """
        if not self._is_private(event):
            return "为保护本地目录隐私，本地漫画库查询禁止群聊使用，请让用户私聊查询。"
        if not self._cfg_bool("enable_llm_tool", True):
            return "当前插件已关闭大模型自动查询漫库工具，请使用 /manga 指令。"

        clean_kw = str(keyword or "").strip()
        mode = "search" if clean_kw else "overview"
        try:
            return await self._build_response_text(
                event.unified_msg_origin,
                mode=mode,
                keyword=clean_kw,
                page=max(1, safe_int(page, 1)),
                force_refresh=bool(force_refresh),
            )
        except Exception as e:
            return f"查询本地漫画库失败：{e}"

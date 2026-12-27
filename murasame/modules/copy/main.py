"""AstrBot 拷贝漫画搜索下载插件。"""

from __future__ import annotations

import asyncio
import math
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.star import Context, Star, register

if __package__:
    # AstrBot 以 data.plugins.<插件目录>.main 的形式导入插件
    from .core.api import DEFAULT_API_DOMAIN, SEARCH_LIMIT, CopyMangaClient
    from .core.auth import AccountPool
    from .core.downloader import (
        ChapterDownloader,
        DownloadResult,
        extract_pages_with_fallback,
    )
    from .core.errors import AllAccountsLimitedError, ApiError, CopyMangaError
    from .core.models import (
        ChapterMeta,
        ComicMeta,
        normalize_chapter,
        normalize_comic,
        normalize_search_results,
    )
    from .core.utils import (
        extract_command_arg,
        extract_from_url,
        filename_filter,
        format_order,
        is_url,
        is_valid_path_word,
        looks_like_chapter_selector,
        parse_chapter_selector,
        split_download_args,
    )
else:  # 兼容直接运行/独立调试
    from core.api import DEFAULT_API_DOMAIN, SEARCH_LIMIT, CopyMangaClient
    from core.auth import AccountPool
    from core.downloader import (
        ChapterDownloader,
        DownloadResult,
        extract_pages_with_fallback,
    )
    from core.errors import AllAccountsLimitedError, ApiError, CopyMangaError
    from core.models import (
        ChapterMeta,
        ComicMeta,
        normalize_chapter,
        normalize_comic,
        normalize_search_results,
    )
    from core.utils import (
        extract_command_arg,
        extract_from_url,
        filename_filter,
        format_order,
        is_url,
        is_valid_path_word,
        looks_like_chapter_selector,
        parse_chapter_selector,
        split_download_args,
    )

try:
    from astrbot.core.utils.astrbot_path import (
        get_astrbot_plugin_data_path,
        get_astrbot_root,
    )
except Exception:  # pragma: no cover - 兼容旧版 AstrBot

    def get_astrbot_root() -> str:
        return os.getcwd()

    def get_astrbot_plugin_data_path() -> str:
        return os.path.join(get_astrbot_root(), "data", "plugin_data")


PLUGIN_NAME = "astrbot_plugin_copymanga"
SEARCH_CACHE_TTL = 10 * 60
SEARCH_DISPLAY_LIMIT = 10
CATALOG_PAGE_SIZE = 20

_CP_PREFIXES = ("cp", "拷贝", "拷贝漫画")
_NEXT_PAGE_WORDS = frozenset({"下一页", "下页", "next"})
_PREV_PAGE_WORDS = frozenset({"上一页", "上页", "prev"})
_FOLLOWUP_ITEM_RE = re.compile(r"^(详情|下载|目录)\s*#?(\d{1,2})$")

HELP_TEXT = """📚 拷贝漫画搜索下载（仅私聊可用）
/cp 搜索 <关键词> [页码]        搜索漫画
/cp 详情 <序号|ID|链接|关键词>    查看分组与章节数
/cp 目录 <目标> [分组] [页码]     浏览章节序号与标题
/cp 下载 <目标> [分组:][latest|all|序号|范围]
/cp 状态                          查看当前下载进度与账号池
/cp 取消                          取消当前会话正在进行的下载
/cp 帮助                          查看本说明

快捷用法：
· 搜索后可直接回复：详情1 / 下载1 / 目录1 / 下一页
· 下载支持中文名加范围，如：/cp 下载 葬送的芙莉莲 1-5
· 下载指定分组（如单行本）：/cp 下载 1 tankobon:all"""


@dataclass
class CachedSearch:
    query: str
    page: int
    total: int
    expires_at: float
    updated_at: float
    results: list[dict] = field(default_factory=list)


@dataclass
class CachedCatalog:
    target: str
    path_word: str
    title: str
    group: str
    page: int
    chapters: list[ChapterMeta]
    expires_at: float
    updated_at: float


@dataclass
class TaskProgress:
    comic_title: str
    total: int
    done: int = 0
    downloaded: int = 0
    existed: int = 0
    failed: int = 0
    current_chapter: str = ""
    cancelled_by_user: bool = False


class _ProgressReporter:
    """把下载进度限制为最多每 5 秒提示一次。"""

    def __init__(
        self,
        plugin: "CopyMangaPlugin",
        umo: str,
        comic_title: str,
        chapter_title: str,
    ) -> None:
        self.plugin = plugin
        self.umo = umo
        self.comic_title = comic_title
        self.chapter_title = chapter_title
        self.last_sent = time.monotonic()
        self._lock = asyncio.Lock()

    async def __call__(self, done: int, total: int) -> None:
        if done >= total:
            return

        async with self._lock:
            now = time.monotonic()
            if now - self.last_sent < 5:
                return
            self.last_sent = now
            await self.plugin._send(
                self.umo,
                f"《{self.comic_title}》 {self.chapter_title} "
                f"下载中 {done}/{total}",
            )


@register(PLUGIN_NAME, "DIY", "拷贝漫画搜索与章节下载", "0.2.0")
class CopyMangaPlugin(Star):
    # Optional host guard; standalone calls are always current.
    interaction_current = staticmethod(lambda: True)

    def __init__(
        self, context: Context, config: AstrBotConfig | None = None
    ) -> None:
        super().__init__(context)
        self.config = config if config is not None else {}

        self.data_dir = Path(get_astrbot_plugin_data_path()) / PLUGIN_NAME
        self.data_dir.mkdir(parents=True, exist_ok=True)

        api_domain = self._cfg_str("api_domain", DEFAULT_API_DOMAIN)
        timeout = self._config_int("request_timeout", 15, minimum=5)
        max_accounts = self._config_int("max_accounts", 5, minimum=1)
        img_concurrency = self._config_int("img_concurrency", 8, minimum=1)
        image_quality = self._cfg_str("image_quality", "high").lower()
        pack_zip = self._cfg_bool("pack_zip", True)
        keep_chapter_dir = self._cfg_bool("keep_chapter_dir", False)
        custom_user = self._cfg_str("custom_username", "")
        custom_pass = self._cfg_str("custom_password", "")

        self.max_chapters_per_task = self._config_int(
            "max_chapters_per_task", 0, minimum=0
        )
        self.chapter_delay_ms = self._config_int(
            "chapter_delay_ms", 300, minimum=0
        )
        self._download_dir_raw = self._cfg_str("download_dir", "")
        self.download_root = self._resolve_download_root()

        self._client_sig = (api_domain, timeout)
        self.client = CopyMangaClient(api_domain, timeout=timeout)
        self.pool = AccountPool(
            self.client,
            self.data_dir,
            max_accounts=max_accounts,
            custom_account=(custom_user, custom_pass) if custom_user and custom_pass else None,
        )
        self.downloader = ChapterDownloader(
            self.client,
            self.pool,
            img_concurrency=img_concurrency,
            image_quality=image_quality,
            pack_zip=pack_zip,
            keep_chapter_dir=keep_chapter_dir,
        )

        self._search_cache: dict[str, CachedSearch] = {}
        self._catalog_cache: dict[str, CachedCatalog] = {}
        self._tasks: dict[str, asyncio.Task] = {}
        self._task_progress: dict[str, TaskProgress] = {}
        self.on_chapters_saved = None  # 可选的宿主回调，独立运行时不依赖漫画库。

        logger.info("拷贝漫画插件已加载，下载目录：%s", self.download_root)

    def _cfg_str(self, key: str, default: str = "") -> str:
        val = self.config.get(key)
        if val is None:
            return default
        text = str(val).strip()
        return text if text else default

    def _config_int(self, key: str, default: int, minimum: int = 1) -> int:
        try:
            value = int(self.config.get(key, default))
        except (TypeError, ValueError):
            value = default
        return max(minimum, value)

    def _cfg_bool(self, key: str, default: bool = False) -> bool:
        val = self.config.get(key)
        if val is None:
            return default
        if isinstance(val, bool):
            return val
        if isinstance(val, str):
            low = val.strip().lower()
            if low in {"1", "true", "yes", "on"}:
                return True
            if low in {"0", "false", "no", "off", ""}:
                return False
            return default
        return bool(val)

    async def _sync_settings(self) -> None:
        """热读取配置：域名/超时变化且无活跃下载时重建客户端，其余参数即时生效。"""
        self.max_chapters_per_task = self._config_int(
            "max_chapters_per_task", 0, minimum=0
        )
        self.chapter_delay_ms = self._config_int(
            "chapter_delay_ms", 300, minimum=0
        )
        raw_dir = self._cfg_str("download_dir", "")
        if raw_dir != self._download_dir_raw:
            self._download_dir_raw = raw_dir
            self.download_root = self._resolve_download_root()

        self.pool.max_accounts = self._config_int("max_accounts", 5, minimum=1)
        custom_user = self._cfg_str("custom_username", "")
        custom_pass = self._cfg_str("custom_password", "")
        if custom_user and custom_pass:
            self.pool.set_custom_account(custom_user, custom_pass)

        self.downloader.img_concurrency = max(
            1, min(20, self._config_int("img_concurrency", 8, minimum=1))
        )
        self.downloader.image_quality = self._cfg_str("image_quality", "high").lower()
        self.downloader.pack_zip = self._cfg_bool("pack_zip", True)
        self.downloader.keep_chapter_dir = self._cfg_bool(
            "keep_chapter_dir", False
        )

        api_domain = self._cfg_str("api_domain", DEFAULT_API_DOMAIN)
        timeout = self._config_int("request_timeout", 15, minimum=5)
        sig = (api_domain, timeout)
        if sig != self._client_sig and not self._tasks:
            old_client = self.client
            new_client = CopyMangaClient(api_domain, timeout=timeout)
            self.client = new_client
            self.pool.client = new_client
            self.downloader.client = new_client
            self._client_sig = sig
            try:
                await old_client.close()
            except Exception:
                logger.debug("关闭旧 CopyMangaClient 失败", exc_info=True)

    def _resolve_download_root(self) -> Path:
        raw = str(self.config.get("download_dir") or "").strip()
        if raw:
            candidate = Path(raw).expanduser()
            if not candidate.is_absolute():
                candidate = Path(get_astrbot_root()) / candidate
        else:
            candidate = self.data_dir / "downloads"

        try:
            candidate.mkdir(parents=True, exist_ok=True)
            return candidate.resolve()
        except OSError as exc:
            logger.warning("下载目录 %s 不可用：%s", candidate, exc)
            fallback = self.data_dir / "downloads"
            fallback.mkdir(parents=True, exist_ok=True)
            return fallback.resolve()

    @filter.command_group("cp", alias={"拷贝", "拷贝漫画"})
    def cp(self):
        """拷贝漫画指令组"""

    @cp.command("帮助", alias={"help"})
    async def help_cmd(self, event: AstrMessageEvent):
        if not self._is_private(event):
            event.stop_event()
            yield event.plain_result("该插件仅支持私聊使用。")
            return
        event.stop_event()
        yield event.plain_result(HELP_TEXT)

    @cp.command("状态")
    async def status_cmd(self, event: AstrMessageEvent):
        """查看当前下载进度与账号池状态。用法：/cp 状态"""
        if not self._is_private(event):
            event.stop_event()
            yield event.plain_result("该插件仅支持私聊使用。")
            return
        event.stop_event()
        await self._sync_settings()

        key = self._session_key(event)
        prog = self._task_progress.get(key)
        lines: list[str] = []
        if prog is not None and key in self._tasks and not self._tasks[key].done():
            lines.append(
                f"⬇️ 进行中：《{prog.comic_title}》 {prog.done}/{prog.total} 章"
                f"（新下 {prog.downloaded}｜已存在 {prog.existed}｜失败 {prog.failed}）"
            )
            if prog.current_chapter:
                lines.append(f"当前章节：{prog.current_chapter}")
        else:
            lines.append("💤 当前会话无运行中的下载任务")

        summary = self.pool.status_summary()
        pool_line = (
            f"🔑 账号池：可用 {summary['available']}/{summary['total']}（上限 {summary['max_accounts']}）"
        )
        if summary["limited"] and summary["retry_after"] > 0:
            pool_line += f"，全部冷却中（约 {summary['retry_after']} 秒后恢复）"
        lines.append(pool_line)
        pack_label = "ZIP" if self.downloader.pack_zip else "文件夹"
        lines.append(
            f"🌐 API 域名：{self.client.api_domain}｜清晰度：{self.downloader.image_quality}｜格式：{pack_label}"
        )
        lines.append(f"📁 下载目录：{self.download_root}")
        yield event.plain_result("\n".join(lines))

    @cp.command("取消")
    async def cancel_cmd(self, event: AstrMessageEvent):
        """取消当前会话正在进行的下载任务。用法：/cp 取消"""
        if not self._is_private(event):
            event.stop_event()
            yield event.plain_result("该插件仅支持私聊使用。")
            return
        event.stop_event()

        key = self._session_key(event)
        task = self._tasks.get(key)
        if task is None or task.done():
            yield event.plain_result("当前会话没有正在运行的下载任务。")
            return

        prog = self._task_progress.get(key)
        if prog is not None:
            prog.cancelled_by_user = True
        task.cancel()
        yield event.plain_result("⏹️ 正在取消下载任务，当前请求结束后会立即停止。")

    @cp.command("搜索")
    async def search(self, event: AstrMessageEvent):
        """搜索漫画。用法：/cp 搜索 <关键词> [页码]"""
        if not self._is_private(event):
            event.stop_event()
            yield event.plain_result("该插件仅支持私聊使用。")
            return
        event.stop_event()
        await self._sync_settings()

        raw = extract_command_arg(event.message_str, "搜索")
        if not raw:
            yield event.plain_result("用法：/cp 搜索 <关键词> [页码]")
            return

        parts = raw.split()
        if len(parts) >= 2 and parts[-1].isdigit() and 1 <= int(parts[-1]) <= 100:
            keyword = " ".join(parts[:-1]).strip()
            page = int(parts[-1])
        else:
            keyword = raw.strip()
            page = 1

        async for msg in self._do_search(event, keyword, page):
            yield msg

    async def _do_search(self, event: AstrMessageEvent, keyword: str, page: int = 1):
        try:
            data = await self.client.search(keyword, page=page)
        except CopyMangaError as exc:
            yield event.plain_result(f"搜索失败：{exc}")
            return
        except Exception:
            logger.exception("搜索漫画异常")
            yield event.plain_result("搜索失败：服务异常。")
            return

        text = self.present_search(event, keyword, page, data)
        if not text:
            text = "没有找到相关漫画，换个关键词试试。" if page == 1 else f"第 {page} 页没有更多结果了。"
        yield event.plain_result(text)

    def present_search(self, event, keyword: str, page: int, data: dict) -> str:
        """Render and cache a successful search without repeating the request."""
        if not self.interaction_current():
            return ''
        text, search = self.prepare_search(keyword, page, data)
        if search:
            self._search_cache[self._session_key(event)] = search
        return text

    @staticmethod
    def prepare_search(keyword: str, page: int, data: dict) -> tuple[str, CachedSearch | None]:
        """Prepare the numbered page without changing the active selection."""
        results = normalize_search_results(data, limit=SEARCH_DISPLAY_LIMIT)
        if not results:
            return '', None

        try:
            total = int(data.get("total") or 0)
        except (TypeError, ValueError):
            total = 0
        if total <= 0:
            total = len(results)

        total_pages = max(1, math.ceil(total / SEARCH_LIMIT))
        lines = [f"🔍 「{keyword}」第 {page}/{total_pages} 页（共约 {total} 部，本页显示 {len(results)} 部）："]
        for index, item in enumerate(results, 1):
            author = f" 作者：{item['author']}" if item["author"] else ""
            lines.append(f"{index}. 《{item['name']}》{author}")
        lines.append("")
        lines.append("💡 快捷回复：详情1 / 目录1 / 下载1" + (" / 下一页" if page < total_pages else ""))

        now = time.monotonic()
        search = CachedSearch(
            query=keyword,
            page=page,
            total=total,
            expires_at=now + SEARCH_CACHE_TTL,
            updated_at=now,
            results=results,
        )
        return "\n".join(lines), search

    @cp.command("详情")
    async def detail(self, event: AstrMessageEvent):
        """查看分组与章节总数。用法：/cp 详情 <序号|path_word|链接|关键词>"""
        if not self._is_private(event):
            event.stop_event()
            yield event.plain_result("该插件仅支持私聊使用。")
            return
        event.stop_event()
        await self._sync_settings()

        target = extract_command_arg(event.message_str, "详情")
        if not target:
            yield event.plain_result("用法：/cp 详情 <序号|path_word|链接|关键词>")
            return

        async for msg in self._do_detail(event, target):
            yield msg

    async def _do_detail(self, event: AstrMessageEvent, target: str):
        try:
            path_word, _chapter_uuid = await self._resolve_target(
                self._session_key(event), target
            )
            path_word, comic_data = await self._load_comic(path_word, target)
            comic = normalize_comic(comic_data, path_word)
            chapters = await self._get_chapters(comic, comic.default_group)
        except (CopyMangaError, ValueError) as exc:
            yield event.plain_result(f"查询失败：{exc}")
            return
        except Exception:
            logger.exception("查询漫画详情异常")
            yield event.plain_result("查询失败：服务异常。")
            return

        groups_text = "、".join(
            f"{k}({v})" for k, v in comic.group_names.items()
        )
        lines = [
            f"《{comic.title}》",
            f"默认分组：{comic.default_group}（共 {len(chapters)} 章）",
            f"可用分组：{groups_text}",
        ]
        if chapters:
            latest = chapters[-1]
            lines.append(
                f"最新章：{format_order(latest.order)} {latest.title}"
            )
        lines.append(f"漫画 ID：{comic.path_word}")
        lines.append("")
        lines.append(f"查看目录：/cp 目录 {comic.path_word}")
        lines.append(f"下载全部：/cp 下载 {comic.path_word} all")
        lines.append(f"下载最新章：/cp 下载 {comic.path_word}")
        yield event.plain_result("\n".join(lines))

    @cp.command("目录")
    async def catalog(self, event: AstrMessageEvent):
        """浏览漫画章节目录。用法：/cp 目录 <目标> [分组] [页码]"""
        if not self._is_private(event):
            event.stop_event()
            yield event.plain_result("该插件仅支持私聊使用。")
            return
        event.stop_event()
        await self._sync_settings()

        raw = extract_command_arg(event.message_str, "目录")
        if not raw:
            yield event.plain_result("用法：/cp 目录 <序号|path_word|链接|关键词> [分组] [页码]")
            return

        parts = raw.split()
        page = 1
        if len(parts) >= 2 and parts[-1].isdigit() and 1 <= int(parts[-1]) <= 200:
            page = int(parts.pop())
        group = ""
        if len(parts) >= 2 and is_valid_path_word(parts[-1]) and not parts[-1].isdigit():
            # 先保留，待拿到 comic.group_names 再判定是否为分组名
            maybe_group = parts[-1]
            target_with_group = " ".join(parts[:-1]).strip()
        else:
            maybe_group = ""
            target_with_group = " ".join(parts).strip()

        async for msg in self._do_catalog(event, target_with_group or raw, group or maybe_group, page):
            yield msg

    async def _do_catalog(
        self, event: AstrMessageEvent, target: str, maybe_group: str = "", page: int = 1
    ):
        key = self._session_key(event)
        try:
            path_word, _ = await self._resolve_target(key, target)
            path_word, comic_data = await self._load_comic(path_word, target)
            comic = normalize_comic(comic_data, path_word)
            if maybe_group and maybe_group in comic.group_names:
                group = maybe_group
            else:
                if maybe_group:
                    # 并非分组名（可能是英文漫画名的一部分）
                    full_target = f"{target} {maybe_group}".strip()
                    path_word, _ = await self._resolve_target(key, full_target)
                    path_word, comic_data = await self._load_comic(path_word, full_target)
                    comic = normalize_comic(comic_data, path_word)
                group = comic.default_group
            chapters = await self._get_chapters(comic, group)
        except (CopyMangaError, ValueError) as exc:
            yield event.plain_result(f"查询目录失败：{exc}")
            return
        except Exception:
            logger.exception("查询章节目录异常")
            yield event.plain_result("查询目录失败：服务异常。")
            return

        if not chapters:
            yield event.plain_result(f"《{comic.title}》分组 {group} 暂无章节。")
            return

        now = time.monotonic()
        if not self.interaction_current():
            return
        self._catalog_cache[key] = CachedCatalog(
            target=comic.path_word,
            path_word=comic.path_word,
            title=comic.title,
            group=group,
            page=page,
            chapters=chapters,
            expires_at=now + SEARCH_CACHE_TTL,
            updated_at=now,
        )
        yield event.plain_result(self._format_catalog_page(self._catalog_cache[key], page))

    @staticmethod
    def _format_catalog_page(cat: CachedCatalog, page: int) -> str:
        total_pages = max(1, math.ceil(len(cat.chapters) / CATALOG_PAGE_SIZE))
        safe_page = max(1, min(total_pages, page))
        cat.page = safe_page
        start = (safe_page - 1) * CATALOG_PAGE_SIZE
        chunk = cat.chapters[start : start + CATALOG_PAGE_SIZE]
        lines = [
            f"📖 《{cat.title}》[{cat.group}] 第 {safe_page}/{total_pages} 页（共 {len(cat.chapters)} 章）："
        ]
        for idx, ch in enumerate(chunk, start + 1):
            lines.append(f"{idx}. {format_order(ch.order)} {ch.title}")
        lines.append("")
        lines.append(f"下载示例：/cp 下载 {cat.path_word} {cat.group}:1-3" + ("｜回复「下一页」翻页" if safe_page < total_pages else ""))
        return "\n".join(lines)

    @cp.command("下载")
    async def download(self, event: AstrMessageEvent):
        """下载漫画。用法：/cp 下载 <序号|path_word|链接|关键词> [分组:][latest|all|序号|范围]"""
        if not self._is_private(event):
            event.stop_event()
            yield event.plain_result("该插件仅支持私聊使用。")
            return
        event.stop_event()
        await self._sync_settings()

        raw = extract_command_arg(event.message_str, "下载")
        if not raw:
            yield event.plain_result(
                "用法：/cp 下载 <序号|path_word|链接|关键词> "
                "[分组:][latest|all|序号|范围]"
            )
            return

        async for msg in self._start_download_command(event, raw):
            yield msg

    async def _start_download_command(self, event: AstrMessageEvent, raw: str):
        group_override = ""
        parts = raw.split()
        # 支持 "/cp 下载 1 tankobon:all" 或 "/cp 下载 1 tankobon:1-3"
        if len(parts) >= 2 and ":" in parts[-1]:
            grp, sel = parts[-1].split(":", 1)
            if is_valid_path_word(grp) and looks_like_chapter_selector(sel or "latest"):
                group_override = grp
                target = " ".join(parts[:-1]).strip()
                selector = sel or "latest"
            else:
                target, selector = split_download_args(raw)
        else:
            target, selector = split_download_args(raw)

        if not target:
            yield event.plain_result("下载目标不能为空。")
            return

        umo = getattr(event, "unified_msg_origin", "") or ""
        key = self._session_key(event)
        running = self._tasks.get(key)
        if running is not None and not running.done():
            yield event.plain_result("当前会话已有下载任务，请先等待完成或发送 /cp 取消。")
            return

        # Resolve a displayed number before giving control back to the user:
        # a new search may replace the page before the worker first runs.
        selected_path = None
        title = target
        if target.isdigit():
            try:
                selected_path, _ = await self._resolve_target(key, target)
            except CopyMangaError as exc:
                yield event.plain_result(str(exc))
                return
            cached = self._search_cache.get(key)
            if cached and 1 <= int(target) <= len(cached.results):
                title = cached.results[int(target) - 1].get("name") or target
        center = getattr(self, 'download_center', None)
        resource = ('copy', selected_path or target, group_override, selector)
        job, duplicate = center.begin(event, 'copy', resource, title) if center else (None, '')
        if duplicate:
            yield event.plain_result(duplicate)
            return
        warn = center.similar_warning(event, title, exclude_job=job) if center and job else ''
        if job is not None:
            job.retry = (target, selector, group_override, selected_path)
        task = asyncio.create_task(
            self._run_download(umo, key, target, selector, group_override=group_override,
                               selected_path=selected_path, job=job)
        )
        if job is not None:
            job.attach(task)
        self._tasks[key] = task

        def _cleanup(done_task: asyncio.Task) -> None:
            if self._tasks.get(key) is done_task:
                self._tasks.pop(key, None)

        task.add_done_callback(_cleanup)
        msg = "⏳ 已创建下载任务，正在解析章节…（可用 /cp 状态 查看或 /cp 取消 中止）"
        if warn:
            msg += f"\n{warn}"
        yield event.plain_result(msg)

    async def retry_download(self, event: AstrMessageEvent, payload) -> str:
        target, selector, group_override, selected_path = payload
        umo = getattr(event, "unified_msg_origin", "") or ""
        key = self._session_key(event)
        running = self._tasks.get(key)
        if running is not None and not running.done():
            return "当前会话已有下载任务，请先等待完成或发送 /cp 取消。"
        center = getattr(self, 'download_center', None)
        resource = ('copy', selected_path or target, group_override, selector)
        job, duplicate = center.begin(event, 'copy', resource, target) if center else (None, '')
        if duplicate:
            return duplicate
        if job is not None:
            job.retry = payload
        task = asyncio.create_task(
            self._run_download(umo, key, target, selector, group_override=group_override,
                               selected_path=selected_path, job=job)
        )
        if job is not None:
            job.attach(task)
        self._tasks[key] = task

        def _cleanup(done_task: asyncio.Task) -> None:
            if self._tasks.get(key) is done_task:
                self._tasks.pop(key, None)

        task.add_done_callback(_cleanup)
        return f"已重试拷贝漫画下载任务：{target}"

    @filter.event_message_type(filter.EventMessageType.ALL)
    async def handle_private_followup(self, event: AstrMessageEvent):
        """仅私聊生效：处理搜索/目录后的 下一页/上一页 与 详情1/下载1/目录1。"""
        if not self._is_private(event):
            return

        raw = (event.message_str or "").strip()
        if not raw:
            return
        first_word = raw.lstrip("/!！").strip().split(None, 1)[0].lower()
        if first_word in _CP_PREFIXES:
            return

        key = self._session_key(event)
        now = time.monotonic()
        search_ctx = self._search_cache.get(key)
        if search_ctx is not None and search_ctx.expires_at <= now:
            self._search_cache.pop(key, None)
            search_ctx = None
        catalog_ctx = self._catalog_cache.get(key)
        if catalog_ctx is not None and catalog_ctx.expires_at <= now:
            self._catalog_cache.pop(key, None)
            catalog_ctx = None

        if search_ctx is None and catalog_ctx is None:
            return

        low = raw.strip(" \t\r\n。.!！?？").lower()
        if low in _NEXT_PAGE_WORDS or low in _PREV_PAGE_WORDS:
            event.stop_event()
            event.should_call_llm(False)
            await self._sync_settings()
            if not self.interaction_current():
                return
            delta = 1 if low in _NEXT_PAGE_WORDS else -1
            # 哪个上下文更近就翻哪个的页
            if catalog_ctx is not None and (
                search_ctx is None or catalog_ctx.updated_at >= search_ctx.updated_at
            ):
                target_page = max(1, catalog_ctx.page + delta)
                catalog_ctx.updated_at = now
                yield event.plain_result(self._format_catalog_page(catalog_ctx, target_page))
                return
            assert search_ctx is not None
            target_page = max(1, search_ctx.page + delta)
            async for msg in self._do_search(event, search_ctx.query, target_page):
                yield msg
            return

        m = _FOLLOWUP_ITEM_RE.match(raw)
        if m and search_ctx is not None:
            event.stop_event()
            event.should_call_llm(False)
            await self._sync_settings()
            if not self.interaction_current():
                return
            if self._search_cache.get(key) is not search_ctx:
                yield event.plain_result("搜索结果已变化，请核对最新编号。")
                return
            action_word, idx_str = m.group(1), m.group(2)
            if action_word == "详情":
                async for msg in self._do_detail(event, idx_str):
                    yield msg
            elif action_word == "目录":
                async for msg in self._do_catalog(event, idx_str):
                    yield msg
            else:
                async for msg in self._start_download_command(event, idx_str):
                    yield msg

    async def _run_download(
        self,
        umo: str,
        key: str,
        target: str,
        selector: str,
        *,
        group_override: str = "",
        selected_path: str | None = None,
        job=None,
    ) -> None:
        progress: TaskProgress | None = None
        cancelled = False
        center = getattr(self, 'download_center', None)
        final_state = '失败'
        final_note = ''
        try:
            if selected_path is not None:
                path_word, chapter_uuid = selected_path, None
            else:
                path_word, chapter_uuid = await self._resolve_target(key, target)
            path_word, comic_data = await self._load_comic(path_word, target)
            comic = normalize_comic(comic_data, path_word)

            if chapter_uuid:
                selected = [
                    ChapterMeta(uuid=chapter_uuid, title="", order=0.0)
                ]
            else:
                group_key = group_override or comic.default_group
                if group_override and group_override not in comic.group_names:
                    raise CopyMangaError(
                        f"分组 {group_override} 不存在，可用分组：{', '.join(comic.group_names)}"
                    )
                chapters = await self._get_chapters(comic, group_key)
                if not chapters:
                    raise CopyMangaError("没有找到可下载的章节。")

                indices = parse_chapter_selector(selector, len(chapters))
                if (
                    self.max_chapters_per_task > 0
                    and len(indices) > self.max_chapters_per_task
                ):
                    raise CopyMangaError(
                        f"单次最多下载 {self.max_chapters_per_task} 章，"
                        "请缩小章节范围，或把 max_chapters_per_task 设为 0。"
                    )
                selected = [chapters[index - 1] for index in indices]

            progress = TaskProgress(comic_title=comic.title, total=len(selected))
            self._task_progress[key] = progress
            if job is not None:
                job.title = comic.title
                job.state = '下载中'
                job.progress = progress

            batch = len(selected) > 1
            if batch:
                await self._send(
                    umo, f"开始下载《{comic.title}》，共 {len(selected)} 章。"
                )

            failed: list[str] = []
            waited_cooldown = False
            for idx, chapter in enumerate(selected):
                progress.current_chapter = chapter.title or chapter.uuid

                # 先校验本地是否已完整存在，跳过不必要的 fetch_chapter API 请求
                if not chapter_uuid:
                    existed_path = await self.downloader.is_chapter_downloaded(
                        comic, chapter, self.download_root
                    )
                    if existed_path is not None:
                        progress.existed += 1
                        progress.done += 1
                        if not batch:
                            label = (
                                "文件"
                                if existed_path.suffix.lower() == ".zip"
                                else "目录"
                            )
                            await self._send(
                                umo,
                                f"《{comic.title}》 {chapter.title}：已完整存在，跳过下载。\n{label}：{existed_path}",
                            )
                            final_state = '已完成'
                            final_note = f'已存在，跳过下载（{chapter.title}）'
                            return
                        continue

                attempt = 0
                while True:
                    try:
                        result = await self._download_one(
                            umo, comic, chapter, announce=not batch
                        )
                        if result.existed:
                            progress.existed += 1
                        else:
                            progress.downloaded += 1
                        progress.done += 1
                        break
                    except AllAccountsLimitedError as exc:
                        if batch and not waited_cooldown and attempt == 0:
                            waited_cooldown = True
                            attempt += 1
                            wait_sec = min(exc.retry_after + 1, 90)
                            await self._send(
                                umo,
                                f"⏸️ 账号池触发 210 限流，等待 {wait_sec} 秒后自动继续…（已完成 {progress.done}/{progress.total} 章）",
                            )
                            await asyncio.sleep(wait_sec)
                            continue
                        if batch:
                            failed.append(f"{chapter.title or chapter.uuid}：{exc}")
                            progress.failed += 1
                            raise CopyMangaError(
                                f"账号池仍处于限流状态，已中止剩余章节（已完成 {progress.done}/{progress.total} 章），稍后可重发命令续传。"
                            )
                        raise
                    except (CopyMangaError, ValueError) as exc:
                        if not batch:
                            raise
                        failed.append(f"{chapter.title or chapter.uuid}：{exc}")
                        progress.failed += 1
                        progress.done += 1
                        break

                if batch and self.chapter_delay_ms > 0 and idx + 1 < len(selected):
                    await asyncio.sleep(self.chapter_delay_ms / 1000.0)

            if not batch:
                final_state = '已完成'
                return

            zip_note = "（已打包为 ZIP）" if self.downloader.pack_zip else ""
            lines = [
                f"《{comic.title}》下载任务结束：共 {len(selected)} 章，"
                f"新下载 {progress.downloaded} 章，已存在 {progress.existed} 章{zip_note}。"
            ]
            if failed:
                lines.append(f"失败 {len(failed)} 章：")
                lines.extend(f"- {item}" for item in failed[:10])
                if len(failed) > 10:
                    lines.append(f"- 其余 {len(failed) - 10} 章省略")
                lines.append("重新发送相同命令可继续下载，已完成的章节会跳过。")
            lines.append(
                "保存目录："
                f"{self.download_root / filename_filter(comic.title)}"
            )
            final_state = '失败' if failed and progress.downloaded == 0 and progress.existed == 0 else '已完成'
            if failed:
                final_note = f'已完成 {progress.done}/{progress.total} 章，失败 {len(failed)} 章'
            await self._send(umo, "\n".join(lines))
        except asyncio.CancelledError:
            cancelled = True
            final_state = '已取消'
            final_note = '用户已取消'
            if progress is not None and progress.cancelled_by_user:
                await self._send(
                    umo,
                    f"⏹️ 已取消《{progress.comic_title}》下载任务"
                    f"（已完成 {progress.done}/{progress.total} 章，新下 {progress.downloaded} 章）。",
                )
            raise
        except (CopyMangaError, ValueError) as exc:
            final_state = '失败'
            final_note = str(exc)[:80]
            await self._send(umo, f"下载中止：{exc}")
        except Exception as exc:
            final_state = '失败'
            final_note = type(exc).__name__
            logger.exception("下载任务异常")
            await self._send(umo, f"下载中止：{exc}")
        finally:
            self._task_progress.pop(key, None)
            if center and job is not None:
                center.finish(
                    job, final_state, note=final_note,
                    notify=final_state in ('已完成', '失败'),
                    manga_title=progress.comic_title if progress and progress.downloaded > 0 else '',
                )
            # 每批只刷新一次，包括部分成功后中止的任务。插件卸载时不再访问其他服务。
            callback = getattr(self, 'on_chapters_saved', None)
            if callback and progress and progress.downloaded > 0 and (
                not cancelled or progress.cancelled_by_user
            ):
                try:
                    note = await callback(progress.comic_title)
                    if note:
                        await self._send(umo, note)
                except Exception as exc:
                    logger.warning('下载后联动异常：%s', type(exc).__name__)

    async def _load_comic(
        self, path_word: str, target: str
    ) -> tuple[str, dict]:
        """获取漫画详情；纯字母关键词被误判为 path_word 时回退到搜索。"""
        try:
            return path_word, await self.client.get_comic(path_word)
        except ApiError:
            if target.isdigit() or is_url(target):
                raise
            data = await self.client.search(target)
            results = normalize_search_results(data, limit=1)
            if not results or results[0]["path_word"] == path_word:
                raise
            fallback = results[0]["path_word"]
            return fallback, await self.client.get_comic(fallback)

    async def _resolve_target(
        self, key: str, target: str
    ) -> tuple[str, str | None]:
        target = target.strip()
        if not target:
            raise CopyMangaError("下载目标不能为空。")

        if is_url(target):
            path_word, chapter_uuid = extract_from_url(target)
            if not path_word:
                raise CopyMangaError("无法从链接中解析漫画 ID。")
            return path_word, chapter_uuid

        if target.isdigit():
            cached = self._search_cache.get(key)
            if cached is None or cached.expires_at <= time.monotonic():
                raise CopyMangaError(
                    "搜索结果已过期，请先使用 /cp 搜索 <关键词>。"
                )
            index = int(target)
            if index < 1 or index > len(cached.results):
                raise CopyMangaError(
                    f"序号超出范围（1-{len(cached.results)}）。"
                )
            return cached.results[index - 1]["path_word"], None

        if is_valid_path_word(target):
            return target, None

        # 不是序号、链接或 path_word 时，按关键词搜索并使用第一条结果
        data = await self.client.search(target)
        results = normalize_search_results(data, limit=1)
        if not results:
            raise CopyMangaError(f"没有找到漫画：{target}")
        return results[0]["path_word"], None

    async def _get_chapters(
        self, comic: ComicMeta, group_key: str | None = None
    ) -> list[ChapterMeta]:
        group = group_key or comic.default_group
        raw = await self.client.get_group_chapters(comic.path_word, group)
        chapters = [
            normalize_chapter(item, group)
            for item in raw
            if isinstance(item, dict) and item.get("uuid")
        ]
        chapters.sort(key=lambda chapter: (chapter.order, chapter.index))
        return chapters

    async def _download_one(
        self,
        umo: str,
        comic: ComicMeta,
        chapter: ChapterMeta,
        announce: bool = True,
    ) -> DownloadResult:
        chapter_data = await self.downloader.fetch_chapter(
            comic.path_word, chapter.uuid
        )
        info = chapter_data.get("chapter")
        if not isinstance(info, dict):
            raise CopyMangaError("章节详情数据不正确。")

        title = str(info.get("name") or chapter.title or chapter.uuid)
        try:
            order = float(info.get("ordered")) / 10.0
        except (TypeError, ValueError):
            order = chapter.order

        pages = extract_pages_with_fallback(info, self.downloader.image_quality)
        if not pages:
            raise CopyMangaError(
                "该章节没有可下载的图片，可能被锁定或需要更高权限。"
            )

        actual = ChapterMeta(
            uuid=chapter.uuid,
            title=title,
            order=order,
            size=len(pages),
            index=chapter.index,
        )
        if announce:
            await self._send(
                umo,
                f"《{comic.title}》 {title}：共 {len(pages)} 页，开始下载。",
            )

        reporter = _ProgressReporter(self, umo, comic.title, title)
        result = await self.downloader.download(
            comic, actual, chapter_data, self.download_root, reporter
        )

        if not announce:
            return result

        is_zip = result.path.suffix.lower() == ".zip"
        if result.existed:
            label = "文件" if is_zip else "目录"
            text = (
                f"《{comic.title}》 {title}：已存在，跳过下载。\n"
                f"{label}：{result.path}"
            )
        else:
            text = (
                f"《{comic.title}》 {title}：下载完成，共 {result.pages} 页"
            )
            if result.skipped:
                text += f"，跳过 {result.skipped} 页"
            if is_zip:
                text += "，已打包为 ZIP"
            label = "保存文件" if is_zip else "保存目录"
            text += f"。\n{label}：{result.path}"
        await self._send(umo, text)
        return result

    async def _send(self, umo: str, text: str) -> None:
        if not umo:
            logger.warning("无法发送消息：unified_msg_origin 为空")
            return
        try:
            result = await self.context.send_message(
                umo, MessageChain().message(text)
            )
            if result is False:
                logger.warning("发送消息失败：%s", text[:120])
        except Exception:
            logger.exception("发送消息异常")

    @staticmethod
    def _session_key(event: AstrMessageEvent) -> str:
        return (
            getattr(event, "unified_msg_origin", "")
            or event.get_sender_id()
        )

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
        return "group" not in umo

    async def terminate(self) -> None:
        tasks = list(self._tasks.values())
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()
        self._task_progress.clear()
        await self.client.close()

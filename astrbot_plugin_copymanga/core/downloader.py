"""章节图片下载器。"""

from __future__ import annotations

import asyncio
import logging
import os
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Awaitable, Callable

from .api import CopyMangaClient
from .auth import AccountPool
from .errors import (
    AllAccountsLimitedError,
    ApiError,
    CopyMangaError,
    IncompleteDownloadError,
    RiskControlError,
    TokenExpiredError,
)
from .models import ChapterMeta, ComicMeta
from .utils import build_chapter_dir, page_numbers

logger = logging.getLogger(__name__)

ProgressCallback = Callable[[int, int], Awaitable[None]]


@dataclass
class DownloadResult:
    chapter: ChapterMeta
    path: Path
    pages: int
    skipped: int
    existed: bool


def extract_pages_with_fallback(
    chapter: dict, quality: str = "high"
) -> list[tuple[int, str, str]]:
    """提取 (页码, 首选图片地址, 原始回退地址)。"""
    contents = chapter.get("contents") or []
    words = chapter.get("words") or []

    urls: list[str] = []
    if isinstance(contents, list):
        for item in contents:
            if not isinstance(item, dict):
                continue
            url = str(item.get("url") or "").strip()
            if url:
                urls.append(url)

    if not urls:
        return []

    numbers = page_numbers(list(words) if isinstance(words, list) else [], len(urls))
    prefer_high = (quality or "high").strip().lower() != "original"
    items: list[tuple[int, str, str]] = []
    for number, raw_url in zip(numbers, urls):
        primary = (
            raw_url.replace(".c800x.", ".c1500x.").replace(".c400x.", ".c1500x.")
            if prefer_high
            else raw_url
        )
        items.append((number, primary, raw_url))
    return sorted(items, key=lambda item: item[0])


def extract_pages(chapter: dict) -> list[tuple[int, str]]:
    """从章节详情中提取 (页码, 图片地址)，并切换到高清地址。"""
    return [
        (number, primary)
        for number, primary, _fallback in extract_pages_with_fallback(chapter, "high")
    ]


def scan_existing_pages(directory: Path) -> set[int]:
    """一次 os.scandir 扫描目录，返回已存在且非空的有效页码集合。"""
    pages: set[int] = set()
    try:
        with os.scandir(directory) as it:
            for entry in it:
                name = entry.name
                if name.startswith(".") or name.endswith(".part"):
                    continue
                stem, sep, _ext = name.partition(".")
                if not sep or not stem.isdigit():
                    continue
                try:
                    if not entry.is_file(follow_symlinks=False):
                        continue
                    if entry.stat(follow_symlinks=False).st_size > 0:
                        pages.add(int(stem))
                except OSError:
                    continue
    except OSError:
        return set()
    return pages


def find_existing_page(directory: Path, page: int) -> Path | None:
    for path in directory.glob(f"{page:03d}.*"):
        if not path.is_file() or path.suffix == ".part":
            continue
        try:
            if path.stat().st_size > 0:
                return path
        except OSError:
            continue
    return None


class ChapterDownloader:
    def __init__(
        self,
        client: CopyMangaClient,
        pool: AccountPool,
        img_concurrency: int = 8,
        image_quality: str = "high",
    ) -> None:
        self.client = client
        self.pool = pool
        self.img_concurrency = max(1, min(20, int(img_concurrency)))
        self.image_quality = (image_quality or "high").strip().lower()

    async def is_chapter_downloaded(
        self, comic: ComicMeta, chapter: ChapterMeta, root: Path
    ) -> Path | None:
        """若目录已知页数已全部完整落盘，返回目录路径以便跳过 fetch_chapter 接口请求。"""
        if chapter.size <= 0:
            return None
        chapter_dir = build_chapter_dir(root, comic.title, chapter.order, chapter.title)

        def _check() -> bool:
            if not chapter_dir.is_dir():
                return False
            existing = scan_existing_pages(chapter_dir)
            return all(page in existing for page in range(1, chapter.size + 1))

        if await asyncio.to_thread(_check):
            return chapter_dir
        return None

    async def fetch_chapter(self, path_word: str, chapter_uuid: str) -> dict:
        """带账号池轮换地获取章节详情。"""
        last_error: Exception | None = None
        for _ in range(4):
            account = await self.pool.acquire()
            try:
                return await self.client.get_chapter(
                    path_word, chapter_uuid, account.token
                )
            except RiskControlError as exc:
                self.pool.mark_limited(account)
                last_error = exc
            except TokenExpiredError as exc:
                self.pool.invalidate_token(account)
                last_error = exc

        if isinstance(last_error, CopyMangaError):
            raise last_error
        raise AllAccountsLimitedError()

    async def download(
        self,
        comic: ComicMeta,
        chapter: ChapterMeta,
        chapter_data: dict,
        root: Path,
        progress: ProgressCallback | None = None,
    ) -> DownloadResult:
        """下载一个章节的全部图片。"""
        info = chapter_data.get("chapter")
        if not isinstance(info, dict):
            raise CopyMangaError("章节详情数据不正确。")

        title = str(info.get("name") or chapter.title or chapter.uuid)
        try:
            order = float(info.get("ordered")) / 10.0
        except (TypeError, ValueError):
            order = chapter.order

        pages = extract_pages_with_fallback(info, self.image_quality)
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
        chapter_dir = build_chapter_dir(root, comic.title, order, title)
        await asyncio.to_thread(chapter_dir.mkdir, parents=True, exist_ok=True)

        existing_pages = await asyncio.to_thread(scan_existing_pages, chapter_dir)
        # 所有页面已经存在时直接返回，避免重复请求图片 CDN
        if all(page in existing_pages for page, _primary, _fallback in pages):
            return DownloadResult(
                chapter=actual,
                path=chapter_dir,
                pages=len(pages),
                skipped=0,
                existed=True,
            )

        skipped = await self._download_pages(
            pages, chapter_dir, existing_pages, progress
        )
        return DownloadResult(
            chapter=actual,
            path=chapter_dir,
            pages=len(pages),
            skipped=skipped,
            existed=False,
        )

    @staticmethod
    def _write_atomic(target: Path, temp_path: Path, data: bytes) -> None:
        try:
            temp_path.write_bytes(data)
            os.replace(temp_path, target)
        finally:
            if temp_path.exists():
                try:
                    temp_path.unlink()
                except OSError:
                    pass

    async def _download_pages(
        self,
        pages: list[tuple[int, str, str]],
        directory: Path,
        existing_pages: set[int],
        progress: ProgressCallback | None,
    ) -> int:
        total = len(pages)
        semaphore = asyncio.Semaphore(self.img_concurrency)
        lock = asyncio.Lock()
        done = 0
        skipped = 0

        async def report(current: int) -> None:
            if progress is None:
                return
            try:
                await progress(current, total)
            except Exception:
                logger.exception("发送下载进度失败")

        async def worker(page: int, primary_url: str, fallback_url: str) -> None:
            nonlocal done, skipped

            async with semaphore:
                if page in existing_pages:
                    async with lock:
                        skipped += 1
                        done += 1
                        current = done
                    await report(current)
                    return

                try:
                    data, extension = await self.client.get_image(primary_url)
                except ApiError as exc:
                    if fallback_url != primary_url and "404" in str(exc):
                        data, extension = await self.client.get_image(fallback_url)
                    else:
                        raise

                target = directory / f"{page:03d}.{extension}"
                temp_path = directory / (
                    f".{page:03d}.{uuid.uuid4().hex}.part"
                )
                await asyncio.to_thread(self._write_atomic, target, temp_path, data)

            async with lock:
                done += 1
                current = done
            await report(current)

        results = await asyncio.gather(
            *(worker(page, primary, fallback) for page, primary, fallback in pages),
            return_exceptions=True,
        )

        failed_pages = [
            page
            for (page, _primary, _fallback), result in zip(pages, results)
            if isinstance(result, Exception)
        ]
        if failed_pages:
            for result in results:
                if isinstance(result, Exception):
                    logger.warning("图片下载失败：%s", result)
            raise IncompleteDownloadError(
                total=total,
                success=total - len(failed_pages),
                failed_pages=failed_pages,
            )

        return skipped

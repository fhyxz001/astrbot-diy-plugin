from __future__ import annotations

import tempfile
import unittest
import zipfile
from pathlib import Path

from core.downloader import (
    ChapterDownloader,
    extract_pages,
    scan_existing_pages,
    scan_zip_pages,
)
from core.errors import ApiError, IncompleteDownloadError
from core.models import ChapterMeta, ComicMeta


class FakeClient:
    def __init__(
        self,
        fail_pages: set[int] | None = None,
        fail_1500x_urls: set[str] | None = None,
    ) -> None:
        self.fail_pages = fail_pages or set()
        self.fail_1500x_urls = fail_1500x_urls or set()
        self.calls = 0
        self.requested_urls: list[str] = []

    async def get_image(self, url: str) -> tuple[bytes, str]:
        self.calls += 1
        self.requested_urls.append(url)
        if url in self.fail_1500x_urls:
            raise ApiError("下载图片失败（HTTP 404）。")
        page = int(url.rsplit("/", 1)[-1].split(".")[0])
        if page in self.fail_pages:
            raise ApiError("模拟图片下载失败")
        return b"\x89PNG\r\n\x1a\n" + b"data", "png"


def make_chapter_data() -> dict:
    return {
        "chapter": {
            "name": "第1话",
            "ordered": 10,
            "group_path_word": "default",
            "contents": [
                {"url": "https://img.test/1.c800x.webp"},
                {"url": "https://img.test/2.c800x.webp"},
            ],
            "words": [0, 1],
        }
    }


class DownloaderTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.comic = ComicMeta(
            path_word="abc",
            title="漫画A",
            group_names={"default": "默认"},
            default_group="default",
        )
        self.chapter = ChapterMeta(uuid="uuid-1", title="第1话", order=1.0)

    async def test_extract_pages_upgrades_url(self) -> None:
        pages = extract_pages(make_chapter_data()["chapter"])
        self.assertEqual(
            pages,
            [
                (1, "https://img.test/1.c1500x.webp"),
                (2, "https://img.test/2.c1500x.webp"),
            ],
        )

    async def test_download_and_resume_without_zip(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            client = FakeClient()
            downloader = ChapterDownloader(
                client, None, img_concurrency=2, pack_zip=False
            )

            result = await downloader.download(
                self.comic,
                self.chapter,
                make_chapter_data(),
                root,
            )
            self.assertEqual(result.pages, 2)
            self.assertFalse(result.existed)
            self.assertEqual(result.skipped, 0)
            self.assertTrue((result.path / "001.png").exists())
            self.assertTrue((result.path / "002.png").exists())

            calls_after_first = client.calls
            again = await downloader.download(
                self.comic,
                self.chapter,
                make_chapter_data(),
                root,
            )
            self.assertTrue(again.existed)
            self.assertEqual(client.calls, calls_after_first)

            (result.path / "002.png").unlink()
            resumed = await downloader.download(
                self.comic,
                self.chapter,
                make_chapter_data(),
                root,
            )
            self.assertFalse(resumed.existed)
            self.assertEqual(resumed.skipped, 1)
            self.assertTrue((result.path / "002.png").exists())

    async def test_download_packs_zip_and_cleans_source_dir(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            client = FakeClient()
            downloader = ChapterDownloader(client, None, img_concurrency=2)

            result = await downloader.download(
                self.comic,
                self.chapter,
                make_chapter_data(),
                root,
            )
            chapter_dir = root / "漫画A" / "0001 第1话"
            expected_zip = root / "漫画A" / "0001 第1话.zip"
            self.assertEqual(result.path, expected_zip)
            self.assertFalse(result.existed)
            self.assertTrue(expected_zip.is_file())
            self.assertFalse(chapter_dir.exists())

            with zipfile.ZipFile(expected_zip, "r") as zf:
                self.assertEqual(zf.namelist(), ["001.png", "002.png"])
                self.assertEqual(
                    zf.read("001.png"), b"\x89PNG\r\n\x1a\n" + b"data"
                )

            # 再次下载直接命中 ZIP，不触发图片请求
            calls_after_first = client.calls
            again = await downloader.download(
                self.comic,
                self.chapter,
                make_chapter_data(),
                root,
            )
            self.assertTrue(again.existed)
            self.assertEqual(again.path, expected_zip)
            self.assertEqual(client.calls, calls_after_first)

            # 预检查直接命中 ZIP
            chapter_with_size = ChapterMeta(
                uuid="uuid-1", title="第1话", order=1.0, size=2
            )
            found = await downloader.is_chapter_downloaded(
                self.comic, chapter_with_size, root
            )
            self.assertEqual(found, expected_zip)

    async def test_pack_zip_keep_source_and_corrupt_zip_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            client = FakeClient()
            downloader = ChapterDownloader(
                client,
                None,
                img_concurrency=2,
                pack_zip=True,
                keep_chapter_dir=True,
            )
            result = await downloader.download(
                self.comic,
                self.chapter,
                make_chapter_data(),
                root,
            )
            chapter_dir = root / "漫画A" / "0001 第1话"
            self.assertTrue(result.path.is_file())
            self.assertTrue(chapter_dir.is_dir())
            self.assertEqual(scan_existing_pages(chapter_dir), {1, 2})

            # 损坏 ZIP 时自动重建，且章节目录已存在全部页面时无需重新请求图片 CDN
            result.path.write_bytes(b"corrupt")
            self.assertEqual(scan_zip_pages(result.path), set())
            calls_before = client.calls
            rebuilt = await downloader.download(
                self.comic,
                self.chapter,
                make_chapter_data(),
                root,
            )
            self.assertTrue(rebuilt.existed)
            self.assertEqual(client.calls, calls_before)
            self.assertEqual(scan_zip_pages(rebuilt.path), {1, 2})

    async def test_incomplete_download_does_not_pack_zip(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            client = FakeClient(fail_pages={2})
            downloader = ChapterDownloader(client, None, img_concurrency=2)
            with self.assertRaises(IncompleteDownloadError):
                await downloader.download(
                    self.comic,
                    self.chapter,
                    make_chapter_data(),
                    root,
                )

            chapter_dir = root / "漫画A" / "0001 第1话"
            chapter_zip = root / "漫画A" / "0001 第1话.zip"
            self.assertTrue((chapter_dir / "001.png").exists())
            self.assertFalse((chapter_dir / "002.png").exists())
            self.assertFalse(chapter_zip.exists())

    async def test_progress_callback(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            values: list[tuple[int, int]] = []

            async def progress(done: int, total: int) -> None:
                values.append((done, total))

            downloader = ChapterDownloader(FakeClient(), None)
            await downloader.download(
                self.comic,
                self.chapter,
                make_chapter_data(),
                Path(temp),
                progress,
            )
            self.assertEqual(values[-1], (2, 2))

    async def test_c1500x_404_fallbacks_to_original_and_precheck(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            client = FakeClient(
                fail_1500x_urls={"https://img.test/2.c1500x.webp"}
            )
            downloader = ChapterDownloader(
                client, None, img_concurrency=2, pack_zip=False
            )
            res = await downloader.download(
                self.comic, self.chapter, make_chapter_data(), root
            )
            self.assertEqual(res.pages, 2)
            self.assertIn("https://img.test/2.c800x.webp", client.requested_urls)
            self.assertEqual(scan_existing_pages(res.path), {1, 2})

            # 已知章节页数全部存在时，is_chapter_downloaded 直接命中
            chapter_with_size = ChapterMeta(
                uuid="uuid-1", title="第1话", order=1.0, size=2
            )
            found = await downloader.is_chapter_downloaded(
                self.comic, chapter_with_size, root
            )
            self.assertEqual(found, res.path)


if __name__ == "__main__":
    unittest.main()

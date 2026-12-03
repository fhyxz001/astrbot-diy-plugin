from __future__ import annotations

import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.storage import ImageStore  # noqa: E402

PNG_BYTES = (
    b"\x89PNG\r\n\x1a\n"
    b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89"
)


class ImageStoreTest(unittest.IsolatedAsyncioTestCase):
    async def test_save_and_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = ImageStore(Path(tmp), retention_hours=1)
            path = await store.save(PNG_BYTES, "image/png")
            self.assertTrue(path.is_file())
            self.assertEqual(path.read_bytes(), PNG_BYTES)

            old_time = time.time() - 7200
            os.utime(path, (old_time, old_time))
            await store.maybe_cleanup(force=True)
            self.assertFalse(path.exists())

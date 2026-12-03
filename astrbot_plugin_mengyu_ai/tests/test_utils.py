from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.models import format_model_list, resolve_model_index  # noqa: E402
from core.utils import (  # noqa: E402
    build_generate_endpoint,
    extract_first_http_url,
    extract_prompt,
    is_cancel_edit,
    is_public_http_url,
    is_use_last_image,
    normalize_api_key,
    normalize_base_url,
    parse_inline_options,
    sniff_image_mime,
    starts_with_command,
)


class UtilsAndModelsTest(unittest.TestCase):
    def test_base_url_and_endpoint(self) -> None:
        self.assertEqual(normalize_base_url("sd.exacg.cc"), "https://sd.exacg.cc")
        self.assertEqual(normalize_base_url("127.0.0.1:8000"), "http://127.0.0.1:8000")
        self.assertEqual(
            build_generate_endpoint("https://sd.exacg.cc"),
            "https://sd.exacg.cc/api/v1/generate_image",
        )
        self.assertEqual(
            build_generate_endpoint("https://sd.exacg.cc/api/v1"),
            "https://sd.exacg.cc/api/v1/generate_image",
        )
        self.assertEqual(
            build_generate_endpoint("https://sd.exacg.cc/api/v1/generate_image"),
            "https://sd.exacg.cc/api/v1/generate_image",
        )

    def test_normalize_api_key(self) -> None:
        self.assertEqual(normalize_api_key("Bearer sk-123"), "sk-123")
        self.assertEqual(normalize_api_key("  sk-123  "), "sk-123")

    def test_public_url_check(self) -> None:
        self.assertTrue(is_public_http_url("https://example.com/a.png"))
        self.assertFalse(is_public_http_url("http://127.0.0.1:8080/a.png"))
        self.assertFalse(is_public_http_url("http://192.168.1.10/a.png"))
        self.assertFalse(is_public_http_url("http://localhost/a.png"))

    def test_command_extract_and_control_words(self) -> None:
        self.assertTrue(starts_with_command("/梦羽 一只猫"))
        self.assertTrue(starts_with_command("my 一只猫"))
        self.assertEqual(extract_prompt("/梦羽 「一只猫」"), "一只猫")
        self.assertTrue(is_cancel_edit("取消！"))
        self.assertTrue(is_use_last_image("用上一张"))

    def test_model_resolution_and_list(self) -> None:
        self.assertEqual(resolve_model_index("0"), 0)
        self.assertEqual(resolve_model_index("14"), 14)
        self.assertEqual(resolve_model_index("qwen"), 14)
        self.assertEqual(resolve_model_index("z-image"), 13)
        self.assertEqual(resolve_model_index("pixel"), 1)
        self.assertIsNone(resolve_model_index("999"))
        listing = format_model_list()
        self.assertIn("Qwen Image Edit2511版", listing)
        self.assertIn("Z-Image", listing)

    def test_parse_inline_options(self) -> None:
        parsed = parse_inline_options(
            'anime girl --m 13 --neg "blurry, low quality" --w 768 --h 1024 --steps 8 --cfg 5.5 --seed 42 --n 2 --img https://example.com/a.jpg'
        )
        self.assertEqual(parsed.prompt, "anime girl")
        self.assertEqual(parsed.model_index, 13)
        self.assertEqual(parsed.invalid_model, "")
        self.assertEqual(parsed.negative_prompt, "blurry, low quality")
        self.assertEqual(parsed.width, 768)
        self.assertEqual(parsed.height, 1024)
        self.assertEqual(parsed.steps, 8)
        self.assertEqual(parsed.cfg, 5.5)
        self.assertEqual(parsed.seed, 42)
        self.assertEqual(parsed.count, 2)
        self.assertEqual(parsed.image_source, "https://example.com/a.jpg")

    def test_parse_inline_shorthand_and_invalid_model(self) -> None:
        parsed = parse_inline_options("猫娘 --横屏 --m unknown_model")
        self.assertEqual(parsed.prompt, "猫娘")
        self.assertEqual(parsed.width, 1152)
        self.assertEqual(parsed.height, 768)
        self.assertEqual(parsed.invalid_model, "unknown_model")

    def test_extract_first_http_url_and_sniff(self) -> None:
        url, rest = extract_first_http_url("请查看 https://example.com/test.png。")
        self.assertEqual(url, "https://example.com/test.png")
        self.assertIn("请查看", rest)
        self.assertEqual(sniff_image_mime(b"\x89PNG\r\n\x1a\n1234"), "image/png")
        self.assertEqual(sniff_image_mime(b"\xff\xd8\xff\xe0"), "image/jpeg")

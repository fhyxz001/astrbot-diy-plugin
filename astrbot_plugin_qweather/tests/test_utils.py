from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.utils import (  # noqa: E402
    extract_command_arg,
    is_time_in_window,
    is_valid_push_time,
    is_valid_umo,
    max_wind_scale,
    normalize_api_host,
    parse_push_time,
    parse_region_query,
)


class UtilsTests(unittest.TestCase):
    def test_normalize_api_host(self) -> None:
        self.assertEqual(
            normalize_api_host("https://abc123.qweatherapi.com/v7"),
            "abc123.qweatherapi.com",
        )
        self.assertEqual(
            normalize_api_host("  http://devapi.qweather.com/  "),
            "devapi.qweather.com",
        )
        self.assertEqual(normalize_api_host(""), "")

    def test_parse_region_query(self) -> None:
        self.assertEqual(
            parse_region_query("", "广东省", "深圳市"),
            ("广东省", "深圳市"),
        )
        self.assertEqual(
            parse_region_query("广东省 深圳市"),
            ("广东省", "深圳市"),
        )
        self.assertEqual(
            parse_region_query("广东/深圳"),
            ("广东", "深圳"),
        )
        self.assertEqual(
            parse_region_query("广东省深圳市"),
            ("广东省", "深圳市"),
        )
        self.assertEqual(
            parse_region_query("北京市朝阳区"),
            ("北京市", "朝阳区"),
        )
        self.assertEqual(
            parse_region_query("浙江杭州"),
            ("浙江", "杭州"),
        )
        self.assertEqual(
            parse_region_query("深圳", "广东省", "广州市"),
            ("", "深圳"),
        )

    def test_push_time_parsing(self) -> None:
        self.assertTrue(is_valid_push_time("07:00"))
        self.assertTrue(is_valid_push_time("7：30"))
        self.assertFalse(is_valid_push_time("25:00"))
        self.assertFalse(is_valid_push_time("bad"))
        self.assertEqual(parse_push_time("07:05"), (7, 5))
        self.assertEqual(parse_push_time("99:99", default=(7, 0)), (7, 0))

    def test_umo_and_wind_and_command_arg(self) -> None:
        self.assertTrue(is_valid_umo("aiocqhttp:FriendMessage:123456"))
        self.assertTrue(is_valid_umo("telegram:FriendMessage:user:1"))
        self.assertFalse(is_valid_umo("aiocqhttp:FriendMessage:"))
        self.assertFalse(is_valid_umo("invalid"))

        self.assertEqual(max_wind_scale("3-4"), 4)
        self.assertEqual(max_wind_scale("6级"), 6)
        self.assertEqual(max_wind_scale("微风"), 0)

        self.assertEqual(
            extract_command_arg("/天气 广东省 深圳市", ("天气", "weather")),
            "广东省 深圳市",
        )
        self.assertEqual(
            extract_command_arg("/weather", ("天气", "weather")),
            "",
        )

    def test_is_time_in_window(self) -> None:
        # 02:00 ~ 07:00 免打扰窗口
        self.assertFalse(is_time_in_window(1 * 60 + 59, (2, 0), (7, 0)))
        self.assertTrue(is_time_in_window(2 * 60, (2, 0), (7, 0)))
        self.assertTrue(is_time_in_window(6 * 60 + 59, (2, 0), (7, 0)))
        self.assertFalse(is_time_in_window(7 * 60, (2, 0), (7, 0)))

        # 18:00 ~ 02:00 跨午夜晚间预警窗口
        self.assertFalse(is_time_in_window(17 * 60 + 59, (18, 0), (2, 0)))
        self.assertTrue(is_time_in_window(18 * 60, (18, 0), (2, 0)))
        self.assertTrue(is_time_in_window(0 * 60 + 30, (18, 0), (2, 0)))
        self.assertFalse(is_time_in_window(2 * 60, (18, 0), (2, 0)))


if __name__ == "__main__":
    unittest.main()

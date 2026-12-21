from __future__ import annotations

import json
import sys
import types
import unittest
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))


def _install_astrbot_stubs() -> None:
    """Install minimal astrbot module stubs so main.py can be imported in unit tests."""
    if "astrbot" in sys.modules:
        return

    astrbot_mod = types.ModuleType("astrbot")
    api_mod = types.ModuleType("astrbot.api")
    event_mod = types.ModuleType("astrbot.api.event")
    star_mod = types.ModuleType("astrbot.api.star")
    core_mod = types.ModuleType("astrbot.core")
    utils_mod = types.ModuleType("astrbot.core.utils")
    waiter_mod = types.ModuleType("astrbot.core.utils.session_waiter")

    class _DummyLogger:
        def info(self, *args, **kwargs):
            pass

        def warning(self, *args, **kwargs):
            pass

        def error(self, *args, **kwargs):
            pass

    class _DummyFilter:
        @staticmethod
        def regex(pattern):
            def deco(fn):
                return fn

            return deco

        @staticmethod
        def command(name, alias=None):
            def deco(fn):
                return fn

            return deco

    class _PlainResult:
        def __init__(self, text: str):
            self.text = text

    class _DummyEvent:
        def __init__(self, message_str: str = ""):
            self.message_str = message_str
            self.sent: list[str] = []
            self.stopped = False

        def plain_result(self, text: str):
            return _PlainResult(text)

        async def send(self, result):
            self.sent.append(getattr(result, "text", str(result)))

        def stop_event(self):
            self.stopped = True

    class _DummyStar:
        def __init__(self, context):
            self.context = context

    class _SessionController:
        def __init__(self):
            self.stopped = False

        def stop(self):
            self.stopped = True

        def keep(self, timeout=60, reset_timeout=True):
            pass

    # Configurable reply queue used by async handler tests
    waiter_mod._queued_replies = []
    waiter_mod._raise_timeout = False
    waiter_mod._sent_replies = []

    def _session_waiter(timeout=60, record_history_chains=False):
        def decorator(fn):
            async def runner(event):
                if waiter_mod._raise_timeout:
                    raise TimeoutError()
                ctrl = _SessionController()
                for reply_text in list(waiter_mod._queued_replies):
                    if ctrl.stopped:
                        break
                    reply_evt = _DummyEvent(reply_text)
                    await fn(ctrl, reply_evt)
                    waiter_mod._sent_replies.extend(reply_evt.sent)

            return runner

        return decorator

    api_mod.AstrBotConfig = dict
    api_mod.logger = _DummyLogger()
    event_mod.AstrMessageEvent = _DummyEvent
    event_mod.filter = _DummyFilter
    star_mod.Context = object
    star_mod.Star = _DummyStar
    waiter_mod.SessionController = _SessionController
    waiter_mod.session_waiter = _session_waiter

    sys.modules["astrbot"] = astrbot_mod
    sys.modules["astrbot.api"] = api_mod
    sys.modules["astrbot.api.event"] = event_mod
    sys.modules["astrbot.api.star"] = star_mod
    sys.modules["astrbot.core"] = core_mod
    sys.modules["astrbot.core.utils"] = utils_mod
    sys.modules["astrbot.core.utils.session_waiter"] = waiter_mod


_install_astrbot_stubs()

from cloud115_client import (  # noqa: E402
    Cloud115Client,
    Cloud115Error,
    OfflineSubmitResult115,
    OfflineTaskResult115,
    sanitize_cookie,
)
from main import (  # noqa: E402
    Pansou115Plugin,
    TargetDirEntry,
    extract_command_keyword,
    extract_natural_keyword,
    extract_offline_links,
    format_dir_prompt,
    get_configured_cloud_types,
    get_configured_dirs,
    is_cancel_command,
    parse_dir_choice,
    parse_dir_entry,
    parse_selection,
)
from pansou_client import (  # noqa: E402
    PanSouClient,
    PanSouError,
    PanSouResource,
    format_cloud_type,
    infer_cloud_type,
    normalize_base_url,
    parse_115_link,
)
from text_encoding import repair_mojibake  # noqa: E402


class TestHelpers(unittest.TestCase):
    def test_normalize_base_url(self):
        self.assertEqual(normalize_base_url("http://127.0.0.1:8888/"), "http://127.0.0.1:8888")
        self.assertEqual(normalize_base_url("127.0.0.1:8888/api/search"), "http://127.0.0.1:8888")
        self.assertEqual(normalize_base_url("https://so.example.com/api/"), "https://so.example.com")
        with self.assertRaises(PanSouError):
            normalize_base_url("")

    def test_parse_115_link(self):
        self.assertEqual(
            parse_115_link("https://115.com/s/sw60op83nuc?password=y909#"),
            ("sw60op83nuc", "y909"),
        )
        self.assertEqual(
            parse_115_link("https://115cdn.com/s/abc12345", fallback_password="abcd"),
            ("abc12345", "abcd"),
        )
        self.assertEqual(
            parse_115_link("https://anxia.com/s/xyz999", note="资源名 提取码：q1w2"),
            ("xyz999", "q1w2"),
        )
        self.assertEqual(parse_115_link("https://pan.quark.cn/s/abcdef"), ("", ""))

    def test_sanitize_cookie(self):
        self.assertEqual(
            sanitize_cookie('Cookie: "UID=1; CID=2;\nSEID=3"'),
            "UID=1; CID=2; SEID=3",
        )
        self.assertEqual(
            sanitize_cookie("Cookie: UID=1; CID=2; SEID=3\n"),
            "UID=1; CID=2; SEID=3",
        )

    def test_natural_and_command_keyword_extraction(self):
        self.assertEqual(extract_natural_keyword("用盘搜找一下 流浪地球"), "流浪地球")
        self.assertEqual(extract_natural_keyword("用盘搜找一下流浪地球2"), "流浪地球2")
        self.assertEqual(extract_natural_keyword("帮我用盘搜搜一下 三体 4K"), "三体 4K")
        self.assertEqual(extract_natural_keyword("盘搜找一下 庆余年"), "庆余年")
        self.assertEqual(extract_natural_keyword("盘搜 流浪地球"), "")

        self.assertEqual(extract_command_keyword("/盘搜 流浪地球 2023"), "流浪地球 2023")
        self.assertEqual(extract_command_keyword("/pansou 沙丘2"), "沙丘2")
        self.assertEqual(extract_command_keyword("盘搜 找一下 繁花"), "繁花")

    def test_parse_selection_and_cancel(self):
        self.assertEqual(parse_selection("1", 5), [1])
        self.assertEqual(parse_selection("1 3, 2、3", 5), [1, 3, 2])
        self.assertTrue(is_cancel_command("取消"))
        self.assertTrue(is_cancel_command("Cancel"))
        with self.assertRaises(ValueError):
            parse_selection("0", 5)
        with self.assertRaises(ValueError):
            parse_selection("6", 5)
        with self.assertRaises(ValueError):
            parse_selection("abc", 5)

    def test_target_dir_parsing_and_choice(self):
        self.assertEqual(
            parse_dir_entry("电影|/影视/电影"),
            TargetDirEntry(label="电影", target="/影视/电影"),
        )
        self.assertEqual(
            parse_dir_entry("0"),
            TargetDirEntry(label="/ (根目录)", target="0"),
        )
        dirs = get_configured_dirs(
            {
                "target_dirs": [
                    "电影|/影视/电影",
                    "/影视/剧集",
                    "/影视/电影",
                    "   ",
                ]
            }
        )
        self.assertEqual(
            dirs,
            [
                TargetDirEntry(label="电影", target="/影视/电影"),
                TargetDirEntry(label="/影视/剧集", target="/影视/剧集"),
            ],
        )
        # Legacy fallback
        self.assertEqual(
            get_configured_dirs({"target_dir": "/旧配置目录"}),
            [TargetDirEntry(label="/旧配置目录", target="/旧配置目录")],
        )
        self.assertEqual(parse_dir_choice("2", dirs).target, "/影视/剧集")
        self.assertEqual(parse_dir_choice("/临时/纪录片", dirs).target, "/临时/纪录片")
        with self.assertRaises(ValueError):
            parse_dir_choice("9", dirs)
        with self.assertRaises(ValueError):
            parse_dir_choice("不存在", dirs)

    def test_mojibake_repair_for_config_paths_and_prompts(self):
        def double_mojibake(text: str) -> str:
            return text.encode("utf-8").decode("latin-1").encode("utf-8").decode("latin-1")

        self.assertEqual(repair_mojibake(double_mojibake("未完结")), "未完结")
        self.assertEqual(repair_mojibake("/Media/Ã¦ÂœÂªÃ¥Â®ÂŒÃ§Â»Â“"), "/Media/未完结")
        self.assertEqual(repair_mojibake("FranÃ§ois"), "François")
        self.assertEqual(repair_mojibake("/影视/电影"), "/影视/电影")
        self.assertEqual(repair_mojibake("café"), "café")

        dirs = get_configured_dirs(
            {
                "target_dirs": [
                    "/9KG",
                    "/Media/" + double_mojibake("未完结"),
                    "/Media/" + double_mojibake("已完结"),
                    "/Media/" + double_mojibake("电影"),
                ]
            }
        )
        self.assertEqual(
            [entry.target for entry in dirs],
            ["/9KG", "/Media/未完结", "/Media/已完结", "/Media/电影"],
        )
        prompt = format_dir_prompt(1, dirs, 360)
        self.assertIn("2. /Media/未完结", prompt)
        self.assertIn("4. /Media/电影", prompt)
        self.assertNotIn("Ã", prompt)

    def test_extract_offline_links(self):
        msg = (
            "帮我云上传这俩：\n"
            "magnet:?xt=urn:btih:0123456789ABCDEF0123456789ABCDEF01234567&dn=TestMovie\n"
            "ed2k://|file|My Movie (2024).mkv|1048576|0123456789ABCDEF0123456789ABCDEF|/\n"
            "magnet:?xt=urn:btih:0123456789ABCDEF0123456789ABCDEF01234567&dn=TestMovie"
        )
        links = extract_offline_links(msg)
        self.assertEqual(
            links,
            [
                "magnet:?xt=urn:btih:0123456789ABCDEF0123456789ABCDEF01234567&dn=TestMovie",
                "ed2k://|file|My Movie (2024).mkv|1048576|0123456789ABCDEF0123456789ABCDEF|/",
            ],
        )

    def test_cloud_type_helpers(self):
        self.assertEqual(format_cloud_type("115"), "115网盘")
        self.assertEqual(format_cloud_type("quark"), "夸克网盘")
        self.assertEqual(format_cloud_type("custom_pan"), "custom_pan")
        self.assertEqual(infer_cloud_type("https://pan.quark.cn/s/abc"), "quark")
        self.assertEqual(infer_cloud_type("https://pan.baidu.com/s/123?pwd=abcd"), "baidu")
        self.assertEqual(infer_cloud_type("magnet:?xt=urn:btih:deadbeef"), "magnet")
        self.assertEqual(
            get_configured_cloud_types({"cloud_types": ["115", " Quark ", "115", ""]}),
            ["115", "quark"],
        )
        self.assertEqual(get_configured_cloud_types({"cloud_types": "baidu, magnet"}), ["baidu", "magnet"])
        self.assertEqual(get_configured_cloud_types({}), ["115", "magnet"])
        self.assertEqual(get_configured_cloud_types({"cloud_types": []}), ["115", "magnet"])


class TestPanSouClient(unittest.IsolatedAsyncioTestCase):
    async def test_search_with_auth_and_dedupe(self):
        calls = []

        async def fake_request(method, url, json_body=None, headers=None):
            calls.append((method, url, json_body, headers))
            if url.endswith("/api/auth/login"):
                return 200, json.dumps({"code": 200, "data": {"token": "jwt-123"}})
            if url.endswith("/api/search"):
                if (headers or {}).get("Authorization") != "Bearer jwt-123":
                    return 401, json.dumps({"message": "unauthorized"})
                return 200, json.dumps(
                    {
                        "code": 200,
                        "data": {
                            "merged_by_type": {
                                "115": [
                                    {
                                        "url": "https://115.com/s/sw111111?password=abcd",
                                        "password": "",
                                        "note": "流浪地球2 4K\n更多介绍",
                                        "source": "tg:movie",
                                        "datetime": "2026-06-10T12:00:00Z",
                                    },
                                    {
                                        "url": "https://115.com/s/sw111111?password=abcd",
                                        "password": "abcd",
                                        "note": "重复条目的过滤测试",
                                    },
                                    {
                                        "url": "https://115cdn.com/s/sw222222",
                                        "password": "9999",
                                        "note": "流浪地球1 高码率",
                                        "source": "plugin:x",
                                    },
                                ]
                            }
                        },
                    }
                )
            return 404, "{}"

        client = PanSouClient(
            base_url="http://127.0.0.1:8888",
            username="admin",
            password="secret",
            request_fn=fake_request,
        )
        items = await client.search_115("流浪地球", max_results=10)
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0].index, 1)
        self.assertEqual(items[0].share_code, "sw111111")
        self.assertEqual(items[0].password, "abcd")
        self.assertEqual(items[0].title, "流浪地球2 4K")
        self.assertEqual(items[1].index, 2)
        self.assertEqual(items[1].share_code, "sw222222")
        self.assertEqual(items[1].password, "9999")
        self.assertEqual(calls[0][1], "http://127.0.0.1:8888/api/auth/login")
        self.assertEqual(calls[1][1], "http://127.0.0.1:8888/api/search")

    async def test_search_defaults_to_115_and_magnet_with_115_first(self):
        calls = []

        async def fake_request(method, url, json_body=None, headers=None):
            calls.append((method, url, json_body))
            return 200, json.dumps(
                {
                    "code": 0,
                    "data": {
                        "merged_by_type": {
                            "baidu": [
                                {
                                    "url": "https://pan.baidu.com/s/1aaa?pwd=b111",
                                    "note": "百度资源1",
                                },
                            ],
                            "quark": [
                                {
                                    "url": "https://pan.quark.cn/s/q111",
                                    "password": "qpwd",
                                    "note": "夸克资源1",
                                },
                            ],
                            "magnet": [
                                {
                                    "url": "magnet:?xt=urn:btih:0123456789ABCDEF0123456789ABCDEF01234567&dn=Movie.2025.mkv",
                                    "note": "",
                                },
                                {
                                    "url": "magnet:?xt=urn:btih:FEDCBA9876543210FEDCBA9876543210FEDCBA98&dn=Movie2.mkv",
                                    "note": "磁力2",
                                },
                            ],
                            "115": [
                                {
                                    "url": "https://115.com/s/sw333?password=115p",
                                    "note": "115资源1",
                                },
                                {
                                    "url": "https://115.com/s/sw444",
                                    "password": "2222",
                                    "note": "115资源2",
                                },
                            ],
                        }
                    },
                }
            )

        client = PanSouClient(base_url="http://127.0.0.1:8888", request_fn=fake_request)
        items = await client.search("Movie", max_results=3)
        self.assertEqual(calls[0][2]["cloud_types"], ["115", "magnet"])
        self.assertEqual(len(items), 3)
        self.assertEqual([it.index for it in items], [1, 2, 3])
        # Only 115 and magnet are kept; all 115 items come strictly before magnet items
        self.assertEqual([it.cloud_type for it in items], ["115", "115", "magnet"])
        self.assertEqual(items[0].share_code, "sw333")
        self.assertEqual(items[1].share_code, "sw444")
        self.assertEqual(items[2].title, "Movie.2025.mkv")

    async def test_search_from_results_shape_filters_and_prioritizes_115(self):
        async def fake_request(method, url, json_body=None, headers=None):
            return 200, json.dumps(
                {
                    "code": 200,
                    "data": {
                        "results": [
                            {
                                "title": "三体全集",
                                "channel": "tg:scifi",
                                "datetime": "2026-06-01T10:00:00Z",
                                "links": [
                                    {"type": "aliyun", "url": "https://www.alipan.com/s/ali123", "password": "abcd"},
                                    {"type": "magnet", "url": "magnet:?xt=urn:btih:1111111111111111111111111111111111111111", "password": ""},
                                    {"type": "quark", "url": "https://pan.quark.cn/s/qk999", "password": ""},
                                    {"type": "115", "url": "https://115.com/s/sw777?password=xyz1", "password": ""},
                                ],
                            }
                        ]
                    },
                }
            )

        client = PanSouClient(base_url="http://127.0.0.1:8888", request_fn=fake_request)
        items = await client.search("三体", max_results=10)
        self.assertEqual(len(items), 2)
        self.assertEqual([it.cloud_type for it in items], ["115", "magnet"])
        self.assertEqual(items[0].share_code, "sw777")
        self.assertEqual(items[0].password, "xyz1")
        self.assertEqual(items[1].source, "tg:scifi")

    async def test_search_repairs_mojibake_in_response(self):
        def double_mojibake(text: str) -> str:
            return text.encode("utf-8").decode("latin-1").encode("utf-8").decode("latin-1")

        async def fake_request(method, url, json_body=None, headers=None):
            return 200, json.dumps(
                {
                    "code": 200,
                    "data": {
                        "merged_by_type": {
                            "115": [
                                {
                                    "url": "https://115.com/s/sw555?password=abcd",
                                    "note": double_mojibake("未完结") + " 4K",
                                    "source": double_mojibake("测试来源"),
                                }
                            ]
                        }
                    },
                },
                ensure_ascii=False,
            )

        client = PanSouClient(base_url="http://127.0.0.1:8888", request_fn=fake_request)
        items = await client.search("测试", max_results=10)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].title, "未完结 4K")
        self.assertEqual(items[0].source, "测试来源")


class TestCloud115Client(unittest.IsolatedAsyncioTestCase):
    async def test_resolve_create_dir_and_receive_share(self):
        calls = []

        async def fake_115(method, url, params=None, data=None, headers=None):
            calls.append((method, url, params, data))
            if "files/getid" in url:
                path = params["path"]
                if path == "/盘搜转存":
                    return 200, json.dumps({"state": True, "id": "1001"})
                return 200, json.dumps({"state": False, "error": "该路径不存在", "errNo": 20001})
            if "files/add" in url:
                self.assertEqual(data["pid"], "1001")
                self.assertEqual(data["cname"], "电影")
                return 200, json.dumps({"state": True, "cid": "1002"})
            if "share/snap" in url:
                return 200, json.dumps(
                    {
                        "state": True,
                        "data": {
                            "userinfo": {"user_id": "88888"},
                            "shareinfo": {"share_title": "流浪地球合集"},
                            "list": [
                                {"fid": "", "cid": "55501", "n": "流浪地球目录", "s": 0},
                                {"fid": "55502", "cid": "55501", "n": "字幕.srt", "s": 1024},
                            ],
                            "count": 2,
                        },
                    }
                )
            if "share/receive" in url:
                return 200, json.dumps({"state": True})
            return 404, "{}"

        client = Cloud115Client(cookie="UID=1; CID=2; SEID=3", request_fn=fake_115)
        result = await client.receive_share(
            share_code="sw111111",
            receive_code="abcd",
            target_dir="/盘搜转存/电影",
        )
        self.assertEqual(result.target_cid, "1002")
        self.assertEqual(result.item_count, 2)
        self.assertEqual(result.share_title, "流浪地球合集")

        receive_call = [c for c in calls if "share/receive" in c[1]][0]
        self.assertEqual(receive_call[3]["file_id"], "55501,55502")
        self.assertEqual(receive_call[3]["cid"], "1002")
        self.assertEqual(receive_call[3]["user_id"], "88888")

    async def test_missing_cookie_raises(self):
        with self.assertRaises(Cloud115Error):
            Cloud115Client(cookie="   ")

    async def test_share_snapshot_repairs_mojibake(self):
        def double_mojibake(text: str) -> str:
            return text.encode("utf-8").decode("latin-1").encode("utf-8").decode("latin-1")

        async def fake_115(method, url, params=None, data=None, headers=None):
            return 200, json.dumps(
                {
                    "state": True,
                    "data": {
                        "userinfo": {"user_id": "88888"},
                        "shareinfo": {"share_title": double_mojibake("未完结合集")},
                        "list": [
                            {
                                "fid": "55502",
                                "cid": "55501",
                                "n": double_mojibake("测试目录") + ".mkv",
                                "s": 1024,
                            }
                        ],
                        "count": 1,
                    },
                },
                ensure_ascii=False,
            )

        client = Cloud115Client(cookie="UID=1; CID=2; SEID=3", request_fn=fake_115)
        snap = await client.get_share_snap("sw111111")
        self.assertEqual(snap.share_title, "未完结合集")
        self.assertEqual(snap.items[0].name, "测试目录.mkv")

    async def test_add_offline_urls(self):
        calls = []

        async def fake_115(method, url, params=None, data=None, headers=None):
            calls.append((method, url, params, data))
            if (params or {}).get("ct") == "offline":
                return 200, json.dumps(
                    {
                        "state": True,
                        "data": {
                            "user_id": 123456,
                            "sign": "sign-xyz",
                            "time": 1710000000,
                        },
                    }
                )
            if "files/getid" in url:
                return 200, json.dumps({"state": True, "id": "2002"})
            if "add_task_urls" in url:
                return 200, json.dumps(
                    {
                        "state": True,
                        "errcode": 0,
                        "result": [
                            {
                                "url": data["url[0]"],
                                "name": "TestMovie.mkv",
                                "info_hash": "hash1",
                                "errcode": 0,
                            },
                            {
                                "url": data["url[1]"],
                                "name": "Sample.mkv",
                                "info_hash": "hash2",
                                "errcode": 10008,
                                "error_msg": "任务已存在",
                            },
                        ],
                    }
                )
            return 404, "{}"

        client = Cloud115Client(cookie="UID=123456_A1; CID=2; SEID=3", request_fn=fake_115)
        res = await client.add_offline_urls(
            [
                "magnet:?xt=urn:btih:0123456789ABCDEF0123456789ABCDEF01234567",
                "ed2k://|file|Sample.mkv|1024|0123456789ABCDEF0123456789ABCDEF|/",
            ],
            target_dir="/影视",
        )
        self.assertEqual(res.target_cid, "2002")
        self.assertEqual(len(res.tasks), 2)
        self.assertTrue(res.tasks[0].success)
        self.assertEqual(res.tasks[0].name, "TestMovie.mkv")
        self.assertFalse(res.tasks[1].success)
        self.assertEqual(res.tasks[1].error, "任务已存在")

        add_call = [c for c in calls if "add_task_urls" in c[1]][0]
        self.assertEqual(add_call[3]["uid"], "123456")
        self.assertEqual(add_call[3]["sign"], "sign-xyz")
        self.assertEqual(add_call[3]["wp_path_id"], "2002")


class TestPluginEndToEnd(unittest.IsolatedAsyncioTestCase):
    async def test_natural_search_select_and_transfer(self):
        from astrbot.api.event import AstrMessageEvent
        import astrbot.core.utils.session_waiter as waiter_mod

        fake_resources = [
            PanSouResource(
                index=1,
                title="沙丘2 4K",
                url="https://115.com/s/sw999?password=1234",
                share_code="sw999",
                password="1234",
                source="tg:test",
                cloud_type="115",
            )
        ]

        class _FakePanSou:
            base_url = "http://127.0.0.1:8888"

            def __init__(self, resources):
                self.resources = resources
                self.last_cloud_types = "unset"

            async def search(self, keyword, max_results=10, cloud_types=None):
                self.last_cloud_types = cloud_types
                return self.resources

            async def close(self):
                pass

        class _Fake115:
            def __init__(self):
                self.transferred_dirs = []

            async def resolve_or_create_dir(self, target_dir):
                return f"cid:{target_dir}"

            async def receive_share(self, share_code, receive_code, target_dir, target_cid=None):
                from cloud115_client import TransferResult115

                self.transferred_dirs.append(target_dir)
                return TransferResult115(
                    share_code=share_code,
                    share_title="沙丘2 4K",
                    item_count=1,
                    target_cid=target_cid or f"cid:{target_dir}",
                    target_dir=target_dir,
                )

            async def close(self):
                pass

        fake_115 = _Fake115()
        plugin = Pansou115Plugin(
            context=object(),
            config={
                "pansou_url": "http://127.0.0.1:8888",
                "cookie_115": "UID=1; CID=2; SEID=3",
                "target_dirs": ["/影视"],
                "max_results": 10,
                "select_timeout": 60,
            },
        )
        plugin._pansou_client = _FakePanSou(fake_resources)
        plugin._pansou_cfg_key = ("http://127.0.0.1:8888", "", "", "", 20)
        plugin._create_115_client = lambda: fake_115

        # 1. Single configured directory -> transfers directly without asking
        waiter_mod._raise_timeout = False
        waiter_mod._queued_replies = ["无效输入", "1"]
        waiter_mod._sent_replies = []

        event = AstrMessageEvent("用盘搜找一下 沙丘2")
        yielded = [res.text async for res in plugin.on_natural_search(event)]

        self.assertTrue(event.stopped)
        self.assertEqual(len(yielded), 1)
        self.assertIn("沙丘2 4K", yielded[0])
        self.assertEqual(len(waiter_mod._sent_replies), 2)
        self.assertIn("未识别到有效序号", waiter_mod._sent_replies[0])
        self.assertIn("已转存 1 个项目", waiter_mod._sent_replies[1])
        self.assertEqual(fake_115.transferred_dirs, ["/影视"])

        # 2. Multiple configured directories -> asks user which directory to use
        plugin.config["target_dirs"] = ["电影|/影视/电影", "/影视/剧集"]
        fake_115.transferred_dirs.clear()
        waiter_mod._queued_replies = ["1", "99", "2"]
        waiter_mod._sent_replies = []

        multi_event = AstrMessageEvent("用盘搜找一下 沙丘2")
        multi_yielded = [res.text async for res in plugin.on_natural_search(multi_event)]
        self.assertEqual(len(multi_yielded), 1)
        self.assertEqual(len(waiter_mod._sent_replies), 3)
        self.assertIn("请选择要转存到的 115 目录", waiter_mod._sent_replies[0])
        self.assertIn("1. 电影 (/影视/电影)", waiter_mod._sent_replies[0])
        self.assertIn("2. /影视/剧集", waiter_mod._sent_replies[0])
        self.assertIn("超出范围", waiter_mod._sent_replies[1])
        self.assertIn("目标目录：/影视/剧集", waiter_mod._sent_replies[2])
        self.assertEqual(fake_115.transferred_dirs, ["/影视/剧集"])

        # 3. Cancel during directory selection
        waiter_mod._queued_replies = ["1", "取消"]
        waiter_mod._sent_replies = []
        cancel_event = AstrMessageEvent("/盘搜 沙丘2")
        cancel_yielded = [r.text async for r in plugin.on_command_search(cancel_event)]
        self.assertEqual(len(cancel_yielded), 1)
        self.assertIn("请选择要转存到的 115 目录", waiter_mod._sent_replies[0])
        self.assertEqual(waiter_mod._sent_replies[1], "已取消本次转存。")

        # 4. Timeout flow
        waiter_mod._raise_timeout = True
        waiter_mod._sent_replies = []
        timeout_event = AstrMessageEvent("用盘搜找一下 沙丘2")
        timeout_yielded = [r.text async for r in plugin.on_natural_search(timeout_event)]
        self.assertEqual(len(timeout_yielded), 2)
        self.assertIn("超时", timeout_yielded[1])

    async def test_all_cloud_results_non_115_and_mixed_selection(self):
        from astrbot.api.event import AstrMessageEvent
        import astrbot.core.utils.session_waiter as waiter_mod

        class _FakePanSou:
            base_url = "http://127.0.0.1:8888"

            def __init__(self, resources):
                self.resources = resources

            async def search(self, keyword, max_results=10, cloud_types=None):
                return self.resources

            async def close(self):
                pass

        class _FakeMixed115:
            def __init__(self):
                self.shared = []
                self.offlined = []

            async def resolve_or_create_dir(self, target_dir):
                return f"cid:{target_dir}"

            async def receive_share(self, share_code, receive_code, target_dir, target_cid=None):
                from cloud115_client import TransferResult115

                self.shared.append((share_code, target_dir))
                return TransferResult115(
                    share_code=share_code,
                    share_title="115片源",
                    item_count=2,
                    target_cid=target_cid or "cid:1",
                    target_dir=target_dir,
                )

            async def add_offline_urls(self, urls, target_dir="/盘搜转存", target_cid=None):
                self.offlined.append((list(urls), target_dir))
                return OfflineSubmitResult115(
                    target_cid=target_cid or "cid:1",
                    target_dir=target_dir,
                    tasks=[
                        OfflineTaskResult115(
                            url=u,
                            name="MagnetMovie.mkv",
                            info_hash="hash1",
                            success=True,
                        )
                        for u in urls
                    ],
                )

            async def close(self):
                pass

        # 1. Only non-transferable results (Quark + Baidu) -> displays results without waiting
        non_115_only = [
            PanSouResource(
                index=1,
                title="三体 夸克版",
                url="https://pan.quark.cn/s/qk1",
                password="q123",
                cloud_type="quark",
            ),
            PanSouResource(
                index=2,
                title="三体 百度版",
                url="https://pan.baidu.com/s/bd1",
                password="b456",
                cloud_type="baidu",
            ),
        ]
        plugin = Pansou115Plugin(
            context=object(),
            config={
                "pansou_url": "http://127.0.0.1:8888",
                "cookie_115": "UID=1; CID=2; SEID=3",
                "target_dirs": ["/影视"],
                "max_results": 10,
                "select_timeout": 60,
            },
        )
        plugin._pansou_client = _FakePanSou(non_115_only)
        plugin._pansou_cfg_key = ("http://127.0.0.1:8888", "", "", "", 20)

        waiter_mod._raise_timeout = True  # Should NOT be reached when nothing is transferable
        waiter_mod._sent_replies = []
        ev_non_115 = AstrMessageEvent("/盘搜 三体")
        yielded_non_115 = [r.text async for r in plugin.on_command_search(ev_non_115)]
        self.assertTrue(ev_non_115.stopped)
        self.assertEqual(len(yielded_non_115), 1)
        self.assertIn("[夸克网盘] 三体 夸克版", yielded_non_115[0])
        self.assertIn("[百度网盘] 三体 百度版", yielded_non_115[0])
        self.assertIn("暂不包含可直接转存到 115", yielded_non_115[0])

        # 2. Mixed results (115 + magnet + quark)
        mixed = [
            PanSouResource(
                index=1,
                title="115片源",
                url="https://115.com/s/sw888?password=abcd",
                share_code="sw888",
                password="abcd",
                cloud_type="115",
            ),
            PanSouResource(
                index=2,
                title="MagnetMovie.mkv",
                url="magnet:?xt=urn:btih:0123456789ABCDEF0123456789ABCDEF01234567",
                cloud_type="magnet",
            ),
            PanSouResource(
                index=3,
                title="夸克片源",
                url="https://pan.quark.cn/s/qk2",
                password="qk88",
                cloud_type="quark",
            ),
        ]
        fake_115 = _FakeMixed115()
        plugin._pansou_client = _FakePanSou(mixed)
        plugin._create_115_client = lambda: fake_115

        waiter_mod._raise_timeout = False
        waiter_mod._queued_replies = ["3", "1 2 3"]
        waiter_mod._sent_replies = []
        ev_mixed = AstrMessageEvent("/盘搜 混合测试")
        yielded_mixed = [r.text async for r in plugin.on_command_search(ev_mixed)]
        self.assertEqual(len(yielded_mixed), 1)
        self.assertIn("[115网盘] 115片源", yielded_mixed[0])
        self.assertIn("[磁力链接] MagnetMovie.mkv", yielded_mixed[0])
        self.assertIn("[夸克网盘] 夸克片源", yielded_mixed[0])

        self.assertEqual(len(waiter_mod._sent_replies), 2)
        self.assertIn("无法转存到 115 网盘", waiter_mod._sent_replies[0])
        self.assertIn("已转存 2 个项目", waiter_mod._sent_replies[1])
        self.assertIn("已提交 115 云上传", waiter_mod._sent_replies[1])
        self.assertIn("已跳过转存", waiter_mod._sent_replies[1])
        self.assertEqual(fake_115.shared, [("sw888", "/影视")])
        self.assertEqual(
            fake_115.offlined,
            [(["magnet:?xt=urn:btih:0123456789ABCDEF0123456789ABCDEF01234567"], "/影视")],
        )

    async def test_offline_magnet_and_ed2k_upload_flows(self):
        from astrbot.api.event import AstrMessageEvent
        import astrbot.core.utils.session_waiter as waiter_mod

        class _FakeOffline115:
            def __init__(self):
                self.submitted = []

            async def add_offline_urls(self, urls, target_dir="/盘搜转存", target_cid=None):
                self.submitted.append((list(urls), target_dir))
                return OfflineSubmitResult115(
                    target_cid=f"cid:{target_dir}",
                    target_dir=target_dir,
                    tasks=[
                        OfflineTaskResult115(
                            url=u,
                            name=f"Task-{idx}",
                            info_hash=f"hash-{idx}",
                            success=True,
                        )
                        for idx, u in enumerate(urls, start=1)
                    ],
                )

            async def close(self):
                pass

        fake_115 = _FakeOffline115()
        plugin = Pansou115Plugin(
            context=object(),
            config={
                "pansou_url": "http://127.0.0.1:8888",
                "cookie_115": "UID=1; CID=2; SEID=3",
                "target_dirs": ["/离线默认"],
                "select_timeout": 60,
                "enable_offline_auto_detect": True,
            },
        )
        plugin._create_115_client = lambda: fake_115

        # 1. Single configured directory -> direct offline upload without asking
        waiter_mod._raise_timeout = False
        waiter_mod._queued_replies = []
        waiter_mod._sent_replies = []
        magnet = "magnet:?xt=urn:btih:0123456789ABCDEF0123456789ABCDEF01234567"
        ed2k = "ed2k://|file|Demo.mkv|2048|0123456789ABCDEF0123456789ABCDEF|/"
        ev_single = AstrMessageEvent(f"{magnet}\n{ed2k}")
        res_single = [r.text async for r in plugin.on_offline_links_message(ev_single)]
        self.assertTrue(ev_single.stopped)
        self.assertEqual(len(res_single), 1)
        self.assertIn("115 云上传任务提交结果", res_single[0])
        self.assertIn("Task-1", res_single[0])
        self.assertIn("Task-2", res_single[0])
        self.assertEqual(fake_115.submitted, [([magnet, ed2k], "/离线默认")])

        # 2. Multiple configured directories -> prompts user and uploads to chosen directory
        plugin.config["target_dirs"] = ["电影|/影视/电影", "/影视/剧集"]
        fake_115.submitted.clear()
        waiter_mod._queued_replies = ["1"]
        waiter_mod._sent_replies = []
        ev_multi = AstrMessageEvent(f"/云上传 {ed2k}")
        res_multi = [r.text async for r in plugin.on_offline_command(ev_multi)]
        self.assertTrue(ev_multi.stopped)
        self.assertEqual(len(res_multi), 1)
        self.assertIn("检测到 1 条离线链接，请选择要云上传到的 115 目录", res_multi[0])
        self.assertEqual(len(waiter_mod._sent_replies), 1)
        self.assertIn("目标目录：电影", waiter_mod._sent_replies[0])
        self.assertEqual(fake_115.submitted, [([ed2k], "/影视/电影")])


if __name__ == "__main__":
    unittest.main()

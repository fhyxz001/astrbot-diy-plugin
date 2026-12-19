from __future__ import annotations

import base64
import json
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.client import MengyuApiClient  # noqa: E402
from core.errors import ApiError, ConfigError  # noqa: E402

PNG_BYTES = (
    b"\x89PNG\r\n\x1a\n"
    b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89"
)
PNG_B64 = base64.b64encode(PNG_BYTES).decode("ascii")
BASE_URL = "https://sd.exacg.cc"


class MengyuApiClientTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.requests: list[httpx.Request] = []

    async def test_generate_sends_expected_payload_and_downloads_url(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            if request.url.path == "/api/v1/generate_image":
                return httpx.Response(
                    200,
                    json={
                        "success": True,
                        "image_url": "https://cdn.example.com/out.png",
                        "seed": 999,
                    },
                )
            if str(request.url) == "https://cdn.example.com/out.png":
                return httpx.Response(
                    200,
                    content=PNG_BYTES,
                    headers={"content-type": "image/png"},
                )
            return httpx.Response(404)

        client = MengyuApiClient(
            BASE_URL,
            "my-secret-key",
            transport=httpx.MockTransport(handler),
        )
        try:
            images = await client.generate(
                "a beautiful anime girl",
                negative_prompt="blurry",
                width=768,
                height=1024,
                steps=25,
                cfg=6.5,
                model_index=2,
                seed=123,
            )
        finally:
            await client.close()

        self.assertEqual(len(images), 1)
        self.assertEqual(images[0].data, PNG_BYTES)
        self.assertEqual(images[0].source, "https://cdn.example.com/out.png")
        self.assertEqual(images[0].seed, 999)

        api_req, cdn_req = self.requests
        self.assertEqual(api_req.method, "POST")
        self.assertEqual(api_req.url.path, "/api/v1/generate_image")
        self.assertEqual(api_req.headers["authorization"], "Bearer my-secret-key")
        self.assertNotIn("authorization", cdn_req.headers)
        self.assertEqual(
            json.loads(api_req.content),
            {
                "prompt": "a beautiful anime girl",
                "negative_prompt": "blurry",
                "width": 768,
                "height": 1024,
                "steps": 25,
                "cfg": 6.5,
                "model_index": 2,
                "seed": 123,
            },
        )

    async def test_qwen_edit_includes_image_source(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            return httpx.Response(200, json={"data": [{"b64_json": PNG_B64}]})

        client = MengyuApiClient(
            BASE_URL,
            "my-secret-key",
            transport=httpx.MockTransport(handler),
        )
        try:
            images = await client.generate(
                "make the background more colorful",
                model_index=15,
                image_source="https://example.com/input.jpg",
            )
        finally:
            await client.close()

        self.assertEqual(len(images), 1)
        body = json.loads(self.requests[0].content)
        self.assertEqual(body["model_index"], 15)
        self.assertEqual(body["image_source"], "https://example.com/input.jpg")

    async def test_validation_and_error_handling(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                401,
                json={"error": {"message": "invalid api key"}},
            )

        client = MengyuApiClient(
            BASE_URL,
            "bad-key",
            transport=httpx.MockTransport(handler),
        )
        try:
            with self.assertRaises(ConfigError):
                await client.generate("cat", model_index=999)
            with self.assertRaises(ConfigError):
                await client.generate("cat", model_index=16)
            with self.assertRaises(ConfigError):
                await client.generate("edit", model_index=15)
            with self.assertRaises(ApiError) as ctx:
                await client.generate("cat")
            self.assertEqual(ctx.exception.status_code, 401)
            self.assertIn("鉴权失败", str(ctx.exception))
        finally:
            await client.close()

    async def test_json_logical_error_body(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={"success": False, "message": "积分不足"},
            )

        client = MengyuApiClient(
            BASE_URL,
            "ok-key",
            transport=httpx.MockTransport(handler),
        )
        try:
            with self.assertRaises(ApiError) as ctx:
                await client.generate("cat")
            self.assertIn("积分不足", str(ctx.exception))
        finally:
            await client.close()

    async def test_broken_proxy_env_falls_back_to_direct(self) -> None:
        real_client = httpx.AsyncClient
        seen: list[bool | None] = []

        def factory(*args, **kwargs):
            seen.append(kwargs.get("trust_env"))
            if kwargs.get("trust_env"):
                raise httpx.InvalidURL("Invalid port: ':1]'")
            return real_client(*args, **kwargs)

        with patch("core.client.httpx.AsyncClient", side_effect=factory):
            client = MengyuApiClient(BASE_URL, "key")
            try:
                self.assertEqual(seen, [True, False, False])
                self.assertIsInstance(client._http, real_client)
            finally:
                await client.close()

    async def test_cloudflare_403_and_zerogpu_500_messages(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            if body.get("model_index") == 1:
                return httpx.Response(
                    500,
                    json={
                        "error": "图像生成失败: 生成失败：You have exceeded your ZeroGPU runs limit. Authenticate with a Hugging Face token for more quota"
                    },
                )
            return httpx.Response(
                403,
                text="<html><title>Just a moment...</title></html>",
                headers={
                    "content-type": "text/html; charset=UTF-8",
                    "cf-mitigated": "challenge",
                    "cf-ray": "abc123-NRT",
                },
            )

        client = MengyuApiClient(
            BASE_URL,
            "my-secret-key",
            transport=httpx.MockTransport(handler),
        )
        try:
            with self.assertRaises(ApiError) as cf_ctx:
                await client.generate("cat", model_index=0)
            self.assertIn("Cloudflare", str(cf_ctx.exception))
            self.assertIn("NRT", str(cf_ctx.exception))
            self.assertNotIn("API Key", str(cf_ctx.exception))

            with self.assertRaises(ApiError) as zg_ctx:
                await client.generate("cat", model_index=1)
            self.assertIn("ZeroGPU", str(zg_ctx.exception))
            self.assertIn("代理", str(zg_ctx.exception))
        finally:
            await client.close()

    async def test_check_proxy_reports_cf_block_pass_and_masks_proxy_creds(self) -> None:
        def ok_handler(request: httpx.Request) -> httpx.Response:
            if request.url.host == "huggingface.co":
                return httpx.Response(200, text="User-agent: *")
            return httpx.Response(
                400,
                json={"error": "prompt不能为空"},
                headers={"cf-ray": "a6c72549ed350a83-SJC"},
            )

        with patch.dict(
            os.environ,
            {"HTTPS_PROXY": "http://user:secretpass@127.0.0.1:7890"},
            clear=False,
        ):
            client = MengyuApiClient(
                BASE_URL,
                "my-secret-key",
                transport=httpx.MockTransport(ok_handler),
                trust_env=True,
            )
            try:
                report = await client.check_proxy()
                ok, short = await client.check_connection()
            finally:
                await client.close()

        self.assertTrue(report.ok)
        self.assertTrue(ok)
        self.assertEqual(report.cf_node, "SJC")
        self.assertIn("SJC", short)
        formatted = report.format_report()
        self.assertIn("***@127.0.0.1:7890", formatted)
        self.assertNotIn("secretpass", formatted)

        def cf_handler(request: httpx.Request) -> httpx.Response:
            if request.url.host == "huggingface.co":
                return httpx.Response(200, text="ok")
            return httpx.Response(
                403,
                text="<html><title>Just a moment...</title></html>",
                headers={
                    "content-type": "text/html",
                    "cf-mitigated": "challenge",
                    "cf-ray": "xyz-NRT",
                },
            )

        blocked_client = MengyuApiClient(
            BASE_URL,
            "my-secret-key",
            transport=httpx.MockTransport(cf_handler),
        )
        try:
            blocked_report = await blocked_client.check_proxy()
            blocked_ok, _ = await blocked_client.check_connection()
        finally:
            await blocked_client.close()

        self.assertFalse(blocked_report.api_ok)
        self.assertFalse(blocked_ok)
        self.assertTrue(blocked_report.api_probe.cf_blocked)
        self.assertIn("Cloudflare", blocked_report.format_report())
        self.assertIn("NRT", blocked_report.format_report())

    async def test_explicit_proxy_config_and_invalid_proxy_handling(self) -> None:
        def ok_handler(request: httpx.Request) -> httpx.Response:
            if request.url.host == "huggingface.co":
                return httpx.Response(200, text="ok")
            return httpx.Response(400, json={"error": "empty"})

        client = MengyuApiClient(
            BASE_URL,
            "my-secret-key",
            transport=httpx.MockTransport(ok_handler),
            proxy="192.168.1.13:7890",
        )
        try:
            self.assertEqual(client.proxy_url, "http://192.168.1.13:7890")
            self.assertFalse(client.trust_env_active)
            self.assertEqual(client.proxy_error, "")
            report = await client.check_proxy()
            self.assertIn("插件指定代理（http://192.168.1.13:7890）", report.format_report())
        finally:
            await client.close()

        bad_client = MengyuApiClient(BASE_URL, "my-secret-key", proxy="ftp://bad-proxy:21")
        try:
            self.assertTrue(bad_client.proxy_error)
            bad_report = await bad_client.check_proxy()
            self.assertFalse(bad_report.api_ok)
            self.assertIn("无效", bad_report.api_probe.summary)
            with self.assertRaises(ConfigError):
                await bad_client.generate("cat")
        finally:
            await bad_client.close()

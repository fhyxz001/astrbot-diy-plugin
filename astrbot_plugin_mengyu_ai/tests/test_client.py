from __future__ import annotations

import base64
import json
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

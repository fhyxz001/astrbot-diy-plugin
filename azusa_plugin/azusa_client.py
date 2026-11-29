"""Azusa PT Agent API 客户端

实现 SKILL.md 中的约定：
- 单一入口 agent.php，以 action 区分能力
- HMAC-SHA256 请求签名（7 段待签名串，空段保留空行）
- 设备授权流程（device.authorize / device.token）
- 统一响应信封 {ret, msg, data}
"""

import hashlib
import hmac
import json
import secrets
import time
from urllib.parse import quote

import aiohttp

BASE_URL = "https://azusa.wiki/agent.php"
SIGN_PATH = "/agent.php"

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

ERROR_HINTS = {
    4004: "参数缺失或非法，请检查命令格式后重试",
    4010: "请求缺少签名头（插件内部错误）",
    4011: "本机时间与服务器偏差过大，请校准系统时间后重试",
    4012: "签名 Nonce 重放，请稍后重试",
    4013: "凭证无效、已吊销或已过期，请重新执行「azusa 授权」",
    4014: "签名不匹配（插件内部错误）",
    4030: "账号被禁用或挂起，请联系站点管理组",
    4031: "权限不足或该接口已关闭",
    4290: "触发站点限流/冷却，请稍后再试",
    5000: "站点服务端异常，请稍后重试",
}


class AzusaAPIError(Exception):
    """站点返回 ret != 0 或响应无法解析时抛出"""

    def __init__(self, ret: int, msg: str):
        super().__init__(f"[{ret}] {msg}")
        self.ret = ret
        self.msg = msg

    @property
    def hint(self) -> str:
        return ERROR_HINTS.get(self.ret, self.msg)


def _rfc3986(v) -> str:
    """RFC3986 百分号编码（空格为 %20）"""
    return quote(str(v), safe="-_.~")


def _check_envelope(payload) -> dict:
    if not isinstance(payload, dict):
        raise AzusaAPIError(5000, "响应格式异常")
    if payload.get("ret") != 0:
        raise AzusaAPIError(int(payload.get("ret", -1)), str(payload.get("msg", "未知错误")))
    return payload.get("data") or {}


async def _post_unsigned(
    action: str,
    body_params: dict,
    timeout: float = 30.0,
    user_agent: str = "",
    session: aiohttp.ClientSession | None = None,
) -> dict:
    """免签名的 action（device.authorize / device.token）"""
    body = json.dumps(body_params, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if user_agent:
        headers["User-Agent"] = user_agent

    owns_session = session is None
    if owns_session:
        session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout))

    try:
        async with session.post(
            BASE_URL + "?action=" + _rfc3986(action), data=body, headers=headers
        ) as resp:
            try:
                payload = await resp.json(content_type=None)
            except Exception:
                raise AzusaAPIError(5000, f"HTTP {resp.status}，响应解析失败")
    except aiohttp.ClientError as e:
        raise AzusaAPIError(5000, f"网络请求失败：{e}")
    finally:
        if owns_session:
            await session.close()
    return _check_envelope(payload)


async def device_authorize(
    client_name: str,
    scopes: str = "*",
    timeout: float = 30.0,
    user_agent: str = "",
    session: aiohttp.ClientSession | None = None,
) -> dict:
    """申请设备码，返回 device_code / user_code / verification_uri 等"""
    return await _post_unsigned(
        "device.authorize",
        {"client_name": client_name, "scopes": scopes},
        timeout,
        user_agent,
        session=session,
    )


async def device_token(
    device_code: str,
    timeout: float = 30.0,
    user_agent: str = "",
    session: aiohttp.ClientSession | None = None,
) -> dict:
    """轮询换取凭证，data.status: pending/slow_down/approved/denied/consumed/expired"""
    return await _post_unsigned(
        "device.token",
        {"device_code": device_code},
        timeout,
        user_agent,
        session=session,
    )


class AzusaClient:
    """携带 access_key/secret 的签名客户端"""

    def __init__(self, access_key: str, secret: str, timeout: float = 30.0,
                 user_agent: str = ""):
        self.access_key = access_key
        self.secret = secret
        self.user_agent = (user_agent or "").strip() or DEFAULT_USER_AGENT
        self.timeout = timeout
        self._session: aiohttp.ClientSession | None = None

    async def _ensure_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=self.timeout)
            )
        return self._session

    async def close(self):
        if self._session and not self._session.closed:
            await self._session.close()

    def _sign(self, method: str, canonical_query: str, timestamp: str, nonce: str,
              body: bytes) -> str:
        canonical = "\n".join(
            [
                self.access_key,
                method.upper(),
                SIGN_PATH,
                canonical_query,
                timestamp,
                nonce,
                hashlib.sha256(body).hexdigest(),
            ]
        )
        return hmac.new(
            self.secret.encode("utf-8"), canonical.encode("utf-8"), hashlib.sha256
        ).hexdigest()

    @staticmethod
    def _clean(params: dict | None) -> dict:
        return {k: v for k, v in (params or {}).items() if v is not None}

    async def request(self, action: str, method: str = "POST",
                      params: dict | None = None) -> dict:
        """调用需签名的 action，成功返回 data 部分，失败抛 AzusaAPIError"""
        method = method.upper()
        params = self._clean(params)
        ts = str(int(time.time()))
        nonce = secrets.token_hex(8)  # 16 位随机串，符合 8~128 位要求

        if method == "GET":
            query = self._clean({"action": action, **params})
            url = BASE_URL + "?" + "&".join(f"{k}={_rfc3986(v)}" for k, v in sorted(query.items()))
            canonical_query = "&".join(f"{k}={_rfc3986(v)}" for k, v in sorted(params.items()))
            body = b""
        else:
            url = BASE_URL + "?action=" + _rfc3986(action)
            canonical_query = ""  # POST 时 action 在查询串中且不参与签名，其余参数在请求体
            body = json.dumps(params, ensure_ascii=False).encode("utf-8") if params else b"{}"

        headers = {
            "Content-Type": "application/json",
            "User-Agent": self.user_agent,
            "X-Azusa-Access-Key": self.access_key,
            "X-Azusa-Timestamp": ts,
            "X-Azusa-Nonce": nonce,
            "X-Azusa-Signature": self._sign(method, canonical_query, ts, nonce, body),
        }

        session = await self._ensure_session()
        try:
            async with session.request(
                method, url, headers=headers, data=None if method == "GET" else body
            ) as resp:
                try:
                    payload = await resp.json(content_type=None)
                except Exception:
                    raise AzusaAPIError(5000, f"HTTP {resp.status}，响应解析失败")
        except aiohttp.ClientError as e:
            raise AzusaAPIError(5000, f"网络请求失败：{e}")
        return _check_envelope(payload)

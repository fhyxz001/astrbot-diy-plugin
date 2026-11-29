"""qBittorrent WebUI API v2 客户端

鉴权方式（按优先级）：
1. API 密钥：请求携带 X-API-Key 头（适用于 qB 前置了密钥鉴权网关/反代，或客户端支持该头）
2. 用户名 + 密码：调用 /api/v2/auth/login 获取 SID 会话 Cookie
API 密钥未通过时会自动回退到账号密码登录。
登录成功后会调用 /api/v2/app/version 验证会话确实有效，便于定位反代吞 Cookie 等问题。
"""

import json
import logging

import aiohttp

log = logging.getLogger("azusa.qb")


class QbError(Exception):
    pass


class QbClient:
    def __init__(self, base_url: str, username: str = "", password: str = "",
                 savepath: str = "", api_key: str = "", timeout: float = 30.0):
        self.base_url = base_url.rstrip("/")
        self.username = username or ""
        self.password = password or ""
        self.savepath = (savepath or "").strip()
        self.api_key = (api_key or "").strip()
        self.timeout = timeout
        self._session: aiohttp.ClientSession | None = None
        self._logged_in = False

    async def _ensure_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            # unsafe=True：允许保存 IP 形式主机（如 127.0.0.1/192.168.x.x）下发的会话 Cookie，
            # aiohttp 默认会丢弃这类 Cookie，导致「登录成功但始终 403」
            jar = aiohttp.CookieJar(unsafe=True)
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=self.timeout), cookie_jar=jar
            )
        return self._session

    async def close(self):
        if self._session and not self._session.closed:
            await self._session.close()

    def _headers(self) -> dict:
        headers = {"Referer": self.base_url, "Origin": self.base_url}
        if self.api_key:
            headers["X-API-Key"] = self.api_key
        return headers

    async def _get_version_status(self) -> int:
        session = await self._ensure_session()
        async with session.get(
            self.base_url + "/api/v2/app/version", headers=self._headers()
        ) as resp:
            return resp.status

    async def login(self):
        """用户名密码登录 WebUI，获取 SID 会话 Cookie，并验证会话有效"""
        session = await self._ensure_session()
        async with session.post(
            self.base_url + "/api/v2/auth/login",
            data={"username": self.username, "password": self.password},
            headers=self._headers(),
        ) as resp:
            status = resp.status
            text = (await resp.text()).strip()
            log.info(
                "qB login: status=%s body=%r set_cookie=%s",
                status, text[:50], resp.headers.getall("Set-Cookie", []),
            )
        if status == 200 and text.lower() == "fails.":
            raise QbError("qB 登录失败：用户名或密码错误（WebUI 返回 Fails.）")
        if status >= 400:
            raise QbError(
                f"qB 登录失败：HTTP {status}"
                "（请检查地址/用户名/密码，且不要在 WebUI 中限制仅本机访问）"
            )
        # 200 "Ok." 为标准成功；部分版本或开启「认证绕过」时返回 204/空响应体，同样视为成功
        self._logged_in = True
        # 校验会话是否真正建立（反代未透传 Set-Cookie 时会在这里发现）
        vstatus = await self._get_version_status()
        if vstatus != 200:
            self._logged_in = False
            raise QbError(
                f"qB 登录后会话验证失败（HTTP {vstatus}），未获得有效会话。常见原因：\n"
                "① 经反向代理访问且代理未透传 Cookie；"
                "② WebUI 开启了 Host 头校验/CSRF 防护，请把机器人地址加入白名单或关闭校验；"
                "③ 访问地址与 WebUI 实际监听地址不一致。"
            )

    async def ping(self) -> None:
        """测试连接与鉴权：API 密钥优先，失败且有账号密码时回退登录"""
        status = await self._get_version_status()
        if status == 200:
            return
        if status in (401, 403) and self.username and self.password:
            await self.login()  # 内部会验证会话
            return
        raise QbError(
            f"qB 认证失败：HTTP {status}"
            "（请检查 API 密钥是否有效，或改用正确的用户名/密码）"
        )

    async def add_url(self, url: str) -> None:
        """把种子下载链接推送到 qB 下载，savepath 非空时使用指定目录"""
        data = {"urls": url}
        if self.savepath:
            data["savepath"] = self.savepath
        session = await self._ensure_session()
        if not self.api_key and not self._logged_in:
            await self.login()

        async def _do() -> tuple[int, str]:
            async with session.post(
                self.base_url + "/api/v2/torrents/add",
                data=data, headers=self._headers(),
            ) as resp:
                return resp.status, (await resp.text()).strip()

        status, text = await _do()
        if status in (401, 403) and self.username and self.password:
            # 会话失效/密钥未被接受：重新登录后重试一次
            self._logged_in = False
            await self.login()
            status, text = await _do()

        if status == 403:
            self._logged_in = False
            raise QbError(
                "qB 拒绝访问（403）。常见原因：\n"
                "① 用户名/密码不正确（请在插件配置中核对）；\n"
                "② 经反向代理访问且代理未透传会话 Cookie；\n"
                "③ WebUI 开启了 Host 头校验或 IP 限制。"
            )
        if status >= 400:
            raise QbError(f"qB 添加种子失败：HTTP {status}")
        if text in ("Ok.", ""):  # 经典成功响应 / 空响应体（与登录一致的兼容处理）
            return
        # qBittorrent 新版本返回 JSON 统计：
        # {"added_torrent_ids":[],"failure_count":0,"pending_count":1,"success_count":0}
        # pending_count 表示种子已被接受、正在异步解析，同样视为成功
        try:
            info = json.loads(text)
            ok = int(info.get("success_count", 0)) + int(info.get("pending_count", 0))
            fail = int(info.get("failure_count", 0))
        except (ValueError, TypeError, AttributeError):
            raise QbError(f"qB 添加种子失败：{text}")
        if fail > 0 or ok == 0:
            raise QbError(f"qB 添加种子失败：{text}")

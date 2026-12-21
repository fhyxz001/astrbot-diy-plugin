from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

try:
    from .text_encoding import repair_mojibake_tree
except ImportError:  # pragma: no cover - fallback for direct script execution
    from text_encoding import repair_mojibake_tree

Request115Fn = Callable[..., Awaitable[tuple[int, str]]]

_DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)


class Cloud115Error(Exception):
    """Raised when a 115 Web API operation fails."""


@dataclass(slots=True)
class UserInfo115:
    user_id: str
    user_name: str
    is_vip: bool = False


@dataclass(slots=True)
class ShareItem115:
    item_id: str
    name: str
    is_dir: bool
    size: int = 0


@dataclass(slots=True)
class ShareSnap115:
    share_code: str
    receive_code: str
    share_title: str
    owner_user_id: str
    items: list[ShareItem115]


@dataclass(slots=True)
class TransferResult115:
    share_code: str
    share_title: str
    item_count: int
    target_cid: str
    target_dir: str


@dataclass(slots=True)
class OfflineTaskResult115:
    url: str
    name: str
    info_hash: str
    success: bool
    error: str = ""


@dataclass(slots=True)
class OfflineSubmitResult115:
    target_cid: str
    target_dir: str
    tasks: list[OfflineTaskResult115]


def extract_uid_from_cookie(cookie: str) -> str:
    """Extract numeric UID prefix from 115 Cookie string if present."""
    match = re.search(r"(?:^|;\s*)UID=([0-9]+)", cookie or "")
    return match.group(1) if match else ""


def sanitize_cookie(raw_cookie: str) -> str:
    """Clean a user-pasted 115 Cookie string."""
    cookie = (raw_cookie or "").strip()
    if not cookie:
        return ""

    cookie = re.sub(r"[\r\n]+", " ", cookie).strip()
    if cookie.lower().startswith("cookie:"):
        cookie = cookie[7:].strip()
    if (cookie.startswith('"') and cookie.endswith('"')) or (
        cookie.startswith("'") and cookie.endswith("'")
    ):
        cookie = cookie[1:-1].strip()
    return cookie


def _is_truthy_state(val: Any) -> bool:
    return val is True or val == 1 or str(val).lower() == "true"


def _extract_error(payload: dict[str, Any], default_msg: str) -> str:
    for key in ("error", "error_msg", "message", "msg"):
        val = payload.get(key)
        if val:
            return str(val)
    errno = payload.get("errno") or payload.get("errNo") or payload.get("code")
    if errno:
        return f"{default_msg} (错误码: {errno})"
    return default_msg


class Cloud115Client:
    """Async client for 115 Web API (cookie validation, folder resolution, share receive)."""

    def __init__(
        self,
        cookie: str,
        timeout: int = 20,
        request_fn: Request115Fn | None = None,
    ) -> None:
        self.cookie = sanitize_cookie(cookie)
        if not self.cookie:
            raise Cloud115Error("未配置 115 网盘 Cookie，请在插件设置中填写 cookie_115。")
        self.timeout = max(3, int(timeout))
        self._request_fn = request_fn
        self._session: Any = None

    def _headers(self, form: bool = False) -> dict[str, str]:
        headers = {
            "Cookie": self.cookie,
            "User-Agent": _DEFAULT_USER_AGENT,
            "Referer": "https://115.com/",
            "Origin": "https://115.com",
            "X-Requested-With": "XMLHttpRequest",
        }
        if form:
            headers["Content-Type"] = "application/x-www-form-urlencoded; charset=UTF-8"
        return headers

    async def _ensure_session(self) -> Any:
        if self._session is None or getattr(self._session, "closed", False):
            import aiohttp

            client_timeout = aiohttp.ClientTimeout(total=self.timeout)
            self._session = aiohttp.ClientSession(timeout=client_timeout)
        return self._session

    async def close(self) -> None:
        """Close the underlying HTTP session if owned by this client."""
        if self._session is not None and not getattr(self._session, "closed", False):
            await self._session.close()
        self._session = None

    async def _request_json(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        headers = self._headers(form=(data is not None))
        if self._request_fn is not None:
            status, text = await self._request_fn(
                method, url, params=params, data=data, headers=headers
            )
        else:
            session = await self._ensure_session()
            try:
                async with session.request(
                    method, url, params=params, data=data, headers=headers
                ) as resp:
                    status = resp.status
                    text = await resp.text()
            except Exception as exc:
                raise Cloud115Error(f"请求 115 接口失败 ({url}): {exc}") from exc

        if status >= 400:
            raise Cloud115Error(f"115 接口返回 HTTP {status}")

        try:
            payload = json.loads(text) if text else {}
        except json.JSONDecodeError as exc:
            raise Cloud115Error(f"115 接口返回了非 JSON 响应: {text[:200]}") from exc

        if not isinstance(payload, dict):
            raise Cloud115Error("115 接口返回数据格式异常。")
        return repair_mojibake_tree(payload)

    async def check_login(self) -> UserInfo115:
        """Verify that the configured 115 Cookie is active and return user info."""
        payload = await self._request_json("GET", "https://webapi.115.com/user/info")
        if _is_truthy_state(payload.get("state")):
            data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
            user_id = str(data.get("user_id") or data.get("uid") or "")
            user_name = str(data.get("user_name") or data.get("uname") or user_id or "115用户")
            is_vip = bool(data.get("vip") or data.get("is_vip"))
            if user_id or user_name:
                return UserInfo115(user_id=user_id, user_name=user_name, is_vip=is_vip)

        # Fallback endpoint check
        nav_payload = await self._request_json(
            "GET", "https://my.115.com/", params={"ct": "ajax", "ac": "nav"}
        )
        if _is_truthy_state(nav_payload.get("state")):
            data = nav_payload.get("data") if isinstance(nav_payload.get("data"), dict) else {}
            user_id = str(data.get("user_id") or "")
            user_name = str(data.get("user_name") or user_id or "115用户")
            return UserInfo115(user_id=user_id, user_name=user_name, is_vip=bool(data.get("vip")))

        err = _extract_error(payload, "115 Cookie 无效或已过期")
        raise Cloud115Error(err)

    async def get_dir_id_by_path(self, path: str) -> str | None:
        """Look up a folder CID by its 115 path. Returns None if not found."""
        norm = "/" + "/".join(seg for seg in path.strip().split("/") if seg)
        if norm == "/":
            return "0"

        payload = await self._request_json(
            "GET", "https://webapi.115.com/files/getid", params={"path": norm}
        )
        if _is_truthy_state(payload.get("state")):
            cid = str(payload.get("id") or payload.get("cid") or "").strip()
            if cid and cid != "0":
                return cid
            return None

        errno = str(payload.get("errNo") or payload.get("errno") or "")
        err_text = _extract_error(payload, "")
        if errno == "990001" or "登录" in err_text:
            raise Cloud115Error(err_text or "115 登录已失效，请更新 Cookie。")
        return None

    async def create_dir(self, parent_cid: str, name: str) -> str:
        """Create a subfolder under parent_cid; returns empty string if already exists."""
        payload = await self._request_json(
            "POST",
            "https://webapi.115.com/files/add",
            data={"pid": parent_cid, "cname": name},
        )
        if _is_truthy_state(payload.get("state")):
            cid = str(payload.get("cid") or payload.get("id") or "").strip()
            if not cid:
                raise Cloud115Error(f"创建目录「{name}」成功但未返回目录 CID。")
            return cid

        errno = str(payload.get("errno") or payload.get("errNo") or payload.get("code") or "")
        if errno == "20004":
            return ""
        raise Cloud115Error(f"创建目录「{name}」失败: {_extract_error(payload, '未知错误')}")

    async def resolve_or_create_dir(self, target_dir: str) -> str:
        """Resolve a target directory (path or numeric CID), creating missing segments."""
        raw = (target_dir or "").strip()
        if not raw or raw == "/" or raw == "0":
            return "0"

        if raw.isdigit():
            return raw

        segments = [seg for seg in raw.split("/") if seg and seg != "."]
        if not segments:
            return "0"

        full_path = "/" + "/".join(segments)
        existing_cid = await self.get_dir_id_by_path(full_path)
        if existing_cid:
            return existing_cid

        parent_cid = "0"
        cur_path = ""
        for seg in segments:
            cur_path = f"{cur_path}/{seg}"
            seg_cid = await self.get_dir_id_by_path(cur_path)
            if seg_cid:
                parent_cid = seg_cid
                continue

            created_cid = await self.create_dir(parent_cid, seg)
            if created_cid:
                parent_cid = created_cid
            else:
                # Folder already existed concurrently; re-query its CID
                seg_cid = await self.get_dir_id_by_path(cur_path)
                if not seg_cid:
                    raise Cloud115Error(f"无法定位或创建目录: {cur_path}")
                parent_cid = seg_cid

        return parent_cid

    async def get_share_snap(
        self, share_code: str, receive_code: str = ""
    ) -> ShareSnap115:
        """Fetch the root snapshot of a 115 share link."""
        items: list[ShareItem115] = []
        share_title = ""
        owner_user_id = ""
        offset = 0
        limit = 100
        max_pages = 10

        for _ in range(max_pages):
            payload = await self._request_json(
                "GET",
                "https://webapi.115.com/share/snap",
                params={
                    "share_code": share_code,
                    "receive_code": receive_code,
                    "cid": "0",
                    "offset": str(offset),
                    "limit": str(limit),
                },
            )
            if not _is_truthy_state(payload.get("state")):
                raise Cloud115Error(
                    f"解析 115 分享失败: {_extract_error(payload, '链接无效或提取码错误')}"
                )

            data = payload.get("data")
            if not isinstance(data, dict):
                raise Cloud115Error("115 分享快照返回数据为空。")

            if not owner_user_id:
                userinfo = data.get("userinfo")
                if isinstance(userinfo, dict):
                    owner_user_id = str(userinfo.get("user_id") or "")

            if not share_title:
                shareinfo = data.get("shareinfo")
                if isinstance(shareinfo, dict):
                    share_title = str(shareinfo.get("share_title") or "")

            raw_list = data.get("list") or []
            if not isinstance(raw_list, list) or not raw_list:
                break

            for entry in raw_list:
                if not isinstance(entry, dict):
                    continue
                fid = str(entry.get("fid") or "").strip()
                cid = str(entry.get("cid") or "").strip()
                is_dir = not fid
                item_id = fid or cid
                if not item_id:
                    continue
                items.append(
                    ShareItem115(
                        item_id=item_id,
                        name=str(entry.get("n") or entry.get("file_name") or item_id),
                        is_dir=is_dir,
                        size=int(entry.get("s") or 0),
                    )
                )

            total_count = int(data.get("count") or len(items))
            offset += len(raw_list)
            if offset >= total_count or len(raw_list) < limit:
                break

        return ShareSnap115(
            share_code=share_code,
            receive_code=receive_code,
            share_title=share_title or f"分享 {share_code}",
            owner_user_id=owner_user_id,
            items=items,
        )

    async def receive_share(
        self,
        share_code: str,
        receive_code: str = "",
        target_dir: str = "/盘搜转存",
        target_cid: str | None = None,
    ) -> TransferResult115:
        """Save all root items from a 115 share link into target_dir."""
        resolved_cid = target_cid if target_cid is not None else await self.resolve_or_create_dir(target_dir)
        snap = await self.get_share_snap(share_code, receive_code)
        if not snap.items:
            raise Cloud115Error("该 115 分享链接内容为空，无法转存。")

        item_ids = [item.item_id for item in snap.items]
        batch_size = 50
        for start in range(0, len(item_ids), batch_size):
            chunk = item_ids[start : start + batch_size]
            form_data: dict[str, Any] = {
                "share_code": share_code,
                "receive_code": receive_code,
                "file_id": ",".join(chunk),
                "cid": resolved_cid,
            }
            if snap.owner_user_id:
                form_data["user_id"] = snap.owner_user_id

            payload = await self._request_json(
                "POST", "https://webapi.115.com/share/receive", data=form_data
            )
            if not _is_truthy_state(payload.get("state")):
                raise Cloud115Error(
                    f"转存到 115 网盘失败: {_extract_error(payload, '转存接口返回失败')}"
                )

        return TransferResult115(
            share_code=share_code,
            share_title=snap.share_title,
            item_count=len(item_ids),
            target_cid=resolved_cid,
            target_dir=target_dir or "/",
        )

    async def get_offline_sign(self) -> tuple[str, str, str]:
        """Fetch dynamic (sign, time, uid) required by 115 offline download API."""
        payload = await self._request_json(
            "GET",
            "https://115.com/",
            params={
                "ct": "offline",
                "ac": "space",
                "_": str(int(time.time() * 1000)),
            },
        )
        if not _is_truthy_state(payload.get("state")):
            raise Cloud115Error(
                f"获取 115 离线签名失败: {_extract_error(payload, 'Cookie 可能已失效')}"
            )

        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        sign = str(data.get("sign") or payload.get("sign") or "").strip()
        ts = str(data.get("time") or payload.get("time") or "").strip()
        uid = str(
            data.get("user_id")
            or payload.get("user_id")
            or extract_uid_from_cookie(self.cookie)
            or ""
        ).strip()

        if not uid:
            uid = (await self.check_login()).user_id

        if not sign or not ts:
            raise Cloud115Error("获取 115 离线签名失败: 返回中缺少 sign 或 time。")

        return sign, ts, uid

    async def add_offline_urls(
        self,
        urls: list[str],
        target_dir: str = "/盘搜转存",
        target_cid: str | None = None,
    ) -> OfflineSubmitResult115:
        """Submit magnet/ed2k/http links as 115 offline cloud download tasks."""
        cleaned_urls = [u.strip() for u in urls if u and u.strip()]
        if not cleaned_urls:
            raise Cloud115Error("未提供有效的离线下载链接。")

        resolved_cid = (
            target_cid
            if target_cid is not None
            else await self.resolve_or_create_dir(target_dir)
        )
        sign, ts, uid = await self.get_offline_sign()

        form_data: dict[str, Any] = {
            "uid": uid,
            "sign": sign,
            "time": ts,
            "savepath": "",
            "wp_path_id": resolved_cid,
        }
        for idx, link in enumerate(cleaned_urls):
            form_data[f"url[{idx}]"] = link

        payload = await self._request_json(
            "POST",
            "https://115.com/web/lixian/?ct=lixian&ac=add_task_urls",
            data=form_data,
        )

        raw_results = payload.get("result")
        if not _is_truthy_state(payload.get("state")) and not isinstance(raw_results, list):
            raise Cloud115Error(
                f"提交 115 云下载失败: {_extract_error(payload, '离线接口返回失败')}"
            )

        tasks: list[OfflineTaskResult115] = []
        if isinstance(raw_results, list) and raw_results:
            for idx, entry in enumerate(raw_results):
                if not isinstance(entry, dict):
                    continue
                link = str(entry.get("url") or (cleaned_urls[idx] if idx < len(cleaned_urls) else ""))
                errcode = entry.get("errcode") if entry.get("errcode") is not None else entry.get("errno")
                item_state = entry.get("state")
                ok = (errcode in (None, 0, "0")) and (item_state is not False)
                err_msg = "" if ok else _extract_error(entry, "任务添加失败")
                tasks.append(
                    OfflineTaskResult115(
                        url=link,
                        name=str(entry.get("name") or link[:60]),
                        info_hash=str(entry.get("info_hash") or ""),
                        success=ok,
                        error=err_msg,
                    )
                )
        else:
            for link in cleaned_urls:
                tasks.append(
                    OfflineTaskResult115(
                        url=link,
                        name=str(payload.get("name") or link[:60]),
                        info_hash=str(payload.get("info_hash") or ""),
                        success=True,
                    )
                )

        return OfflineSubmitResult115(
            target_cid=resolved_cid,
            target_dir=target_dir or "/",
            tasks=tasks,
        )

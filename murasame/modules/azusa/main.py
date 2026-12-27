"""Azusa (梓喵) PT 站漫画搜索与下载助手 — AstrBot 插件

特性：
- 仅私聊可用（严禁群聊使用，群内非指令消息静默忽略，显式命令提示拒绝）
- 精简聚焦：设备授权、漫画搜索（含翻页与优惠标签）、种子详情、下载链接、推送 qBittorrent
- 敏感操作二次确认支持直接回复「确认 / 取消」，提示时长跟随 confirm_expire_sec 配置
- 复用 qBittorrent 会话与授权轮询连接，支持 User-Agent 与 qB 配置热更新
"""

from __future__ import annotations

import asyncio
import html as html_lib
import json
import re
import time
from dataclasses import dataclass, field
from pathlib import Path

import aiohttp

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, StarTools, register
from astrbot.core.message.message_event_result import MessageChain

try:
    from .azusa_client import (
        DEFAULT_USER_AGENT,
        AzusaAPIError,
        AzusaClient,
        device_authorize,
        device_token,
    )
except ImportError:  # 兼容非包加载方式
    from azusa_client import (
        DEFAULT_USER_AGENT,
        AzusaAPIError,
        AzusaClient,
        device_authorize,
        device_token,
    )

try:
    from .qb_client import QbClient, QbError
except ImportError:  # 兼容非包加载方式
    from qb_client import QbClient, QbError

SEARCH_CACHE_TTL = 1800.0
MAX_BATCH_PUSH = 10

_CONFIRM_WORDS = frozenset({"确认", "确定", "y", "yes"})
_CANCEL_WORDS = frozenset({"取消", "算了", "不用了", "n", "no"})
_NEXT_PAGE_WORDS = frozenset({"下一页", "下页", "next"})
_PREV_PAGE_WORDS = frozenset({"上一页", "上页", "prev"})
_SHORT_CMD_RE = re.compile(
    r"^(推送|下载|详情)\s*(#?\d+(?:[\s,，\-~～到至]+#?\d+)*)$"
)


class NotAuthorized(Exception):
    pass


@dataclass
class SearchContext:
    query: str
    page: int
    torrent_ids: list[int] = field(default_factory=list)
    updated_at: float = field(default_factory=time.time)
    titles: tuple[str, ...] = ()

    @classmethod
    def from_items(cls, query, page, items):
        valid = [t for t in items if str(_get(t, "id", default="")).isdigit()]
        return cls(query, page, [int(t["id"]) for t in valid],
                   titles=tuple(str(_get(t, "name", "title", "small_descr", default=query)) for t in valid))


# ---------------------------------------------------------------- 工具函数


def _get(d: dict, *names, default=None):
    """按候选字段名依次取值（接口字段名以实际返回为准，这里做防御性兼容）"""
    for n in names:
        if isinstance(d, dict) and d.get(n) is not None:
            return d[n]
    return default


def _fmt_size(size) -> str:
    try:
        size = float(size)
    except (TypeError, ValueError):
        return "?"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(size) < 1024:
            return f"{size:.2f}{unit}"
        size /= 1024
    return f"{size:.2f}PB"


def _strip_html(s) -> str:
    if not s:
        return ""
    s = re.sub(r"<br\s*/?>", "\n", str(s), flags=re.I)
    s = re.sub(r"<[^>]+>", "", s)
    s = html_lib.unescape(s)
    return re.sub(r"\n{3,}", "\n\n", s).strip()


def _fmt_num(v, default="?") -> str:
    try:
        return f"{float(v):,.0f}"
    except (TypeError, ValueError):
        return str(v) if v is not None else default


def _fmt_duration(seconds: int) -> str:
    if seconds >= 60 and seconds % 60 == 0:
        return f"{seconds // 60} 分钟"
    return f"{seconds} 秒"


def _chunks(lines: list[str], per: int = 18) -> list[str]:
    """把行列表切成若干条消息，避免单条过长被截断"""
    if not lines:
        return ["（无结果）"]
    lines = [str(x) for x in lines if str(x).strip()]
    if not lines:
        return ["（无结果）"]
    return ["\n".join(lines[i : i + per]) for i in range(0, len(lines), per)]


def _parse_page(args: str, default: int = 1) -> tuple[str, int]:
    """从参数尾部解析可选页码，返回 (剩余参数, 页码)"""
    args = (args or "").strip()
    parts = args.split()
    if parts and parts[-1].isdigit() and len(parts[-1]) <= 4 and len(parts) > 1:
        return " ".join(parts[:-1]), max(1, int(parts[-1]))
    if args.isdigit():
        return "", max(1, int(args))
    return args, default


def _parse_short_indices(spec: str) -> list[int]:
    """解析 '1'、'1,3,5'、'1-3' 等搜索序号列表（统一按 #序号 处理）。"""
    text = (
        (spec or "")
        .replace("，", ",")
        .replace("、", ",")
        .replace("#", "")
        .replace("～", "-")
        .replace("~", "-")
        .replace("到", "-")
        .replace("至", "-")
    )
    indices: list[int] = []
    for token in re.split(r"[,\s]+", text.strip()):
        if not token:
            continue
        m = re.fullmatch(r"(\d{1,3})\s*-\s*(\d{1,3})", token)
        if m:
            start, end = int(m.group(1)), int(m.group(2))
            if start > end:
                start, end = end, start
            if end - start >= MAX_BATCH_PUSH:
                end = start + MAX_BATCH_PUSH - 1
            for n in range(start, end + 1):
                if n > 0 and n not in indices:
                    indices.append(n)
        elif token.isdigit():
            n = int(token)
            if n > 0 and n not in indices:
                indices.append(n)
        if len(indices) >= MAX_BATCH_PUSH:
            break
    return indices[:MAX_BATCH_PUSH]


# ---------------------------------------------------------------- 格式化


def _extract_promo_tag(t: dict) -> str:
    """提取 Free / 2xFree / 50% 等优惠标识（兼容多种站点字段）。"""
    if t.get("is_free") or t.get("free") is True:
        return "[Free] "
    promo = _get(t, "promotion", "discount", "sp_state", "free_type")
    if isinstance(promo, str) and promo.strip():
        val = promo.strip()
        if val.lower() not in {"normal", "none", "0", "无"}:
            return f"[{val}] "
    elif isinstance(promo, dict):
        name = _get(promo, "name", "label", "text")
        if name and str(name).strip().lower() not in {"normal", "none", "无"}:
            return f"[{name}] "
    return ""


def _fmt_torrent_line(idx: int, t: dict) -> str:
    name = _get(t, "name", "title", "small_descr", default=f"#{_get(t, 'id', default='?')}")
    tid = _get(t, "id", default="?")
    promo = _extract_promo_tag(t)
    size = _fmt_size(_get(t, "size"))
    seed = _fmt_num(_get(t, "seeders", "seeding_leechers", "seed"))
    leech = _fmt_num(_get(t, "leechers", "leech"))
    done = _fmt_num(_get(t, "completed", "times_completed", "finished"))
    added = str(_get(t, "added", "created_at", "added_at", default=""))[:16]
    return (
        f"{idx}. {promo}[{tid}] **{name}**\n"
        f"    **{size}** | ↑{seed} ↓{leech} 完成:{done} | **{added}**"
    )


def _fmt_pagination(data: dict) -> str:
    p = _get(data, "pagination", default={}) or {}
    if not p:
        return ""
    cur = _get(p, "current_page", default=1)
    last = _get(p, "last_page", default="?")
    total = _get(p, "total", default="?")
    more = "（可回复「下一页」翻页）" if p.get("has_more") else ""
    return f"— 第 {cur}/{last} 页，共 {total} 条 {more}".strip()


# ---------------------------------------------------------------- 插件主体


@register(
    "azusa_pt_agent",
    "azusa",
    "Azusa (梓喵) PT 站漫画搜索与下载助手（仅私聊）",
    "1.1.0",
)
class AzusaPlugin(Star):

    # Optional host guard; standalone calls are always current.
    interaction_current = staticmethod(lambda: True)

    def __init__(self, context: Context, config: AstrBotConfig | None = None):
        super().__init__(context)
        self.config = config or {}
        self.client: AzusaClient | None = None
        self._owner_umo: str = ""
        self._qb_client: QbClient | None = None
        self._qb_sig: tuple[str, str, str, str, str] | None = None
        self._pending: dict[str, dict] = {}
        self._auth_tasks: set[asyncio.Task] = set()
        self._search_contexts: dict[str, SearchContext] = {}
        self._load_client()

    async def terminate(self):
        for t in self._auth_tasks:
            t.cancel()
        self._auth_tasks.clear()
        if self.client:
            await self.client.close()
            self.client = None
        if self._qb_client:
            await self._qb_client.close()
            self._qb_client = None
        self._qb_sig = None

    # -------------------- 凭证管理 --------------------

    def _cred_path(self) -> Path:
        try:
            d = StarTools.get_data_dir("azusa_pt_agent")
        except Exception:
            d = Path("data") / "azusa_pt_agent"
        d.mkdir(parents=True, exist_ok=True)
        return d / "credentials.json"

    def _user_agent(self) -> str:
        return str(self.config.get("user_agent", "") or "").strip() or DEFAULT_USER_AGENT

    def _load_client(self):
        path = self._cred_path()
        if not path.exists():
            return
        try:
            cred = json.loads(path.read_text(encoding="utf-8"))
            if cred.get("access_key") and cred.get("secret"):
                self._owner_umo = str(cred.get("owner_umo") or "").strip()
                self.client = AzusaClient(
                    cred["access_key"], cred["secret"], user_agent=self._user_agent()
                )
        except Exception as e:
            logger.warning(f"[azusa] 加载凭证失败：{e}")

    def _save_creds(self, access_key: str, secret: str, owner_umo: str = ""):
        # 安全要求：secret 只保存到受控本地文件，不写日志、不回显
        self._owner_umo = owner_umo.strip()
        self._cred_path().write_text(
            json.dumps(
                {
                    "access_key": access_key,
                    "secret": secret,
                    "owner_umo": self._owner_umo,
                    "client_name": str(self.config.get("client_name", "AstrBot-Azusa-Agent")),
                    "saved_at": int(time.time()),
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

    def _clear_creds(self):
        self._owner_umo = ""
        path = self._cred_path()
        if path.exists():
            path.unlink()

    async def _call_api(self, action: str, method: str = "POST", params: dict | None = None) -> dict:
        if self.client is None:
            raise NotAuthorized()
        self.client.user_agent = self._user_agent()
        return await self.client.request(action, method, params)

    def _per_page(self) -> int:
        try:
            v = int(self.config.get("per_page", 10))
        except (TypeError, ValueError):
            v = 10
        return max(1, min(100, v))

    def _confirm_expire_sec(self) -> int:
        try:
            return max(30, int(self.config.get("confirm_expire_sec", 180)))
        except (TypeError, ValueError):
            return 180

    def _confirm_before_push(self) -> bool:
        val = self.config.get("confirm_before_push", False)
        if isinstance(val, bool):
            return val
        return str(val).strip().lower() in {"1", "true", "yes", "on"}

    # -------------------- 通用辅助与私聊隔离 --------------------

    def _is_private(self, event: AstrMessageEvent) -> bool:
        try:
            if hasattr(event, "is_private_chat"):
                return bool(event.is_private_chat())
        except Exception:
            pass
        try:
            gid = event.get_group_id()
            if gid:
                return False
        except Exception:
            pass
        umo = str(getattr(event, "unified_msg_origin", "") or "").lower()
        if "group" in umo:
            return False
        if "friend" in umo or "private" in umo:
            return True
        return False

    def _allowed_umos(self) -> list[str]:
        raw = self.config.get("allowed_umos", [])
        if isinstance(raw, str):
            return [x.strip() for x in re.split(r"[,，\s]+", raw) if x.strip()]
        if isinstance(raw, (list, tuple, set)):
            return [str(x).strip() for x in raw if str(x).strip()]
        return []

    def _is_authorized_session(self, event: AstrMessageEvent, *, for_auth: bool = False) -> bool:
        umo = str(getattr(event, "unified_msg_origin", "") or "")
        whitelist = self._allowed_umos()
        if whitelist:
            return umo in whitelist
        if for_auth and self.client is None:
            return True
        if self._owner_umo:
            return umo == self._owner_umo
        return True

    @staticmethod
    def _deny_group(event: AstrMessageEvent):
        return event.plain_result("🔒 为保护账号安全，Azusa 插件禁止群聊使用，请私聊我后再试。")

    @staticmethod
    def _deny_umo(event: AstrMessageEvent):
        return event.plain_result("🔒 当前私聊会话不在授权绑定范围内，无权操作此 Azusa 账号。")

    def _arm_pending(self, event: AstrMessageEvent, desc: str, fn, kwargs: dict) -> int:
        expire = self._confirm_expire_sec()
        self._pending[event.unified_msg_origin] = {
            "fn": fn,
            "kwargs": kwargs,
            "desc": desc,
            "expires": time.time() + expire,
        }
        return expire

    @staticmethod
    def _confirm_hint(desc: str, expire_sec: int) -> str:
        return (
            f"⚠️ 待确认操作：\n{desc}\n\n"
            f"直接回复「确认」执行，回复「取消」放弃（{_fmt_duration(expire_sec)}内有效）。"
        )

    @staticmethod
    def _err_text(e: Exception) -> str:
        if isinstance(e, NotAuthorized):
            return "❌ 尚未授权，请先私聊执行：azusa 授权"
        if isinstance(e, AzusaAPIError):
            return f"❌ 操作失败 [{e.ret}]：{e.hint}"
        logger.error(f"[azusa] 未预期异常：{e!r}")
        return f"❌ 发生未预期的错误：{e}"

    async def _notify(self, session: str, text: str):
        """授权流程后台任务中主动向会话推送消息"""
        try:
            await self.context.send_message(session, MessageChain().message(text))
        except Exception as e:
            logger.warning(f"[azusa] 主动消息发送失败：{e}")

    # -------------------- 命令入口 --------------------

    @filter.command("azusa", alias={"梓喵"})
    async def azusa(self, event: AstrMessageEvent):
        """Azusa PT 漫画搜索与下载助手主命令"""
        if not self._is_private(event):
            event.stop_event()
            yield self._deny_group(event)
            return

        text = (event.message_str or "").strip().lstrip("/!#").strip()
        parts = text.split(None, 1)
        if parts and parts[0].lower() in ("azusa", "梓喵"):
            rest = parts[1] if len(parts) > 1 else ""
        else:
            rest = text

        sub_parts = rest.split(None, 1)
        sub = sub_parts[0].lower() if sub_parts else "帮助"
        args = sub_parts[1] if len(sub_parts) > 1 else ""

        if not self._is_authorized_session(event, for_auth=(sub in {"授权", "登录", "帮助", "help"})):
            event.stop_event()
            yield self._deny_umo(event)
            return

        routes = {
            "帮助": self._cmd_help,
            "help": self._cmd_help,
            "状态": self._cmd_status,
            "授权": self._cmd_auth,
            "登录": self._cmd_auth,
            "解绑": self._cmd_unbind,
            "搜索": self._cmd_search,
            "详情": self._cmd_detail,
            "下载": self._cmd_download,
            "推送": self._cmd_push,
            "qb": self._cmd_qb,
            "确认": self._cmd_confirm,
            "取消": self._cmd_cancel,
        }
        handler = routes.get(sub) or routes["帮助"]
        async for msg in handler(event, args):
            yield msg

    # -------------------- 私聊快捷跟进（确认/取消、翻页、推送1/下载1/详情1） --------------------

    @filter.event_message_type(filter.EventMessageType.ALL)
    async def handle_private_followup(self, event: AstrMessageEvent):
        """仅私聊生效：处理直接回复 确认/取消、下一页/上一页、推送1/下载1/详情1。"""
        if not self._is_private(event):
            return

        raw = (event.message_str or "").strip()
        if not raw:
            return
        stripped_cmd = raw.lstrip("/!#").strip()
        first_word = stripped_cmd.split(None, 1)[0].lower() if stripped_cmd else ""
        if first_word in {"azusa", "梓喵"}:
            return

        if not self._is_authorized_session(event):
            return

        umo = event.unified_msg_origin
        now = time.time()

        # 1. 待确认操作：直接回复 确认 / 取消
        pend = self._pending.get(umo)
        if pend is not None:
            if pend["expires"] <= now:
                self._pending.pop(umo, None)
            else:
                low = raw.strip(" \t\r\n。.!！?？~～").lower()
                if low in _CONFIRM_WORDS:
                    event.stop_event()
                    event.should_call_llm(False)
                    async for r in self._cmd_confirm(event):
                        yield r
                    return
                if low in _CANCEL_WORDS:
                    event.stop_event()
                    event.should_call_llm(False)
                    async for r in self._cmd_cancel(event):
                        yield r
                    return

        # 2. 最近搜索上下文：翻页与快捷序号操作
        ctx = self._search_contexts.get(umo)
        if ctx is None or (now - ctx.updated_at > SEARCH_CACHE_TTL):
            if ctx is not None:
                self._search_contexts.pop(umo, None)
            return

        low = raw.strip(" \t\r\n。.!！?？").lower()
        if low in _NEXT_PAGE_WORDS:
            event.stop_event()
            event.should_call_llm(False)
            async for r in self._cmd_search(event, f"{ctx.query} {ctx.page + 1}"):
                yield r
            return
        if low in _PREV_PAGE_WORDS:
            event.stop_event()
            event.should_call_llm(False)
            target_page = max(1, ctx.page - 1)
            async for r in self._cmd_search(event, f"{ctx.query} {target_page}"):
                yield r
            return

        m = _SHORT_CMD_RE.match(raw)
        if m:
            event.stop_event()
            event.should_call_llm(False)
            action_word, spec = m.group(1), m.group(2)
            indices = _parse_short_indices(spec)
            arg_str = " ".join(f"#{n}" for n in indices)
            handler = {
                "推送": self._cmd_push,
                "下载": self._cmd_download,
                "详情": self._cmd_detail,
            }[action_word]
            async for r in handler(event, arg_str):
                yield r

    # -------------------- 帮助 --------------------

    async def _cmd_help(self, event: AstrMessageEvent, args: str = ""):
        text = (
            "📖 Azusa (梓喵) 漫画搜索与下载助手（仅私聊可用）\n\n"
            "— 账号 —\n"
            "azusa 授权    发起设备授权（首次必做）\n"
            "azusa 状态    查看授权状态与 qBittorrent 连接\n"
            "azusa 解绑    删除本地保存的凭证（需确认）\n\n"
            "— 漫画搜索与下载 —\n"
            "azusa 搜索 <关键词> [页码]   搜索站内资源\n"
            "azusa 详情 <种子ID|#序号>    查看简介与文件列表\n"
            "azusa 下载 <种子ID|#序号>    获取 1 小时有效下载链接\n"
            "azusa 推送 <种子ID|#序号>    推送到 qBittorrent 下载\n"
            "azusa qb                    测试 qB 连接与保存目录\n\n"
            "⚡ 快捷用法：\n"
            "· 搜索出结果后，可直接回复：推送1 / 推送 1,3 / 推送 1-3 / 下载1 / 详情1 / 下一页\n"
            "· 待确认操作直接回复「确认」或「取消」即可。\n"
            "· 也支持直接用自然语言说“帮我搜一下某某漫画并推送下载”。"
        )
        yield event.plain_result(text)

    # -------------------- 账号 / 授权 --------------------

    async def _cmd_auth(self, event: AstrMessageEvent, args: str):
        extra = args.strip()
        if self.client and not extra.startswith("重新"):
            yield event.plain_result(
                "ℹ️ 已存在授权凭证。如需重新授权，请先执行「azusa 解绑」。"
            )
            return
        client_name = str(self.config.get("client_name", "AstrBot-Azusa-Agent"))
        try:
            data = await device_authorize(client_name, user_agent=self._user_agent())
        except AzusaAPIError as e:
            yield event.plain_result(self._err_text(e))
            return

        device_code = data.get("device_code", "")
        user_code = data.get("user_code", "")
        uri = data.get("verification_uri_complete") or data.get("verification_uri", "")
        interval = max(2, int(data.get("interval", 3) or 3))
        expires_in = int(data.get("expires_in", 600) or 600)

        task = asyncio.create_task(
            self._poll_auth(event.unified_msg_origin, device_code, interval, expires_in)
        )
        self._auth_tasks.add(task)
        task.add_done_callback(self._auth_tasks.discard)

        yield event.plain_result(
            f"🔑 设备授权已发起，请用浏览器登录站点后打开：\n{uri}\n\n"
            f"用户码：{user_code}\n"
            f"有效期 {expires_in // 60} 分钟。点击「批准授权」后我会自动保存凭证并通知你。\n"
            "（凭证仅保存在本机，secret 不会在聊天中回显）"
        )

    async def _poll_auth(self, session: str, device_code: str, interval: int, expires_in: int):
        deadline = time.time() + expires_in
        await asyncio.sleep(interval)
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30.0)) as poll_session:
            while time.time() < deadline:
                try:
                    data = await device_token(
                        device_code,
                        user_agent=self._user_agent(),
                        session=poll_session,
                    )
                except AzusaAPIError as e:
                    if e.ret == 4004:
                        await self._notify(session, f"❌ 设备授权失败：{e.msg}")
                        return
                    await asyncio.sleep(interval)
                    continue
                status = data.get("status")
                if status == "approved":
                    ak, sk = data.get("access_key"), data.get("secret")
                    if ak and sk:
                        self._save_creds(ak, sk, owner_umo=session)
                        if self.client:
                            await self.client.close()
                        self.client = AzusaClient(ak, sk, user_agent=self._user_agent())
                        await self._notify(
                            session, "✅ 授权成功，凭证已保存到本机。现在可以搜索和下载漫画了。"
                        )
                    else:
                        await self._notify(session, "❌ 授权响应缺少凭证字段，请重试。")
                    return
                if status == "denied":
                    await self._notify(session, "❌ 你在站点上拒绝了本次授权。")
                    return
                if status == "expired":
                    await self._notify(session, "⌛ 授权码已过期，请重新执行「azusa 授权」。")
                    return
                await asyncio.sleep(interval + (1 if status == "slow_down" else 0))
        await self._notify(session, "⌛ 授权等待超时，请重新执行「azusa 授权」。")

    async def _cmd_unbind(self, event: AstrMessageEvent, args: str):
        desc = "删除本地保存的 Azusa 授权凭证"
        expire = self._arm_pending(
            event,
            f"{desc}（如需彻底失效，可在站点 agent_auth.php 页面吊销）",
            self._exec_unbind,
            {},
        )
        yield event.plain_result(self._confirm_hint(desc, expire))

    async def _exec_unbind(self) -> list[str]:
        if self.client:
            await self.client.close()
        self.client = None
        self._clear_creds()
        return ["✅ 已删除本地授权凭证。如需继续使用，请重新执行「azusa 授权」。"]

    async def _cmd_status(self, event: AstrMessageEvent, args: str):
        if not self.client:
            yield event.plain_result("当前状态：未授权。请执行「azusa 授权」完成设备授权。")
            return
        try:
            data = await self._call_api("site.info")
        except Exception as e:
            yield event.plain_result(self._err_text(e))
            return
        lines = ["✅ 已授权（凭证保存在本机）"]
        site = _get(data, "site", default={}) or {}
        site_name = _get(site, "name", "site_name", "title")
        if site_name:
            lines.append(f"站点：{site_name}")
        user = _get(data, "user", "account", "profile", default={}) or {}
        uname = _get(user, "username", "user_name", "name")
        if uname:
            lines.append(f"账号：{uname}（uid: {_get(user, 'id', 'uid', default='?')}）")

        qb = await self._get_qb()
        if qb is None:
            lines.append("qBittorrent：未配置（仅可获取下载链接）")
        else:
            try:
                await qb.ping()
                lines.append(f"qBittorrent：连接正常（保存目录：{qb.savepath or 'qB 默认'}）")
            except QbError as e:
                lines.append(f"qBittorrent：异常（{e}）")
        yield event.plain_result("\n".join(lines))

    # -------------------- 种子搜索与详情 --------------------

    def _resolve_tids(self, event: AstrMessageEvent, args: str) -> list[int]:
        """解析空格/逗号分隔的多个种子 ID 或 #序号（如 '#1 #2'、'123,456'）。"""
        umo = event.unified_msg_origin
        ctx = self._search_contexts.get(umo)
        ids = ctx.torrent_ids if (ctx and time.time() - ctx.updated_at <= SEARCH_CACHE_TTL) else []
        resolved: list[int] = []

        tokens = [t.strip() for t in re.split(r"[,，\s]+", (args or "").strip()) if t.strip()]
        for token in tokens:
            if token.startswith("#"):
                num_str = token[1:]
                if num_str.isdigit():
                    idx = int(num_str)
                    if 1 <= idx <= len(ids) and ids[idx - 1] not in resolved:
                        resolved.append(ids[idx - 1])
            elif token.isdigit():
                tid = int(token)
                if tid > 0 and tid not in resolved:
                    resolved.append(tid)
            if len(resolved) >= MAX_BATCH_PUSH:
                break
        return resolved

    def _remember_search(self, umo: str, query: str, page: int, items: list[dict]) -> list[int]:
        return self.install_search(umo, SearchContext.from_items(query, page, items))

    def install_search(self, umo: str, search: SearchContext) -> list[int]:
        if not search.torrent_ids or not self.interaction_current():
            return []
        if len(self._search_contexts) > 128:
            cutoff = time.time() - SEARCH_CACHE_TTL
            self._search_contexts = {
                k: v for k, v in self._search_contexts.items() if v.updated_at >= cutoff
            }
        self._pending.pop(umo, None)
        self._search_contexts[umo] = search
        return search.torrent_ids

    async def _cmd_search(self, event: AstrMessageEvent, args: str):
        query, page = _parse_page(args)
        if not query:
            yield event.plain_result("用法：azusa 搜索 <关键词> [页码]")
            return
        try:
            data = await self._call_api(
                "torrent.search", params={"query": query, "page": page, "per_page": self._per_page()}
            )
        except Exception as e:
            yield event.plain_result(self._err_text(e))
            return
        items = [t for t in data.get("items") or [] if str(t.get("id", "")).isdigit()]
        self._remember_search(event.unified_msg_origin, query, page, items)
        lines = [f"🔎 搜索「{query}」结果："]
        if not items:
            lines.append("（没有找到匹配的种子）")
        for i, t in enumerate(items, 1):
            lines.append(_fmt_torrent_line(i, t))
        pg = _fmt_pagination(data)
        if pg:
            lines.append(pg)
        if items:
            lines.append("💡 直接回复：推送1 / 推送 1,3 / 下载1 / 详情1 / 下一页")
        for msg in _chunks(lines):
            yield event.plain_result(msg)

    async def _cmd_detail(self, event: AstrMessageEvent, args: str):
        tids = self._resolve_tids(event, args)
        if not tids:
            yield event.plain_result(
                "用法：azusa 详情 <种子id 或 #序号>\n（#序号 = 最近一次搜索结果中的第几个）"
            )
            return
        tid = tids[0]
        try:
            t = await self._call_api("torrent.detail", params={"id": tid})
        except Exception as e:
            yield event.plain_result(self._err_text(e))
            return
        descr = _strip_html(_get(t, "descr", "description", "intro", default=""))
        files = _get(t, "files", default=[]) or []
        promo = _extract_promo_tag(t)
        lines = [
            f"🧲 {promo}种子 [{_get(t, 'id', default=tid)}] **{_get(t, 'name', 'title', default='')}**",
            f"分类：{_get(t, 'category', default='—')}  制作组：{_get(t, 'team', 'team_name', default='—')}"
            f"  编码：{_get(t, 'codec', default='—')}  规格：{_get(t, 'standard', default='—')}",
            f"大小：{_fmt_size(_get(t, 'size'))}  ↑{_fmt_num(_get(t, 'seeders'))} ↓{_fmt_num(_get(t, 'leechers'))}"
            f" 完成：{_fmt_num(_get(t, 'completed', 'times_completed'))}",
            f"发布时间：{str(_get(t, 'added', 'created_at', default='—'))[:19]}",
        ]
        if descr:
            lines.append("—— 简介 ——")
            lines.append(descr[:600] + ("…（已截断）" if len(descr) > 600 else ""))
        if files:
            lines.append(f"—— 文件列表（共 {len(files)} 个，最多显示 20 个）——")
            for f in files[:20]:
                lines.append(f"· {_get(f, 'name', 'filename', default='?')}（{_fmt_size(_get(f, 'size'))}）")
        for msg in _chunks(lines):
            yield event.plain_result(msg)

    async def _cmd_download(self, event: AstrMessageEvent, args: str):
        tids = self._resolve_tids(event, args)
        if not tids:
            yield event.plain_result(
                "用法：azusa 下载 <种子id 或 #序号>\n（支持多选，如「下载 1,3」或「azusa 下载 #1 #2」）"
            )
            return
        for tid in tids:
            try:
                data = await self._call_api("torrent.download", params={"id": tid})
            except Exception as e:
                yield event.plain_result(f"[{tid}] {self._err_text(e)}")
                continue
            url = _get(data, "url", "download_url", "link", default="")
            expire = _get(data, "expires_in", "expire", default="3600")
            if not url:
                yield event.plain_result(
                    f"❌ [{tid}] 未获取到下载链接，接口返回：{json.dumps(data, ensure_ascii=False)[:200]}"
                )
                continue
            yield event.plain_result(
                f"🧲 种子 [{tid}] 下载链接（{expire}秒内有效）：\n{url}\n\n"
                "⚠️ 链接含个人凭据，请勿分享给他人。"
            )

    # -------------------- qBittorrent 推送（复用实例） --------------------

    async def _get_qb(self) -> QbClient | None:
        url = str(self.config.get("qb_url", "") or "").strip()
        if not url:
            if self._qb_client is not None:
                old = self._qb_client
                self._qb_client = None
                self._qb_sig = None
                await old.close()
            return None

        sig = (
            url,
            str(self.config.get("qb_username", "") or ""),
            str(self.config.get("qb_password", "") or ""),
            str(self.config.get("qb_savepath", "") or ""),
            str(self.config.get("qb_api_key", "") or ""),
        )
        if self._qb_client is not None and self._qb_sig == sig:
            return self._qb_client

        if self._qb_client is not None:
            old = self._qb_client
            self._qb_client = None
            await old.close()

        self._qb_client = QbClient(
            sig[0],
            username=sig[1],
            password=sig[2],
            savepath=sig[3],
            api_key=sig[4],
        )
        self._qb_sig = sig
        return self._qb_client

    async def _cmd_qb(self, event: AstrMessageEvent, args: str):
        qb = await self._get_qb()
        if not qb:
            yield event.plain_result(
                "❌ 尚未配置 qBittorrent。请在 AstrBot WebUI 插件配置中填写：\n"
                "qb_url（如 http://127.0.0.1:8080），以及 API 密钥 qb_api_key 或用户名密码 qb_username/qb_password，"
                "可选 qb_savepath 作为默认下载目录。"
            )
            return
        try:
            await qb.ping()
        except QbError as e:
            yield event.plain_result(f"❌ {e}")
            return
        path = qb.savepath or "qB 默认目录"
        auth = f"API 密钥（{qb.api_key[:4]}****）" if qb.api_key else f"账号 {qb.username}"
        yield event.plain_result(f"✅ qBittorrent 连接成功（{auth}），下载将保存到：{path}")

    async def _cmd_push(self, event: AstrMessageEvent, args: str):
        tids = self._resolve_tids(event, args)
        if not tids:
            yield event.plain_result(
                "用法：azusa 推送 <种子id 或 #序号>  把种子推送到 qBittorrent 下载\n"
                "（支持多选，如「推送 1,3」或「推送 1-3」）"
            )
            return
        qb = await self._get_qb()
        if not qb:
            yield event.plain_result(
                "❌ 尚未配置 qBittorrent。请在 AstrBot WebUI 插件配置中填写：\n"
                "qb_url（如 http://127.0.0.1:8080），以及 API 密钥 qb_api_key 或用户名密码 qb_username/qb_password，"
                "可选 qb_savepath 作为默认下载目录。"
            )
            return

        if not self.interaction_current():
            return
        if self._confirm_before_push():
            desc = f"推送 {len(tids)} 个种子到 qBittorrent 下载：{tids}\n保存目录：{qb.savepath or 'qB 默认目录'}"
            expire = self._arm_pending(event, desc, self._exec_push_tids, {"tids": tids, "event": event})
            yield event.plain_result(self._confirm_hint(desc, expire))
            return

        for msg in await self._exec_push_tids(tids, event=event):
            yield event.plain_result(msg)

    async def _exec_push_tids(self, tids: list[int], event: AstrMessageEvent | None = None) -> list[str]:
        qb = await self._get_qb()
        if not qb:
            return ["❌ qBittorrent 配置已失效。"]
        center = getattr(self, 'download_center', None)
        path = qb.savepath or "qB 默认目录"
        titles: dict[int, str] = {}
        if event is not None:
            ctx = self._search_contexts.get(event.unified_msg_origin)
            if ctx is not None:
                for tid_val, name in zip(ctx.torrent_ids, ctx.titles):
                    titles[tid_val] = name
        lines: list[str] = []
        for tid in tids:
            title = titles.get(tid) or f"种子 #{tid}"
            job = None
            if center and event is not None:
                job, dup = center.begin(event, 'azusa', ('azusa', tid), title)
                if dup:
                    lines.append(f"⏭️ 种子 [{tid}] {dup}")
                    continue
            try:
                data = await self._call_api("torrent.download", params={"id": tid})
                url = _get(data, "url", "download_url", "link", default="")
                if not url:
                    if center and job is not None:
                        center.finish(job, '失败', note='未获取到下载链接')
                    lines.append(f"❌ 种子 [{tid}] 未获取到下载链接。")
                    continue
                await qb.add_url(url)
                if center and job is not None:
                    job.state = '已提交'
                    job.note = f'已提交至 qBittorrent（{path}）'
                    center._emit('download.submitted', {'job': job, 'source': 'azusa', 'owner': job.owner},
                                 dedup_key=f'dl:sub:{job.number}')
                lines.append(f"✅ 种子 [{tid}] 已推送到 qBittorrent（{path}）")
            except NotAuthorized:
                if center and job is not None:
                    center.finish(job, '失败', note='未授权')
                return [self._err_text(NotAuthorized())]
            except AzusaAPIError as e:
                if center and job is not None:
                    center.finish(job, '失败', note='接口错误')
                lines.append(f"❌ 种子 [{tid}] {self._err_text(e).lstrip('❌ ')}")
            except QbError as e:
                if center and job is not None:
                    center.finish(job, '失败', note='qBittorrent 异常')
                lines.append(f"❌ 种子 [{tid}] {e}")
            except Exception as e:
                if center and job is not None:
                    center.finish(job, '失败', note=type(e).__name__)
                lines.append(f"❌ 种子 [{tid}] {self._err_text(e).lstrip('❌ ')}")
        return ["\n".join(lines)] if lines else ["没有可推送的种子。"]

    # -------------------- 二次确认 --------------------

    async def _cmd_confirm(self, event: AstrMessageEvent, args: str = ""):
        origin = event.unified_msg_origin
        pend = self._pending.get(origin)
        if not pend:
            yield event.plain_result("当前没有待确认的操作。")
            return
        if time.time() > pend["expires"]:
            self._pending.pop(origin, None)
            yield event.plain_result("⌛ 确认已超时，请重新发起操作。")
            return
        self._pending.pop(origin)
        try:
            results = await pend["fn"](**pend["kwargs"])
        except Exception as e:
            yield event.plain_result(self._err_text(e))
            return
        for msg in results:
            yield event.plain_result(msg)

    async def _cmd_cancel(self, event: AstrMessageEvent, args: str = ""):
        pend = self._pending.pop(event.unified_msg_origin, None)
        if pend:
            yield event.plain_result("已取消待确认操作。")
        else:
            yield event.plain_result("当前没有待确认的操作。")

    # -------------------- 自然语言（LLM 工具：仅搜索与下载） --------------------

    def _tool_guard(self, event: AstrMessageEvent) -> str | None:
        if not self._is_private(event):
            return "该功能禁止在群聊中使用，请私聊操作。"
        if not self._is_authorized_session(event):
            return "当前会话无权操作此 Azusa 账号。"
        if not self.client:
            return "尚未授权 Azusa 站点，请用户先在私聊中发送「azusa 授权」完成设备授权。"
        return None

    @filter.llm_tool("azusa_search_torrents")
    async def lt_search(self, event: AstrMessageEvent, query: str, page: int = 1):
        """在 Azusa PT 站（梓喵）站内搜索漫画/资源种子。query 为关键词；page 为页码，从 1 开始。"""
        guard = self._tool_guard(event)
        if guard:
            return guard
        try:
            safe_page = max(1, int(page))
            data = await self._call_api(
                "torrent.search",
                params={"query": query, "page": safe_page, "per_page": self._per_page()},
            )
            items = [t for t in data.get("items") or [] if str(t.get("id", "")).isdigit()]
            if not items:
                return f"「{query}」没有找到匹配的种子。"
            lines = [f"「{query}」搜索结果："]
            for i, t in enumerate(items, 1):
                lines.append(_fmt_torrent_line(i, t))
            pg = _fmt_pagination(data)
            if pg:
                lines.append(pg)
            self._remember_search(event.unified_msg_origin, query, safe_page, items)
            lines.append("可直接回复「推送1」、「下载1」或「详情1」。")
            return "\n".join(lines)
        except Exception as e:
            return self._err_text(e)

    @filter.llm_tool("azusa_torrent_detail")
    async def lt_detail(self, event: AstrMessageEvent, torrent_id: int):
        """查看 Azusa PT 站某一种子的详情（含简介与文件列表）。torrent_id 为种子编号。"""
        guard = self._tool_guard(event)
        if guard:
            return guard
        try:
            t = await self._call_api("torrent.detail", params={"id": int(torrent_id)})
            return "\n".join(
                [
                    f"[{torrent_id}] {_get(t, 'name', 'title', default='')}",
                    f"大小 {_fmt_size(_get(t, 'size'))} | ↑{_fmt_num(_get(t, 'seeders'))} ↓{_fmt_num(_get(t, 'leechers'))}",
                    _strip_html(_get(t, "descr", "description", default=""))[:500],
                ]
            )
        except Exception as e:
            return self._err_text(e)

    @filter.llm_tool("azusa_download_link")
    async def lt_download(self, event: AstrMessageEvent, torrent_id: int):
        """获取 Azusa PT 站某一种子的 .torrent 下载链接（1 小时有效，敏感信息不可外传）。"""
        guard = self._tool_guard(event)
        if guard:
            return guard
        try:
            data = await self._call_api("torrent.download", params={"id": int(torrent_id)})
            url = _get(data, "url", "download_url", "link", default="")
            return f"下载链接（1小时内有效，勿分享）：\n{url}" if url else "未获取到下载链接。"
        except Exception as e:
            return self._err_text(e)

    @filter.llm_tool("azusa_push_to_qb")
    async def lt_push_qb(self, event: AstrMessageEvent, torrent_id: int):
        """把 Azusa PT 站某一种子推送到用户配置的 qBittorrent 开始下载。torrent_id 为种子编号。"""
        guard = self._tool_guard(event)
        if guard:
            return guard
        tid = str(torrent_id).strip()
        if not tid.isdigit():
            return "torrent_id 必须是种子编号。"
        texts = []
        async for r in self._cmd_push(event, tid):
            try:
                texts.extend(getattr(seg, "text", "") for seg in r.chain)
            except Exception:
                pass
        return "\n".join(t for t in texts if t) or "已处理。"

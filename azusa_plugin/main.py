"""Azusa (梓喵) PT 站助手 — AstrBot 插件

特性：
- 仅私聊可用（群聊中触发会提示拒绝）
- 设备授权流程获取凭证，secret 只保存在本地数据目录，绝不回显
- 消耗魔力值 / 发送消息 / 删除等敏感操作均需二次确认（azusa 确认 / azusa 取消）
- 长列表结果自动分段发送
- 显式命令与自然语言（LLM 工具）并行支持
"""

import asyncio
import html as html_lib
import json
import re
import time
from pathlib import Path

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, StarTools, register
from astrbot.core.message.message_event_result import MessageChain

try:
    from .azusa_client import (
        AzusaAPIError,
        AzusaClient,
        device_authorize,
        device_token,
    )
except ImportError:  # 兼容非包加载方式
    from azusa_client import AzusaAPIError, AzusaClient, device_authorize, device_token

try:
    from .qb_client import QbClient, QbError
except ImportError:  # 兼容非包加载方式
    from qb_client import QbClient, QbError


class NotAuthorized(Exception):
    pass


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


def _chunks(lines: list[str], per: int = 18) -> list[str]:
    """把行列表切成若干条消息，避免单条过长被截断"""
    if not lines:
        return ["（无结果）"]
    lines = [str(x) for x in lines if str(x).strip()]
    if not lines:
        return ["（无结果）"]
    return ["\n".join(lines[i : i + per]) for i in range(0, len(lines), per)]


def _recv_params(receiver: str) -> dict:
    """用户输入纯数字按用户 ID 处理，否则按用户名处理"""
    receiver = str(receiver).strip()
    if receiver.isdigit():
        return {"receiver_id": int(receiver)}
    return {"receiver": receiver}


def _parse_ids(s: str) -> list[int]:
    return [int(x) for x in re.findall(r"\d+", s)]


def _split_text(text: str, width: int = 1500) -> list[str]:
    """长正文按字符宽度切分为多条消息，避免单条过长被截断"""
    text = (text or "").strip()
    if not text:
        return ["（空）"]
    return [text[i : i + width] for i in range(0, len(text), width)]


def _parse_page(args: str, default: int = 1) -> tuple[str, int]:
    """从参数尾部解析可选页码，返回 (剩余参数, 页码)"""
    args = (args or "").strip()
    parts = args.split()
    if parts and parts[-1].isdigit() and len(parts[-1]) <= 4 and len(parts) > 1:
        return " ".join(parts[:-1]), max(1, int(parts[-1]))
    if args.isdigit():
        return "", max(1, int(args))
    return args, default


# ---------------------------------------------------------------- 格式化


def _fmt_torrent_line(idx: int, t: dict) -> str:
    name = _get(t, "name", "title", "small_descr", default=f"#{_get(t, 'id', default='?')}")
    tid = _get(t, "id", default="?")
    size = _fmt_size(_get(t, "size"))
    seed = _fmt_num(_get(t, "seeders", "seeding_leechers", "seed"))
    leech = _fmt_num(_get(t, "leechers", "leech"))
    done = _fmt_num(_get(t, "completed", "times_completed", "finished"))
    added = str(_get(t, "added", "created_at", "added_at", default=""))[:16]
    return f"{idx}. [{tid}] **{name}**\n    **{size}** | ↑{seed} ↓{leech} 完成:{done} | **{added}**"


def _fmt_pagination(data: dict) -> str:
    p = _get(data, "pagination", default={}) or {}
    if not p:
        return ""
    cur = _get(p, "current_page", default=1)
    last = _get(p, "last_page", default="?")
    total = _get(p, "total", default="?")
    more = "（有更多，可翻页）" if p.get("has_more") else ""
    return f"— 第 {cur}/{last} 页，共 {total} 条 {more}".strip()


def _fmt_user_summary(u: dict) -> list[str]:
    lines = []
    name = _get(u, "username", "user_name", "name")
    if name:
        lines.append(f"👤 {name}（uid: {_get(u, 'id', 'uid', default='?')}）")
    up = _get(u, "uploaded", "upload")
    down = _get(u, "downloaded", "download")
    if up is not None:
        lines.append(f"上传：{_fmt_size(up)}    下载：{_fmt_size(down)}")
    ratio = _get(u, "ratio", "share_ratio")
    if ratio is None and up is not None and down:
        try:
            ratio = float(up) / float(down) if float(down) > 0 else float("inf")
        except (TypeError, ValueError):
            ratio = None
    if ratio is not None:
        lines.append(f"分享率：{ratio if isinstance(ratio, str) else round(float(ratio), 2)}")
    bonus = _get(u, "bonus", "seed_bonus", "magic")
    if bonus is not None:
        lines.append(f"魔力值：{_fmt_num(bonus)}")
    for label, keys in (
        ("做种", ("seeding_count", "seeding", "seeding_size_count")),
        ("下载中", ("leeching_count", "leeching")),
        ("已购勋章", ("medal_count", "medals")),
    ):
        v = _get(u, *keys)
        if v is not None:
            lines.append(f"{label}：{v}")
    title = _get(u, "title", "class", "user_title")
    if title:
        lines.append(f"头衔：{title}")
    return lines or ["（无摘要数据）"]


# ---------------------------------------------------------------- 插件主体


@register("azusa_pt_agent", "azusa", "Azusa (梓喵) PT 站助手：搜索种子、个人数据、魔力值、勋章、收藏、站内信等（仅私聊）", "1.0.0")
class AzusaPlugin(Star):

    def __init__(self, context: Context, config: AstrBotConfig | None = None):
        super().__init__(context)
        self.config = config or {}
        self.client: AzusaClient | None = None
        self._pending: dict[str, dict] = {}  # 每个会话最多一个待确认操作
        self._auth_tasks: set[asyncio.Task] = set()
        self._last_results: dict[str, list[int]] = {}  # 会话 → 最近一次搜索的种子id，支持 #序号 短引用
        self._load_client()

    async def terminate(self):
        for t in self._auth_tasks:
            t.cancel()
        self._auth_tasks.clear()
        if self.client:
            await self.client.close()
            self.client = None

    # -------------------- 凭证管理 --------------------

    def _cred_path(self) -> Path:
        try:
            d = StarTools.get_data_dir("azusa_pt_agent")
        except Exception:
            d = Path("data") / "azusa_pt_agent"
        d.mkdir(parents=True, exist_ok=True)
        return d / "credentials.json"

    def _user_agent(self) -> str:
        return str(self.config.get("user_agent", "") or "").strip()

    def _load_client(self):
        path = self._cred_path()
        if not path.exists():
            return
        try:
            cred = json.loads(path.read_text(encoding="utf-8"))
            if cred.get("access_key") and cred.get("secret"):
                self.client = AzusaClient(
                    cred["access_key"], cred["secret"], user_agent=self._user_agent()
                )
        except Exception as e:
            logger.warning(f"[azusa] 加载凭证失败：{e}")

    def _save_creds(self, access_key: str, secret: str):
        # 安全要求：secret 只保存到受控本地文件，不写日志、不回显
        self._cred_path().write_text(
            json.dumps(
                {
                    "access_key": access_key,
                    "secret": secret,
                    "client_name": str(self.config.get("client_name", "AstrBot-Azusa-Agent")),
                    "saved_at": int(time.time()),
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

    def _clear_creds(self):
        path = self._cred_path()
        if path.exists():
            path.unlink()

    async def _call_api(self, action: str, method: str = "POST", params: dict | None = None) -> dict:
        if self.client is None:
            raise NotAuthorized()
        return await self.client.request(action, method, params)

    def _per_page(self) -> int:
        try:
            v = int(self.config.get("per_page", 10))
        except (TypeError, ValueError):
            v = 10
        return max(1, min(100, v))

    # -------------------- 通用辅助 --------------------

    def _is_private(self, event: AstrMessageEvent) -> bool:
        try:
            return bool(event.is_private_chat())
        except Exception:
            try:
                return not event.get_group_id()
            except Exception:
                return True

    def _deny_group(self, event: AstrMessageEvent):
        return event.plain_result("🔒 为保护账号安全，Azusa 插件仅支持私聊使用，请私信我后再试。")

    def _arm_pending(self, event: AstrMessageEvent, desc: str, fn, kwargs: dict):
        expire = 180
        try:
            expire = max(30, int(self.config.get("confirm_expire_sec", 180)))
        except (TypeError, ValueError):
            pass
        self._pending[event.unified_msg_origin] = {
            "fn": fn,
            "kwargs": kwargs,
            "desc": desc,
            "expires": time.time() + expire,
        }

    @staticmethod
    def _confirm_hint(desc: str) -> str:
        return (
            f"⚠️ 待确认操作：\n{desc}\n\n"
            "回复「azusa 确认」执行，回复「azusa 取消」放弃（3 分钟内有效）。"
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
        """Azusa PT 站助手主命令"""
        if not self._is_private(event):
            yield self._deny_group(event)
            return

        text = (event.message_str or "").strip().lstrip("/!#").strip()
        parts = text.split(None, 1)
        if parts and parts[0].lower() in ("azusa", "梓喵"):
            rest = parts[1] if len(parts) > 1 else ""
        else:
            rest = text  # 无空格中文别名（如“梓喵帮助”）已被 AstrBot 匹配命令词

        sub_parts = rest.split(None, 1)
        sub = sub_parts[0] if sub_parts else "帮助"
        args = sub_parts[1] if len(sub_parts) > 1 else ""

        routes = {
            "帮助": self._cmd_help, "help": self._cmd_help,
            "状态": self._cmd_status, "授权": self._cmd_auth, "登录": self._cmd_auth,
            "cookie": self._cmd_auth, "解绑": self._cmd_unbind, "站点": self._cmd_site, "公告": self._cmd_announcements, "读公告": self._cmd_read_announcement,
            "搜索": self._cmd_search, "详情": self._cmd_detail, "下载": self._cmd_download,
            "推送": self._cmd_push, "qb": self._cmd_qb,
            "我的": self._cmd_profile, "做种": self._cmd_seeding,
            "下载中": self._cmd_leeching, "已完成": self._cmd_finished, "魔力": self._cmd_bonus,
            "赠魔力": self._cmd_bonus_gift,
            "勋章": self._cmd_medals, "我的勋章": self._cmd_my_medals,
            "买勋章": self._cmd_medal_buy, "送勋章": self._cmd_medal_gift,
            "展示勋章": self._cmd_medal_display,
            "人物卡": self._cmd_characters, "展示人物卡": self._cmd_character_display,
            "收藏": self._cmd_bookmarks, "加收藏": self._cmd_bookmark_add, "删收藏": self._cmd_bookmark_remove,
            "信箱": self._cmd_messages, "读信": self._cmd_message_read,
            "发信": self._cmd_message_send, "删信": self._cmd_message_delete,
            "管理": self._cmd_staff_contact,
            "凭证": self._cmd_credentials, "吊销": self._cmd_credential_revoke,
            "确认": self._cmd_confirm, "取消": self._cmd_cancel,
        }
        handler = routes.get(sub) or routes["帮助"]
        async for msg in handler(event, args):
            yield msg

    # -------------------- 帮助 --------------------

    async def _cmd_help(self, event: AstrMessageEvent, args: str = ""):
        sections = [
            "📖 Azusa PT 助手（仅私聊可用）\n"
            "— 账号 —\n"
            "azusa 授权  开始设备授权（首次必做）\n"
            "azusa 状态  查看授权状态与账号摘要\n"
            "azusa 站点  查看站点信息\n"
            "azusa 凭证  查看站点上的授权凭证\n"
            "azusa 吊销 <id>  吊销凭证（需确认）\n"
            "azusa 解绑  删除本地凭证（需确认）",
            "— 种子 —\n"
            "azusa 搜索 <关键词> [页码]\n"
            "azusa 详情 <种子ID>\n"
            "azusa 下载 <种子ID|#序号>  获取1小时有效下载链接\n"
            "azusa 推送 <种子ID|#序号>  推送到 qBittorrent 下载\n"
            "azusa qb  测试 qB 连接与保存目录\n"
            "⚡ 快捷：搜索结果出来后，直接回复 推送1 / 下载1 / 详情1（序号=结果中的第几个）\n"
            "（#序号 = 最近一次搜索结果中的第几个，如「azusa 搜索 漫画」后「azusa 推送 #1」）",
            "— 个人数据 —\n"
            "azusa 我的\n"
            "azusa 做种 [页码] / 下载中 [页码] / 已完成 [页码]\n"
            "azusa 魔力 [页码]  魔力值余额与流水\n"
            "azusa 赠魔力 <用户ID或用户名> <数量> [留言]（需确认）",
            "— 勋章 / 人物卡 —\n"
            "azusa 勋章 [页码]  勋章商店\n"
            "azusa 我的勋章 [页码] / 人物卡 [页码]\n"
            "azusa 买勋章 <勋章ID>（需确认）\n"
            "azusa 送勋章 <勋章ID> <用户>（需确认）\n"
            "azusa 展示勋章 <id1,id2,...|清空>（最多5个，需确认）\n"
            "azusa 展示人物卡 <details|forums> <id1,...|清空>（需确认）",
            "— 收藏 / 站内信 —\n"
            "azusa 收藏 [页码] / 加收藏 <种子ID> / 删收藏 <种子ID>（需确认）\n"
            "azusa 信箱 [inbox|sent|unread] [页码]\n"
            "azusa 读信 <id> / 删信 <id>（需确认）\n"
            "azusa 发信 <用户> <主题> | <内容>（需确认）",
            "— 其他 —\n"
            "azusa 公告 [页码] / 读公告 <id>\n"
            "azusa 管理 <主题> | <内容>  联系管理组（需确认）\n"
            "azusa 确认 / 取消  敏感操作的二次确认\n\n"
            "也可以直接用自然语言对我说，例如“帮我搜一下 2024 的4K资源”。",
        ]
        for msg in _chunks(sections, per=3):
            yield event.plain_result(msg)

    # -------------------- 账号 / 授权 --------------------

    async def _cmd_auth(self, event: AstrMessageEvent, args: str):
        extra = args.strip()
        if self.client and not extra.startswith("重新"):
            yield event.plain_result(
                "ℹ️ 已存在授权凭证。如需重新授权，请先执行「azusa 解绑」"
                "（或在站点 agent_auth.php 页面吊销旧凭证）。"
            )
            return
        if extra:
            yield event.plain_result(
                "ℹ️ 站点 agent.php 接口仅支持签名鉴权，Cookie 无法用于本插件，已忽略输入内容。\n"
                "下面改用设备授权流程获取凭证。"
            )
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

    async def _poll_auth(self, session: str, device_code: str, interval: int,
                         expires_in: int):
        deadline = time.time() + expires_in
        await asyncio.sleep(interval)
        while time.time() < deadline:
            try:
                data = await device_token(device_code, user_agent=self._user_agent())
            except AzusaAPIError as e:
                if e.ret == 4004:  # device_code 非法，直接终止
                    await self._notify(session, f"❌ 设备授权失败：{e.msg}")
                    return
                await asyncio.sleep(interval)
                continue
            status = data.get("status")
            if status == "approved":
                ak, sk = data.get("access_key"), data.get("secret")
                if ak and sk:
                    self._save_creds(ak, sk)
                    if self.client:
                        await self.client.close()
                    self.client = AzusaClient(ak, sk, user_agent=self._user_agent())
                    await self._notify(
                        session, "✅ 授权成功，凭证已保存到本机。现在可以使用 azusa 命令了。"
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
            # pending / slow_down / consumed → 继续等待
            await asyncio.sleep(interval + (1 if status == "slow_down" else 0))
        await self._notify(session, "⌛ 授权等待超时，请重新执行「azusa 授权」。")

    async def _cmd_unbind(self, event: AstrMessageEvent, args: str):
        self._arm_pending(
            event,
            "删除本地保存的 Azusa 授权凭证（如需彻底失效，可在站点 agent_auth.php 页面吊销）",
            self._exec_unbind,
            {},
        )
        yield event.plain_result(self._confirm_hint("删除本地保存的 Azusa 授权凭证"))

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
        lines.extend(_fmt_user_summary(user if user else data))
        for msg in _chunks(lines):
            yield event.plain_result(msg)

    async def _cmd_site(self, event: AstrMessageEvent, args: str):
        try:
            data = await self._call_api("site.info")
        except Exception as e:
            yield event.plain_result(self._err_text(e))
            return
        site = _get(data, "site", default=data) or {}
        lines = ["🌐 站点信息"]
        for label, keys in (
            ("名称", ("name", "site_name", "title")),
            ("地址", ("url", "base_url", "domain", "site_url")),
            ("种子数", ("torrents", "torrent_count", "torrents_count")),
            ("用户数", ("users", "user_count", "users_count")),
            ("做种/下载数", ("seeders", "seeders_count")),
            ("活跃用户", ("active_users", "activeusers")),
        ):
            v = _get(site, *keys)
            if v is not None:
                lines.append(f"{label}：{v}")
        if len(lines) == 1:
            # 字段名与预期不符时，原样展示部分返回内容便于排查
            lines.append(json.dumps(site, ensure_ascii=False)[:500])
        for msg in _chunks(lines):
            yield event.plain_result(msg)

    async def _cmd_credentials(self, event: AstrMessageEvent, args: str):
        try:
            data = await self._call_api("credential.list")
        except Exception as e:
            yield event.plain_result(self._err_text(e))
            return
        items = _get(data, "items", default=data if isinstance(data, list) else []) or []
        lines = ["🗂 我的授权凭证："]
        for i, c in enumerate(items, 1):
            lines.append(
                f"{i}. id={_get(c, 'id', default='?')}  {(_get(c, 'client_name', 'name', default='?'))}"
                f"  scopes={_get(c, 'scopes', default='?')}"
                f"  最近使用：{str(_get(c, 'last_used_at', 'last_used', default='—'))[:19]}"
            )
        lines.append("提示：不需要的凭证请及时用「azusa 吊销 <id>」吊销。")
        for msg in _chunks(lines):
            yield event.plain_result(msg)

    async def _cmd_credential_revoke(self, event: AstrMessageEvent, args: str):
        ids = _parse_ids(args)
        if len(ids) != 1:
            yield event.plain_result("用法：azusa 吊销 <凭证id>（id 可用「azusa 凭证」查询）")
            return
        self._arm_pending(
            event, f"吊销站点授权凭证 id={ids[0]}（吊销后该凭证立即失效）",
            self._exec_credential_revoke, {"cred_id": ids[0]},
        )
        yield event.plain_result(self._confirm_hint(f"吊销站点授权凭证 id={ids[0]}"))

    async def _exec_credential_revoke(self, cred_id: int) -> list[str]:
        await self._call_api("credential.revoke", params={"id": cred_id})
        return [f"✅ 凭证 id={cred_id} 已吊销。若那是当前使用的凭证，请重新「azusa 授权」。"]

    # -------------------- 公告 --------------------

    async def _cmd_announcements(self, event: AstrMessageEvent, args: str):
        _, page = _parse_page(args)
        try:
            data = await self._call_api("announcement.list", params={"page": page})
        except Exception as e:
            yield event.plain_result(self._err_text(e))
            return
        items = _get(data, "items", default=[]) or []
        lines = ["📢 站点公告："]
        for i, a in enumerate(items, 1):
            unread = "🔴" if a.get("unread") or not a.get("read") else "🔵"
            lines.append(
                f"{i}. {unread} [{_get(a, 'id', default='?')}] {_get(a, 'title', 'subject', default='无标题')}"
                f"（{str(_get(a, 'created_at', 'date', 'added', default=''))[:10]}）"
            )
        pg = _fmt_pagination(data)
        if pg:
            lines.append(pg)
        lines.append("用「azusa 读公告 <id>」查看正文。")
        for msg in _chunks(lines):
            yield event.plain_result(msg)

    async def _cmd_read_announcement(self, event: AstrMessageEvent, args: str):
        ids = _parse_ids(args)
        if len(ids) != 1:
            yield event.plain_result("用法：azusa 读公告 <公告id>")
            return
        try:
            data = await self._call_api("announcement.read", params={"id": ids[0]})
        except Exception as e:
            yield event.plain_result(self._err_text(e))
            return
        body = _strip_html(_get(data, "content", "body", "text", default=""))
        yield event.plain_result(f"📢 公告 [{ids[0]}] {_get(data, 'title', 'subject', default='')}")
        for msg in _split_text(body):
            yield event.plain_result(msg)

    # -------------------- 种子 --------------------

    def _resolve_tid(self, event: AstrMessageEvent, token: str) -> int | None:
        """把「#序号」（最近一次搜索结果中的第几个）或站点种子id解析为种子id"""
        token = (token or "").strip()
        if token.startswith("#"):
            n = token[1:]
            if not n.isdigit():
                return None
            ids = self._last_results.get(event.unified_msg_origin) or []
            return ids[int(n) - 1] if 1 <= int(n) <= len(ids) else None
        return int(token) if token.isdigit() else None

    # -------------------- 快捷指令（无 azusa 前缀） --------------------

    _SHORT_TID_RE = re.compile(r"^(推送|下载|详情)\s*#?(\d+)$")

    @filter.regex(r"^(推送|下载|详情)\s*#?\d+$")
    async def cmd_short_tid(self, event: AstrMessageEvent):
        """快捷指令：推送1 / 下载1 / 详情1（序号指最近一次搜索结果）"""
        if not self._is_private(event):
            yield self._deny_group(event)
            return
        m = self._SHORT_TID_RE.match(event.message_str.strip())
        if not m:
            return
        sub, target = m.group(1), f"#{m.group(2)}"
        handler = {"推送": self._cmd_push, "下载": self._cmd_download, "详情": self._cmd_detail}[sub]
        async for r in handler(event, target):
            yield r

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
        items = _get(data, "items", default=[]) or []
        self._last_results[event.unified_msg_origin] = [
            int(t["id"]) for t in items if str(_get(t, "id", default="")).isdigit()
        ]
        lines = [f"🔎 搜索「{query}」结果："]
        if not items:
            lines.append("（没有找到匹配的种子）")
        for i, t in enumerate(items, 1):
            lines.append(_fmt_torrent_line(i, t))
        pg = _fmt_pagination(data)
        if pg:
            lines.append(pg)
        if items:
            lines.append("💡 后续直接回复：推送1（下载到 qB）、下载1（获取链接）、详情1；完整写法 azusa 推送 #1 同样有效。")
        for msg in _chunks(lines):
            yield event.plain_result(msg)

    async def _cmd_detail(self, event: AstrMessageEvent, args: str):
        tid = self._resolve_tid(event, args.strip().split()[0] if args.strip() else "")
        if tid is None:
            yield event.plain_result(
                "用法：azusa 详情 <种子id 或 #序号>\n（#序号 = 最近一次搜索结果中的第几个）"
            )
            return
        try:
            t = await self._call_api("torrent.detail", params={"id": tid})
        except Exception as e:
            yield event.plain_result(self._err_text(e))
            return
        descr = _strip_html(_get(t, "descr", "description", "intro", default=""))
        files = _get(t, "files", default=[]) or []
        lines = [
            f"🧲 种子 [{_get(t, 'id', default=tid)}] **{_get(t, 'name', 'title', default='')}**",
            f"分类：{_get(t, 'category', default='—')}  制作组：{_get(t, 'team', 'team_name', default='—')}"
            f"  编码：{_get(t, 'codec', default='—')}  规格：{_get(t, 'standard', default='—')}",
            f"大小：{_fmt_size(_get(t, 'size'))}  ↑{_fmt_num(_get(t, 'seeders'))} ↓{_fmt_num(_get(t, 'leechers'))}"
            f" 完成：{_fmt_num(_get(t, 'completed', 'times_completed'))}",
            f"发布时间：{str(_get(t, 'added', 'created_at', default='—'))[:19]}"
            f"  发布者：{_get(t, 'owner', 'uploader', 'username', default='—')}",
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
        tid = self._resolve_tid(event, args.strip().split()[0] if args.strip() else "")
        if tid is None:
            yield event.plain_result(
                "用法：azusa 下载 <种子id 或 #序号>\n（#序号 = 最近一次搜索结果中的第几个）"
            )
            return
        try:
            data = await self._call_api("torrent.download", params={"id": tid})
        except Exception as e:
            yield event.plain_result(self._err_text(e))
            return
        url = _get(data, "url", "download_url", "link", default="")
        expire = _get(data, "expires_in", "expire", default="3600")
        if not url:
            yield event.plain_result(f"❌ 未获取到下载链接，接口返回：{json.dumps(data, ensure_ascii=False)[:200]}")
            return
        yield event.plain_result(
            f"🧲 种子 [{tid}] 下载链接（{expire}秒内有效）：\n{url}\n\n"
            "⚠️ 链接含个人凭据，请勿分享给他人，也不要用于批量刷流。"
        )

    # -------------------- qBittorrent 推送 --------------------

    def _qb(self) -> QbClient | None:
        url = str(self.config.get("qb_url", "") or "").strip()
        if not url:
            return None
        return QbClient(
            url,
            username=str(self.config.get("qb_username", "") or ""),
            password=str(self.config.get("qb_password", "") or ""),
            savepath=str(self.config.get("qb_savepath", "") or ""),
            api_key=str(self.config.get("qb_api_key", "") or ""),
        )

    async def _cmd_qb(self, event: AstrMessageEvent, args: str):
        qb = self._qb()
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
        finally:
            await qb.close()
        path = qb.savepath or "qB 默认目录"
        auth = f"API 密钥（{qb.api_key[:4]}****）" if qb.api_key else f"账号 {qb.username}"
        yield event.plain_result(f"✅ qBittorrent 连接成功（{auth}），下载将保存到：{path}")

    async def _cmd_push(self, event: AstrMessageEvent, args: str):
        tid = self._resolve_tid(event, args.strip().split()[0] if args.strip() else "")
        if tid is None:
            yield event.plain_result(
                "用法：azusa 推送 <种子id 或 #序号>  把种子推送到 qBittorrent 下载\n"
                "（#序号 = 最近一次搜索结果中的第几个，如：azusa 搜索 漫画 后执行 azusa 推送 #1）"
            )
            return
        qb = self._qb()
        if not qb:
            yield event.plain_result(
                "❌ 尚未配置 qBittorrent。请在 AstrBot WebUI 插件配置中填写：\n"
                "qb_url（如 http://127.0.0.1:8080），以及 API 密钥 qb_api_key 或用户名密码 qb_username/qb_password，"
                "可选 qb_savepath 作为默认下载目录。"
            )
            return
        try:
            data = await self._call_api("torrent.download", params={"id": tid})
            url = _get(data, "url", "download_url", "link", default="")
            if not url:
                yield event.plain_result(
                    f"❌ 未获取到下载链接，接口返回：{json.dumps(data, ensure_ascii=False)[:200]}"
                )
                return
            await qb.add_url(url)  # 内部会先自动登录
        except NotAuthorized:
            yield event.plain_result(self._err_text(NotAuthorized()))
            return
        except AzusaAPIError as e:
            yield event.plain_result(self._err_text(e))
            return
        except QbError as e:
            yield event.plain_result(f"❌ {e}")
            return
        except Exception as e:
            yield event.plain_result(self._err_text(e))
            return
        finally:
            await qb.close()
        path = qb.savepath or "qB 默认目录"
        yield event.plain_result(
            f"✅ 种子 [{tid}] 已推送到 qBittorrent 下载（保存目录：{path}）。\n"
            "用「azusa 下载中」可查看站点侧进度。"
        )

    # -------------------- 个人数据 --------------------

    async def _cmd_profile(self, event: AstrMessageEvent, args: str):
        try:
            data = await self._call_api("user.profile")
        except Exception as e:
            yield event.plain_result(self._err_text(e))
            return
        lines = ["👤 我的信息"] + _fmt_user_summary(data)
        for msg in _chunks(lines):
            yield event.plain_result(msg)

    async def _user_list(self, action: str, title: str, page: int, fmt_line):
        data = await self._call_api(action, params={"page": page, "per_page": self._per_page()})
        items = _get(data, "items", default=[]) or []
        lines = [f"{title}（第 {page} 页）："]
        if not items:
            lines.append("（空）")
        for i, it in enumerate(items, 1):
            lines.append(fmt_line(i, it))
        pg = _fmt_pagination(data)
        if pg:
            lines.append(pg)
        return lines

    async def _cmd_seeding(self, event: AstrMessageEvent, args: str):
        _, page = _parse_page(args)
        try:
            lines = await self._user_list(
                "user.seeding", "🌱 做种中", page,
                lambda i, it: f"{i}. [{_get(it, 'torrent_id', 'id', default='?')}] "
                              f"**{_get(it, 'name', 'title', default='?')}**\n"
                              f"    **{_fmt_size(_get(it, 'size'))}** | ↑{_fmt_num(_get(it, 'seeders'))} "
                              f"↓{_fmt_num(_get(it, 'leechers'))} | "
                              f"已上传 {_fmt_size(_get(it, 'uploaded'))}",
            )
        except Exception as e:
            yield event.plain_result(self._err_text(e))
            return
        for msg in _chunks(lines):
            yield event.plain_result(msg)

    async def _cmd_leeching(self, event: AstrMessageEvent, args: str):
        _, page = _parse_page(args)
        try:
            lines = await self._user_list(
                "user.leeching", "⬇️ 下载中", page,
                lambda i, it: f"{i}. [{_get(it, 'torrent_id', 'id', default='?')}] "
                              f"**{_get(it, 'name', 'title', default='?')}**\n"
                              f"    **{_fmt_size(_get(it, 'size'))}** | 进度 {_get(it, 'progress', 'percent', default='?')}",
            )
        except Exception as e:
            yield event.plain_result(self._err_text(e))
            return
        for msg in _chunks(lines):
            yield event.plain_result(msg)

    async def _cmd_finished(self, event: AstrMessageEvent, args: str):
        _, page = _parse_page(args)
        try:
            lines = await self._user_list(
                "user.finished", "✅ 已完成", page,
                lambda i, it: f"{i}. [{_get(it, 'torrent_id', 'id', default='?')}] "
                              f"**{_get(it, 'name', 'title', default='?')}**\n"
                              f"    **{_fmt_size(_get(it, 'size'))}** | "
                              f"完成时间 **{str(_get(it, 'finished_at', 'completed_at', 'time', default='—'))[:19]}**",
            )
        except Exception as e:
            yield event.plain_result(self._err_text(e))
            return
        for msg in _chunks(lines):
            yield event.plain_result(msg)

    async def _cmd_bonus(self, event: AstrMessageEvent, args: str):
        _, page = _parse_page(args)
        try:
            data = await self._call_api("bonus.info", params={"page": page, "per_page": self._per_page()})
        except Exception as e:
            yield event.plain_result(self._err_text(e))
            return
        balance = _get(data, "balance", "bonus", "total")
        lines = ["✨ 魔力值"]
        if balance is not None:
            lines.append(f"当前余额：{_fmt_num(balance)}")
        items = _get(data, "items", "logs", "records", default=[]) or []
        if items:
            lines.append("—— 流水 ——")
            for i, r in enumerate(items, 1):
                amount = _get(r, "amount", "change", "bonus", default="?")
                lines.append(
                    f"{i}. {amount:+} | {_get(r, 'type', 'action', 'reason', default='—')} | "
                    f"{str(_get(r, 'created_at', 'time', 'date', default=''))[:19]}"
                )
        pg = _fmt_pagination(data)
        if pg:
            lines.append(pg)
        for msg in _chunks(lines):
            yield event.plain_result(msg)

    # -------------------- 魔力值赠送 --------------------

    async def _cmd_bonus_gift(self, event: AstrMessageEvent, args: str):
        parts = (args or "").split(None, 2)
        if len(parts) < 2 or not parts[1].isdigit():
            yield event.plain_result("用法：azusa 赠魔力 <用户ID或用户名> <数量> [留言]\n数量范围 25 ~ 500000")
            return
        receiver, amount = parts[0], int(parts[1])
        message = parts[2] if len(parts) > 2 else ""
        if not 25 <= amount <= 500000:
            yield event.plain_result("❌ 数量超出范围（25 ~ 500000）")
            return
        params = {**_recv_params(receiver), "amount": amount}
        if message:
            params["message"] = message
        desc = f"赠送魔力值 {amount} 给 {receiver}" + (f"，留言：{message}" if message else "") + "\n（系统会扣税，实际到账由站点配置决定）"
        self._arm_pending(event, desc, self._exec_bonus_gift, {"params": params})
        yield event.plain_result(self._confirm_hint(desc))

    async def _exec_bonus_gift(self, params: dict) -> list[str]:
        data = await self._call_api("bonus.gift", params=params)
        got = _get(data, "received", "received_amount", "amount_received")
        lines = [f"✅ 魔力值赠送成功（{params.get('amount')}）"]
        if got is not None:
            lines.append(f"对方实际到账：{_fmt_num(got)}")
        balance = _get(data, "balance", "my_balance")
        if balance is not None:
            lines.append(f"我的余额：{_fmt_num(balance)}")
        return lines

    # -------------------- 勋章 / 人物卡 --------------------

    async def _cmd_medals(self, event: AstrMessageEvent, args: str):
        _, page = _parse_page(args)
        try:
            data = await self._call_api(
                "medal.list", params={"page": page, "per_page": self._per_page()}
            )
        except Exception as e:
            yield event.plain_result(self._err_text(e))
            return
        items = _get(data, "items", default=[]) or []
        lines = ["🎖 勋章商店："]
        if not items:
            lines.append("（暂无在售勋章）")
        for i, m in enumerate(items, 1):
            owned = "（已拥有）" if m.get("owned") else ""
            price = _get(m, "price", default="?")
            stock = _get(m, "stock", "inventory", default="?")
            buyable = _get(m, "get_type", default="")
            lines.append(
                f"{i}. [{_get(m, 'medal_id', 'id', default='?')}] {_get(m, 'name', 'medal_name', default='?')}{owned}\n"
                f"    价格 {price} 魔力 | 库存 {stock} | {buyable}"
            )
        pg = _fmt_pagination(data)
        if pg:
            lines.append(pg)
        for msg in _chunks(lines):
            yield event.plain_result(msg)

    async def _cmd_my_medals(self, event: AstrMessageEvent, args: str):
        _, page = _parse_page(args)
        try:
            data = await self._call_api(
                "medal.mine", params={"page": page, "per_page": self._per_page()}
            )
        except Exception as e:
            yield event.plain_result(self._err_text(e))
            return
        items = _get(data, "items", default=[]) or []
        lines = ["🏅 我的勋章（user_medal.id → 名称）："]
        if not items:
            lines.append("（还没有勋章）")
        for i, m in enumerate(items, 1):
            expire = str(_get(m, "expire_at", "expired_at", default=""))[:10]
            status = "已过期" if m.get("expired") else ("有效" if m.get("valid", True) else _get(m, "status", default="—"))
            lines.append(
                f"{i}. user_medal.id={_get(m, 'id', default='?')}  "
                f"{_get(m, 'name', 'medal_name', default='?')}（{status}"
                + (f"，到期 {expire}" if expire else "") + "）"
            )
        pg = _fmt_pagination(data)
        if pg:
            lines.append(pg)
        lines.append("设置展示用「azusa 展示勋章 <user_medal.id列表>」，注意不是勋章编号。")
        for msg in _chunks(lines):
            yield event.plain_result(msg)

    async def _cmd_medal_buy(self, event: AstrMessageEvent, args: str):
        ids = _parse_ids(args)
        if len(ids) != 1:
            yield event.plain_result("用法：azusa 买勋章 <勋章id>（商店里的编号）")
            return
        self._arm_pending(
            event, f"购买勋章 medal_id={ids[0]}（消耗魔力值；余额不足时若开启欠款购买将按价格×1.1 欠款）",
            self._exec_medal_buy, {"medal_id": ids[0]},
        )
        yield event.plain_result(self._confirm_hint(f"购买勋章 medal_id={ids[0]}"))

    async def _exec_medal_buy(self, medal_id: int) -> list[str]:
        await self._call_api("medal.buy", params={"medal_id": medal_id})
        return [f"✅ 勋章 medal_id={medal_id} 购买成功"]

    async def _cmd_medal_gift(self, event: AstrMessageEvent, args: str):
        parts = (args or "").split()
        if len(parts) < 2 or not parts[0].isdigit():
            yield event.plain_result("用法：azusa 送勋章 <勋章id> <用户ID或用户名>\n需消耗魔力值并支付手续费")
            return
        medal_id, receiver = int(parts[0]), parts[1]
        desc = f"把勋章 medal_id={medal_id} 赠送给 {receiver}（消耗魔力值+手续费；对方已拥有或互斥分组冲突会失败）"
        self._arm_pending(
            event, desc, self._exec_medal_gift,
            {"params": {"medal_id": medal_id, **_recv_params(receiver)}},
        )
        yield event.plain_result(self._confirm_hint(desc))

    async def _exec_medal_gift(self, params: dict) -> list[str]:
        await self._call_api("medal.gift", params=params)
        return [f"✅ 勋章赠送成功（medal_id={params.get('medal_id')}）"]

    async def _cmd_medal_display(self, event: AstrMessageEvent, args: str):
        arg = (args or "").strip()
        if not arg:
            yield event.plain_result(
                "用法：azusa 展示勋章 <user_medal.id1,user_medal.id2,...|清空>\n"
                "id 用「azusa 我的勋章」查询；顺序即展示顺序，最多 5 个；传「清空」取消全部展示"
            )
            return
        if arg in ("清空", "取消", "clear"):
            ids, desc = [], "清空勋章展示"
        else:
            ids = _parse_ids(arg)
            if not ids or len(ids) > 5:
                yield event.plain_result("❌ 最多设置 5 个勋章，请用英文逗号分隔 user_medal.id")
                return
            desc = f"设置展示勋章（按顺序）：{ids}"
        self._arm_pending(
            event, desc + "\n（有 30 秒冷却）", self._exec_medal_display, {"ids": ids},
        )
        yield event.plain_result(self._confirm_hint(desc))

    async def _exec_medal_display(self, ids: list[int]) -> list[str]:
        await self._call_api("medal.set-display", params={"user_medal_ids": ids})
        return [f"✅ 展示勋章已更新：{ids if ids else '（已清空）'}"]

    async def _cmd_characters(self, event: AstrMessageEvent, args: str):
        _, page = _parse_page(args)
        try:
            data = await self._call_api(
                "character.list", params={"page": page, "per_page": self._per_page()}
            )
        except Exception as e:
            yield event.plain_result(self._err_text(e))
            return
        items = _get(data, "items", default=[]) or []
        lines = ["🎴 我的人物卡（user_character.id → 名称）："]
        if not items:
            lines.append("（还没有人物卡）")
        for i, c in enumerate(items, 1):
            lines.append(
                f"{i}. id={_get(c, 'id', default='?')}  "
                f"{_get(c, 'name', 'character_name', default='?')}"
                f"（{_get(c, 'status', default='正常')}）"
            )
        pg = _fmt_pagination(data)
        if pg:
            lines.append(pg)
        lines.append("设置展示用「azusa 展示人物卡 details|forums <id列表|清空>」。")
        for msg in _chunks(lines):
            yield event.plain_result(msg)

    async def _cmd_character_display(self, event: AstrMessageEvent, args: str):
        parts = (args or "").split(None, 1)
        target = parts[0].lower() if parts else ""
        rest = parts[1].strip() if len(parts) > 1 else ""
        if target not in ("details", "forums") or not rest:
            yield event.plain_result(
                "用法：azusa 展示人物卡 <details|forums> <user_character.id列表|清空>\n"
                "details=个人详情页（最多5张）；forums=论坛帖（仅取第一张）"
            )
            return
        if rest in ("清空", "取消", "clear"):
            ids, desc = [], f"清空人物卡展示（{target}）"
        else:
            ids = _parse_ids(rest)
            if not ids or (target == "details" and len(ids) > 5):
                yield event.plain_result("❌ details 最多 5 张，请用英文逗号分隔 user_character.id")
                return
            desc = f"设置人物卡展示（{target}）：{ids}"
        cooldown = "30 秒" if target == "details" else "10 秒"
        self._arm_pending(
            event, desc + f"\n（冷却 {cooldown}）",
            self._exec_character_display, {"target": target, "ids": ids},
        )
        yield event.plain_result(self._confirm_hint(desc))

    async def _exec_character_display(self, target: str, ids: list[int]) -> list[str]:
        params = {"target": target}
        if ids or target == "details":
            params["ids"] = ids
        await self._call_api("character.set-display", params=params)
        return [f"✅ 人物卡展示已更新（{target}）：{ids if ids else '（已清空）'}"]

    # -------------------- 收藏 --------------------

    async def _cmd_bookmarks(self, event: AstrMessageEvent, args: str):
        _, page = _parse_page(args)
        try:
            data = await self._call_api("bookmark.list", params={"page": page, "per_page": self._per_page()})
        except Exception as e:
            yield event.plain_result(self._err_text(e))
            return
        items = _get(data, "items", default=[]) or []
        lines = ["⭐ 我的收藏："]
        if not items:
            lines.append("（空）")
        for i, b in enumerate(items, 1):
            t = _get(b, "torrent", default=b) or {}
            lines.append(_fmt_torrent_line(i, t))
        pg = _fmt_pagination(data)
        if pg:
            lines.append(pg)
        for msg in _chunks(lines):
            yield event.plain_result(msg)

    async def _cmd_bookmark_add(self, event: AstrMessageEvent, args: str):
        ids = _parse_ids(args)
        if len(ids) != 1:
            yield event.plain_result("用法：azusa 加收藏 <种子id>")
            return
        try:
            await self._call_api("bookmark.add", params={"torrent_id": ids[0]})
        except Exception as e:
            yield event.plain_result(self._err_text(e))
            return
        yield event.plain_result(f"✅ 已收藏种子 [{ids[0]}]")

    async def _cmd_bookmark_remove(self, event: AstrMessageEvent, args: str):
        ids = _parse_ids(args)
        if len(ids) != 1:
            yield event.plain_result("用法：azusa 删收藏 <种子id>")
            return
        self._arm_pending(
            event, f"取消收藏种子 torrent_id={ids[0]}",
            self._exec_bookmark_remove, {"torrent_id": ids[0]},
        )
        yield event.plain_result(self._confirm_hint(f"取消收藏种子 torrent_id={ids[0]}"))

    async def _exec_bookmark_remove(self, torrent_id: int) -> list[str]:
        await self._call_api("bookmark.remove", params={"torrent_id": torrent_id})
        return [f"✅ 已取消收藏种子 [{torrent_id}]"]

    # -------------------- 站内信 --------------------

    async def _cmd_messages(self, event: AstrMessageEvent, args: str):
        mailbox, page = "inbox", 1
        tokens = (args or "").split()
        for t in tokens:
            if t.lower() in ("inbox", "sent", "unread"):
                mailbox = t.lower()
            elif t.isdigit():
                page = max(1, int(t))
        try:
            data = await self._call_api(
                "message.list", params={"mailbox": mailbox, "page": page, "per_page": self._per_page()}
            )
        except Exception as e:
            yield event.plain_result(self._err_text(e))
            return
        items = _get(data, "items", default=[]) or []
        name = {"inbox": "📥 收件箱", "sent": "📤 发件箱", "unread": "🔴 未读"}[mailbox]
        lines = [f"{name}（第 {page} 页）："]
        if not items:
            lines.append("（空）")
        for i, m in enumerate(items, 1):
            who = _get(m, "sender", "from_user", default={}) if mailbox != "sent" else _get(m, "receiver", "to_user", default={})
            who_name = _get(who, "username", default=who) if not isinstance(who, str) else who
            unread = "🔴" if (m.get("unread") or not m.get("read", True)) and mailbox != "sent" else "⚪"
            lines.append(
                f"{i}. {unread} [{_get(m, 'id', default='?')}] {_get(m, 'subject', 'title', default='（无主题）')}\n"
                f"    {'来自' if mailbox != 'sent' else '发给'}：{who_name} | "
                f"{str(_get(m, 'created_at', 'date', 'time', default=''))[:19]}"
            )
        pg = _fmt_pagination(data)
        if pg:
            lines.append(pg)
        lines.append("用「azusa 读信 <id>」查看正文。")
        for msg in _chunks(lines):
            yield event.plain_result(msg)

    async def _cmd_message_read(self, event: AstrMessageEvent, args: str):
        ids = _parse_ids(args)
        if len(ids) != 1:
            yield event.plain_result("用法：azusa 读信 <站内信id>")
            return
        try:
            data = await self._call_api("message.read", params={"id": ids[0]})
        except Exception as e:
            yield event.plain_result(self._err_text(e))
            return
        sender = _get(data, "sender", default={})
        sender_name = _get(sender, "username", default=sender) if isinstance(sender, dict) else sender
        body = _strip_html(_get(data, "message", "content", "body", "text", default=""))
        yield event.plain_result(
            f"✉️ 站内信 [{ids[0]}] {_get(data, 'subject', 'title', default='')}\n"
            f"来自：{sender_name or '—'} | {str(_get(data, 'created_at', 'date', default=''))[:19]}"
        )
        for msg in _split_text(body):
            yield event.plain_result(msg)

    async def _cmd_message_send(self, event: AstrMessageEvent, args: str):
        segs = (args or "").split("|")
        head = (segs[0] or "").split(None, 1)
        if len(head) < 2 or len(segs) < 2:
            yield event.plain_result("用法：azusa 发信 <用户ID或用户名> <主题> | <内容>")
            return
        receiver, subject = head[0], head[1].strip()
        msg = segs[1].strip()
        if not msg:
            yield event.plain_result("❌ 内容不能为空")
            return
        params = {**_recv_params(receiver), "subject": subject, "msg": msg}
        desc = f"发送站内信给 {receiver}\n主题：{subject}\n内容：{msg[:200]}"
        self._arm_pending(event, desc, self._exec_message_send, {"params": params})
        yield event.plain_result(self._confirm_hint(desc))

    async def _exec_message_send(self, params: dict) -> list[str]:
        await self._call_api("message.send", params=params)
        return ["✅ 站内信发送成功"]

    async def _cmd_message_delete(self, event: AstrMessageEvent, args: str):
        ids = _parse_ids(args)
        if len(ids) != 1:
            yield event.plain_result("用法：azusa 删信 <站内信id>")
            return
        self._arm_pending(
            event, f"删除站内信 id={ids[0]}（沿用站点收/发件箱语义）",
            self._exec_message_delete, {"mid": ids[0]},
        )
        yield event.plain_result(self._confirm_hint(f"删除站内信 id={ids[0]}"))

    async def _exec_message_delete(self, mid: int) -> list[str]:
        await self._call_api("message.delete", params={"id": mid})
        return [f"✅ 站内信 id={mid} 已删除"]

    # -------------------- 联系管理组 --------------------

    async def _cmd_staff_contact(self, event: AstrMessageEvent, args: str):
        segs = (args or "").split("|", 1)
        if len(segs) < 2 or not segs[0].strip() or not segs[1].strip():
            yield event.plain_result(
                "用法：azusa 管理 <主题> | <内容>\n"
                "仅用于举报、申诉或咨询，会进入管理组处理队列，请勿滥发。"
            )
            return
        subject, msg = segs[0].strip(), segs[1].strip()
        desc = f"向管理组提交联系短讯\n主题：{subject}\n内容：{msg[:200]}"
        self._arm_pending(
            event, desc, self._exec_staff_contact, {"subject": subject, "msg": msg},
        )
        yield event.plain_result(self._confirm_hint(desc))

    async def _exec_staff_contact(self, subject: str, msg: str) -> list[str]:
        await self._call_api("staff.contact", params={"subject": subject, "msg": msg})
        return ["✅ 已提交给管理组，请耐心等待处理（有 60 秒发送间隔限制）"]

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

    # -------------------- 自然语言（LLM 工具） --------------------
    # 与显式命令共用同一套逻辑与安全限制；消耗类操作同样进入二次确认流程。

    def _tool_guard(self, event: AstrMessageEvent) -> str | None:
        if not self._is_private(event):
            return "该功能仅支持私聊使用。"
        if not self.client:
            return "尚未授权 Azusa 站点，请用户先在私聊中发送「azusa 授权」完成设备授权。"
        return None

    @filter.llm_tool("azusa_search_torrents")
    async def lt_search(self, event: AstrMessageEvent, query: str, page: int = 1):
        """在 Azusa PT 站（梓喵）站内搜索种子。query 为关键词；page 为页码，从 1 开始。"""
        guard = self._tool_guard(event)
        if guard:
            return guard
        try:
            data = await self._call_api(
                "torrent.search", params={"query": query, "page": max(1, int(page)), "per_page": self._per_page()}
            )
            items = _get(data, "items", default=[]) or []
            lines = [f"「{query}」搜索结果："]
            for i, t in enumerate(items, 1):
                lines.append(_fmt_torrent_line(i, t))
            pg = _fmt_pagination(data)
            if pg:
                lines.append(pg)
            lines.append("可用「azusa 详情 <id>」查看详情。")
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

    @filter.llm_tool("azusa_my_profile")
    async def lt_profile(self, event: AstrMessageEvent):
        """查询用户在 Azusa PT 站的个人信息：上传/下载量、分享率、魔力值等。"""
        guard = self._tool_guard(event)
        if guard:
            return guard
        try:
            data = await self._call_api("user.profile")
            return "\n".join(_fmt_user_summary(data))
        except Exception as e:
            return self._err_text(e)

    @filter.llm_tool("azusa_my_bonus")
    async def lt_bonus(self, event: AstrMessageEvent):
        """查询用户在 Azusa PT 站的魔力值余额。"""
        guard = self._tool_guard(event)
        if guard:
            return guard
        try:
            data = await self._call_api("bonus.info", params={"page": 1, "per_page": 5})
            balance = _get(data, "balance", "bonus", "total")
            return f"魔力值余额：{_fmt_num(balance)}" if balance is not None else json.dumps(data, ensure_ascii=False)[:300]
        except Exception as e:
            return self._err_text(e)

    @filter.llm_tool("azusa_seeding_list")
    async def lt_seeding(self, event: AstrMessageEvent, page: int = 1):
        """查询用户在 Azusa PT 站的做种中列表。page 为页码。"""
        guard = self._tool_guard(event)
        if guard:
            return guard
        try:
            lines = await self._user_list("user.seeding", "做种中", max(1, int(page)), _fmt_torrent_line)
            return "\n".join(_chunks(lines))
        except Exception as e:
            return self._err_text(e)

    @filter.llm_tool("azusa_announcements")
    async def lt_announcements(self, event: AstrMessageEvent):
        """查看 Azusa PT 站的最新公告列表。"""
        guard = self._tool_guard(event)
        if guard:
            return guard
        try:
            data = await self._call_api("announcement.list", params={"page": 1})
            items = _get(data, "items", default=[]) or []
            lines = ["站点公告："]
            for a in items[:10]:
                lines.append(f"[{_get(a, 'id', default='?')}] {_get(a, 'title', 'subject', default='')}")
            return "\n".join(lines)
        except Exception as e:
            return self._err_text(e)

    @filter.llm_tool("azusa_bookmarks")
    async def lt_bookmarks(self, event: AstrMessageEvent):
        """查看用户在 Azusa PT 站的种子收藏列表。"""
        guard = self._tool_guard(event)
        if guard:
            return guard
        try:
            data = await self._call_api("bookmark.list", params={"page": 1, "per_page": self._per_page()})
            items = _get(data, "items", default=[]) or []
            lines = ["我的收藏："]
            for i, b in enumerate(items, 1):
                lines.append(_fmt_torrent_line(i, _get(b, "torrent", default=b) or {}))
            return "\n".join(lines)
        except Exception as e:
            return self._err_text(e)

    @filter.llm_tool("azusa_mailbox")
    async def lt_mailbox(self, event: AstrMessageEvent, mailbox: str = "inbox"):
        """查看用户在 Azusa PT 站的站内信列表。mailbox 取值：inbox 收件箱 / sent 发件箱 / unread 未读。"""
        guard = self._tool_guard(event)
        if guard:
            return guard
        try:
            data = await self._call_api(
                "message.list", params={"mailbox": mailbox, "page": 1, "per_page": self._per_page()}
            )
            items = _get(data, "items", default=[]) or []
            lines = ["站内信列表："]
            for m in items[:10]:
                lines.append(f"[{_get(m, 'id', default='?')}] {_get(m, 'subject', 'title', default='')}")
            return "\n".join(lines)
        except Exception as e:
            return self._err_text(e)

    @filter.llm_tool("azusa_medal_shop")
    async def lt_medal_shop(self, event: AstrMessageEvent, page: int = 1):
        """浏览 Azusa PT 站的勋章商店（价格、库存、可购性）。page 为页码。"""
        guard = self._tool_guard(event)
        if guard:
            return guard
        try:
            data = await self._call_api("medal.list", params={"page": max(1, int(page)), "per_page": self._per_page()})
            items = _get(data, "items", default=[]) or []
            lines = ["勋章商店："]
            for m in items:
                lines.append(
                    f"[{_get(m, 'medal_id', 'id', default='?')}] {_get(m, 'name', default='?')} "
                    f"价格 {_get(m, 'price', default='?')} 库存 {_get(m, 'stock', default='?')}"
                )
            return "\n".join(lines)
        except Exception as e:
            return self._err_text(e)

    @filter.llm_tool("azusa_gift_bonus")
    async def lt_gift_bonus(self, event: AstrMessageEvent, receiver: str, amount: int, message: str = ""):
        """赠送魔力值给其他用户（会扣税）。receiver 为用户 ID 或用户名；amount 取值 25~500000。此操作需要用户二次确认后才会执行。"""
        guard = self._tool_guard(event)
        if guard:
            return guard
        try:
            amount = int(amount)
        except (TypeError, ValueError):
            return "amount 必须是数字。"
        if not 25 <= amount <= 500000:
            return "amount 取值范围 25 ~ 500000。"
        params = {**_recv_params(receiver), "amount": amount}
        if message:
            params["message"] = message
        desc = f"赠送魔力值 {amount} 给 {receiver}" + (f"，留言：{message}" if message else "")
        self._arm_pending(event, desc, self._exec_bonus_gift, {"params": params})
        return self._confirm_hint(desc)

    @filter.llm_tool("azusa_send_site_message")
    async def lt_send_message(self, event: AstrMessageEvent, receiver: str, subject: str, msg: str):
        """给其他用户发送 Azusa PT 站内信。receiver 为用户 ID 或用户名。此操作需要用户二次确认后才会执行。"""
        guard = self._tool_guard(event)
        if guard:
            return guard
        if not subject or not msg:
            return "主题与内容不能为空。"
        params = {**_recv_params(receiver), "subject": subject, "msg": msg}
        desc = f"发送站内信给 {receiver}\n主题：{subject}\n内容：{msg[:200]}"
        self._arm_pending(event, desc, self._exec_message_send, {"params": params})
        return self._confirm_hint(desc)

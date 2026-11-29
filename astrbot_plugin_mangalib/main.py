import re

import aiohttp
from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, register

# 自然语言触发关键词：消息中出现这些词时自动查询漫画库
MANGA_TRIGGER = r"本地漫画|漫画库|漫画列表"
# 从书名号/引号中提取搜索词，如「本地漫画里有《孤独摇滚》吗」
QUOTE_PATTERN = re.compile(r'[《「『“"]([^《》「『』”"]{1,100})[》」』”"]')


def human_size(num_bytes) -> str:
    """字节数转人类可读大小"""
    size = float(num_bytes or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:.2f} {unit}"
        size /= 1024
    return f"{size:.2f} TB"


@register("astrbot_plugin_mangalib", "hexb", "漫库速查：查询本地漫画库", "1.0.1")
class MangaPlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.config = config

    async def _fetch_folders(self) -> dict:
        """调用远程接口获取漫画库数据"""
        baseurl = str(self.config.get("baseurl", "")).strip().rstrip("/")
        if not baseurl:
            raise RuntimeError("baseurl 未配置，请先在插件配置页填写")
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(
                    f"{baseurl}/api/folders",
                    timeout=aiohttp.ClientTimeout(total=15),
                ) as resp:
                    resp.raise_for_status()
                    data = await resp.json()
        except Exception as e:
            raise RuntimeError(f"请求失败: {e}") from e
        if not isinstance(data, dict) or not data.get("ok"):
            raise RuntimeError("接口返回数据异常（ok 不为 true）")
        return data

    async def _reply(self, event: AstrMessageEvent, keyword: str = ""):
        """查询并回复：keyword 为空时展示概览，否则按名称搜索"""
        try:
            data = await self._fetch_folders()
        except Exception as e:
            logger.error(f"[manga] 查询失败: {e}")
            yield event.plain_result(f"查询失败: {e}")
            return

        folders = data.get("folders") or []

        if keyword:
            kw = keyword.casefold()
            matched = [f for f in folders if kw in str(f.get("name", "")).casefold()]
            if not matched:
                yield event.plain_result(f"没有找到与「{keyword}」匹配的漫画")
                return
            lines = [f"🔍 搜索「{keyword}」，共 {len(matched)} 个结果："]
            for i, f in enumerate(matched[:20], 1):
                lines.append(f"{i}. {f.get('name')}（{human_size(f.get('size_bytes'))}）")
            if len(matched) > 20:
                lines.append(f"…其余 {len(matched) - 20} 个未显示")
            yield event.plain_result("\n".join(lines))
            return

        top = sorted(folders, key=lambda f: f.get("size_bytes") or 0, reverse=True)[:10]
        lines = [
            "📚 本地漫画库",
            f"目录：{data.get('dir', '未知')}",
            f"共 {data.get('count', len(folders))} 项 | 总大小：{human_size(data.get('total_bytes'))}",
            "",
            "体积最大前 10：",
        ]
        for i, f in enumerate(top, 1):
            lines.append(f"{i}. {f.get('name')}（{human_size(f.get('size_bytes'))}）")
        lines.append("")
        lines.append("提示：/manga <关键词> 可按名称搜索")
        yield event.plain_result("\n".join(lines))

    @filter.command("manga")
    async def manga(self, event: AstrMessageEvent):
        """查询本地漫画库：/manga 查看概览，/manga <关键词> 按名称搜索"""
        # 从消息文本中解析关键词（兼容含空格的名称）
        text = event.message_str.strip()
        parts = text.split(None, 1)
        if parts and parts[0].lstrip("/").lower() == "manga":
            keyword = parts[1].strip() if len(parts) > 1 else ""
        else:
            keyword = text
        async for result in self._reply(event, keyword):
            yield result

    @filter.regex(MANGA_TRIGGER)
    async def manga_chat(self, event: AstrMessageEvent):
        """自然语言触发：消息中出现「本地漫画/漫画库/漫画列表」时自动查询"""
        # 尝试从书名号/引号中提取搜索词，如「本地漫画里有《孤独摇滚》吗」
        keyword = ""
        m = QUOTE_PATTERN.search(event.message_str)
        if m:
            keyword = m.group(1).strip()
        async for result in self._reply(event, keyword):
            yield result

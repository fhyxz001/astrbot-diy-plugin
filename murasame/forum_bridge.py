"""Forum push batch indexing & NGA thread actions without stealing active focus."""
import asyncio
import logging
import re
import time
from collections import deque

logger = logging.getLogger('murasame')


ACTION_RE = re.compile(
    r'^/?(?P<prev>上一批)?(?P<action>展开|总结|只看楼主|看热评|只看图片|查看原帖|收藏帖子)[ \t]*(?P<index>[0-9]{1,5})$'
)
LIST_RE = re.compile(r'^/?(查看最近推送|最近推送|我的帖子收藏|帖子收藏)$')
IMAGE_ACTION_RE = re.compile(
    r'^/?(?:保存帖子[ \t]*(?P<save_idx>[0-9]{1,5})的图片'
    r'|提取帖子[ \t]*(?P<desc_idx>[0-9]{1,5})的图片描述'
    r'|(?P<engine>梦羽)?使用帖子[ \t]*(?P<edit_idx>[0-9]{1,5})第[ \t]*(?P<img_idx>[0-9]{1,3})张图改图[ \t]+(?P<prompt>.+))$'
)
KIND = 'forum_nga'
HISTORY_KIND = 'forum_nga_history'
MAX_BATCHES = 5
MAX_BOOKMARKS = 50
BATCH_TTL = 1800
HISTORY_TTL = 86400


class ForumBridge:
    def __init__(self, bot):
        self.bot = bot
        self._bookmarks = {}  # (umo, sender_id) -> list[(tid, ts)]

    def bind(self, key, instance):
        if key == 'forum':
            instance.on_nga_list = self._remember

    def _enabled(self):
        return (self.bot.settings.get('linkage') or {}).get('forum_expand', False)

    def matches(self, text):
        if not self._enabled():
            return False
        s = (text or '').strip()
        return bool(ACTION_RE.fullmatch(s) or LIST_RE.fullmatch(s) or IMAGE_ACTION_RE.fullmatch(s))

    def _remember(self, umo, links, label=''):
        forum = self.bot.active.get('forum')
        nga = self.bot.active.get('nga')
        if not self._enabled() or not forum or not nga:
            return
        if links and umo not in forum.state.bound_umos:
            return
        # 空元组使解绑前的编号失效。只缓存编号映射，不保存标题、原链或 Cookie。
        tids = tuple(nga.topic_id(link) for link in links)
        self.bot.contexts.put((umo, ''), KIND, tids, ttl=BATCH_TTL)
        if not tids:
            self.bot.contexts.drop((umo, ''), HISTORY_KIND)
            return
        history = self.bot.contexts.get((umo, ''), HISTORY_KIND)
        if history is None:
            history = deque(maxlen=MAX_BATCHES)
        history.append({'tids': tids, 'label': str(label or 'NGA 推送')[:40], 'ts': time.time()})
        self.bot.contexts.put((umo, ''), HISTORY_KIND, history, ttl=HISTORY_TTL)
        events = getattr(self.bot, 'events', None)
        if events:
            try:
                task = asyncio.create_task(events.emit(
                    'forum.pushed', {'umo': umo, 'count': len(tids), 'label': label},
                ))
                task.add_done_callback(lambda t: t.exception() if not t.cancelled() else None)
            except RuntimeError:
                pass

    def recent_summary(self, umo, *, since_seconds=86400):
        history = self.bot.contexts.get((umo, ''), HISTORY_KIND) or ()
        cutoff = time.time() - since_seconds
        total = 0
        labels = []
        for entry in reversed(history):
            if entry['ts'] >= cutoff:
                total += len(entry['tids'])
                if entry['label'] not in labels:
                    labels.append(entry['label'])
        return total, labels

    def format_recent_batches(self, umo):
        history = self.bot.contexts.get((umo, ''), HISTORY_KIND) or ()
        if not history:
            return '本会话近期没有可用的 NGA 推送记录。'
        lines = ['📰 最近的 NGA 推送批次']
        for i, entry in enumerate(reversed(history), 1):
            tag = '最新' if i == 1 else ('上一批' if i == 2 else f'第 {i} 批')
            lines.append(f'{i}. [{tag}] {entry["label"]}（{len(entry["tids"])} 条）')
        lines.append('可用：展开N / 总结N / 只看楼主N / 看热评N / 只看图片N / 查看原帖N / 收藏帖子N')
        lines.append('操作上一批可加前缀，例如「上一批展开2」。')
        return '\n'.join(lines)

    def _resolve_tid(self, umo, index, *, previous=False):
        history = self.bot.contexts.get((umo, ''), HISTORY_KIND) or ()
        if previous:
            if len(history) < 2:
                return None, '没有上一批可用的 NGA 推送清单。'
            tids = history[-2]['tids']
        else:
            tids = self.bot.contexts.get((umo, ''), KIND)
            if not tids:
                return None, '本会话近 30 分钟内没有可用的 NGA 文字清单。'
        if not 1 <= index <= len(tids):
            return None, f'请按{"上一批" if previous else "最近"} NGA 清单的编号操作（1–{len(tids)}）。'
        tid = tids[index - 1]
        if not tid:
            return None, '该条目没有有效的 NGA 原帖链接。'
        return tid, ''

    async def _fetch_topic_data(self, nga, tid, *, pages=1, with_comments=False):
        import aiohttp
        from .modules.nga import nga as nga_mod
        cookie = re.sub(r'^cookie:\s*', '', str(nga.config.get('cookie') or '').strip(), flags=re.I)
        if not cookie or '=' not in cookie or '\n' in cookie or '\r' in cookie:
            return None, None, None, '请先在 NGA 帖子预览的插件设置中填写单行 Cookie。'
        headers = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36'}
        async with nga.slots, aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=15), headers=headers,
            cookie_jar=aiohttp.DummyCookieJar(),
        ) as session:
            first = await nga_mod.page_data(session, tid, cookie, 1)
            topic = nga_mod.main_post(first)
            comments = ''
            if with_comments:
                comments = await nga_mod.hot_comments(
                    session, tid, cookie, topic, first,
                    max(1, min(pages, nga_mod.number(nga.config.get('pages'), 5))),
                    max(1, min(15, nga_mod.number(nga.config.get('hot_count'), 5))),
                )
            return topic, first, comments, ''

    async def _fetch_images(self, nga, tid, limit=5):
        import aiohttp
        from .modules.nga import nga as nga_mod
        cookie = re.sub(r'^cookie:\s*', '', str(nga.config.get('cookie') or '').strip(), flags=re.I)
        if not cookie or '=' not in cookie or '\n' in cookie or '\r' in cookie:
            return None, [], '请先在 NGA 帖子预览的插件设置中填写单行 Cookie。'
        headers = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36'}
        async with nga.slots, aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=15), headers=headers,
            cookie_jar=aiohttp.DummyCookieJar(),
        ) as session:
            first = await nga_mod.page_data(session, tid, cookie, 1)
            topic = nga_mod.main_post(first)
            unavailable = set()
            fetched = []
            for url in topic.images[:limit]:
                raw = await nga_mod.photo_bytes(session, url, unavailable)
                if raw:
                    fetched.append((url, raw))
            return topic, fetched, ''

    async def _summarize(self, event, nga, tid):
        try:
            topic, _, comments, err = await self._fetch_topic_data(nga, tid, with_comments=True)
        except Exception as exc:
            logger.warning('NGA 总结读取失败 tid=%s error=%s', tid, type(exc).__name__)
            return '读取帖子失败，请检查 Cookie 或稍后重试。'
        if err:
            return err
        llm = getattr(self.bot.context, 'llm_generate', None)
        if not callable(llm):
            return f'【#{tid} {topic.title}】\n楼主：{topic.author}\n{topic.body[:400]}\n（当前宿主不支持 LLM 总结）'
        try:
            get_pid = getattr(self.bot.context, 'get_current_chat_provider_id', None)
            provider_id = await get_pid(umo=event.unified_msg_origin) if callable(get_pid) else ''
            if not provider_id:
                return f'【#{tid} {topic.title}】\n未找到可用聊天模型，先展示正文摘要：\n{topic.body[:400]}'
            prompt = (
                f'标题：{topic.title}\n楼主：{topic.author}\n'
                f'主楼正文：\n{topic.body[:2000]}\n\n热评/回复：\n{comments[:1200]}\n\n'
                '请用 3–5 条简短要点总结该帖的核心内容、主要观点或讨论结论。不要编造未提及的事实。'
            )
            resp = await asyncio.wait_for(
                llm(chat_provider_id=provider_id, prompt=prompt,
                    system_prompt='你是客观、精炼的论坛帖子总结助手。'),
                timeout=25,
            )
            summary = str(getattr(resp, 'completion_text', '') or '').strip()
            if summary:
                return f'📝 【#{tid} {topic.title}】\n{summary}'
        except Exception as exc:
            logger.warning('NGA 总结 LLM 失败 tid=%s error=%s', tid, type(exc).__name__)
        return f'【#{tid} {topic.title}】\n总结暂时不可用，以下为主楼摘要：\n{topic.body[:400]}'

    async def _op_only(self, nga, tid):
        import aiohttp
        from .modules.nga import nga as nga_mod
        cookie = re.sub(r'^cookie:\s*', '', str(nga.config.get('cookie') or '').strip(), flags=re.I)
        if not cookie or '=' not in cookie or '\n' in cookie or '\r' in cookie:
            return '请先在 NGA 帖子预览的插件设置中填写单行 Cookie。'
        headers = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36'}
        try:
            async with nga.slots, aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=15), headers=headers,
                cookie_jar=aiohttp.DummyCookieJar(),
            ) as session:
                first = await nga_mod.page_data(session, tid, cookie, 1)
                topic = nga_mod.main_post(first)
                rows = nga_mod.rows(first)
                main = next((r for r in rows if nga_mod.number(r.get('lou'), -1) == 0), rows[0] if rows else {})
                op_id = str(main.get('authorid') or '')
                lines = [f'👤 只看楼主：{topic.author}（#{tid}）', f'标题：{topic.title}', f'主楼：{topic.body[:600]}']
                found = 0
                max_pages = max(1, min(5, nga_mod.number(nga.config.get('pages'), 5)))
                for page in range(1, max_pages + 1):
                    data = first if page == 1 else await nga_mod.page_data(session, tid, cookie, page)
                    for post in nga_mod.rows(data):
                        floor = nga_mod.number(post.get('lou', post.get('floor')), 0)
                        if floor <= 0:
                            continue
                        if op_id and str(post.get('authorid') or '') != op_id:
                            continue
                        if not op_id:
                            continue
                        text = nga_mod.reply_text(post)
                        if text:
                            lines.append(f'{floor}楼：{text[:200]}')
                            found += 1
                            if found >= 15:
                                break
                    if found >= 15:
                        break
                if not found:
                    lines.append('（已读取页面中暂未发现楼主后续回复）')
                return '\n'.join(lines)
        except Exception as exc:
            logger.warning('NGA 只看楼主失败 tid=%s error=%s', tid, type(exc).__name__)
            return '读取楼主回复失败，请检查 Cookie 或稍后重试。'

    def _bookmark(self, event, tid):
        key = self.bot._session(event)
        items = self._bookmarks.setdefault(key, [])
        if any(t == tid for t, _ in items):
            return f'帖子 #{tid} 已在你的收藏中（发送「我的帖子收藏」查看）。'
        items.append((tid, time.time()))
        if len(items) > MAX_BOOKMARKS:
            del items[:len(items) - MAX_BOOKMARKS]
        return f'✅ 已收藏帖子 #{tid}：https://bbs.nga.cn/read.php?tid={tid}'

    def _list_bookmarks(self, event):
        items = self._bookmarks.get(self.bot._session(event)) or []
        if not items:
            return '暂无收藏的帖子。收到 NGA 清单后可回复「收藏帖子1」。'
        lines = [f'⭐ 我的帖子收藏（{len(items)} 条）']
        for i, (tid, _) in enumerate(reversed(items[-20:]), 1):
            lines.append(f'{i}. #{tid} https://bbs.nga.cn/read.php?tid={tid}')
        return '\n'.join(lines)

    async def handle(self, event, text):
        s = (text or '').strip()
        if not self._enabled():
            return
        event.stop_event()
        umo = event.unified_msg_origin
        forum = self.bot.active.get('forum')
        nga = self.bot.active.get('nga')

        list_match = LIST_RE.fullmatch(s)
        if list_match:
            if '收藏' in list_match[1]:
                yield event.plain_result(self._list_bookmarks(event))
                return
            if not forum or umo not in forum.state.bound_umos:
                yield event.plain_result('本会话未绑定论坛推送。')
                return
            if not event.is_private_chat() and not event.is_admin():
                yield event.plain_result('群聊仅管理员可查看推送记录。')
                return
            yield event.plain_result(self.format_recent_batches(umo))
            return

        if not forum or not nga:
            yield event.plain_result('请先启用论坛推送和 NGA 帖子预览。')
            return
        if umo not in forum.state.bound_umos:
            yield event.plain_result('本会话未绑定论坛推送。')
            return
        if not event.is_private_chat() and not event.is_admin():
            yield event.plain_result('群聊仅管理员可按编号操作帖子。')
            return

        img_match = IMAGE_ACTION_RE.fullmatch(s)
        if img_match:
            if not self.bot.images.enabled():
                yield event.plain_result('请先在「智能联动」中开启「图片互通：AI 创作中心」。')
                return
            post_idx = int(img_match['save_idx'] or img_match['desc_idx'] or img_match['edit_idx'])
            tid, err = self._resolve_tid(umo, post_idx)
            if err:
                yield event.plain_result(err)
                return
            try:
                topic, fetched, err = await self._fetch_images(nga, tid, limit=10)
            except Exception as exc:
                logger.warning('NGA 图片获取失败 tid=%s error=%s', tid, type(exc).__name__)
                yield event.plain_result('读取帖子图片失败，请检查 Cookie 或稍后重试。')
                return
            if err:
                yield event.plain_result(err)
                return
            if not fetched:
                yield event.plain_result(f'帖子 #{tid} 主楼未包含可下载的配图。')
                return
            batch = self.bot.images.begin(event)
            for idx, (url, raw) in enumerate(fetched, 1):
                self.bot.images.sent(batch, idx, raw, url, topic.title)
            if img_match['save_idx']:
                yield event.plain_result(
                    f'已将帖子 #{tid} 的 {len(fetched)} 张图片存入图片缓存（编号 1–{len(fetched)}），'
                    '可直接回复「改图1 要求」或「收藏第1张」。'
                )
                return
            if img_match['desc_idx']:
                async for out in self.bot.images.handle(event, '提取第1张的画面描述'):
                    yield out
                return
            prefix = '梦羽改图' if img_match['engine'] else '改图'
            async for out in self.bot.images.handle(event, f'{prefix}{img_match["img_idx"]} {img_match["prompt"]}'):
                yield out
            return

        match = ACTION_RE.fullmatch(s)
        if not match:
            return
        tid, err = self._resolve_tid(umo, int(match['index']), previous=bool(match['prev']))
        if err:
            yield event.plain_result(err)
            return
        action = match['action']
        if action == '查看原帖':
            yield event.plain_result(f'https://bbs.nga.cn/read.php?tid={tid}')
        elif action == '收藏帖子':
            yield event.plain_result(self._bookmark(event, tid))
        elif action == '展开':
            await nga.preview_tid(event, tid)
        elif action == '总结':
            yield event.plain_result(await self._summarize(event, nga, tid))
        elif action == '只看楼主':
            yield event.plain_result(await self._op_only(nga, tid))
        elif action == '看热评':
            try:
                topic, _, comments, err = await self._fetch_topic_data(nga, tid, with_comments=True)
                yield event.plain_result(err or f'🔥 【#{tid} {topic.title}】热评\n{comments}')
            except Exception as exc:
                logger.warning('NGA 热评读取失败 tid=%s error=%s', tid, type(exc).__name__)
                yield event.plain_result('读取热评失败，请检查 Cookie 或稍后重试。')
        elif action == '只看图片':
            try:
                topic, fetched, err = await self._fetch_images(nga, tid, limit=9)
            except Exception as exc:
                logger.warning('NGA 只看图片失败 tid=%s error=%s', tid, type(exc).__name__)
                yield event.plain_result('读取图片失败，请检查 Cookie 或稍后重试。')
                return
            if err:
                yield event.plain_result(err)
                return
            if not fetched:
                yield event.plain_result(f'帖子 #{tid} 主楼没有可展示的图片。')
                return
            from astrbot.api.message_components import Image
            await event.send(event.chain_result([Image.fromBytes(raw) for _, raw in fetched]))

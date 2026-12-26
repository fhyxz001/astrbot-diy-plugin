"""Opt-in private manga update tracker backed by CopyManga chapter metadata."""
import asyncio
import json
import os
import re
import time
from dataclasses import asdict, dataclass
from pathlib import Path

from astrbot.api import logger

try:
    from astrbot.core.utils.astrbot_path import get_astrbot_plugin_data_path
except Exception:  # pragma: no cover
    def get_astrbot_plugin_data_path():
        return str(Path.cwd() / 'data' / 'plugin_data')


COMMAND = re.compile(
    r'^[/!！]?(?:'
    r'(追更列表|我的追更|追更|检查更新|查看更新|漫画更新)'
    r'|(?:(追更|订阅漫画)\s+(.+))'
    r'|(?:(取消追更|退订漫画)\s+(.+))'
    r')$'
)
MAX_SUBSCRIPTIONS = 50
CHECK_INTERVAL = 3600 * 6  # check every 6 hours when background checking is enabled


@dataclass
class Subscription:
    owner_umo: str
    owner_id: str
    path_word: str
    title: str
    group: str
    last_order: float = 0.0
    last_chapter: str = ''
    chapter_count: int = 0
    has_update: bool = False
    pending_chapter: str = ''
    pending_count: int = 0
    updated_at: float = 0.0

    @property
    def owner(self):
        return (self.owner_umo, self.owner_id)


class MangaUpdates:
    def __init__(self, bot, *, state_path: Path | None = None):
        self.bot = bot
        base = Path(get_astrbot_plugin_data_path()) / 'astrbot_plugin_murasame'
        self.state_path = state_path or (base / 'updates.json')
        self.subs: list[Subscription] = []
        self._task: asyncio.Task | None = None
        self._closed = False
        self._loaded = False

    @property
    def options(self):
        return self.bot.settings.get('linkage') or {}

    def enabled(self):
        return not self._closed and self.options.get('manga_updates') is True

    def matches(self, text):
        return bool(COMMAND.fullmatch((text or '').strip()))

    def load(self):
        if self._loaded:
            return
        self._loaded = True
        try:
            if not self.state_path.exists():
                return
            raw = json.loads(self.state_path.read_text('utf-8'))
            if isinstance(raw, list):
                self.subs = [
                    Subscription(**{k: v for k, v in item.items() if k in Subscription.__dataclass_fields__})
                    for item in raw
                    if isinstance(item, dict) and item.get('owner_umo') and item.get('path_word')
                ][:MAX_SUBSCRIPTIONS * 4]
        except Exception as exc:
            logger.warning('丛雨追更记录读取失败：%s', type(exc).__name__)

    def save(self):
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.state_path.with_suffix('.tmp')
            tmp.write_text(json.dumps([asdict(s) for s in self.subs], ensure_ascii=False, indent=2), 'utf-8')
            os.replace(tmp, self.state_path)
        except OSError as exc:
            logger.warning('丛雨追更记录保存失败：%s', type(exc).__name__)

    def start(self):
        self.load()
        if self._closed or not self.enabled():
            return
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._loop(), name='murasame_manga_updates')

    async def close(self):
        self._closed = True
        if self._task is not None and not self._task.done():
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
        self._task = None

    async def _loop(self):
        try:
            await asyncio.sleep(60)
            while not self._closed:
                if self.enabled():
                    await self.check_all(notify=True)
                await asyncio.sleep(CHECK_INTERVAL)
        except asyncio.CancelledError:
            return

    def owner_subs(self, owner):
        self.load()
        return [s for s in self.subs if s.owner == owner]

    def summary_for_owner(self, owner):
        """Return (total, updated_titles) for briefing."""
        items = self.owner_subs(owner)
        updated = [s for s in items if s.has_update]
        return len(items), [f'《{s.title}》→ {s.pending_chapter or "有新章节"}' for s in updated[:5]]

    async def _fetch_latest(self, target):
        cp = self.bot.active.get('copy')
        if not cp:
            raise RuntimeError('未启用拷贝漫画模块。')
        await cp._sync_settings()
        from .modules.copy.core.models import normalize_comic
        from .modules.copy.core.utils import is_valid_path_word
        if is_valid_path_word(target):
            path_word, data = await cp._load_comic(target, target)
        else:
            res = await cp.client.search(target, page=1)
            items = res.get('list') or []
            if not items:
                raise ValueError(f'未在拷贝漫画找到「{target}」。')
            path_word = items[0]['path_word']
            data = await cp.client.get_comic(path_word)
        comic = normalize_comic(data, path_word)
        chapters = await cp._get_chapters(comic, comic.default_group)
        latest = chapters[-1] if chapters else None
        return comic, chapters, latest

    async def subscribe(self, event, target):
        self.load()
        owner = self.bot._session(event)
        existing = self.owner_subs(owner)
        if len(existing) >= MAX_SUBSCRIPTIONS:
            return f'追更数量已达上限（{MAX_SUBSCRIPTIONS}）。'
        try:
            comic, chapters, latest = await self._fetch_latest(target.strip())
        except Exception as exc:
            return f'订阅失败：{exc}'
        for sub in existing:
            if sub.path_word == comic.path_word:
                return f'已经在追更《{sub.title}》了（当前记录：{sub.last_chapter or "无章节"}）。'
        sub = Subscription(
            owner_umo=owner[0],
            owner_id=owner[1],
            path_word=comic.path_word,
            title=comic.title,
            group=comic.default_group,
            last_order=float(latest.order) if latest else 0.0,
            last_chapter=str(latest.title) if latest else '',
            chapter_count=len(chapters),
            updated_at=time.time(),
        )
        self.subs.append(sub)
        self.save()
        local_note = ''
        if self.options.get('local_check', True) and 'library' in self.bot.active:
            try:
                hits = await self.bot.manga_router.local_matches(event, comic.title, False)
                if hits:
                    local_note = f'\n本地书架发现 {len(hits)} 个相似目录（按目录名匹配，不代表章节齐全）。'
            except Exception:
                pass
        latest_txt = sub.last_chapter or '暂无章节'
        return f'✅ 已加入追更：《{sub.title}》\n当前最新：{latest_txt}（共 {sub.chapter_count} 章）{local_note}'

    def unsubscribe(self, event, target):
        self.load()
        owner = self.bot._session(event)
        items = self.owner_subs(owner)
        if not items:
            return '当前没有追更中的漫画。'
        key = target.strip()
        victim = None
        if key.isdigit():
            idx = int(key)
            if 1 <= idx <= len(items):
                victim = items[idx - 1]
        else:
            for sub in items:
                if key in (sub.path_word, sub.title) or key.casefold() in sub.title.casefold():
                    victim = sub
                    break
        if not victim:
            return f'未找到追更项「{key}」，请发送「追更列表」查看编号。'
        self.subs.remove(victim)
        self.save()
        return f'已取消追更：《{victim.title}》。'

    def format_list(self, event):
        items = self.owner_subs(self.bot._session(event))
        if not items:
            return '暂无追更漫画。私聊发送「追更 书名」即可订阅。'
        lines = [f'📚 我的追更（{len(items)} 部）']
        for i, sub in enumerate(items, 1):
            badge = f' 🆕 新章节：{sub.pending_chapter}' if sub.has_update else ''
            lines.append(f'{i}. 《{sub.title}》（{sub.last_chapter or "无"} / 共 {sub.chapter_count} 章）{badge}')
        lines.append('发送「检查更新」立即检测，或「取消追更 编号/书名」。')
        return '\n'.join(lines)

    async def check_owner(self, owner, *, notify=False, mark_seen=True):
        """Check updates for a single owner. Returns list of updated descriptions."""
        self.load()
        cp = self.bot.active.get('copy')
        if not cp:
            return [], '未启用拷贝漫画模块，无法检查更新。'
        items = self.owner_subs(owner)
        if not items:
            return [], '当前没有追更中的漫画。'
        updated = []
        changed = False
        for sub in items:
            try:
                comic, chapters, latest = await self._fetch_latest(sub.path_word)
                count = len(chapters)
                order = float(latest.order) if latest else 0.0
                chap_title = str(latest.title) if latest else ''
                is_new = (order > sub.last_order) or (count > sub.chapter_count)
                if is_new:
                    sub.has_update = True
                    sub.pending_chapter = chap_title
                    sub.pending_count = max(0, count - sub.chapter_count)
                    sub.updated_at = time.time()
                    msg = f'《{sub.title}》更新：{chap_title}' + (f'（+{sub.pending_count} 章）' if sub.pending_count else '')
                    updated.append(msg)
                    changed = True
                    if mark_seen:
                        sub.last_order = order
                        sub.last_chapter = chap_title
                        sub.chapter_count = count
                        sub.has_update = False
                        sub.pending_chapter = ''
                        sub.pending_count = 0
                    events = getattr(self.bot, 'events', None)
                    if events:
                        await events.emit('manga.updated', {
                            'owner': owner, 'title': sub.title, 'path_word': sub.path_word,
                            'chapter': chap_title, 'delta': sub.pending_count,
                        }, dedup_key=f'update:{owner[0]}:{sub.path_word}:{order}:{count}')
                else:
                    sub.title = comic.title
                    sub.updated_at = time.time()
            except Exception as exc:
                logger.warning('检查追更失败 %s：%s', sub.path_word, type(exc).__name__)
        if changed:
            self.save()
        if updated and notify:
            notifier = getattr(self.bot, 'notifier', None)
            if notifier:
                text = '📚 漫画追更提醒\n' + '\n'.join(f'· {line}' for line in updated)
                await notifier.send(
                    owner[0], text, category='manga_update',
                    dedup_key=f'manga_upd:{owner[0]}:{":".join(sorted(updated))[:80]}',
                    polish=self.options.get('notify_polish', False),
                )
        return updated, ''

    async def check_all(self, *, notify=True):
        self.load()
        owners = list(dict.fromkeys(s.owner for s in self.subs))
        total = 0
        for owner in owners:
            updated, _ = await self.check_owner(owner, notify=notify, mark_seen=False)
            total += len(updated)
        return total

    async def reply(self, event, text):
        if not event.is_private_chat():
            return '漫画追更仅限私聊使用。'
        if not self.enabled():
            return '请在「智能联动」中开启漫画追更。'
        match = COMMAND.fullmatch((text or '').strip())
        if not match:
            return '用法：追更 书名 / 追更列表 / 检查更新 / 取消追更 编号'
        if match[2]:
            return await self.subscribe(event, match[3])
        if match[4]:
            return self.unsubscribe(event, match[5])
        action = match[1]
        if action in ('检查更新', '查看更新', '漫画更新'):
            updated, err = await self.check_owner(self.bot._session(event), notify=False, mark_seen=True)
            if err:
                return err
            if not updated:
                return '📚 所有追更漫画暂未检测到新章节。'
            return '📚 发现以下更新：\n' + '\n'.join(f'· {line}' for line in updated)
        return self.format_list(event)

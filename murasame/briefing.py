"""Opt-in private daily comprehensive briefing across weather, manga, downloads, forum & files."""
import asyncio
import json
import os
import re
from pathlib import Path

from astrbot.api import logger

from .notifications import local_now

try:
    from astrbot.core.utils.astrbot_path import get_astrbot_plugin_data_path
except Exception:  # pragma: no cover
    def get_astrbot_plugin_data_path():
        return str(Path.cwd() / 'data' / 'plugin_data')


COMMAND = re.compile(r'^[/!！]?(今日简报|早安简报|丛雨简报|简报|订阅简报|取消简报|今日热帖)$')
TIME_RE = re.compile(r'^(\d{1,2}):(\d{2})$')
ALL_SECTIONS = ('weather', 'manga', 'downloads', 'forum', 'files')


class DailyBriefing:
    def __init__(self, bot, *, state_path: Path | None = None):
        self.bot = bot
        base = Path(get_astrbot_plugin_data_path()) / 'astrbot_plugin_murasame'
        self.state_path = state_path or (base / 'briefing.json')
        self._task: asyncio.Task | None = None
        self._closed = False
        self._loaded = False
        self._subscribers = {}  # umo -> {'owner_id': str, 'sections': list[str], 'last_date': str}

    @property
    def options(self):
        return self.bot.settings.get('linkage') or {}

    def enabled(self):
        return not self._closed and self.options.get('daily_briefing') is True

    def matches(self, text):
        return bool(COMMAND.fullmatch((text or '').strip()))

    def load(self):
        if self._loaded:
            return
        self._loaded = True
        try:
            if not self.state_path.exists():
                return
            data = json.loads(self.state_path.read_text('utf-8'))
            if isinstance(data, dict):
                self._subscribers = {
                    str(k): v for k, v in data.items()
                    if isinstance(v, dict) and v.get('owner_id')
                }
        except Exception as exc:
            logger.warning('丛雨简报配置读取失败：%s', type(exc).__name__)

    def save(self):
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.state_path.with_suffix('.tmp')
            tmp.write_text(json.dumps(self._subscribers, ensure_ascii=False, indent=2), 'utf-8')
            os.replace(tmp, self.state_path)
        except OSError as exc:
            logger.warning('丛雨简报配置保存失败：%s', type(exc).__name__)

    def start(self):
        self.load()
        if self._closed or not self.enabled():
            return
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._loop(), name='murasame_briefing')

    async def close(self):
        self._closed = True
        if self._task is not None and not self._task.done():
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
        self._task = None

    def _target_hm(self):
        raw = str(self.options.get('briefing_time') or '08:00').strip()
        match = TIME_RE.match(raw)
        if not match:
            return 8, 0
        h, m = int(match[1]), int(match[2])
        if 0 <= h <= 23 and 0 <= m <= 59:
            return h, m
        return 8, 0

    async def _loop(self):
        try:
            await asyncio.sleep(15)
            while not self._closed:
                if self.enabled():
                    await self.run_due()
                await asyncio.sleep(60)
        except asyncio.CancelledError:
            return

    async def run_due(self, *, now_dt=None):
        """Send briefing to opted-in private subscribers within the 30-min window."""
        self.load()
        if not self.enabled() or not self._subscribers:
            return 0
        now = now_dt or local_now(self.options.get('timezone', 'Asia/Shanghai'))
        th, tm = self._target_hm()
        now_min = now.hour * 60 + now.minute
        target_min = th * 60 + tm
        if not (target_min <= now_min <= target_min + 30):
            return 0
        today = now.strftime('%Y-%m-%d')
        sent = 0
        notifier = getattr(self.bot, 'notifier', None)
        if not notifier:
            return 0
        for umo, info in list(self._subscribers.items()):
            if info.get('last_date') == today:
                continue
            if ':GroupMessage:' in umo:
                continue
            owner = (umo, str(info['owner_id']))
            sections = tuple(info.get('sections') or ALL_SECTIONS)
            text = await self.compose(owner, sections=sections)
            ok = await notifier.send(
                umo, text, category='briefing',
                dedup_key=f'briefing:{umo}:{today}',
                polish=self.options.get('notify_polish', False),
                now_dt=now,
            )
            if ok:
                info['last_date'] = today
                sent += 1
        if sent:
            self.save()
        return sent

    async def compose(self, owner, *, sections=ALL_SECTIONS):
        umo = owner[0]
        parts = ['🌸 丛雨的每日简报']

        if 'weather' in sections and 'weather' in self.bot.active:
            weather = self.bot.active['weather']
            if getattr(weather, 'client', None) and getattr(weather.client, 'configured', False):
                try:
                    settings = await weather._sync_settings()
                    sub = weather.state.get_subscription(umo)
                    prov = (sub.province if sub else settings.province) or ''
                    city = (sub.city if sub else settings.city) or ''
                    if prov or city:
                        report = await asyncio.wait_for(weather.client.fetch_weather_report(prov, city), timeout=8)
                        if report.daily:
                            d = report.daily[0]
                            parts.append(f'🌤 今日天气\n{report.location.display_name}：{d.text_day}/{d.text_night}，{d.temp_min}~{d.temp_max}℃')
                        elif report.now:
                            parts.append(f'🌤 今日天气\n{report.location.display_name}：{report.now.text}，{report.now.temp}℃')
                except Exception as exc:
                    logger.debug('简报天气段跳过：%s', type(exc).__name__)

        if 'manga' in sections:
            lines = []
            updates = getattr(self.bot, 'updates', None)
            if updates and updates.enabled():
                total, updated = updates.summary_for_owner(owner)
                lines.append(f'追更 {total} 部，有更新 {len(updated)} 部')
                lines.extend(f'· {item}' for item in updated[:3])
            library = self.bot.active.get('library')
            if library and getattr(library, '_cache', None):
                folders = (library._cache.data or {}).get('folders') or []
                lines.append(f'本地书架索引：{len(folders)} 个目录')
            if lines:
                parts.append('📚 漫画书架\n' + '\n'.join(lines))

        if 'downloads' in sections:
            center = getattr(self.bot, 'downloads', None)
            if center and center.enabled():
                active, done, failed, _ = center.summary_for_owner(owner)
                if active or done or failed:
                    parts.append(f'📥 下载情况\n进行中 {active}｜近 24 小时完成 {done}｜失败 {failed}')
                else:
                    parts.append('📥 下载情况\n近 24 小时暂无下载任务')

        if 'forum' in sections:
            fb = getattr(self.bot, 'forum_bridge', None)
            if fb:
                count, labels = fb.recent_summary(umo)
                if count:
                    parts.append(f'📰 论坛热帖\n近 24 小时推送 {count} 条（' + '、'.join(labels[:3]) + '）')

        if 'files' in sections:
            center = getattr(self.bot, 'downloads', None)
            if center:
                fcount, samples = center.recent_files(umo)
                if fcount:
                    sample_txt = '、'.join(samples[:3])
                    parts.append(f'📂 文件变化\n近 24 小时新增 {fcount} 个文件' + (f'（{sample_txt}）' if sample_txt else ''))

        if len(parts) == 1:
            parts.append('暂时没有可汇总的数据，先去使用天气、漫画、下载或论坛功能吧。')
        else:
            parts.append('回复「查看更新」「下载任务」「今日热帖」查看详情。')
        return '\n\n'.join(parts)

    async def reply(self, event, text):
        if not event.is_private_chat():
            return '每日简报仅限私聊使用，不会向群聊自动发送下载和文件信息。'
        self.load()
        cmd = (text or '').strip().lstrip('/!！')
        owner = self.bot._session(event)
        if cmd == '今日热帖':
            fb = getattr(self.bot, 'forum_bridge', None)
            return fb.format_recent_batches(owner[0]) if fb else '论坛模块未启用。'
        if cmd == '订阅简报':
            if not self.enabled():
                return '请先在「智能联动」中开启每日综合简报。'
            self._subscribers[owner[0]] = {
                'owner_id': owner[1],
                'sections': list(ALL_SECTIONS),
                'last_date': self._subscribers.get(owner[0], {}).get('last_date', ''),
            }
            self.save()
            h, m = self._target_hm()
            return f'✅ 已订阅每日综合简报，将在每天 {h:02d}:{m:02d} 左右发送至本私聊（受免打扰时段约束）。'
        if cmd == '取消简报':
            if owner[0] in self._subscribers:
                self._subscribers.pop(owner[0])
                self.save()
                return '已取消本私聊的每日综合简报订阅。'
            return '本私聊尚未订阅每日综合简报。'
        return await self.compose(owner)

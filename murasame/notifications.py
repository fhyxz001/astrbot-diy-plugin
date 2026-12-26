"""Unified proactive notification helper: quiet hours, dedup, rate limit, retry & AI polish."""
import asyncio
import re
import time
from collections import OrderedDict, deque
from datetime import datetime
from zoneinfo import ZoneInfo

from astrbot.api import logger


QUIET_RE = re.compile(r'^\s*(\d{1,2}):(\d{2})\s*[-~～]\s*(\d{1,2}):(\d{2})\s*$')
DEFAULT_DEDUP_SECONDS = 300
DEFAULT_RATE_LIMIT = 10  # messages per window per UMO
DEFAULT_RATE_WINDOW = 60


def parse_quiet_window(raw):
    match = QUIET_RE.match(str(raw or ''))
    if not match:
        return None
    sh, sm, eh, em = (int(match[i]) for i in range(1, 5))
    if not (0 <= sh <= 23 and 0 <= sm <= 59 and 0 <= eh <= 23 and 0 <= em <= 59):
        return None
    start = sh * 60 + sm
    end = eh * 60 + em
    if start == end:
        return None
    return start, end


def in_quiet_window(window, now_dt):
    if not window:
        return False
    start, end = window
    cur = now_dt.hour * 60 + now_dt.minute
    if start < end:
        return start <= cur < end
    return cur >= start or cur < end


def local_now(tz_name='Asia/Shanghai'):
    try:
        return datetime.now(ZoneInfo(str(tz_name or 'Asia/Shanghai')))
    except Exception:
        return datetime.now()


class NotificationService:
    def __init__(self, bot, *, clock=time.monotonic):
        self.bot = bot
        self._clock = clock
        self._dedup = OrderedDict()
        self._rates = {}  # umo -> deque[float]
        self._closed = False

    @property
    def options(self):
        return self.bot.settings.get('linkage') or {}

    def quiet_window(self):
        return parse_quiet_window(self.options.get('quiet_hours', '02:00-07:00'))

    def is_quiet(self, now_dt=None):
        window = self.quiet_window()
        if not window:
            return False
        return in_quiet_window(window, now_dt or local_now(self.options.get('timezone', 'Asia/Shanghai')))

    def _check_dedup(self, dedup_key, ttl):
        if not dedup_key:
            return False
        now = self._clock()
        for key, exp in list(self._dedup.items()):
            if exp <= now:
                self._dedup.pop(key, None)
        if dedup_key in self._dedup:
            return True
        self._dedup[dedup_key] = now + ttl
        self._dedup.move_to_end(dedup_key)
        while len(self._dedup) > 512:
            self._dedup.popitem(last=False)
        return False

    def _allow_rate(self, umo, limit=DEFAULT_RATE_LIMIT, window=DEFAULT_RATE_WINDOW):
        now = self._clock()
        bucket = self._rates.setdefault(umo, deque())
        while bucket and now - bucket[0] >= window:
            bucket.popleft()
        if len(bucket) >= limit:
            return False
        bucket.append(now)
        return True

    async def polish(self, umo, text, *, scene='notification'):
        llm = getattr(self.bot.context, 'llm_generate', None)
        if not callable(llm):
            return text
        try:
            provider_id = str(self.options.get('notify_provider') or '').strip()
            if not provider_id:
                get_pid = getattr(self.bot.context, 'get_current_chat_provider_id', None)
                if callable(get_pid):
                    provider_id = await get_pid(umo=umo)
            if not provider_id:
                return text
            system_prompt = (
                '你是丛雨工具箱的助手「丛雨」。请把下面的通知改写为简短自然的开场口吻（1-2 句），'
                '禁止编造事实、禁止遗漏任何关键数字或书名，也不要使用代码块。'
            )
            prompt = f'场景：{scene}\n通知内容：\n{text}\n\n请只输出 1 到 2 句自然开场白。'
            resp = await asyncio.wait_for(
                llm(chat_provider_id=provider_id, prompt=prompt, system_prompt=system_prompt),
                timeout=15,
            )
            intro = str(getattr(resp, 'completion_text', '') or '').strip().strip('`"')
            if not intro or len(intro) > 300:
                return text
            return f'{intro}\n\n{text}'
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.debug('丛雨通知润色回退原文：%s', type(exc).__name__)
            return text

    async def send(self, umo, text, *, category='general', dedup_key=None,
                   dedup_ttl=DEFAULT_DEDUP_SECONDS, polish=False, force=False,
                   retries=2, now_dt=None):
        """Send a proactive message safely. Never leak private categories to group chats."""
        if self._closed or not umo or not str(text or '').strip():
            return False
        if category in ('download', 'file', 'briefing', 'manga_update') and ':GroupMessage:' in str(umo):
            logger.warning('丛雨通知已拦截群聊发送敏感分类：%s', category)
            return False
        if not force and self.is_quiet(now_dt=now_dt):
            logger.debug('丛雨通知处于免打扰时段，跳过：%s', category)
            return False
        if not force and self._check_dedup(dedup_key, dedup_ttl):
            return False
        if not force and not self._allow_rate(umo):
            logger.warning('丛雨通知触发频控，跳过：%s', umo)
            return False

        body = await self.polish(umo, text, scene=category) if polish else text
        from astrbot.api.event import MessageChain
        chain = MessageChain().message(body)
        attempts = max(1, int(retries) + 1)
        for attempt in range(attempts):
            try:
                result = await self.bot.context.send_message(umo, chain)
                if result is not False:
                    return True
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning('丛雨通知发送异常（第 %d/%d 次）：%s',
                               attempt + 1, attempts, type(exc).__name__)
            if attempt + 1 < attempts:
                await asyncio.sleep(min(2.0, 0.5 * (attempt + 1)))
        return False

    def close(self):
        self._closed = True
        self._dedup.clear()
        self._rates.clear()

"""Optional session-local image handoff. No new permanent files."""
import asyncio
from collections import OrderedDict
from dataclasses import dataclass, replace
from pathlib import Path
import re
import time
from urllib.parse import urlsplit


EDIT = re.compile(r'[/!！]?(梦羽)?改图([0-9]{1,3})(?:\s+(.+))?', re.S)
TTL = 1800
MAX_IMAGES = 20
MAX_BYTES = 64 * 1024 * 1024


@dataclass(frozen=True)
class ImageRef:
    source: Path | bytes
    url: str

    async def read(self):
        if isinstance(self.source, bytes):
            return self.source
        try:
            return await asyncio.to_thread(self.source.read_bytes)
        except OSError:
            return b''


class ImageBridge:
    def __init__(self, bot):
        self.bot = bot
        self.cache = OrderedDict()
        self.size = 0
        self.timer = None
        self.closed = False

    def enabled(self):
        return not self.closed and (self.bot.settings.get('linkage') or {}).get('image_bridge', False)

    def bind(self, key, instance):
        if key in ('gpt', 'mengyu', 'sharemoe') and self.enabled():
            instance._image_bridge = self

    def _session(self, event):
        if not self.enabled() or not event.get_sender_id() or not event.unified_msg_origin:
            return None
        return self.bot._session(event)

    def begin(self, event):
        session = self._session(event)
        if not session or not self.bot.contexts.is_current():
            return None
        # Only the latest request may populate its manifest, even if an older one finishes later.
        batch = (session, object())
        self.bot.contexts.put(session, 'image_search', batch, ttl=TTL)
        for key in list(self.cache):
            if key[0][0] == session:
                self._drop(key)
        return batch

    def _drop(self, key):
        self.size -= len(self.cache.pop(key)[1].source)

    def _expire(self):
        self.timer = None
        now = time.monotonic()
        while self.cache:
            key = next(iter(self.cache))
            delay = self.cache[key][0] - now
            if delay > 0:
                self.timer = asyncio.get_running_loop().call_later(delay, self._expire)
                break
            self._drop(key)

    def sent(self, batch, number, data, url):
        if not self.enabled() or not self.bot.contexts.is_current():
            return
        if self.bot.contexts.get(batch[0], 'image_search') is not batch:
            return
        if not data or len(data) > MAX_BYTES or not 1 <= number <= MAX_IMAGES:
            return
        key = (batch, number)
        if key in self.cache:
            self._drop(key)
        self.cache[key] = (time.monotonic() + TTL, ImageRef(data, url))
        self.size += len(data)
        while len(self.cache) > MAX_IMAGES or self.size > MAX_BYTES:
            self._drop(next(iter(self.cache)))
        if self.timer is None:
            self._expire()

    def generated(self, event, path, url, ttl):
        session = self._session(event)
        if session and self.bot.contexts.is_current():
            self.bot.contexts.put(session, 'image_last', ImageRef(Path(path), url), ttl=ttl)

    def previous(self, event):
        session = self._session(event)
        return self.bot.contexts.get(session, 'image_last') if session else None

    def can_draw_with_gpt(self):
        return self.enabled() and 'gpt' in self.bot.active

    async def draw_with_gpt(self, event, prompt):
        if not self.enabled():
            yield event.plain_result('请先在「智能联动」开启图片互通。')
            return
        gpt = self.bot.active.get('gpt')
        if not gpt:
            yield event.plain_result('ChatGPT2API 模块未启用或未启动。')
            return
        session = self._session(event)
        if not session or not self.bot.contexts.is_current():
            return
        revision = self.bot.contexts.running(session) or self.bot.contexts.begin(session)
        self.bot._focus(event, 'gpt', revision=revision)
        settings = await revision.run(gpt._sync_settings())
        if getattr(settings, 'show_progress_hint', False):
            settings = replace(settings, show_progress_hint=False)
        results = gpt._handle_request(event, prompt, require_image=False, images=[], settings=settings)
        async for result in revision.stream(results):
            yield result

    async def public_url(self, event, image, editor, base_url):
        def allowed(url):
            try:
                parts = urlsplit(url or '')
                return (parts.scheme in ('http', 'https') and parts.username is None
                        and editor.bridge_url_allowed(url, base_url))
            except ValueError:
                return False

        if allowed(image.url):
            return image.url
        data = await image.read()
        url = await self.bot.publish_image(event, data) if data else ''
        return url if allowed(url) else ''

    def matches(self, text):
        return bool(self.enabled() and EDIT.fullmatch(text.strip()))

    async def handle(self, event, text):
        match = EDIT.fullmatch(text.strip())
        if not match or not self.enabled():
            return
        event.stop_event()
        key = 'mengyu' if match[1] else 'gpt'
        editor = self.bot.active.get(key)
        if not editor:
            yield event.plain_result('指定的绘图模块未启用或未启动。')
            return
        if not match[3]:
            yield event.plain_result('请填写改图要求，例如：改图3 改成夜景。')
            return
        session = self._session(event)
        batch = self.bot.contexts.get(session, 'image_search') if session else None
        item = self.cache.get((batch, int(match[2])))
        if not item or item[0] <= time.monotonic():
            yield event.plain_result('这个清单编号没有可用图片，请检查编号或重新搜图。')
            return
        revision = self.bot.contexts.begin(session)
        self.bot._focus(event, key, revision=revision)
        editor._pending_edits.pop(editor._pending_key(event), None)
        kwargs = {'bridge_image': item[1]} if key == 'mengyu' else {'images': [item[1].source]}
        # The all-message handler stops propagation. Its first yielded result must
        # not be a progress hint: some adapters stop iterating after that result.
        settings = await revision.run(editor._sync_settings())
        if getattr(settings, 'show_progress_hint', False):
            settings = replace(settings, show_progress_hint=False)
        results = editor._handle_request(event, match[3].strip(), require_image=True,
                                         settings=settings, **kwargs)
        async for result in revision.stream(results):
            yield result

    async def close(self):
        self.closed = True
        if self.timer:
            self.timer.cancel()
            self.timer = None
        self.cache.clear()
        self.size = 0

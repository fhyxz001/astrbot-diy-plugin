"""Lightweight, in-memory async event bus. Subscriber failures never break emitters."""
import asyncio
import inspect
from collections import OrderedDict
from time import monotonic

from astrbot.api import logger


class EventBus:
    def __init__(self, dedup_limit=512, dedup_ttl=600):
        self._handlers = {}
        self._seen = OrderedDict()
        self._dedup_limit = dedup_limit
        self._dedup_ttl = dedup_ttl
        self._closed = False

    def subscribe(self, name, handler):
        if self._closed:
            return
        bucket = self._handlers.setdefault(name, [])
        if handler not in bucket:
            bucket.append(handler)

    def unsubscribe(self, name, handler):
        bucket = self._handlers.get(name)
        if bucket and handler in bucket:
            bucket.remove(handler)

    def _duplicate(self, dedup_key):
        if not dedup_key:
            return False
        now = monotonic()
        for key, expires in list(self._seen.items()):
            if expires <= now:
                self._seen.pop(key, None)
        if dedup_key in self._seen:
            return True
        self._seen[dedup_key] = now + self._dedup_ttl
        self._seen.move_to_end(dedup_key)
        while len(self._seen) > self._dedup_limit:
            self._seen.popitem(last=False)
        return False

    async def emit(self, name, payload=None, *, dedup_key=None):
        """Dispatch event sequentially; isolate subscriber failures."""
        if self._closed or self._duplicate(dedup_key):
            return 0
        delivered = 0
        for handler in list(self._handlers.get(name, ())):
            try:
                result = handler(payload)
                if inspect.isawaitable(result):
                    await result
                delivered += 1
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning('丛雨事件 %s 处理异常：%s', name, type(exc).__name__)
        return delivered

    def clear(self):
        self._closed = True
        self._handlers.clear()
        self._seen.clear()

"""Bounded, in-memory interaction slots. Never fall back to another sender."""
from collections import OrderedDict
from contextvars import ContextVar
from time import monotonic


_running = ContextVar('murasame_interaction', default=None)


class Revision:
    """One request, scoped to a sender. Child tasks inherit its write guard."""

    def __init__(self, store, session):
        self.store, self.session = store, session

    def current(self):
        return self.store.get(self.session, 'revision') is self

    async def run(self, awaitable):
        # Never leave a ContextVar set across a yield back into AstrBot.
        token = _running.set(self)
        try:
            return await awaitable
        finally:
            _running.reset(token)

    async def stream(self, results):
        try:
            while self.current():
                try:
                    result = await self.run(anext(results))
                except StopAsyncIteration:
                    break
                if self.current():
                    yield result
        finally:
            await self.run(results.aclose())


class ContextStore:
    def __init__(self, capacity=4096, clock=monotonic):
        self._slots = OrderedDict()
        self._capacity = capacity
        self._clock = clock

    def now(self):
        """Use the same clock for nested records and their enclosing slot."""
        return self._clock()

    def begin(self, session):
        revision = Revision(self, session)
        self.put(session, 'revision', revision, ttl=3600)
        return revision

    @staticmethod
    def is_current():
        revision = _running.get()
        return revision is None or revision.current()

    def running(self, session):
        revision = _running.get()
        if revision and revision.store is self and revision.session == session:
            return revision

    def put(self, session, kind, value, ttl=1800):
        key = (session, kind)
        self._slots[key] = self._clock() + ttl, value
        self._slots.move_to_end(key)
        if len(self._slots) > self._capacity:
            self._slots.popitem(last=False)

    def get(self, session, kind):
        key = (session, kind)
        slot = self._slots.get(key)
        if slot is not None:
            expires, value = slot
            if expires > self._clock():
                self._slots.move_to_end(key)
                return value
            self.drop(session, kind)
        return None

    def drop(self, session, kind):
        self._slots.pop((session, kind), None)

    def clear(self):
        self._slots.clear()

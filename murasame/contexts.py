"""Bounded, in-memory interaction slots. Never fall back to another sender."""
from collections import OrderedDict
from time import monotonic


class ContextStore:
    def __init__(self, capacity=4096, clock=monotonic):
        self._slots = OrderedDict()
        self._capacity = capacity
        self._clock = clock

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

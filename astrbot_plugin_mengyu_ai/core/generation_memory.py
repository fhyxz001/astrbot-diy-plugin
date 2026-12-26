"""Session-local drawing snapshots. Store the exact API input separately from user intent."""

from __future__ import annotations

import time
from dataclasses import dataclass

from .models import format_model_name
from .utils import InlineOptions


@dataclass(frozen=True)
class Drawing:
    description: str
    options: InlineOptions
    model: int
    prompt: str
    negative: str
    strategy: str
    level: int
    width: int
    height: int
    steps: int
    cfg: float
    seed: int
    count: int
    source: str
    fallback: bool = False
    scene: str = ''
    output_url: str = ''
    bridge_origin: int | tuple | None = None
    original_prompt: str = ''

    def parameters(self) -> str:
        return (f'{format_model_name(self.model)} · {self.strategy} · 增强 {self.level}\n'
                f'{self.width}×{self.height} · {self.steps} 步 · CFG {self.cfg:g} · '
                f'种子 {self.seed} · {self.count} 张')

    def prompts(self) -> str:
        return f'正面：{self.prompt}\n负面：{self.negative or "无"}'

    def preview(self) -> str:
        note = '\n未读到原图尺寸，使用回退尺寸。' if self.fallback else ''
        return (f'🎨 梦羽 · 提示词预览\n{self.parameters()}{note}\n'
                f'原文：{self.description}\n{self.prompts()}\n'
                '5 分钟内回复「生成」提交绘图，或回复「扩写」「取消」。')


class TimedStore:
    """Bound retention even in busy public groups; never persist image URLs on disk."""

    def __init__(self, limit=256):
        self.entries = {}
        self.limit = limit

    def put(self, key, value, seconds):
        now = time.monotonic()
        self.entries = {k: v for k, v in self.entries.items() if v[0] > now and k != key}
        if len(self.entries) >= self.limit:
            self.entries.pop(next(iter(self.entries)))
        self.entries[key] = (now + seconds, value)

    def get(self, key):
        entry = self.entries.get(key)
        if entry and entry[0] > time.monotonic():
            return entry[1]
        self.entries.pop(key, None)
        return None

    def pop(self, key):
        value = self.get(key)
        self.entries.pop(key, None)
        return value

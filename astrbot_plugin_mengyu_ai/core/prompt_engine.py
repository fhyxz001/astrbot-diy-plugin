"""预览、向导、工具和直接指令共用的提示词准备流程。"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path

from .character_manager import CharacterManager
from .errors import ConfigError
from .llm_converter import Converter
from .model_router import infer_size, route_model
from .models import parse_model_list
from .prompt_profiles import PROFILES, apply_profile
from .tag_processor import TagProcessor


@dataclass(frozen=True)
class PreparedPrompt:
    prompt: str
    negative: str
    size: tuple[int, int] | None
    strategy: str
    level: int


def looks_like_tags(text: str) -> bool:
    """识别已经编写的标签串；含完整叙述、中文或命令的文本仍交给转换器。"""
    text = text.strip().replace('，', ',')
    if not text.isascii() or re.search(r'[!?;\n]|\.(?:\s|$)', text):
        return False
    parts = [part.strip() for part in text.split(',') if part.strip()]
    if len(parts) < 2:
        return bool(re.fullmatch(r'(?:\d+(?:girls?|boys?)|[\w]+_[\w]+|solo)', text, re.I))
    return all(
        len(part.split()) <= 6 and re.search('[a-z]', part, re.I)
        and not re.match(r'(?:draw|paint|create|show|please|make|generate|a|an|the)\s', part, re.I)
        for part in parts
    )


def _hints(characters: list[dict], style: str, max_tags: int | None) -> str:
    data = {}
    if style and style.strip().casefold() not in ('auto', '自动'):
        data['style'] = style.strip()
    if characters:
        fields = ('name', 'character_tag', 'copyright_tag', 'appearance_tags',
                  'signature_tags', 'default_outfit_tags')
        data['characters'] = [{key: item[key] for key in fields if item.get(key)}
                              for item in characters]
    if max_tags:
        data['max_tags'] = max_tags
    return json.dumps(data, ensure_ascii=False) if data else ''


def _integer(value, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return default


class PromptEngine:
    def __init__(self, context, config, data_dir: Path):
        self.config = config
        self.characters = CharacterManager(config, data_dir)
        self.converter = Converter(context, config)
        self.processor = TagProcessor(config)

    def route(self, description: str, style: str = '') -> int:
        disabled = frozenset(parse_model_list(self.config.get('disabled_models'), max_index=14))
        return route_model(
            description, style, self.characters.match(description), self.config,
            disabled=disabled,
        )

    async def prepare(
        self, umo: str, description: str, model_index: int, *, level: int = -1,
        negative: str | None = None, style: str = '',
        strategy_override: str = '', force_convert: bool = False,
    ) -> PreparedPrompt:
        cfg = self.config
        description = description.strip()
        if not description or len(description) > 4000:
            raise ConfigError('请提供 1～4000 字符的绘图描述。')
        if model_index not in PROFILES:
            raise ConfigError('无法识别所选的梦羽模型。')
        profile = PROFILES[model_index]
        strategy = strategy_override or profile.strategy
        uses_tags = strategy in {'danbooru', 'pixel', 'pencil', 'illustration'}
        if level == -1:
            level = _integer(cfg.get('enhancement_level'), 2)
        level = max(0, min(3, level)) if (force_convert or strategy_override or cfg.get('enable_conversion', True)) else 0
        size = infer_size(description, model_index) if cfg.get('auto_aspect', True) else None
        prompt = description
        if level:
            chars = self.characters.match(description)
            cap = min(profile.max_tags, max(5, _integer(cfg.get('max_tags'), 50)))
            preformatted = uses_tags and cfg.get('detect_tags', True) and looks_like_tags(description)
            if not preformatted:
                prompt = await self.converter.convert(
                    umo, description, strategy, level,
                    hints=_hints(chars, style, cap if uses_tags else None),
                    cache_key=f'{model_index}:{strategy}',
                )
            if uses_tags:
                prompt = await self.processor.process(prompt, description, chars, cap)
        if not prompt.strip():
            raise ConfigError('没有得到有效的绘图内容，请补充描述或调整标签校验模式。')
        if strategy_override == 'english_natural':
            default_neg = str(cfg.get('default_negative_prompt') or '').strip()
            resolved_neg = default_neg if negative is None else negative
        else:
            prompt, resolved_neg = apply_profile(model_index, prompt, description, negative, cfg)
        if len(prompt) > 4000:
            raise ConfigError('组合后的提示词超过 4000 字符，请精简描述或模型预设。')
        return PreparedPrompt(prompt, resolved_neg, size, strategy, level)

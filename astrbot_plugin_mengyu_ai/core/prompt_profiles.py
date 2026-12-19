"""模型提示词预设。宽高、步数、CFG 和已有专用词沿用 ModelSpec。"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass

from .errors import ConfigError
from .models import MODELS_BY_INDEX


def json_object(config, key: str) -> dict:
    value = config.get(key) or {}
    if isinstance(value, str):
        value = value.strip()
        if not value:
            value = {}
        else:
            try:
                value = json.loads(value)
            except ValueError as exc:
                raise ConfigError(f'梦羽配置 {key} 需要有效的 JSON 对象。') from exc
    if not isinstance(value, dict):
        raise ConfigError(f'梦羽配置 {key} 需要 JSON 对象。')
    return value


_LIGHT = ('masterpiece', 'best quality')
_MINIMAL = ('worst quality', 'low quality', 'watermark')
_SOFT = (*_MINIMAL, 'bad anatomy', 'blurry')
_ANIME = (*_SOFT, 'bad hands', 'extra fingers', 'missing fingers', 'extra limbs', 'signature')
_REALSKIN = (*_SOFT, 'bad hands')


@dataclass(frozen=True)
class Profile:
    strategy: str
    quality: tuple[str, ...] = ()
    style: tuple[str, ...] = ()
    negative: tuple[str, ...] = ()
    max_tags: int = 50

    @property
    def uses_tags(self) -> bool:
        return self.strategy in {'danbooru', 'pixel', 'pencil', 'illustration'}


PROFILES = {
    0: Profile('danbooru', _LIGHT, negative=_REALSKIN),
    1: Profile('danbooru', _LIGHT, negative=_SOFT),
    2: Profile('pixel', style=MODELS_BY_INDEX[2].tags,
               negative=('photorealistic', '3d', 'blurry', 'watermark'), max_tags=25),
    3: Profile('danbooru', MODELS_BY_INDEX[3].tags,
               negative=(*_SOFT, 'lowres', 'bad hands', 'extra digits', 'fewer digits', 'signature')),
    4: Profile('pencil', style=MODELS_BY_INDEX[4].tags, negative=_SOFT),
    5: Profile('illustration', _LIGHT, negative=_SOFT),
    6: Profile('danbooru', _LIGHT, negative=_REALSKIN),
    7: Profile('danbooru', _LIGHT, negative=_SOFT),
    **{idx: Profile('danbooru', negative=_MINIMAL) for idx in (8, 9, 10)},
    **{idx: Profile('danbooru', _LIGHT, negative=_ANIME, max_tags=45) for idx in (11, 12)},
    13: Profile('moss'),
    14: Profile('natural_zh'),
    15: Profile('edit'),
    16: Profile('video'),
    17: Profile('video'),
}


def _tags(value) -> tuple[str, ...]:
    if isinstance(value, str):
        value = value.replace('，', ',').split(',')
    if not isinstance(value, (list, tuple)) or not all(isinstance(s, str) for s in value):
        raise ConfigError('梦羽 custom_profiles 词表需为字符串数组或逗号分隔的字符串。')
    return tuple(s.strip() for s in value if s.strip())


def _norm(tag: str) -> str:
    return ' '.join(tag.casefold().replace('_', ' ').split())


def _unique(tags, existing=()):
    seen = {_norm(tag) for tag in existing}
    result = []
    for tag in tags:
        normalized = _norm(tag)
        if normalized and normalized not in seen:
            seen.add(normalized)
            result.append(tag)
    return result


def _wants(pattern: str, text: str) -> bool:
    """匹配意图关键词，但跳过「不要模糊 / no text」这类否定表达。"""
    negated = r'(?:(?<![a-z])(?:no|not|without)(?![a-z])|不要|不用|不能|严禁|禁止|避免|没有|别|无|不)[^，,。；;.!?！？]{0,8}$'
    for match in re.finditer(pattern, text, flags=re.I):
        before = text[max(0, match.start() - 12):match.start()]
        if re.search(negated, before, flags=re.I):
            continue
        return True
    return False


def apply_profile(index: int, prompt: str, description: str, negative: str | None, config) -> tuple[str, str]:
    """仅追加本地预设；单次负面词（包括显式清空）完全覆盖全局和预设。"""
    default_neg = str(config.get('default_negative_prompt') or '').strip()
    if not config.get('use_model_presets', True):
        return prompt, default_neg if negative is None else negative

    profile = PROFILES[index]
    overrides = json_object(config, 'custom_profiles').get(str(index), {})
    if not isinstance(overrides, dict):
        raise ConfigError(f'梦羽 custom_profiles 中模型 {index} 的配置应为 JSON 对象。')
    prefix = []
    for group in ('quality', 'style'):
        if config.get('auto_' + group, True):
            prefix.extend(_tags(overrides.get(group, getattr(profile, group))))
    prompt = ', '.join([*_unique(prefix, _tags(prompt)), prompt])
    if negative is not None:
        return prompt, negative
    if not config.get('auto_negative', True):
        return prompt, default_neg
    preset = _tags(overrides.get('negative', profile.negative))
    if not preset:
        return prompt, default_neg
    positive = {_norm(tag) for tag in _tags(prompt)}
    intent = f'{description} {prompt}'
    if _wants('虚化|浅景深|模糊|depth of field|bokeh|blur', intent):
        positive.add('blurry')
    if _wants('文字|海报|印字|标题|招牌|标语|text|letters', intent):
        positive.update(('text', 'letters'))
    # 用户自己的全局负面词保持优先；只过滤自动追加的词。
    extras = [tag for tag in preset if _norm(tag) not in positive]
    return prompt, ', '.join(_unique((*_tags(default_neg), *extras)))

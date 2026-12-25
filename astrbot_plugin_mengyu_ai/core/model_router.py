"""文生图路由。改图、视频及显式模型由调用方处理，不在这里重选。"""

from __future__ import annotations

import re

from .errors import ConfigError
from .models import resolve_model_index
from .prompt_profiles import json_object


def _model(value, fallback: int, allowed: range) -> int:
    index = resolve_model_index(str(value))  # 0 是实际的模型索引
    return index if index in allowed else fallback


# 从较具体的画风到宽泛类别匹配。style 的优先级高于原文关键词。
_STYLES = (
    (r"wainsfw(?:[- ]?v?)?15(?!\d)|\bv15\b", 10),
    (r"wainsfw(?:[- ]?v?)?16(?!\d)|\bv16\b", 9),
    (r"wainsfw|\bv17\b", 8),
    (r"realskin[- ]?eps", 6),
    (r"realskin[- ]?vpred", 7),
    (r"realskin|真实皮肤|写实皮肤|皮肤质感", 0),
    (r"harem\s*1\.6g?", 12),
    (r"dogma|高对比度?二次元|harem[- ]?vpred", 1),
    (r"harem", 11),
    (r"z[- ]?image|中文文字|文字排版|宣传海报|海报|广告标语|文字设计|poster", 14),
    (r"(?<!\d)像素(?![数值点])|(?<![a-z])pixel(?: art)?(?![a-z])|8[- ]?bit", 2),
    (r"水彩|素描|铅笔|手绘|pencil|watercolou?r|sketch", 4),
    (r"唯美插画|梦幻插画|one[ _-]?obsession|illustration", 5),
    (r"\bmoss\b", 13),
    (r"摄影|真实照片|写实|真人|实拍|街拍|照片|photograph|realistic|\bphoto\b", 'realistic'),
    (r"noobai|复杂场景|多(?:个角色|人)|双人|合照|群像|[两三四五]个(?:人|女孩|男孩|角色)|[2-9](?:girls|boys)", 3),
    (r"二次元|动漫|动画风|anime|galgame", 'anime'),
)


def _route_segments(text: str) -> tuple[str, ...]:
    for marker in ("。新要求优先：", "。后续修改："):
        if marker in text:
            tail = text.rsplit(marker, 1)[-1].strip()
            if tail:
                return (tail, text)
    return (text,)


def _avoid_disabled(
    index: int, disabled: set[int] | frozenset[int], anime: int
) -> int:
    if not disabled or index not in disabled:
        return index
    for candidate in (anime, 11, 0, 8, 13, 14, *range(15)):
        if candidate not in disabled:
            return candidate
    return index


def route_model(
    description: str,
    style: str,
    characters: list[dict],
    config,
    disabled: set[int] | frozenset[int] = frozenset(),
) -> int:
    anime = _model(config.get('anime_model', 11), 11, range(13))
    if not config.get('auto_route', True):
        return _avoid_disabled(anime, disabled, anime)
    realistic = _model(config.get('realistic_model', 13), 13, range(13, 15))
    custom = json_object(config, 'custom_routes')
    for text in (style, *_route_segments(description)):
        if not text or text.casefold().strip() in {'auto', '自动'}:
            continue
        lowered = re.sub(
            r'(?:不要|不是|不想要|不画|避免|去掉|拒绝)\s*用?'
            r'(?:写实|真人|摄影|水彩|像素|动漫|二次元|手绘|素描|海报)(?:风格|风|画|照|照片)?',
            '', text.casefold(),
        )
        for keyword in sorted(custom, key=len, reverse=True):
            if keyword.strip() and keyword.strip().casefold() in lowered:
                index = _model(custom[keyword], -1, range(15))
                if index == -1:
                    raise ConfigError('梦羽 custom_routes 的目标应为文生图模型（0～14）。')
                return _avoid_disabled(index, disabled, anime)
        for pattern, model in _STYLES:
            if re.search(pattern, lowered):
                if model == 'anime':
                    return _avoid_disabled(anime, disabled, anime)
                if model == 'realistic':
                    return _avoid_disabled(realistic, disabled, anime)
                return _avoid_disabled(model, disabled, anime)
    if len(characters) > 1:
        return _avoid_disabled(3, disabled, anime)
    if characters:
        preferred = _model(characters[0].get('preferred_model'), anime, range(15))
        return _avoid_disabled(preferred, disabled, anime)
    return _avoid_disabled(anime, disabled, anime)


_ASPECTS = (
    (r"电脑(?:桌面)?壁纸|桌面壁纸|宽屏壁纸|desktop wallpaper|(?<!\d)16[:：]9(?!\d)", (1344, 768)),
    (r"手机(?:锁屏)?壁纸|锁屏壁纸|phone wallpaper|(?<!\d)9[:：]16(?!\d)", (768, 1344)),
    (r"头像|方形|方图|正方|avatar|square|(?<!\d)1[:：]1(?!\d)", (1024, 1024)),
    (r"横图|横向|横版|横屏|全景|风景|landscape|panorama|双人合照|多人合照", (1216, 832)),
    (r"竖图|竖向|竖版|竖屏|全身立绘|全身照|vertical|full body", (832, 1216)),
)


def infer_size(description: str, model_index: int) -> tuple[int, int] | None:
    if model_index == 2 or model_index >= 15:
        return None  # 像素模型保留低分辨率，Qwen 跟随源图
    for segment in _route_segments(description):
        for pattern, size in _ASPECTS:
            if re.search(pattern, segment, flags=re.I):
                return size
    return None

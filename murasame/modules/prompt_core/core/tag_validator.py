"""离线标签索引及可选的 Danbooru 批量查词。资源含来源、哈希与许可。"""

from __future__ import annotations

import json
import re
import time
from functools import lru_cache
from importlib.resources import files
from pathlib import Path

import httpx

_parent = __package__.rpartition('.')[0]
RESOURCES = files(_parent).joinpath('resources') if _parent else Path(__file__).resolve().parents[1] / 'resources'


def normal(text: str) -> str:
    return ' '.join(text.lower().replace('_', ' ').split())


@lru_cache(maxsize=1)
def catalog() -> tuple[dict[str, str], dict[str, str]]:
    raw = json.loads((RESOURCES / 'danbooru.json').read_text(encoding='utf-8'))
    categories = {normal(tag): group for group in ('tags', 'characters', 'copyright')
                  for tag in raw[group]}
    aliases = {normal(k): normal(v) for k, v in raw['aliases'].items()}
    return categories, aliases


# 进程内短期缓存，按规范化名称索引，不保存原始提示词和用户信息。
_cache: dict[str, tuple[float, str]] = {}


async def verify_unknown(tags: list[str]) -> dict[str, str]:
    """批量查最多 20 个未知标签。空字符串表示确实查无结果，网络故障则不写缓存。"""
    now = time.monotonic()
    result = {tag: _cache[tag][1] for tag in tags if tag in _cache and _cache[tag][0] > now}
    pending = [tag for tag in dict.fromkeys(tags)
               if tag not in result and re.fullmatch(r"[a-z0-9() '\-:]{1,72}", tag)][:20]
    if not pending:
        return result
    try:
        client_kwargs = {
            'timeout': 4.0,
            'headers': {'User-Agent': 'AstrBot-Mengyu/0.3'},
        }
        try:
            client = httpx.AsyncClient(**client_kwargs)
        except (httpx.InvalidURL, ValueError):
            # 某些环境 NO_PROXY 含 httpx 无法解析的条目（如 [::1]）；退回直连。
            client = httpx.AsyncClient(trust_env=False, **client_kwargs)
        async with client:
            response = await client.get('https://danbooru.donmai.us/tags.json', params={
                'search[name_comma]': ','.join(t.replace(' ', '_') for t in pending),
                'only': 'name,category,post_count,is_deprecated', 'limit': len(pending),
            })
            response.raise_for_status()
            rows = response.json()
        if not isinstance(rows, list):
            return result
        groups = {0: 'tags', 3: 'copyright', 4: 'characters'}
        found = {normal(row['name']): groups[row['category']] for row in rows
                 if isinstance(row, dict) and row.get('category') in groups
                 and row.get('post_count', 0) > 0 and not row.get('is_deprecated')}
    except (httpx.HTTPError, httpx.InvalidURL, ValueError, TypeError, KeyError, AttributeError):
        return result
    for tag in pending:
        result[tag] = found.get(tag, '')
        if len(_cache) >= 4096:
            _cache.pop(next(iter(_cache)))
        _cache[tag] = (now + 3600, result[tag])
    return result

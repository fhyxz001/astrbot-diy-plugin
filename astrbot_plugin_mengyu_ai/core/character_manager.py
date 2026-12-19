"""内置、管理面板与指令新增角色；不把插件数据写回安装目录。"""

from __future__ import annotations

import json
import re
from functools import lru_cache
from pathlib import Path

from .tag_validator import RESOURCES, normal

_CHANGE_OUTFIT = re.compile(
    r'穿|着装|换装|衣服|服装|装扮|女仆|西装|校服|裙|裤|礼服|制服|和服|旗袍|汉服|睡衣|浴衣|泳衣|泳装|巫女|外套|盔甲|卫衣|衬衫|'
    r'\b(wearing|outfit|dress|maid|suit|shirt|skirt|kimono|armor|uniform|miko|jacket|swimsuit)\b', re.I,
)
_CHANGE_HAIR = re.compile(r'染发|发色|[黑白金黄绿蓝棕红粉紫灰银橙青]色?(?:的)?(?:长|短|头)?发|\b(?:black|white|red|blue|green|pink|purple|brown|grey|silver|blonde|orange|aqua) hair\b')
_CHANGE_EYES = re.compile(r'瞳色|眼睛颜色|[黑白金黄绿蓝棕红粉紫灰银橙青]色?(?:的)?(?:眼|瞳)|\b(?:black|white|yellow|silver|golden|red|blue|green|pink|purple|brown|grey|orange|aqua) eyes\b')
_CHANGE_STYLE = re.compile(r'发型|马尾|辫|丸子头|披发|披肩发|短发|光头|\b(?:braid|twintails|ponytail|short hair|bald)\b')


@lru_cache(maxsize=1)
def _builtins() -> dict:
    return json.loads((RESOURCES / 'characters.json').read_text(encoding='utf-8'))


def _strings(data) -> list[str]:
    if isinstance(data, str):
        data = re.split('[,，]', data)
    if not isinstance(data, list):
        return []
    return [s.strip() for s in data if isinstance(s, str) and s.strip()]


def _overridden(tag: str, text: str) -> bool:
    if tag in {'long hair', 'very long hair', 'short hair', 'medium hair'}:
        return bool(re.search(r'长发|短发|光头|\b(?:short hair|long hair|bald)\b', text))
    if tag in {'twintails', 'braid', 'ponytail', 'two side up', 'ahoge'}:
        return bool(_CHANGE_STYLE.search(text))
    if tag.endswith(' hair'):
        return bool(_CHANGE_HAIR.search(text))
    if tag.endswith(' eyes'):
        return bool(_CHANGE_EYES.search(text))
    return False


class CharacterManager:
    def __init__(self, config, data_dir: Path):
        self.config = config
        self.path = Path(data_dir) / 'mengyu_characters.json'

    def _saved(self) -> dict:
        try:
            data = json.loads(self.path.read_text('utf-8'))
        except FileNotFoundError:
            return {}
        if not isinstance(data, dict):
            raise ValueError('角色文件必须是 JSON 对象')
        return data

    def _characters(self) -> dict[str, dict]:
        extra = self.config.get('custom_characters') or {}
        if isinstance(extra, str):
            try:
                extra = json.loads(extra)
            except ValueError:
                extra = {}
        try:
            saved = self._saved()
        except (OSError, ValueError):
            saved = {}
        result = {}
        for source in (_builtins(), extra, saved):
            if not isinstance(source, dict):
                continue
            for key, item in source.items():
                if isinstance(item, str):
                    item = {'character_tag': item}
                if not isinstance(item, dict):
                    continue
                tag = item.get('character_tag')
                if not isinstance(tag, str) or not normal(tag):
                    continue
                name = str(item.get('name') or key).strip()
                if not name:
                    continue
                model = str(item.get('preferred_model', 11))
                result[name] = {
                    'name': name, 'series': str(item.get('series') or ''),
                    'character_tag': normal(tag), 'copyright_tag': normal(str(item.get('copyright_tag') or '')),
                    'preferred_model': int(model) if model in {str(i) for i in range(15)} else 11,
                    'aliases': _strings(item.get('aliases')),
                    **{field: [normal(s) for s in _strings(item.get(field))]
                       for field in ('appearance_tags', 'signature_tags', 'default_outfit_tags')},
                }
        return result

    def match(self, description: str) -> list[dict]:
        if not self.config.get('use_characters', True):
            return []
        text = normal(description)
        candidates = []
        for name, item in self._characters().items():
            for phrase in [name, item['character_tag'], *item['aliases']]:
                phrase = normal(phrase)
                if not phrase:
                    continue
                pattern = re.escape(phrase)
                if phrase.isascii():
                    pattern = rf'(?<![a-z0-9]){pattern}(?![a-z0-9])'
                for match in re.finditer(pattern, text):
                    if not re.search(r'(?:不要|不是|去掉|排除|without |not )\s*$', text[:match.start()]):
                        candidates.append((match.start(), -len(phrase), name, item))
        selected = {}
        end = 0
        for start, length, name, item in sorted(candidates, key=lambda x: x[:3]):
            if start < end or name in selected:
                continue
            end = start - length
            selected[name] = item
            if _CHANGE_OUTFIT.search(text):
                item['suppressed_outfit_tags'] = item['default_outfit_tags']
                item['default_outfit_tags'] = []
            for field in ('appearance_tags', 'signature_tags'):
                item[field] = [tag for tag in item[field] if not _overridden(tag, text)]
        return list(selected.values())

    def command(self, text: str) -> str:
        parts = text.strip().split(None, 1)
        action = parts[0] if parts else ''
        args = parts[1].strip() if len(parts) > 1 else ''
        if action == '角色列表':
            return '角色列表：' + '、'.join(self._characters()) + '\n角色详情 名字｜添加角色 名字 | 英文tag | 特征tags｜删除角色 名字'
        if action == '角色详情':
            item = self._characters().get(args)
            if not item:
                return '未找到该角色，请使用「角色列表」确认名称。'
            tags = [item['character_tag'], item['copyright_tag'], *item['appearance_tags'],
                    *item['signature_tags'], *item['default_outfit_tags']]
            return (f"{args} {item['series']} · 推荐模型 {item['preferred_model']}\n"
                    f"别名：{'、'.join(item['aliases']) or '无'}\n标签：{', '.join(filter(None, tags))}")
        try:
            saved = self._saved()
            if action == '添加角色':
                fields = [s.strip() for s in re.split('[|｜]', args)]
                if (len(fields) not in (2, 3) or not 1 <= len(fields[0]) <= 40
                        or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_ ()'.!:\-]{0,94}", fields[1])
                        or len(args) > 500 or '\n' in args):
                    return '格式：添加角色 中文名 | 英文tag | 特征tag1, 特征tag2'
                saved[fields[0]] = {'character_tag': fields[1], 'appearance_tags': _strings(fields[2]) if len(fields) == 3 else []}
                message = f'已保存角色：{fields[0]}'
            elif action == '删除角色':
                if args not in saved:
                    return '仅可删除通过指令添加的角色。'
                del saved[args]
                message = f'已删除自定义角色：{args}'
            else:
                return '请使用角色列表、角色详情、添加角色或删除角色。'
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temp = self.path.with_suffix('.tmp')
            temp.write_text(json.dumps(saved, ensure_ascii=False, indent=2), encoding='utf-8')
            temp.replace(self.path)
            return message
        except (OSError, ValueError):
            return '未能更新角色库，请检查角色文件格式及目录写入权限。'

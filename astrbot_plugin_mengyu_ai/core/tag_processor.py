"""处理转换器产生的内容标签，质量、风格和负面预设由 prompt_profiles 管理。"""

from __future__ import annotations

import re
from collections import defaultdict, deque

from .tag_validator import catalog, normal, verify_unknown

_RESERVED = re.compile(
    r'masterpiece|(?:\w+ )*quality|(?:very )?aesthetic|absurdres|highres|lowres|newest|'
    r'\d+k(?: uhd)?|(?:ultra|highly|extremely) detailed|best illustration|score \d+(?: up)?|'
    r'bad (?:anatomy|hands|proportions|feet)|(?:extra|missing|fewer) (?:fingers|limbs|digits|arms|legs)|'
    r'blurry|watermark|signature|jpeg artifacts|deformed|malformed hands|mutated hands|worst resolution'
)
_COUNT = re.compile(r'(?:\d+\+?|multiple )\s*(?:girls?|boys?|others?|women|men|people)|no humans|solo')
_APPAREL = re.compile(
    r'\b(?:clothes|clothing|dress|maid|skirt|suit|apron|ribbon|shoe|shoes|shirt|hat|hood|'
    r'socks|sleeves|headdress|swimsuit|hoodie|boots|pants|uniform|hair ornament|necktie|'
    r'bow|gloves|vest|tie|headband|headwear|coat|legwear|thighhighs|kimono|frills|armor|'
    r'sweater|jacket|earrings|glasses|necklace|pantyhose|scarf|miko|serafuku|shorts|top|bikini)\b'
)
_APPEARANCE = re.compile(r'\b(hair|eyes|braid|braids|bangs|twintails|ponytail|ahoge|sidelocks|ears|skin|tail|two side up|heterochromia)\b')
_POSE = re.compile(r'\b(standing|walking|running|sitting|lying|kneeling|squatting|holding|arms?|hands?|jumping|leaning|waving|crossed legs|dancing|pointing|crouching|hug|peace sign|on back|on side|on stomach)\b')
_EXPRESSION = re.compile(r'\b(looking|smile|smiling|laughing|blush|grin|sad|angry|happy|mouth|tears|crying|wink|one eye closed|closed eyes|open eyes|expressionless|surprised|serious)\b')
_CAMERA = re.compile(r'^(from |upper body|lower body|cowboy shot|portrait|full body|close-up|wide shot|dutch angle|pov|profile|face focus|straight-on|panorama)')
_LIGHT = re.compile(r'\b(light|lighting|sunlight|backlighting|glow|glowing|depth of field|shadows|bokeh|lens flare|rim lighting)\b')
_COLORS = {'red': '红', 'green': '绿', 'black': '黑', 'white': '白', 'silver': '银', 'aqua': '青',
           'blue': '蓝', 'blonde': '金', 'pink': '粉', 'purple': '紫', 'brown': '棕', 'grey': '灰', 'orange': '橙'}
_GROUPS = (
    {'standing': '站在|站立|站着|站姿', 'sitting': '坐', 'lying': '躺|卧姿|侧卧', 'kneeling': '跪'},
    {'very long hair': '超长发|及腰长发', 'medium hair': '中长发', 'long hair': '长发', 'short hair': '短发'},
    {'closed eyes': '闭眼|闭着眼|闭目', 'open eyes': '睁眼|睁开眼'},
    {'indoors': '室内|屋内', 'outdoors': '室外|户外'},
    {'day': '白天|白日', 'night': '夜|晚上'},
    {'full body': '全身', 'close-up': '特写', 'upper body': '半身|上半身', 'cowboy shot': '大腿以上'},
    {'from behind': '背影|背面|背对', 'front view': '正面|面向镜头'},
    {c+' hair': cn+'色?(?:的)?(?:头|长|短)?发' for c, cn in _COLORS.items()},
    {c+' eyes': cn+'色?(?:的)?(?:眼|瞳)' for c, cn in _COLORS.items()},
)
_EXCLUSIONS = {
    '眼镜': 'glasses|eyewear|sunglasses', '帽子': 'hat|cap', '帽': 'hat', '背景': 'detailed background',
    '文字': 'text|letters', '蝴蝶结': 'bow', '耳环': 'earrings', '路人': 'crowd|people|bystander',
    '笑': 'smile|grin|laughing', '脸红': 'blush', '动物': 'cat|dog|animal', '猫耳': 'cat ears',
    '裙子': 'skirt|dress', '和服': 'kimono', '女仆装': 'maid', '巫女服': 'miko', '武器': 'weapon|sword|gun',
}


def _rank(tag: str, category: str) -> int:
    if _COUNT.fullmatch(tag):
        return 1 if tag == 'solo' else 0
    if category == 'characters':
        return 2
    if category == 'copyright':
        return 3
    if _EXPRESSION.search(tag):
        return 8
    if _POSE.search(tag):
        return 7
    if _APPAREL.search(tag):
        return 6
    if _APPEARANCE.search(tag):
        return 5 if tag.endswith('eyes') else 4
    if _CAMERA.search(tag):
        return 9
    return 11 if _LIGHT.search(tag) else 10


_NEGATED_BEFORE = re.compile(
    r'(?:不要|不是|别|不用|不能|避免|去掉|没有|无|(?<![a-z])(?:no|not|without)(?![a-z]))\s*$'
)


def _has_positive_match(pattern: str, segment: str) -> bool:
    for match in re.finditer(pattern, segment):
        before = segment[max(0, match.start() - 12):match.start()]
        if not _NEGATED_BEFORE.search(before):
            return True
    return False


def _select_from_group(group: dict[str, str], found: list[str], text: str) -> str:
    segments: list[str] = []
    for marker in ('。新要求优先：', '。后续修改：'):
        normalized_marker = normal(marker)
        if normalized_marker in text:
            tail = text.rsplit(normalized_marker, 1)[-1].strip()
            if tail:
                segments.append(tail)
                break
    segments.append(text)
    for segment in segments:
        for tag, zh in group.items():
            if tag in found and (
                _has_positive_match(zh, segment)
                or _has_positive_match(r'\b' + re.escape(tag) + r'\b', segment)
            ):
                return tag
    return found[0]


def _conflicts(tags: list[str], text: str, multi: bool) -> set[str]:
    rejected = set()
    for cn, pattern in _EXCLUSIONS.items():
        if re.search(r'(?:不要|不戴|去掉|没有|禁止|避免|去除|不穿|无)(?:戴|有|出现|穿)?' + cn, text):
            rejected.update(t for t in tags if re.search(r'\b(?:' + pattern + r')\b', t))
    for tag in tags:
        if re.search(r'\b(?:no|without|exclude) (?:any )?' + re.escape(tag) + r'\b', text):
            rejected.add(tag)
    if multi or 'no humans' in tags:
        rejected.add('solo')
    if multi:
        return rejected
    for group in _GROUPS:
        if ('heterochromia' in tags or '异瞳' in text) and 'red eyes' in group:
            continue
        if ('multicolored hair' in tags or '双色' in text) and 'red hair' in group:
            continue
        found = [tag for tag in tags if tag in group]
        if len(set(found)) < 2:
            continue
        # 原描述优先于模型；仅删除冲突标签，不凭空补出新元素。
        selected = _select_from_group(group, found, text)
        rejected.update(tag for tag in found if tag != selected)
    if {'closed eyes', 'from behind'} & (set(tags) - rejected):
        rejected.add('looking at viewer')
    return rejected


def _pieces(text: str):
    text = re.split(r'(?i)\bnegative(?: prompt| tags)?\s*[:：]|负面(?:提示)?词?\s*[:：]', text, maxsplit=1)[0]
    text = re.sub(r'```(?:text|tags|plaintext)?', '', text, flags=re.I)
    text = re.sub(r'(?i)^\s*(?:positive prompt|positive|prompt|tags|danbooru tags|正面提示词)\s*[:：]', '', text)
    for token in re.split(r'[,，;；\n、]+', text):
        token = token.strip(' \r\t`*".').replace(r'\(', '(').replace(r'\)', ')')
        if token.startswith('(') and token.endswith(')'):
            token = re.sub(r':\s*[0-9.]+$', '', token[1:-1]).strip()
        key = normal(token)
        if not key or len(key) > 100 or _RESERVED.fullmatch(key):
            continue
        if re.search(r'\b(?:i am|here is|there is|she is|he is|this is|the image|the prompt|negative prompt)\b|^(?:a |an |the |--|<|#|https?:)', key):
            continue
        yield key, token


class TagProcessor:
    def __init__(self, config):
        self.config = config

    async def process(self, tags: str, description: str, characters: list[dict], max_tags: int) -> str:
        categories, aliases = catalog()
        allowed = {normal(t) for t in re.split('[,，]', str(self.config.get('tag_whitelist') or '')) if t.strip()}
        normalize = self.config.get('tag_normalize', True)
        dedup = self.config.get('tag_dedup', True)
        mode = self.config.get('tag_validation', 'standard')
        text = normal(description)
        preferred, suppressed, extras = {}, set(), []
        for role in characters:
            identity = normal(role['character_tag'])
            preferred[identity] = 'characters'
            suppressed.update(normal(a) for a in role.get('aliases', []))
            copyright = role.get('copyright_tag')
            if copyright:
                preferred[normal(copyright)] = 'copyright'
            for field in ('appearance_tags', 'signature_tags', 'default_outfit_tags'):
                extras.extend(role.get(field, []))
            for tag in role.get('suppressed_outfit_tags', []):
                if tag not in text and not re.search({'maid': '女仆', 'miko': '巫女', 'kimono': '和服'}.get(tag, re.escape(tag)), text):
                    suppressed.add(tag)
        allowed.update(extras)
        seen, selected, display = set(), [], defaultdict(deque)
        seeded = [(t, t) for t in (*preferred, *extras) if t]
        for key, token in [*seeded, *_pieces(tags)]:
            if key not in preferred:
                key = aliases.get(key, key)
            if key not in preferred and (key in suppressed or _RESERVED.fullmatch(key)):
                continue
            if dedup and key in seen:
                continue
            if key not in categories and key not in preferred and key not in allowed:
                if not key.isascii() or len(key.split()) > 5 or not re.fullmatch(r"[a-z0-9() '\-:]+", key):
                    continue
            seen.add(key)
            selected.append(key)
            display[key].append(key if normalize else token)
        unknown = [tag for tag in selected if tag not in categories and tag not in preferred and tag not in allowed]
        if unknown and mode != 'loose' and self.config.get('online_tag_check', False):
            preferred.update(await verify_unknown(unknown))
        if mode == 'strict':
            selected = [tag for tag in selected if tag in categories or tag in allowed or preferred.get(tag)]
        elif mode != 'loose':
            selected = [tag for tag in selected if preferred.get(tag) != '']
        if self.config.get('tag_conflicts', True):
            multi = (len(characters) > 1 or {'1girl', '1boy'} <= seen or
                     any(re.match(r'^(?:[2-9]|\d\d|multiple )(?:girls|boys|others|people)', s) for s in selected))
            rejected = _conflicts(selected, text, multi)
            selected = [tag for tag in selected if tag not in rejected or preferred.get(tag) in ('characters', 'copyright')]
        selected.sort(key=lambda tag: _rank(tag, preferred.get(tag, categories.get(tag, ''))))
        return ', '.join(display[tag].popleft() for tag in selected[:max_tags])

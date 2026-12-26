"""Built-in prompt generator/optimizer (no Mengyu image generation client)."""
import json
import re
from dataclasses import dataclass
from pathlib import Path

from astrbot.api import logger

try:
    from astrbot.core.utils.astrbot_path import get_astrbot_plugin_data_path
except Exception:  # pragma: no cover
    def get_astrbot_plugin_data_path():
        return str(Path.cwd() / 'data' / 'plugin_data')


STRATEGIES = {
    'english_natural': '英文自然语言',
    'danbooru': '二次元标签',
    'illustration': '唯美插画标签',
    'pixel': '像素画标签',
    'pencil': '铅笔淡彩标签',
    'natural_zh': '中文自然语言',
    'moss': '写实自然语言',
}
STRATEGY_ALIASES = {
    '英文': 'english_natural', 'english': 'english_natural', 'en': 'english_natural',
    '自然语言': 'english_natural', 'gpt': 'english_natural',
    '二次元': 'danbooru', '动漫': 'danbooru', 'anime': 'danbooru', '标签': 'danbooru', 'tag': 'danbooru', 'danbooru': 'danbooru',
    '插画': 'illustration', 'illustration': 'illustration',
    '像素': 'pixel', 'pixel': 'pixel',
    '铅笔': 'pencil', '水彩': 'pencil', '手绘': 'pencil', 'pencil': 'pencil',
    '中文': 'natural_zh', 'zh': 'natural_zh',
    '写实': 'moss', '摄影': 'moss', 'moss': 'moss',
}
TAG_STRATEGIES = frozenset({'danbooru', 'pixel', 'pencil', 'illustration'})
DRAW_REPLY = re.compile(r'^(?:用\s*)?(?:chatgpt|gpt)\s*画$', re.I)
DRAFT_KIND = 'prompt_draft'
DRAFT_TTL = 1800


@dataclass(frozen=True)
class PromptDraft:
    original: str
    prompt: str
    strategy: str


def looks_like_tags(text: str) -> bool:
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


def _int(value, default, minimum, maximum):
    try:
        return max(minimum, min(maximum, int(value)))
    except (TypeError, ValueError, OverflowError):
        return default


class PromptStudio:
    """Lightweight prompt optimization helper that feeds ChatGPT2API drawing."""

    def __init__(self, bot):
        self.bot = bot
        self._converter = None
        self._characters = None
        self._processor = None
        self._last_cfg = None

    @property
    def config(self):
        return self.bot.settings.get('prompt') or {}

    def enabled(self):
        return self.config.get('enabled', True) is not False

    def _ensure_engine(self):
        from .modules.prompt_core.core.character_manager import CharacterManager
        from .modules.prompt_core.core.llm_converter import Converter
        from .modules.prompt_core.core.tag_processor import TagProcessor

        cfg = self.config
        if self._converter is None or self._last_cfg is not cfg:
            data_dir = Path(get_astrbot_plugin_data_path()) / 'astrbot_plugin_murasame'
            data_dir.mkdir(parents=True, exist_ok=True)
            self._characters = CharacterManager(cfg, data_dir)
            self._converter = Converter(self.bot.context, cfg)
            self._processor = TagProcessor(cfg)
            self._last_cfg = cfg

    @staticmethod
    def parse_request(raw: str, default_strategy: str):
        text = (raw or '').strip()
        if not text:
            return '', default_strategy
        first, _, rest = text.partition(' ')
        key = first.strip().casefold()
        if rest.strip() and key in STRATEGY_ALIASES:
            return rest.strip(), STRATEGY_ALIASES[key]
        return text, default_strategy

    def list_characters(self) -> str:
        try:
            self._ensure_engine()
            chars = self._characters._characters()
        except Exception as exc:
            logger.warning('丛雨提示词读取角色词典失败：%s', type(exc).__name__)
            return '读取角色词典失败，请检查 custom_characters JSON 格式。'
        if not chars:
            return '当前角色词典为空。'
        lines = [f'可用角色（共 {len(chars)} 个）：']
        for name in sorted(chars)[:40]:
            tag = chars[name].get('character_tag', '')
            lines.append(f'· {name}' + (f'（{tag}）' if tag else ''))
        if len(chars) > 40:
            lines.append(f'…其余 {len(chars) - 40} 个略')
        return '\n'.join(lines)

    async def generate(self, event, raw: str, *, strategy: str = '', level: int = -1) -> str:
        if not self.enabled():
            return '请先在设置页「绘图工坊 → 提示词工坊」启用生成提示词功能。'
        cfg = self.config
        if getattr(event, 'get_group_id', lambda: '')() and not cfg.get('allow_group', True):
            return '当前已限制提示词功能仅在私聊使用。'
        text = (raw or '').strip()
        if text in ('帮助', 'help', '?'):
            return (
                '用法：/生成提示词 [风格] <画面描述>\n'
                '别名：/提示词、/prompt\n'
                '可选风格：英文 / 二次元 / 插画 / 像素 / 水彩 / 中文 / 写实\n'
                '查看内置角色：/生成提示词 角色列表\n'
                '生成后可回复「GPT画」直接交给 ChatGPT2API 出图。'
            )
        if text in ('角色', '角色列表'):
            return self.list_characters()

        default_strategy = str(cfg.get('default_strategy') or 'english_natural')
        if default_strategy not in STRATEGIES:
            default_strategy = 'english_natural'
        if strategy and strategy in STRATEGY_ALIASES:
            strategy = STRATEGY_ALIASES[strategy]
        if strategy and strategy in STRATEGIES:
            description = text
        else:
            description, strategy = self.parse_request(text, default_strategy)

        if not description or len(description) > 4000:
            return '请提供 1～4000 字符的画面描述，例如：/生成提示词 夜晚雨中的霓虹街道'

        lvl = _int(cfg.get('enhancement_level'), 2, 0, 3) if level == -1 else _int(level, 2, 0, 3)
        self._ensure_engine()
        chars = self._characters.match(description) if cfg.get('use_characters', True) else []
        uses_tags = strategy in TAG_STRATEGIES
        cap = _int(cfg.get('max_tags'), 50, 5, 100)
        hints_dict = {}
        if chars:
            fields = ('name', 'character_tag', 'copyright_tag', 'appearance_tags',
                      'signature_tags', 'default_outfit_tags')
            hints_dict['characters'] = [{k: c[k] for k in fields if c.get(k)} for c in chars]
        if uses_tags:
            hints_dict['max_tags'] = cap
        hints = json.dumps(hints_dict, ensure_ascii=False) if hints_dict else ''

        try:
            if lvl == 0:
                prompt = description
            elif uses_tags and cfg.get('detect_tags', True) and looks_like_tags(description):
                prompt = await self._processor.process(description, description, chars, cap)
            else:
                prompt = await self._converter.convert(
                    event.unified_msg_origin, description, strategy, lvl,
                    hints=hints, cache_key=f'prompt:{strategy}',
                )
                if uses_tags:
                    prompt = await self._processor.process(prompt, description, chars, cap)
        except Exception as exc:
            return f'提示词生成失败：{exc}'

        prompt = (prompt or '').strip()
        if not prompt:
            return '未能生成有效提示词，请换个描述再试。'

        session = self.bot._session(event)
        draft = PromptDraft(original=description, prompt=prompt, strategy=strategy)
        self.bot.contexts.put(session, DRAFT_KIND, draft, ttl=DRAFT_TTL)
        lines = [
            f'✨ 已生成提示词（{STRATEGIES[strategy]} · 增强等级 {lvl}）：',
            prompt,
        ]
        if self.bot.images.can_draw_with_gpt():
            lines.append('\n回复「GPT画」即可使用 ChatGPT2API 直接出图。')
        elif 'gpt' in self.bot.active:
            lines.append('\n可复制上方提示词发送 /st <提示词> 出图（开启图片互通后可直接回复「GPT画」）。')
        return '\n'.join(lines)

    def matches_draw(self, text: str) -> bool:
        return bool(DRAW_REPLY.fullmatch((text or '').strip().strip('。.!！?？')))

    def draft(self, event) -> PromptDraft | None:
        return self.bot.contexts.get(self.bot._session(event), DRAFT_KIND)

    def clear_draft(self, event):
        self.bot.contexts.drop(self.bot._session(event), DRAFT_KIND)

    async def handle_draw(self, event):
        event.stop_event()
        if not self.bot.images.can_draw_with_gpt():
            yield event.plain_result('请先启用 ChatGPT2API 并在「智能联动」开启图片互通。')
            return
        draft = self.draft(event)
        if not draft:
            yield event.plain_result('请先发送 /生成提示词 <描述> 生成草稿，再回复「GPT画」。')
            return
        self.clear_draft(event)
        async for result in self.bot.images.draw_with_gpt(event, draft.prompt, original=draft.original):
            yield result

"""与 AstrBot 无关的通用工具。"""

from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import urlsplit, urlunsplit

DEFAULT_COMMANDS = ("st", "生图", "绘图")
EDIT_COMMANDS = ("改图", "修图", "图片编辑", "edit")
CONTINUE_EDIT_COMMANDS = ("微调", "继续改")
HELP_SUBCOMMANDS = frozenset({"帮助", "help", "?", "？"})
STATUS_SUBCOMMANDS = frozenset({"状态", "自检", "检查", "status", "check"})
EDIT_CANCEL_WORDS = frozenset(
    {"取消", "算了", "不用了", "不改了", "退出", "结束", "cancel"}
)
USE_LAST_IMAGE_WORDS = frozenset(
    {"用上一张", "上一张", "继续", "用刚才那张", "刚才那张", "last"}
)
MAX_IMAGE_BYTES = 30 * 1024 * 1024

_ASPECT_SIZE_MAP = {
    "1:1": "1024x1024",
    "16:9": "1536x1024",
    "3:2": "1536x1024",
    "9:16": "1024x1536",
    "2:3": "1024x1536",
}
_SHORTHAND_SIZE_MAP = {
    "横屏": "1536x1024",
    "横图": "1536x1024",
    "竖屏": "1024x1536",
    "竖图": "1024x1536",
    "方图": "1024x1024",
}
_SHORTHAND_QUALITY_MAP = {
    "高清": "high",
    "高画质": "high",
    "标清": "low",
    "快速": "low",
}
_VALID_QUALITIES = frozenset({"low", "medium", "high", "auto"})


@dataclass(frozen=True)
class InlineOptions:
    """从用户提示词中解析出的单次覆盖参数。"""

    prompt: str
    count: int | None = None
    size: str | None = None
    quality: str | None = None
    upload: bool | None = None

_TRIM_CHARS = " \t\r\n\u3000"
_SCHEME_RE = re.compile(r"^[a-z][a-z0-9+.-]*://", re.IGNORECASE)
_QUOTE_PAIRS = {
    '"': '"',
    "'": "'",
    "“": "”",
    "‘": "’",
    "「": "」",
    "『": "』",
}
_MIME_EXTENSIONS = {
    "image/png": "png",
    "image/jpeg": "jpg",
    "image/jpg": "jpg",
    "image/webp": "webp",
    "image/gif": "gif",
    "image/bmp": "bmp",
    "image/avif": "avif",
}


def normalize_base_url(value: object) -> str:
    """规范化服务地址，允许只填写 IP:端口。"""
    text = str(value or "").strip().strip(_TRIM_CHARS)
    if not text:
        return ""
    if not _SCHEME_RE.match(text):
        text = f"http://{text}"

    parts = urlsplit(text)
    if parts.scheme.lower() not in {"http", "https"} or not parts.netloc:
        return ""
    path = parts.path.rstrip("/")
    return urlunsplit((parts.scheme.lower(), parts.netloc, path, "", ""))


def build_endpoint(base_url: object, action: str = "generations") -> str:
    """根据用户填写的地址拼接 OpenAI 兼容的图片接口。

    ``action`` 为 ``generations``（文生图）或 ``edits``（图片编辑）。
    """
    base = normalize_base_url(base_url)
    if not base:
        return ""

    action = "edits" if action == "edits" else "generations"
    path = base.rstrip("/")
    for suffix in ("/images/generations", "/images/edits"):
        if path.endswith(suffix):
            path = path[: -len(suffix)]
            break
    if path.endswith("/images"):
        return f"{path}/{action}"
    if path.endswith("/v1"):
        return f"{path}/images/{action}"
    return f"{path}/v1/images/{action}"


def _match_command(
    text: str, commands: tuple[str, ...]
) -> re.Match[str] | None:
    for command in commands:
        match = re.match(
            rf"^{re.escape(command)}(?=$|[\s\u3000])",
            text,
            flags=re.IGNORECASE,
        )
        if match:
            return match
    return None


def starts_with_command(
    message: object,
    commands: tuple[str, ...] = DEFAULT_COMMANDS,
) -> bool:
    """判断消息是否以指定指令开头（忽略开头的 /、! 等前缀）。"""
    text = str(message or "").strip(_TRIM_CHARS)
    if not text:
        return False
    text = re.sub(r"^[/!！]+", "", text).strip(_TRIM_CHARS)
    return _match_command(text, commands) is not None


def extract_prompt(
    message: object,
    commands: tuple[str, ...] = DEFAULT_COMMANDS,
) -> str:
    """从 AstrBot 的 message_str 中取出 /st 后面的提示词。

    兼容三类输入：
    - ``/st 一只猫``（AstrBot 常见形式）
    - ``st 一只猫``（适配器去掉了斜杠）
    - ``一只猫``（适配器已剥离指令，直接给参数）
    """
    text = str(message or "").strip(_TRIM_CHARS)
    if not text:
        return ""

    text = re.sub(r"^[/!！]+", "", text).strip(_TRIM_CHARS)

    match = _match_command(text, commands)
    if match:
        text = text[match.end() :].strip(_TRIM_CHARS)

    if len(text) >= 2 and _QUOTE_PAIRS.get(text[0]) == text[-1]:
        text = text[1:-1].strip(_TRIM_CHARS)
    return text


def sniff_image_mime(data: bytes) -> str:
    """通过文件头识别常见的图片格式。"""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data.startswith(b"BM"):
        return "image/bmp"
    if (
        len(data) >= 12
        and data[4:8] == b"ftyp"
        and data[8:12] in {b"avif", b"avis"}
    ):
        return "image/avif"
    return ""


def guess_image_extension(
    data: bytes,
    mime_type: str = "",
    url: str = "",
) -> str:
    """推断图片扩展名，默认 png。"""
    mime = (mime_type or "").split(";", 1)[0].strip().lower()
    if mime in _MIME_EXTENSIONS:
        return _MIME_EXTENSIONS[mime]

    sniffed = sniff_image_mime(data)
    if sniffed:
        return _MIME_EXTENSIONS[sniffed]

    path = (url or "").split("?", 1)[0].split("#", 1)[0].lower()
    for ext in ("png", "jpg", "jpeg", "webp", "gif", "bmp", "avif"):
        if path.endswith(f".{ext}"):
            return "jpg" if ext == "jpeg" else ext
    return "png"


def normalize_api_key(value: object) -> str:
    """允许配置里误填 Bearer 前缀。"""
    key = str(value or "").strip()
    if key.lower().startswith("bearer "):
        key = key[7:].strip()
    return key


def truncate(text: object, limit: int = 300) -> str:
    """压缩空白并截断，避免把整段 HTML/JSON 发到聊天里。"""
    compact = re.sub(r"\s+", " ", str(text or "")).strip()
    if len(compact) <= limit:
        return compact
    return f"{compact[:limit]}…"


def is_cancel_edit(text: object) -> bool:
    """判断用户是否想取消等待补发图片。"""
    cleaned = str(text or "").strip(_TRIM_CHARS + "。.!！?？~～")
    return cleaned.lower() in EDIT_CANCEL_WORDS


def is_use_last_image(text: object) -> bool:
    """判断用户是否选择直接基于上一张生成的图片改图。"""
    cleaned = str(text or "").strip(_TRIM_CHARS + "。.!！?？~～")
    return cleaned.lower() in USE_LAST_IMAGE_WORDS


def parse_inline_options(
    raw_prompt: str, *, max_count: int = 4
) -> InlineOptions:
    """解析提示词中的 --n / --size / --ar / --q 等临时覆盖参数并从提示词移除。"""
    text = str(raw_prompt or "").strip(_TRIM_CHARS)
    if not text:
        return InlineOptions(prompt="")

    count: int | None = None
    size: str | None = None
    quality: str | None = None
    upload: bool | None = None

    def _take_count(match: re.Match[str]) -> str:
        nonlocal count
        try:
            num = int(match.group(1))
        except ValueError:
            return match.group(0)
        count = max(1, min(max_count, num))
        return " "

    def _take_size(match: re.Match[str]) -> str:
        nonlocal size
        val = match.group(1).strip().lower()
        if val == "auto" or re.fullmatch(r"\d{3,4}[xX*×]\d{3,4}", val):
            size = val.replace("*", "x").replace("×", "x")
            return " "
        return match.group(0)

    def _take_ar(match: re.Match[str]) -> str:
        nonlocal size
        ratio = match.group(1).replace("：", ":")
        mapped = _ASPECT_SIZE_MAP.get(ratio)
        if mapped:
            size = mapped
            return " "
        return match.group(0)

    def _take_quality(match: re.Match[str]) -> str:
        nonlocal quality
        val = match.group(1).strip().lower()
        if val in _VALID_QUALITIES:
            quality = val
            return " "
        return match.group(0)

    def _take_shorthand(match: re.Match[str]) -> str:
        nonlocal size, quality
        token = match.group(1)
        if token in _SHORTHAND_SIZE_MAP:
            size = _SHORTHAND_SIZE_MAP[token]
            return " "
        if token in _SHORTHAND_QUALITY_MAP:
            quality = _SHORTHAND_QUALITY_MAP[token]
            return " "
        return match.group(0)

    # 使用前瞻/后瞻边界，避免误伤正常文本中的字符
    text = re.sub(
        r"(?:^|(?<=\s))(?:--n|-n)(?:=|\s+)(\d{1,2})(?=$|\s)",
        _take_count,
        text,
        flags=re.IGNORECASE,
    )
    text = re.sub(
        r"(?:^|(?<=\s))(?:--size|-s)(?:=|\s+)([0-9xX*×]+|auto)(?=$|\s)",
        _take_size,
        text,
        flags=re.IGNORECASE,
    )
    text = re.sub(
        r"(?:^|(?<=\s))--ar(?:=|\s+)(\d{1,2}[:：]\d{1,2})(?=$|\s)",
        _take_ar,
        text,
        flags=re.IGNORECASE,
    )
    text = re.sub(
        r"(?:^|(?<=\s))(?:--quality|--q|-q)(?:=|\s+)([a-zA-Z]+)(?=$|\s)",
        _take_quality,
        text,
        flags=re.IGNORECASE,
    )
    text = re.sub(
        r"(?:^|(?<=\s))--(横屏|横图|竖屏|竖图|方图|高清|高画质|标清|快速)(?=$|\s)",
        _take_shorthand,
        text,
    )

    def _take_upload(match: re.Match[str]) -> str:
        nonlocal upload
        token = match.group(1).lower()
        upload = token in {"upload", "图床"}
        return " "

    text = re.sub(
        r"(?:^|(?<=\s))--(upload|no-upload|图床|不上传)(?=$|\s)",
        _take_upload,
        text,
        flags=re.IGNORECASE,
    )

    # 清理移除参数后多余的空格，但保留换行结构
    lines = [re.sub(r"[ \t]{2,}", " ", line).strip() for line in text.splitlines()]
    cleaned = "\n".join(line for line in lines if line).strip()
    return InlineOptions(
        prompt=cleaned, count=count, size=size, quality=quality, upload=upload
    )

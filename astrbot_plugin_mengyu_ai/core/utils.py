"""与 AstrBot 无关的通用工具与参数解析。"""

from __future__ import annotations

import ipaddress
import re
from dataclasses import dataclass
from urllib.parse import urlsplit, urlunsplit

from .models import resolve_model_index

DEFAULT_BASE_URL = "https://sd.exacg.cc"
DEFAULT_COMMANDS = ("梦羽", "my", "mengyu", "梦羽生图")
EDIT_COMMANDS = ("梦羽改图", "myedit", "梦羽编辑")
CONTINUE_EDIT_COMMANDS = ("梦羽微调", "梦羽继续改")
HELP_SUBCOMMANDS = frozenset({"帮助", "help", "?", "？"})
STATUS_SUBCOMMANDS = frozenset({"状态", "自检", "检查", "status", "check"})
PROXY_SUBCOMMANDS = frozenset({"代理", "代理检测", "测速", "探测", "proxy"})
MODEL_SUBCOMMANDS = frozenset({"模型", "模型列表", "列表", "models", "model"})
EDIT_CANCEL_WORDS = frozenset(
    {"取消", "算了", "不用了", "不改了", "退出", "结束", "cancel"}
)
USE_LAST_IMAGE_WORDS = frozenset(
    {"用上一张", "上一张", "继续", "用刚才那张", "刚才那张", "last"}
)

MAX_IMAGE_BYTES = 30 * 1024 * 1024
MIN_DIM = 64
MAX_DIM = 2048
MIN_STEPS = 1
MAX_STEPS = 50
MIN_CFG = 1.0
MAX_CFG = 10.0

_ASPECT_SIZE_MAP: dict[str, tuple[int, int]] = {
    "1:1": (1024, 1024),
    "16:9": (1280, 720),
    "9:16": (720, 1280),
    "3:2": (1152, 768),
    "2:3": (768, 1152),
    "4:3": (1024, 768),
    "3:4": (768, 1024),
}
_SHORTHAND_SIZE_MAP: dict[str, tuple[int, int]] = {
    "横屏": (1152, 768),
    "横图": (1152, 768),
    "竖屏": (768, 1152),
    "竖图": (768, 1152),
    "方图": (1024, 1024),
}

_TRIM_CHARS = " \t\r\n\u3000"
_SCHEME_RE = re.compile(r"^[a-z][a-z0-9+.-]*://", re.IGNORECASE)
_LOCAL_HOST_RE = re.compile(
    r"^(?:localhost|127(?:\.\d+){3}|0\.0\.0\.0|\[::1\]|(?:\d{1,3}\.){3}\d{1,3})(?::\d+)?(?:$|/)",
    re.IGNORECASE,
)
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


@dataclass(frozen=True)
class InlineOptions:
    """从用户提示词中解析出的单次覆盖参数。"""

    prompt: str
    model_index: int | None = None
    invalid_model: str = ""
    negative_prompt: str | None = None
    width: int | None = None
    height: int | None = None
    steps: int | None = None
    cfg: float | None = None
    seed: int | None = None
    count: int | None = None
    image_source: str | None = None
    level: int = -1
    style: str = ""


def clamp_int(value: int, minimum: int, maximum: int) -> int:
    return max(minimum, min(maximum, int(value)))


def clamp_float(value: float, minimum: float, maximum: float) -> float:
    return max(minimum, min(maximum, float(value)))


def normalize_base_url(value: object) -> str:
    """规范化服务地址；域名默认 https，本地/IP 默认 http。"""
    text = str(value or "").strip().strip(_TRIM_CHARS)
    if not text:
        return ""
    if not _SCHEME_RE.match(text):
        scheme = "http" if _LOCAL_HOST_RE.match(text) else "https"
        text = f"{scheme}://{text}"

    parts = urlsplit(text)
    if parts.scheme.lower() not in {"http", "https"} or not parts.netloc:
        return ""
    path = parts.path.rstrip("/")
    return urlunsplit((parts.scheme.lower(), parts.netloc, path, "", ""))


def normalize_proxy_url(value: object) -> str:
    """规范化出站代理地址；省略协议时默认补 http://。"""
    text = str(value or "").strip().strip(_TRIM_CHARS)
    if not text:
        return ""
    if "://" not in text:
        text = f"http://{text}"
    return text


def build_generate_endpoint(base_url: object) -> str:
    """拼接梦羽 AI Studio 生图接口 `/api/v1/generate_image`。"""
    base = normalize_base_url(base_url)
    if not base:
        return ""

    path = base.rstrip("/")
    if path.endswith("/api/v1/generate_image"):
        return path
    if path.endswith("/api/v1"):
        return f"{path}/generate_image"
    return f"{path}/api/v1/generate_image"


def is_http_url(value: object) -> bool:
    text = str(value or "").strip()
    if not text:
        return False
    try:
        parts = urlsplit(text)
    except ValueError:
        return False
    return parts.scheme.lower() in {"http", "https"} and bool(parts.hostname)


def is_public_http_url(value: object) -> bool:
    """判断 URL 是否为公网可访问的 HTTP(S) 地址（过滤内网/本机地址）。"""
    if not is_http_url(value):
        return False
    parts = urlsplit(str(value).strip())
    host = (parts.hostname or "").strip().lower()
    if not host or host == "localhost" or host.endswith(".local"):
        return False
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return True
    return not (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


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


def _is_outer_wrapped(text: str) -> bool:
    if len(text) < 2:
        return False
    opener = text[0]
    closer = _QUOTE_PAIRS.get(opener)
    if not closer or text[-1] != closer:
        return False
    if opener == closer:
        return closer not in text[1:-1]
    depth = 0
    for idx, ch in enumerate(text):
        if ch == opener:
            depth += 1
        elif ch == closer:
            depth -= 1
            if depth == 0 and idx < len(text) - 1:
                return False
    return depth == 0


def extract_prompt(
    message: object,
    commands: tuple[str, ...] = DEFAULT_COMMANDS,
) -> str:
    """从消息文本中提取指令后面的提示词。"""
    text = str(message or "").strip(_TRIM_CHARS)
    if not text:
        return ""

    text = re.sub(r"^[/!！]+", "", text).strip(_TRIM_CHARS)

    match = _match_command(text, commands)
    if match:
        text = text[match.end() :].strip(_TRIM_CHARS)

    if _is_outer_wrapped(text):
        text = text[1:-1].strip(_TRIM_CHARS)
    return text


def sniff_image_mime(data: bytes) -> str:
    """通过文件头识别常见图片格式。"""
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


def extract_first_http_url(text: object) -> tuple[str, str]:
    """从文本中提取首个 HTTP(S) URL，并返回 (url, 剩余文本)。"""
    raw = str(text or "")
    match = re.search(r"https?://[^\s\u3000\"'<>]+", raw, flags=re.IGNORECASE)
    if not match:
        return "", raw
    url = match.group(0).rstrip(".,;!?，。；！？)）]】")
    before = raw[: match.start()]
    after = raw[match.start() + len(url) :]
    rest = re.sub(r"[ \t]{2,}", " ", f"{before} {after}").strip()
    return url, rest


def parse_inline_options(
    raw_prompt: str, *, max_count: int = 4
) -> InlineOptions:
    """解析提示词中的 --m / --neg / --level / --raw / --w / --h / --size / --ar / --steps / --cfg / --seed / --n / --img 参数。"""
    text = str(raw_prompt or "").strip(_TRIM_CHARS)
    if not text:
        return InlineOptions(prompt="")

    model_index: int | None = None
    invalid_model = ""
    negative_prompt: str | None = None
    width: int | None = None
    height: int | None = None
    steps: int | None = None
    cfg: float | None = None
    seed: int | None = None
    count: int | None = None
    image_source: str | None = None

    def _take_negative(match: re.Match[str]) -> str:
        nonlocal negative_prompt
        val = (
            match.group(1)
            or match.group(2)
            or match.group(3)
            or match.group(4)
            or ""
        ).strip()
        negative_prompt = val
        return " "

    def _take_model(match: re.Match[str]) -> str:
        nonlocal model_index, invalid_model
        val = (match.group(1) or match.group(2) or "").strip()
        resolved = resolve_model_index(val)
        if resolved is None:
            invalid_model = val
        else:
            model_index = resolved
            invalid_model = ""
        return " "

    def _take_image_source(match: re.Match[str]) -> str:
        nonlocal image_source
        val = match.group(1).strip()
        if is_http_url(val):
            image_source = val
            return " "
        return match.group(0)

    def _take_width(match: re.Match[str]) -> str:
        nonlocal width
        try:
            width = clamp_int(int(match.group(1)), MIN_DIM, MAX_DIM)
            return " "
        except ValueError:
            return match.group(0)

    def _take_height(match: re.Match[str]) -> str:
        nonlocal height
        try:
            height = clamp_int(int(match.group(1)), MIN_DIM, MAX_DIM)
            return " "
        except ValueError:
            return match.group(0)

    def _take_size(match: re.Match[str]) -> str:
        nonlocal width, height
        parts = re.split(r"[xX*×]", match.group(1).strip())
        if len(parts) != 2:
            return match.group(0)
        try:
            width = clamp_int(int(parts[0]), MIN_DIM, MAX_DIM)
            height = clamp_int(int(parts[1]), MIN_DIM, MAX_DIM)
            return " "
        except ValueError:
            return match.group(0)

    def _take_ar(match: re.Match[str]) -> str:
        nonlocal width, height
        ratio = match.group(1).replace("：", ":")
        mapped = _ASPECT_SIZE_MAP.get(ratio)
        if mapped:
            width, height = mapped
            return " "
        return match.group(0)

    def _take_steps(match: re.Match[str]) -> str:
        nonlocal steps
        try:
            steps = clamp_int(int(match.group(1)), MIN_STEPS, MAX_STEPS)
            return " "
        except ValueError:
            return match.group(0)

    def _take_cfg(match: re.Match[str]) -> str:
        nonlocal cfg
        try:
            cfg = round(clamp_float(float(match.group(1)), MIN_CFG, MAX_CFG), 2)
            return " "
        except ValueError:
            return match.group(0)

    def _take_seed(match: re.Match[str]) -> str:
        nonlocal seed
        try:
            val = int(match.group(1))
            seed = -1 if val < 0 else val
            return " "
        except ValueError:
            return match.group(0)

    def _take_count(match: re.Match[str]) -> str:
        nonlocal count
        try:
            count = clamp_int(int(match.group(1)), 1, max_count)
            return " "
        except ValueError:
            return match.group(0)

    def _take_shorthand(match: re.Match[str]) -> str:
        nonlocal width, height
        mapped = _SHORTHAND_SIZE_MAP.get(match.group(1))
        if mapped:
            width, height = mapped
            return " "
        return match.group(0)

    # 先提取可能含空格的带引号负面提示词与模型名
    text = re.sub(
        r'(?:^|(?<=\s))(?:--negative|--neg|--np)(?:=|\s+)(?:"([^"]*)"|\'([^\']*)\'|“([^”]*)”|(\S+))(?=$|\s)',
        _take_negative,
        text,
        flags=re.IGNORECASE,
    )
    text = re.sub(
        r'(?:^|(?<=\s))(?:--model|--m|-m)(?:=|\s+)(?:"([^"]+)"|(\S+))(?=$|\s)',
        _take_model,
        text,
        flags=re.IGNORECASE,
    )
    text = re.sub(
        r"(?:^|(?<=\s))(?:--image_source|--image|--img)(?:=|\s+)(https?://\S+)(?=$|\s)",
        _take_image_source,
        text,
        flags=re.IGNORECASE,
    )
    text = re.sub(
        r"(?:^|(?<=\s))(?:--width|--w|-w)(?:=|\s+)(\d{2,4})(?=$|\s)",
        _take_width,
        text,
        flags=re.IGNORECASE,
    )
    text = re.sub(
        r"(?:^|(?<=\s))(?:--height|--h|-h)(?:=|\s+)(\d{2,4})(?=$|\s)",
        _take_height,
        text,
        flags=re.IGNORECASE,
    )
    text = re.sub(
        r"(?:^|(?<=\s))(?:--size|-s)(?:=|\s+)(\d{2,4}[xX*×]\d{2,4})(?=$|\s)",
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
        r"(?:^|(?<=\s))--steps(?:=|\s+)(\d{1,3})(?=$|\s)",
        _take_steps,
        text,
        flags=re.IGNORECASE,
    )
    text = re.sub(
        r"(?:^|(?<=\s))--cfg(?:=|\s+)(\d+(?:\.\d+)?)(?=$|\s)",
        _take_cfg,
        text,
        flags=re.IGNORECASE,
    )
    text = re.sub(
        r"(?:^|(?<=\s))--seed(?:=|\s+)(-?\d+)(?=$|\s)",
        _take_seed,
        text,
        flags=re.IGNORECASE,
    )
    text = re.sub(
        r"(?:^|(?<=\s))(?:--n|-n)(?:=|\s+)(\d{1,2})(?=$|\s)",
        _take_count,
        text,
        flags=re.IGNORECASE,
    )
    text = re.sub(
        r"(?:^|(?<=\s))--(横屏|横图|竖屏|竖图|方图)(?=$|\s)",
        _take_shorthand,
        text,
    )

    level = -1

    def _take_level(match: re.Match[str]) -> str:
        nonlocal level
        raw = match.group(1)
        level = 0 if raw is None else clamp_int(int(raw), 0, 3)
        return " "

    text = re.sub(
        r"(?<!\S)--(?:raw|level(?:=|\s+)(-?\d+))(?=$|\s)",
        _take_level,
        text,
        flags=re.IGNORECASE,
    )
    lines = [re.sub(r"[ \t]{2,}", " ", line).strip() for line in text.splitlines()]
    cleaned = "\n".join(line for line in lines if line).strip()
    return InlineOptions(
        prompt=cleaned,
        model_index=model_index,
        invalid_model=invalid_model,
        negative_prompt=negative_prompt,
        width=width,
        height=height,
        steps=steps,
        cfg=cfg,
        seed=seed,
        count=count,
        image_source=image_source,
        level=level,
    )

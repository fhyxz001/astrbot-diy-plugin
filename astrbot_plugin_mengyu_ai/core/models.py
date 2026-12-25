"""梦羽 AI Studio 模型目录与选择向导辅助。"""

from __future__ import annotations

import re
from dataclasses import dataclass

CATEGORY_ANIME = "anime"
CATEGORY_REALISTIC = "realistic"
CATEGORY_VIDEO = "video"
CATEGORY_PROMPT = "prompt"
OPERATION_IMAGE = "image"
OPERATION_EDIT = "edit"
OPERATION_VIDEO = "video"
OPERATION_PROMPT = "prompt"

CATEGORY_LABELS = {
    CATEGORY_ANIME: "二次元/插画系",
    CATEGORY_REALISTIC: "写实/通用系",
    CATEGORY_VIDEO: "视频系",
    CATEGORY_PROMPT: "提示词优化",
}
OPERATION_LABELS = {
    OPERATION_IMAGE: "生图",
    OPERATION_EDIT: "改图",
    OPERATION_VIDEO: "出视频",
    OPERATION_PROMPT: "提示词优化",
}
OFFICIAL_SITE_URL = "https://sd.exacg.cc/"


@dataclass(frozen=True)
class ModelSpec:
    """单个梦羽 AI Studio 模型的元数据。"""

    index: int
    name: str
    kind: str  # "image" | "image_edit" | "video"
    category: str  # anime | realistic | video
    note: str = ""
    recommended_steps: int = 28
    aliases: tuple[str, ...] = ()
    recommended: bool = False
    size: tuple[int, int] | None = (832, 1216)
    cfg: float | None = 7.0
    tags: tuple[str, ...] = ()

    def preset_label(self) -> str:
        if self.is_video:
            return ""
        size = "%d×%d" % self.size if self.size else "跟随原图"
        cfg = f"{self.cfg:g}" if self.cfg is not None else "默认"
        extra = f"，补充 {', '.join(self.tags)}" if self.tags else ""
        return f"{size}，{self.recommended_steps} 步，CFG {cfg}{extra}"

    def apply_tags(self, prompt: str) -> str:
        if not self.tags:
            return prompt
        existing = {s.strip().casefold().replace('_', ' ')
                    for s in prompt.replace('，', ',').split(',')}
        missing = [tag for tag in self.tags if tag not in existing]
        return ", ".join([*missing, prompt])

    @property
    def is_video(self) -> bool:
        return self.kind == "video"

    @property
    def requires_image_source(self) -> bool:
        return self.kind == "image_edit"


# 索引与 https://sd.exacg.cc/ 当前前端下拉框的 value 一致（2026-12 校验）。
MODEL_SPECS: tuple[ModelSpec, ...] = (
    ModelSpec(
        0,
        "MiaoMiao RealSkin Anima v1.1",
        "image",
        CATEGORY_ANIME,
        note="偏真实皮肤质感，推荐 Danbooru 标签",
        aliases=("realskin", "realskin-anima", "anima", "realskin-anima1.1"),
    ),
    ModelSpec(
        1,
        "MiaoMiao Harem vPred Dogma 1.1",
        "image",
        CATEGORY_ANIME,
        note="纯二次元，推荐标签写法",
        aliases=("harem-dogma", "dogma", "harem-vpred", "harem1.1"),
    ),
    ModelSpec(
        2,
        "MiaoMiao Pixel 像素 1.0",
        "image",
        CATEGORY_ANIME,
        note="像素画风",
        tags=("pixel art",),
        aliases=("pixel", "像素"),
    ),
    ModelSpec(
        3,
        "NoobAIXL V1.1",
        "image",
        CATEGORY_ANIME,
        note="二次元出图质量和提示词理解强，生态成熟、LoRA 多",
        tags=("masterpiece", "best quality", "newest", "absurdres"),
        aliases=("noob", "noobai", "noobaixl", "noobai-xl"),
    ),
    ModelSpec(
        4,
        "illustrious_pencil 融合",
        "image",
        CATEGORY_ANIME,
        note="Illustrious 铅笔/手绘、素描淡彩风",
        tags=("pencil drawing", "sketch", "watercolor"),
        aliases=("pencil", "illustrious-pencil", "铅笔"),
    ),
    ModelSpec(
        5,
        "one_obsession",
        "image",
        CATEGORY_ANIME,
        note="唯美插画风，推荐标签写法",
        aliases=("obsession", "one-obsession", "oneobsession"),
    ),
    ModelSpec(
        6,
        "MiaoMiao RealSkin EPS 1.3",
        "image",
        CATEGORY_ANIME,
        note="RealSkin 版本，偏真实皮肤质感",
        aliases=("eps", "eps1.3", "realskin-eps", "realskin-eps1.3"),
    ),
    ModelSpec(
        7,
        "MiaoMiao RealSkin vPred 1.1",
        "image",
        CATEGORY_ANIME,
        note="RealSkin，vPred 预测，色彩对比更强",
        aliases=("realskin-vpred", "realskin-vpred1.1", "realskin1.1", "vpred1.1"),
    ),
    ModelSpec(
        8,
        "Wainsfw illustrious v17",
        "image",
        CATEGORY_ANIME,
        note="Illustrious NSFW 向微调，推荐 v17",
        aliases=("v17", "wainsfw", "wainsfw17", "wainsfw-v17"),
        recommended=True,
    ),
    ModelSpec(
        9,
        "Wainsfw illustrious v16",
        "image",
        CATEGORY_ANIME,
        note="Illustrious NSFW 向微调旧版 v16",
        aliases=("v16", "wainsfw16", "wainsfw-v16"),
    ),
    ModelSpec(
        10,
        "Wainsfw illustrious v15",
        "image",
        CATEGORY_ANIME,
        note="Illustrious NSFW 向微调旧版 v15",
        aliases=("v15", "wainsfw15", "wainsfw-v15"),
    ),
    ModelSpec(
        11,
        "MiaoMiao Harem 1.75",
        "image",
        CATEGORY_ANIME,
        note="Harem 纯二次元美少女",
        aliases=("harem", "harem1.75", "1.75"),
        recommended=True,
    ),
    ModelSpec(
        12,
        "MiaoMiao Harem 1.6G",
        "image",
        CATEGORY_ANIME,
        note="Harem 1.6G 版本",
        aliases=("harem1.6g", "1.6g", "harem1.6"),
    ),
    ModelSpec(
        13,
        "Moss Image",
        "image",
        CATEGORY_REALISTIC,
        note="写实与通用场景，直接用自然语言描述",
        aliases=("moss", "moss-image"),
        recommended=True,
    ),
    ModelSpec(
        14,
        "Z-Image",
        "image",
        CATEGORY_REALISTIC,
        note="自然语言/中文理解好，写实和海报文字强；不附加推荐质量提示词",
        aliases=("z-image", "zimage", "自然语言", "自然语言文生图"),
    ),
    ModelSpec(
        15,
        "Qwen Image Edit2511版",
        "image_edit",
        CATEGORY_REALISTIC,
        note="改图专用，附公网图链，写清「把 XX 改成 XX，其余不变」",
        size=None,
        aliases=("qwen", "qwen-edit", "qwen-image-edit", "edit", "改图"),
        recommended=True,
    ),
    ModelSpec(
        16,
        "rpwan2.2-14B-fast 视频（新年贺庆版，5秒）",
        "video",
        CATEGORY_VIDEO,
        note="Wan2.2 14B fast 图生/文生视频，5 秒；开发者 API 暂不支持",
        aliases=("newyear", "video-newyear", "rpwan22-newyear", "新年", "贺庆"),
        recommended=True,
    ),
    ModelSpec(
        17,
        "rpwan2.2-14B-fast 视频（动态加强-实验性，5秒）",
        "video",
        CATEGORY_VIDEO,
        note="动作幅度更大但可能不稳；开发者 API 暂不支持",
        aliases=("dynamic", "video-dynamic", "rpwan22-dynamic", "动态", "动态加强", "实验性"),
    ),
)

MODELS_BY_INDEX: dict[int, ModelSpec] = {
    spec.index: spec for spec in MODEL_SPECS
}
IMAGE_MODEL_MAX_INDEX = 15
QWEN_EDIT_MODEL_INDEX = 15
Z_IMAGE_MODEL_INDEX = 14
VIDEO_MODEL_INDICES = (16, 17)
QUICK_MODEL_INDICES = (0, 11, 8, 13, 14)

_QUICK_SHORT_NOTES = {
    0: "真实皮肤质感",
    11: "纯二次元美少女",
    8: "NSFW 向",
    13: "写实/通用",
    14: "中文/海报文字",
    15: "改图",
}
_MEASURE_WORD_PREFIX = re.compile(
    r"^(?:个|只|位|名|张|朵|条|把|杯|碗|本|座|辆|套|种|款|次|步|秒|岁|年|月|日|天|点|分|倍|组|排|层)"
)


def get_model_spec(index: int) -> ModelSpec | None:
    return MODELS_BY_INDEX.get(index)


def format_model_name(index: int) -> str:
    spec = MODELS_BY_INDEX.get(index)
    if spec is None:
        return f"模型 #{index}"
    return f"[{spec.index}] {spec.name}"


def resolve_model_index(value: object) -> int | None:
    """根据数字索引或别名/关键词解析模型索引；无法识别时返回 None。"""
    text = str(value or "").strip()
    if not text:
        return None
    try:
        idx = int(text)
    except ValueError:
        idx = None
    if idx is not None:
        return idx if idx in MODELS_BY_INDEX else None

    lowered = text.lower()
    for spec in MODEL_SPECS:
        if lowered == spec.name.lower() or lowered in spec.aliases:
            return spec.index

    matches = [
        spec.index
        for spec in MODEL_SPECS
        if lowered in spec.name.lower()
    ]
    if len(matches) == 1:
        return matches[0]
    return None


def parse_model_list(value: object, *, max_index: int = IMAGE_MODEL_MAX_INDEX) -> tuple[int, ...]:
    """解析逗号/空格分隔的模型索引或别名列表，去重保序。"""
    if value is None:
        return ()
    if isinstance(value, (list, tuple, set)):
        tokens = [str(item).strip() for item in value]
    else:
        tokens = re.split(r"[,，;；、\s]+", str(value).strip())
    result: list[int] = []
    seen: set[int] = set()
    for token in tokens:
        if not token:
            continue
        idx = resolve_model_index(token)
        if idx is None or not 0 <= idx <= max_index or idx in seen:
            continue
        seen.add(idx)
        result.append(idx)
    return tuple(result)


def parse_leading_model(
    text: object, *, allow_aliases: bool = False
) -> tuple[int | None, str]:
    """解析「<模型> <描述>」快捷语法。默认只认纯数字并避开「2 只猫」类量词。"""
    raw = str(text or "").strip()
    match = re.match(r"^(\S+)[\s\u3000]+(.+)$", raw, flags=re.DOTALL)
    if not match:
        return None, raw
    head, rest = match.group(1).strip(), match.group(2).strip()
    if not rest:
        return None, raw
    if head.isascii() and head.isdigit():
        idx = int(head)
        if 0 <= idx <= IMAGE_MODEL_MAX_INDEX and not _MEASURE_WORD_PREFIX.match(rest):
            return idx, rest
        return None, raw
    if allow_aliases:
        idx = resolve_model_index(head)
        if idx is not None and 0 <= idx <= IMAGE_MODEL_MAX_INDEX:
            return idx, rest
    return None, raw


def format_quick_menu(
    default_model: int,
    disabled: set[int] | frozenset[int] = frozenset(),
) -> str:
    """单屏快速生图菜单：隐藏视频/旧版与禁用模型，支持 1 步直出。"""
    default_name = format_model_name(default_model)
    lines = [f"🎨 梦羽快速生图（默认：{default_name}）", "常用模型："]
    shown: list[int] = [i for i in QUICK_MODEL_INDICES if i not in disabled]
    if 0 <= default_model < QWEN_EDIT_MODEL_INDEX and default_model not in shown and default_model not in disabled:
        shown.insert(0, default_model)
    for idx in shown:
        spec = MODELS_BY_INDEX[idx]
        short = _QUICK_SHORT_NOTES.get(idx) or spec.note.split("，")[0]
        star = " ⭐默认" if idx == default_model else ""
        lines.append(f" {idx:>2}. {spec.name}（{short}）{star}")
    if QWEN_EDIT_MODEL_INDEX not in disabled:
        lines.append(" 15. Qwen Image Edit（改图）")
    example_idx = shown[0] if shown else default_model
    lines.append(
        f"直接发描述即用默认模型出图，或「模型 描述」一步出图（例：{example_idx} 坂田银时吃火锅）。"
    )
    lines.append("其他：回复「改图」「提示词」「全部」「向导」「取消」。")
    return "\n".join(lines)


def model_candidates(category: str, operation: str) -> list[ModelSpec]:
    """返回某个方向与操作下可用的模型列表。"""
    if operation == OPERATION_VIDEO or category == CATEGORY_VIDEO:
        return [MODELS_BY_INDEX[i] for i in VIDEO_MODEL_INDICES]
    if operation == OPERATION_EDIT:
        return [MODELS_BY_INDEX[QWEN_EDIT_MODEL_INDEX]]
    if category == CATEGORY_ANIME:
        return [
            spec
            for spec in MODEL_SPECS
            if spec.category == CATEGORY_ANIME and spec.kind == "image"
        ]
    if category == CATEGORY_REALISTIC:
        return [
            spec
            for spec in MODEL_SPECS
            if spec.category == CATEGORY_REALISTIC and spec.kind == "image"
        ]
    return []


def recommended_model_index(category: str, operation: str) -> int:
    if operation == OPERATION_VIDEO or category == CATEGORY_VIDEO:
        return 16
    if operation == OPERATION_EDIT:
        return QWEN_EDIT_MODEL_INDEX
    if category == CATEGORY_REALISTIC:
        return 13
    return 11


def _normalize_choice(text: object) -> str:
    return (
        str(text or "")
        .strip()
        .lower()
        .replace(" ", "")
        .replace("\u3000", "")
        .strip("。.!！?？,，;；:：")
    )


def parse_category_choice(text: object) -> str | None:
    """解析方向选择：序号、类别词或常见别名。"""
    normalized = _normalize_choice(text)
    if not normalized:
        return None
    if normalized in {"1", "一", "①"}:
        return CATEGORY_ANIME
    if normalized in {"2", "二", "②"}:
        return CATEGORY_REALISTIC
    if normalized in {"3", "三", "③"}:
        return CATEGORY_VIDEO
    if normalized in {"4", "四", "④"}:
        return CATEGORY_PROMPT
    if any(
        word in normalized
        for word in ("提示词", "优化", "润色", "生词", "prompt", "optimize")
    ):
        return CATEGORY_PROMPT
    if "视频" in normalized or normalized in {"video", "rpwan2.2", "rpwan22"}:
        return CATEGORY_VIDEO
    if any(word in normalized for word in ("写实", "通用", "真人", "realistic", "moss")):
        return CATEGORY_REALISTIC
    if any(
        word in normalized
        for word in ("二次元", "插画", "动漫", "anime", "harem", "realskin", "noob")
    ):
        return CATEGORY_ANIME
    return None


def parse_operation_choice(text: object, *, allow_index: bool = True) -> str | None:
    """解析操作选择：生图 / 改图 / 出视频。"""
    normalized = _normalize_choice(text)
    if not normalized:
        return None
    if allow_index:
        if normalized in {"1", "一", "①"}:
            return OPERATION_IMAGE
        if normalized in {"2", "二", "②"}:
            return OPERATION_EDIT
        if normalized in {"3", "三", "③"}:
            return OPERATION_VIDEO
    if any(word in normalized for word in ("视频", "video")):
        return OPERATION_VIDEO
    if any(word in normalized for word in ("改图", "编辑", "修图", "修改", "edit")):
        return OPERATION_EDIT
    if any(
        word in normalized
        for word in ("生图", "文生图", "画图", "生成图", "出图", "image")
    ):
        return OPERATION_IMAGE
    return None


def format_category_menu() -> str:
    return "\n".join(
        [
            "🎨 梦羽创作向导",
            "你想做什么方向？",
            "1. 二次元/插画系：Harem、RealSkin、NoobAI、illustrious、Wainsfw、Pixel 等",
            "2. 写实/通用系：Moss Image、Z-Image",
            "3. 视频系：rpwan2.2-14B-fast（5 秒视频）",
            "4. 提示词优化：将中文描述润色为英文正负面提示词（不画图、不扣积分）",
            "回复序号或「二次元 / 写实 / 视频 / 提示词优化」；回复「取消」退出。",
        ]
    )


def format_operation_menu(category: str) -> str:
    label = CATEGORY_LABELS.get(category, category)
    return "\n".join(
        [
            f"🎨 已选方向：{label}",
            "想做什么？",
            "1. 生图（文生图）",
            "2. 改图（使用 Qwen Image Edit 修改已有图片）",
            "3. 出视频（改用视频系 rpwan2.2 模型）",
            "回复序号或「生图 / 改图 / 出视频」；回复「返回」重选方向，回复「取消」退出。",
        ]
    )


def format_video_notice() -> str:
    return "\n".join(
        [
            "🎬 视频系模型：",
            "建议先生成满意的首帧，再用图生视频。",
            "  16. rpwan2.2-14B-fast（新年贺庆版，5 秒；人物特写更稳）",
            "  17. rpwan2.2-14B-fast（动态加强-实验性，5 秒；动作幅度更大，脸部容易变形）",
            "⚠️ 梦羽开发者 API 目前没有视频生成接口（/api/v1 只提供 generate_image，且会拒绝视频模型），机器人这边无法直接出视频。",
            f"请到官网 {OFFICIAL_SITE_URL} 选择视频模型生成（支持图生/文生视频）。",
            "需要图片创作时，重新发送「梦羽」即可重新选择方向。",
        ]
    )


def format_model_menu(category: str, operation: str) -> str:
    if operation == OPERATION_VIDEO or category == CATEGORY_VIDEO:
        return format_video_notice()
    if operation == OPERATION_EDIT:
        return "\n".join(
            [
                "🖼️ 改图使用 [15] Qwen Image Edit2511版（需要原图可公网访问的 URL）。",
                "回复任意内容继续填写改图要求，或回复「取消」退出。",
            ]
        )
    if category == CATEGORY_ANIME:
        return "\n".join(
            [
                "🎨 二次元/插画系 · 生图选模型",
                "Harem 纯二次元美少女：",
                "  1. MiaoMiao Harem vPred Dogma 1.1（vPred/Dogma 分支，色彩对比更强）",
                " 11. MiaoMiao Harem 1.75 ⭐默认",
                " 12. MiaoMiao Harem 1.6G",
                "RealSkin 真实皮肤质感：",
                "  0. MiaoMiao RealSkin Anima v1.1（新版本）",
                "  6. MiaoMiao RealSkin EPS 1.3",
                "  7. MiaoMiao RealSkin vPred 1.1",
                "综合/画风：",
                "  3. NoobAIXL V1.1（提示词理解强，生态成熟）",
                "  4. illustrious_pencil 融合（铅笔/淡彩手绘）",
                "  5. one_obsession（唯美插画）",
                "  2. MiaoMiao Pixel 像素 1.0（像素风）",
                "  8. Wainsfw illustrious v17 ⭐推荐（NSFW 向；旧版 9=v16、10=v15）",
                "回复模型索引或别名（如 harem / realskin / noob / v17），或「默认」用推荐模型；",
                "回复「返回」重选操作，回复「取消」退出。",
            ]
        )
    return "\n".join(
        [
            "🎨 写实/通用系 · 生图选模型",
            " 13. Moss Image ⭐默认（新模型，写实和通用场景）",
            " 14. Z-Image（中文理解好、写实和海报文字强；不附加推荐质量提示词）",
            "回复 13 / 14 或「默认」；回复「返回」重选操作，回复「取消」退出。",
        ]
    )


def format_model_list() -> str:
    """生成 /梦羽 模型 展示文本（按方向分组，索引与官网同步）。"""
    lines = ["🎨 梦羽 AI Studio 模型列表（当前官网索引 0~17）：", ""]
    groups = [
        (CATEGORY_ANIME, "【二次元/插画系】"),
        (CATEGORY_REALISTIC, "【写实/通用系】"),
        (CATEGORY_VIDEO, "【视频系】"),
    ]
    for category, title in groups:
        lines.append(title)
        for spec in MODEL_SPECS:
            if spec.category != category:
                continue
            tag = " [改图]" if spec.kind == "image_edit" else ""
            note = f" — {spec.note}" if spec.note else ""
            lines.append(f" {spec.index:>2}. {spec.name}{tag}{note}")
            if not spec.is_video:
                lines.append(f"     推荐：{spec.preset_label()}")
        lines.append("")
    lines.append("💡 回复「梦羽」进入向导，按方向与操作选择模型；也可用 --m 索引/别名 临时指定。")
    lines.append("⚠️ 视频模型（16~17）开发者 API 暂不支持，需到官网使用。")
    return "\n".join(lines)

"""梦羽 AI Studio 模型目录与解析辅助。"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ModelSpec:
    """单个梦羽 AI Studio 模型的元数据。"""

    index: int
    name: str
    kind: str  # "image" | "image_edit" | "video"
    note: str = ""
    recommended_steps: int | None = None
    aliases: tuple[str, ...] = ()

    @property
    def is_video(self) -> bool:
        return self.kind == "video"

    @property
    def requires_image_source(self) -> bool:
        return self.kind == "image_edit"


MODEL_SPECS: tuple[ModelSpec, ...] = (
    ModelSpec(
        0,
        "Miaomiao Harem vPred Dogma 1.1",
        "image",
        aliases=("dogma", "harem-dogma"),
    ),
    ModelSpec(
        1,
        "MiaoMiao Pixel 像素 1.0",
        "image",
        aliases=("pixel", "像素"),
    ),
    ModelSpec(
        2,
        "NoobAIXL V1.1",
        "image",
        aliases=("noob", "noobaixl"),
    ),
    ModelSpec(
        3,
        "illustrious_pencil 融合",
        "image",
        aliases=("pencil",),
    ),
    ModelSpec(
        4,
        "[全新模型]one_obsession",
        "image",
        aliases=("obsession", "one_obsession"),
    ),
    ModelSpec(
        5,
        "[全新模型]MiaoMiao RealSkin EPS 1.3",
        "image",
        aliases=("realskin-eps", "eps1.3"),
    ),
    ModelSpec(
        6,
        "[全新模型]MiaoMiao RealSkin vPred 1.1",
        "image",
        aliases=("realskin1.1",),
    ),
    ModelSpec(
        7,
        "[新服开放]MiaoMiao RealSkin vPred 1.0",
        "image",
        aliases=("realskin1.0",),
    ),
    ModelSpec(
        8,
        "[全新模型]Wainsfw illustrious v17",
        "image",
        aliases=("wainsfw17", "v17"),
    ),
    ModelSpec(
        9,
        "[全新模型]Wainsfw illustrious v16",
        "image",
        aliases=("wainsfw16", "v16"),
    ),
    ModelSpec(
        10,
        "[新服开放]Wainsfw illustrious v15",
        "image",
        aliases=("wainsfw15", "v15"),
    ),
    ModelSpec(
        11,
        "[新服开放]MiaoMiao Harem 1.75",
        "image",
        aliases=("harem1.75", "1.75"),
    ),
    ModelSpec(
        12,
        "[新服开放]MiaoMiao Harem 1.6G",
        "image",
        aliases=("harem1.6g", "1.6g"),
    ),
    ModelSpec(
        13,
        "[自然语言文生图]Z-Image(步数请改成8步并取消勾选附加推荐质量提示词)",
        "image",
        note="推荐 8 步",
        recommended_steps=8,
        aliases=("z-image", "zimage", "自然语言"),
    ),
    ModelSpec(
        14,
        "Qwen Image Edit2511版",
        "image_edit",
        note="改图模型，需传入原图 URL",
        aliases=("qwen", "qwen-edit", "edit"),
    ),
    ModelSpec(
        15,
        "[新年贺庆版]视频生成模型 rpwan2.2-14B-fast(5秒视频)",
        "video",
        note="视频模型，暂不支持 API",
    ),
    ModelSpec(
        16,
        "[动态加强-实验性]视频生成模型 rpwan2.2-14B-fast(5秒视频)",
        "video",
        note="视频模型，暂不支持 API",
    ),
    ModelSpec(
        17,
        "[全新模型]视频生成模型 MiniMax H3 Turbo LoRA(5秒视频)",
        "video",
        note="视频模型，暂不支持 API",
    ),
    ModelSpec(
        18,
        "[全新模型]视频生成服务器2 MiniMax H3 Turbo LoRA(5秒视频)",
        "video",
        note="视频模型，暂不支持 API",
    ),
)

MODELS_BY_INDEX: dict[int, ModelSpec] = {
    spec.index: spec for spec in MODEL_SPECS
}
IMAGE_MODEL_MAX_INDEX = 14
QWEN_EDIT_MODEL_INDEX = 14
Z_IMAGE_MODEL_INDEX = 13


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


def format_model_list() -> str:
    """生成 /梦羽 模型 展示文本。"""
    lines = ["🎨 梦羽 AI Studio 可用模型索引："]
    for spec in MODEL_SPECS:
        if spec.is_video:
            continue
        tag = " [改图]" if spec.requires_image_source else ""
        note = f"（{spec.note}）" if spec.note else ""
        lines.append(f"  {spec.index:>2}. {spec.name}{tag}{note}")
    lines.append("")
    lines.append("🎬 视频模型（15~18）文档标注暂不支持 API 调用。")
    lines.append("💡 用法示例：/梦羽 少女 --m 13 --steps 8 ｜ /梦羽改图 换成夜景")
    return "\n".join(lines)

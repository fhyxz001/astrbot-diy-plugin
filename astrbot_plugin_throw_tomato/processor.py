"""番茄贴图处理核心模块。"""

from __future__ import annotations

import random
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageOps, ImageSequence

_RESAMPLING = getattr(Image, "Resampling", Image)
_LANCZOS = _RESAMPLING.LANCZOS
_BICUBIC = _RESAMPLING.BICUBIC
_PALETTE_ADAPTIVE = getattr(getattr(Image, "Palette", Image), "ADAPTIVE", Image.ADAPTIVE)

# 超过该体积且无需透明通道时自动改用 JPEG 编码，降低平台发送失败风险。
_MAX_PNG_BYTES = 4 * 1024 * 1024
_MAX_ANIMATED_FRAMES = 60


@dataclass(frozen=True)
class CompositedImage:
    """贴图处理后的输出数据。"""

    data: bytes
    extension: str
    width: int
    height: int
    tomato_box: tuple[int, int, int, int]


def _prepare_tomato(
    tomato_path: Path,
    base_width: int,
    base_height: int,
    *,
    scale_min: float,
    scale_max: float,
    random_rotate: bool,
    rng: random.Random,
) -> Image.Image:
    """按底图尺寸缩放并可选随机旋转番茄贴图。"""
    with Image.open(tomato_path) as raw:
        tomato = raw.convert("RGBA")

    low = max(0.05, min(0.9, float(scale_min)))
    high = max(low, min(0.95, float(scale_max)))
    scale = rng.uniform(low, high)

    short_side = max(1, min(base_width, base_height))
    target_w = max(16, int(round(short_side * scale)))
    target_h = max(16, int(round(target_w * tomato.height / max(1, tomato.width))))

    tomato = tomato.resize((target_w, target_h), resample=_LANCZOS)

    if random_rotate:
        angle = rng.uniform(-20.0, 20.0)
        tomato = tomato.rotate(angle, expand=True, resample=_BICUBIC)

    # 极端长宽比或小图情况下，确保贴图不超过底图 90% 宽高。
    max_w = max(1, int(base_width * 0.9))
    max_h = max(1, int(base_height * 0.9))
    if tomato.width > max_w or tomato.height > max_h:
        ratio = min(max_w / tomato.width, max_h / tomato.height)
        fit_w = max(1, int(round(tomato.width * ratio)))
        fit_h = max(1, int(round(tomato.height * ratio)))
        tomato = tomato.resize((fit_w, fit_h), resample=_LANCZOS)

    return tomato


def _pick_center_random_position(
    base_width: int,
    base_height: int,
    tomato_width: int,
    tomato_height: int,
    *,
    center_offset_ratio: float,
    rng: random.Random,
) -> tuple[int, int]:
    """在底图中心附近随机生成不越界的番茄左上角坐标。"""
    spread = max(0.0, min(0.45, float(center_offset_ratio)))
    cx = base_width / 2.0
    cy = base_height / 2.0

    tx = cx + rng.uniform(-spread, spread) * base_width
    ty = cy + rng.uniform(-spread, spread) * base_height

    max_x = max(0, base_width - tomato_width)
    max_y = max(0, base_height - tomato_height)

    x = int(round(tx - tomato_width / 2.0))
    y = int(round(ty - tomato_height / 2.0))

    x = max(0, min(max_x, x))
    y = max(0, min(max_y, y))
    return x, y


def _composite_rgba(
    frame_rgba: Image.Image,
    tomato: Image.Image,
    pos: tuple[int, int],
) -> Image.Image:
    overlay = Image.new("RGBA", frame_rgba.size, (0, 0, 0, 0))
    overlay.paste(tomato, pos, tomato)
    return Image.alpha_composite(frame_rgba, overlay)


def _encode_static(composited: Image.Image, *, preserve_alpha: bool) -> tuple[bytes, str]:
    png_buf = BytesIO()
    composited.save(png_buf, format="PNG")
    png_bytes = png_buf.getvalue()
    if preserve_alpha or len(png_bytes) <= _MAX_PNG_BYTES:
        return png_bytes, "png"

    jpg_buf = BytesIO()
    composited.convert("RGB").save(jpg_buf, format="JPEG", quality=92, optimize=True)
    return jpg_buf.getvalue(), "jpg"


def _process_animated(
    base: Image.Image,
    tomato_path: Path,
    *,
    scale_min: float,
    scale_max: float,
    center_offset_ratio: float,
    random_rotate: bool,
    rng: random.Random,
) -> CompositedImage:
    width, height = base.size
    tomato = _prepare_tomato(
        tomato_path,
        width,
        height,
        scale_min=scale_min,
        scale_max=scale_max,
        random_rotate=random_rotate,
        rng=rng,
    )
    x, y = _pick_center_random_position(
        width,
        height,
        tomato.width,
        tomato.height,
        center_offset_ratio=center_offset_ratio,
        rng=rng,
    )

    frames: list[Image.Image] = []
    durations: list[int] = []
    default_duration = int(base.info.get("duration", 100) or 100)
    loop = int(base.info.get("loop", 0) or 0)

    for idx, frame in enumerate(ImageSequence.Iterator(base)):
        if idx >= _MAX_ANIMATED_FRAMES:
            break
        durations.append(int(frame.info.get("duration", default_duration) or default_duration))
        frame_rgba = frame.convert("RGBA")
        if frame_rgba.size != (width, height):
            frame_rgba = frame_rgba.resize((width, height), resample=_LANCZOS)
        composited = _composite_rgba(frame_rgba, tomato, (x, y))
        frames.append(composited.convert("P", palette=_PALETTE_ADAPTIVE))

    if not frames:
        raise ValueError("动图未包含有效帧。")

    out_buf = BytesIO()
    frames[0].save(
        out_buf,
        format="GIF",
        save_all=True,
        append_images=frames[1:],
        duration=durations,
        loop=loop,
        disposal=2,
    )
    return CompositedImage(
        data=out_buf.getvalue(),
        extension="gif",
        width=width,
        height=height,
        tomato_box=(x, y, x + tomato.width, y + tomato.height),
    )


def throw_tomato_on_image(
    image_bytes: bytes,
    tomato_path: Path,
    *,
    scale_min: float = 0.32,
    scale_max: float = 0.48,
    center_offset_ratio: float = 0.18,
    random_rotate: bool = True,
    rng: random.Random | None = None,
) -> CompositedImage:
    """在用户图片中心随机位置贴上番茄图并返回编码后的图片字节。"""
    if not image_bytes:
        raise ValueError("图片数据为空。")
    if not tomato_path.is_file():
        raise FileNotFoundError(f"未找到番茄素材文件：{tomato_path}")

    rand = rng if rng is not None else random.Random()

    with Image.open(BytesIO(image_bytes)) as raw:
        fmt = (raw.format or "").upper()
        if getattr(raw, "is_animated", False) and getattr(raw, "n_frames", 1) > 1 and fmt in {"GIF", "WEBP"}:
            return _process_animated(
                raw,
                tomato_path,
                scale_min=scale_min,
                scale_max=scale_max,
                center_offset_ratio=center_offset_ratio,
                random_rotate=random_rotate,
                rng=rand,
            )

        base = ImageOps.exif_transpose(raw)
        preserve_alpha = base.mode in ("RGBA", "LA") or (
            base.mode == "P" and "transparency" in base.info
        )
        base_rgba = base.convert("RGBA")

    width, height = base_rgba.size
    tomato = _prepare_tomato(
        tomato_path,
        width,
        height,
        scale_min=scale_min,
        scale_max=scale_max,
        random_rotate=random_rotate,
        rng=rand,
    )
    x, y = _pick_center_random_position(
        width,
        height,
        tomato.width,
        tomato.height,
        center_offset_ratio=center_offset_ratio,
        rng=rand,
    )
    composited = _composite_rgba(base_rgba, tomato, (x, y))
    data, ext = _encode_static(composited, preserve_alpha=preserve_alpha)

    return CompositedImage(
        data=data,
        extension=ext,
        width=width,
        height=height,
        tomato_box=(x, y, x + tomato.width, y + tomato.height),
    )

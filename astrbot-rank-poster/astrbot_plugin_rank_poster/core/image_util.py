"""海报图片处理：把多组拼图裁剪成当前页对应的 3 组（30 张封面）。"""

from __future__ import annotations

import io

try:  # Pillow 已在 requirements.txt 中声明；缺失时优雅降级。
    from PIL import Image
except ImportError:  # pragma: no cover - 取决于运行环境
    Image = None  # type: ignore[assignment]

from .layout import GROUP_GAP, GROUP_HEIGHT, GROUPS_PER_PAGE


def group_range(page: int) -> tuple[int, int]:
    """第 page 页对应的组区间，返回 [start, end)（组号从 1 开始计）。"""
    start = (max(1, page) - 1) * GROUPS_PER_PAGE + 1
    return start, start + GROUPS_PER_PAGE


def crop_page(image_bytes: bytes, groups: int, page: int) -> tuple[bytes, bool]:
    """从 groups 组的拼图里裁出第 page 页对应的连续 3 组。

    Returns:
        (图片字节, 是否真的裁剪过)
    """
    if not image_bytes or groups <= 1 or page <= 1:
        return image_bytes, False
    if Image is None:
        return image_bytes, False

    start, end = group_range(page)
    if start > groups:
        return image_bytes, False
    if start <= 1 and end - 1 >= groups:
        # 请求的组全部属于这一页，整图就是答案。
        return image_bytes, False
    end = min(end, groups + 1)

    try:
        source = Image.open(io.BytesIO(image_bytes))
        source.load()
        width, height = source.size
    except Exception:
        return image_bytes, False

    # 已知版式：每组 2560px，组间 12px。若服务端版式变化，按实际高度反推组高。
    expected = groups * GROUP_HEIGHT + (groups - 1) * GROUP_GAP
    if abs(height - expected) <= groups * 4:
        group_height = GROUP_HEIGHT
    else:
        group_height = max(1, (height - (groups - 1) * GROUP_GAP) // groups)

    span = end - start
    top = (start - 1) * (group_height + GROUP_GAP)
    bottom = top + span * group_height + (span - 1) * GROUP_GAP
    if top < 0 or bottom > height:
        return image_bytes, False

    try:
        cropped = source.crop((0, top, width, bottom))
        if cropped.mode != "RGB":
            cropped = cropped.convert("RGB")
        buffer = io.BytesIO()
        cropped.save(buffer, format="JPEG", quality=95)
        return buffer.getvalue(), True
    except Exception:
        return image_bytes, False

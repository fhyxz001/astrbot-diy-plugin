"""海报图片处理：把多组拼图裁剪成当前页对应的 3 组（30 张封面）。"""

from __future__ import annotations

import io

try:  # Pillow 已在 requirements.txt 中声明；缺失时优雅降级。
    from PIL import Image, ImageChops
except ImportError:  # pragma: no cover - 取决于运行环境
    Image = None  # type: ignore[assignment]
    ImageChops = None  # type: ignore[assignment]

from .layout import (
    CANVAS_WIDTH,
    COLS,
    COVERS_PER_GROUP,
    GROUP_GAP,
    GROUP_HEIGHT,
    GROUPS_PER_PAGE,
    LEGACY_WIDTH,
    PAD,
    ROWS,
)

# 新版式按行间空白带定位。JPEG 压缩会让紧贴封面的几行留白带一点噪点，
# 所以只把「几乎全是底色」的行算作空白行，再把被噪点切碎的空白合并回来。
COLOR_TOLERANCE = 10
BLANK_RATIO = 0.03
MIN_BLANK_BAND = 3
MAX_BLANK_BAND = PAD + PAD // 2
MERGE_DISTANCE = MIN_BLANK_BAND


def group_range(page: int) -> tuple[int, int]:
    """第 page 页对应的组区间，返回 [start, end)（组号从 1 开始计）。"""
    start = (max(1, page) - 1) * GROUPS_PER_PAGE + 1
    return start, start + GROUPS_PER_PAGE


def crop_page(
    image_bytes: bytes, groups: int, page: int, count: int | None = None
) -> tuple[bytes, bool]:
    """从 groups 组的拼图里裁出第 page 页对应的连续 3 组。

    Args:
        count: 榜单实际条目数（链接接口的 ``count``）。新版式行高不固定，
            需要它推算总行数；缺省按满组计算。

    Returns:
        (图片字节, 是否真的裁剪过)。无法确定版式时不裁剪，返回原图。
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

    box = _legacy_box(width, height, groups, start, end)
    if box is None:
        box = _padded_box(source, groups, page, count)
    if box is None:
        return image_bytes, False

    try:
        cropped = source.crop(box)
        if cropped.mode != "RGB":
            cropped = cropped.convert("RGB")
        buffer = io.BytesIO()
        cropped.save(buffer, format="JPEG", quality=95)
        return buffer.getvalue(), True
    except Exception:
        return image_bytes, False


def _legacy_box(width: int, height: int, groups: int, start: int, end: int) -> tuple[int, int, int, int] | None:
    """旧版式：每组固定 2560px、组间 12px，直接按位置计算。"""
    expected = groups * GROUP_HEIGHT + (groups - 1) * GROUP_GAP
    if width != LEGACY_WIDTH or abs(height - expected) > groups * 4:
        return None
    span = end - start
    top = (start - 1) * (GROUP_HEIGHT + GROUP_GAP)
    bottom = top + span * GROUP_HEIGHT + (span - 1) * GROUP_GAP
    if top < 0 or bottom > height:
        return None
    return (0, top, width, bottom)


def _padded_box(source, groups: int, page: int, count: int | None) -> tuple[int, int, int, int] | None:
    """新版式：行高不固定，按行间空白带找出本页首行上方与末行下方的留白。

    空白带依次是顶部留白、每一行下方的间隔、底部留白，共「总行数 + 1」条。
    条数对不上说明版式不是预期的那样，交给调用方保持原图。
    """
    width, height = source.size
    if width != CANVAS_WIDTH:
        return None
    items = groups * COVERS_PER_GROUP
    if count is not None:
        items = min(max(0, count), items)
    rows = max(1, -(-items // COLS))
    bands = _blank_bands(source)
    if len(bands) != rows + 1:
        return None

    first = (page - 1) * ROWS * GROUPS_PER_PAGE
    if first >= rows:
        return None
    last = min(first + ROWS * GROUPS_PER_PAGE, rows)
    top = bands[first][0]
    bottom = bands[last][1]
    if bottom <= top or bottom > height:
        return None
    return (0, top, width, bottom)


def _blank_bands(source) -> list[tuple[int, int]]:
    """返回每条横向空白带的 [起始行, 结束行)，按从上到下排序。"""
    if source.mode != "RGB":
        source = source.convert("RGB")
    height = source.size[1]
    background = source.getpixel((0, 0))

    difference = ImageChops.difference(source, Image.new("RGB", source.size, background))
    red, green, blue = difference.split()
    strongest = ImageChops.lighter(ImageChops.lighter(red, green), blue)
    table = [0] * (COLOR_TOLERANCE + 1) + [255] * (255 - COLOR_TOLERANCE)
    mask = strongest.point(table)
    # 缩成单列后，每个值就是该行「非底色像素」的占比（0-255）。
    column = mask.resize((1, height), Image.BOX).tobytes()

    limit = int(round(BLANK_RATIO * 255))
    bands: list[tuple[int, int]] = []
    start: int | None = None
    for y, value in enumerate(column):
        if value <= limit:
            if start is None:
                start = y
            continue
        if start is not None and y - start >= MIN_BLANK_BAND:
            bands.append((start, y))
        start = None
    if start is not None and height - start >= MIN_BLANK_BAND:
        bands.append((start, height))

    merged: list[tuple[int, int]] = []
    for top, bottom in bands:
        if merged and top - merged[-1][1] <= MERGE_DISTANCE and bottom - merged[-1][0] <= MAX_BLANK_BAND:
            merged[-1] = (merged[-1][0], bottom)
        else:
            merged.append((top, bottom))
    return merged

import asyncio
from io import BytesIO

from PIL import Image, ImageOps
from astrbot.api import logger
from astrbot.api.message_components import Image as Picture

from .nga import photo_bytes


def groups(urls, weixin):
    # 微信按 10 条预算，预留主楼和热评。超出的图片从尾部起均摊。
    slots = min(len(urls), 8) if weixin else len(urls)
    for i in range(slots):
        yield range(i * len(urls) // slots, (i + 1) * len(urls) // slots)


def thumbnail(raw, size):
    with Image.open(BytesIO(raw)) as src:
        if src.width * src.height > 40_000_000:
            raise ValueError('Oversized image')
        src.thumbnail(size, Image.Resampling.LANCZOS)
        return ImageOps.exif_transpose(src).convert('RGB')


def join_images(tiles):
    width = max(tile.width for tile in tiles)
    height = sum(tile.height for tile in tiles) + 6 * (len(tiles) - 1)
    canvas = Image.new('RGB', (width, height), 'white')
    y = 0
    for tile in tiles:
        canvas.paste(tile, ((width - tile.width) // 2, y))
        y += tile.height + 6
    out = BytesIO()
    canvas.save(out, 'JPEG', quality=90)
    return out.getvalue()


async def send_photos(event, session, urls):
    weixin = event.get_platform_name() == 'weixin_oc'
    unavailable = set()
    failed = 0
    for batch in groups(urls, weixin):
        tiles = []
        payload = None
        for index in batch:
            try:
                raw = await photo_bytes(session, urls[index], unavailable)
                if raw is None:
                    failed += 1
                    continue
                if len(batch) == 1:
                    payload = raw
                else:
                    size = (1440, max(1, 4800 // len(batch) - 6))
                    tiles.append(await asyncio.to_thread(thumbnail, raw, size))
            except Exception as exc:
                logger.warning('NGA 配图处理失败 index=%s error=%s', index + 1, type(exc).__name__)
                failed += 1
        if not tiles and not payload:
            continue
        try:
            if tiles:
                payload = await asyncio.to_thread(join_images, tiles)
            if weixin:
                await asyncio.sleep(0.5)
            await event.send(event.chain_result([Picture.fromBytes(payload)]))
        except Exception as exc:
            failed += len(tiles) or 1
            logger.warning('NGA 配图发送失败 range=%s-%s error=%s', batch.start + 1, batch.stop, type(exc).__name__)
    return failed

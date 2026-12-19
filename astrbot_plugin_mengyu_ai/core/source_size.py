"""仅探测公网原图的尺寸，不发送梦羽凭据或下载完整大图。"""

import asyncio
import ipaddress
import socket
import struct

import aiohttp
from PIL import Image, ImageFile

from .utils import MAX_DIM, MIN_DIM, is_public_http_url


def _public_socket(addr_info):
    # 校验实际连接地址，避免域名解析到内网；不跟随重定向。
    family, kind, proto, _, address = addr_info
    ip = ipaddress.ip_address(address[0])
    if not ip.is_global or ip.is_multicast:
        raise OSError("非公网地址")
    return socket.socket(family, kind, proto)


def fit_size(width: int, height: int) -> tuple[int, int]:
    if width <= 0 or height <= 0:
        raise ValueError("图片尺寸无效")
    scale = min(MAX_DIM / max(width, height), max(1, MIN_DIM / min(width, height)))
    return max(MIN_DIM, round(width * scale)), max(MIN_DIM, round(height * scale))


async def source_size(url: str) -> tuple[int, int] | None:
    if not is_public_http_url(url):
        return None
    limit = 256 * 1024
    try:
        async with aiohttp.ClientSession(
            connector=aiohttp.TCPConnector(socket_factory=_public_socket),
            timeout=aiohttp.ClientTimeout(total=5), auto_decompress=False,
        ) as session:
            async with session.get(url, allow_redirects=False, headers={
                'Range': f'bytes=0-{limit - 1}', 'Accept-Encoding': 'identity',
            }) as response:
                if response.status not in (200, 206):
                    return None
                parser = ImageFile.Parser()
                async for chunk in response.content.iter_chunked(16384):
                    parser.feed(chunk[:limit])
                    if parser.image:
                        return fit_size(*parser.image.size)
                    limit -= len(chunk)
                    if limit <= 0:
                        break
    except (aiohttp.ClientError, asyncio.TimeoutError, OSError, ValueError,
            Image.DecompressionBombError, SyntaxError, OverflowError,
            ZeroDivisionError, struct.error, EOFError):
        pass
    return None

from io import BytesIO
from pathlib import Path
import unicodedata

from PIL import Image, ImageDraw, ImageFont

FONTS = (
    '/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc',
    '/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc',
    '/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc',
    '/usr/share/fonts/noto/NotoSansCJK-Regular.ttc',
    'C:/Windows/Fonts/msyh.ttc', 'C:/Windows/Fonts/simhei.ttf',
    '/System/Library/Fonts/PingFang.ttc',
)


def font_file(custom):
    for path in (custom, *FONTS):
        if path and Path(path).is_file():
            return path
    raise OSError('Missing CJK font')


def wrap(text, font, max_lines):
    lines = []
    for paragraph in text.expandtabs(2).splitlines():
        line = ''
        for char in paragraph:
            if unicodedata.category(char) == 'Cc':
                continue
            if font.getlength(line + char) > 812:
                lines.append(line)
                line = ''
            if len(lines) >= max_lines:
                lines[-1] = lines[-1][:-2] + '…'
                return lines
            line += char
        if len(lines) >= max_lines:
            lines[-1] = lines[-1][:-2] + '…'
            break
        lines.append(line)
    return lines


def render(topic, tid, custom):
    path = font_file(custom)
    small, regular, large = [ImageFont.truetype(path, size) for size in (24, 32, 44)]
    title = wrap(topic.title, large, 5)
    body = wrap(topic.body or ('配图见下方' if topic.images else '（主楼无文字）'), regular, 140)
    height = 286 + len(title) * 62 + len(body) * 49
    image = Image.new('RGB', (960, height), '#ede5d4')
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((24, 24, 936, height - 24), 26, '#fffbef')
    draw.rounded_rectangle((72, 64, 168, 108), 10, '#553922')
    draw.text((120, 85), 'NGA', font=small, fill='#ffe29e', anchor='mm')
    draw.text((188, 85), '玩家社区   /   主楼', font=small, fill='#885328', anchor='lm')
    draw.text((886, 85), f'#{tid}', font=small, fill='#885328', anchor='rm')
    y = 142
    for line in title:
        draw.text((72, y), line, font=large, fill='#30231a', anchor='lt', stroke_width=1)
        y += 62
    draw.text((72, y + 6), topic.author[:18], font=small, fill='#895834', anchor='lt')
    stats = f'{len(topic.images)} 张配图'
    if topic.replies >= 0:
        stats += f'    /    {topic.replies} 条回复'
    draw.text((886, y + 6), stats, font=small, fill='#895834', anchor='rt')
    draw.line((72, y + 56, 886, y + 56), '#dec9a2', 2)
    y += 88
    for line in body:
        draw.text((72, y), line, font=regular, fill='#403730', anchor='lt')
        y += 49
    out = BytesIO()
    image.save(out, 'PNG')
    return out.getvalue()

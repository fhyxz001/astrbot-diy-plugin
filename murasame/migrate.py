"""丛雨工具箱：在安装 AstrBot 的机器上离线迁移配置，仅依赖 Python 3.9+。"""
import argparse
import json
import os
import tempfile
from datetime import datetime
from pathlib import Path

PLUGIN = 'astrbot_plugin_murasame'
OLD = {
    'nga': 'nga_preview', 'forum': 'forum_poster', 'gpt': 'chatgpt2api_image',
    'mengyu': 'mengyu_ai', 'sharemoe': 'sharemoe_search', 'library': 'mangalib',
    'copy': 'copymanga', 'azusa': 'azusa_plugin', 'pan': 'pansou115',
    'gofile': 'gofile', 'rank': 'rank_poster', 'watch': 'folder_watcher',
    'weather': 'qweather',
}


def read(path):
    if path.is_symlink() or not path.is_file():
        raise ValueError(f'文件缺失或为链接：{path}')
    data = json.loads(path.read_text(encoding='utf-8-sig'))
    if not isinstance(data, dict):
        raise ValueError(f'配置格式错误：{path.name}')
    return data


def compatible(value, kind):
    types = {'string': (str,), 'text': (str,), 'int': (int,), 'float': (int, float),
             'bool': (bool,), 'list': (list,), 'template_list': (list,), 'object': (dict,)}
    return type(value) in types.get(kind, ())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--data', type=Path, default=Path('/AstrBot/data'), help='AstrBot data 目录')
    parser.add_argument('--apply', action='store_true', help='备份并写入，默认只预览')
    parser.add_argument('--only', nargs='+', choices=OLD, help='仅处理指定模块')
    args = parser.parse_args()
    folder = args.data / 'config'
    dest = folder / (PLUGIN + '_config.json')
    schema = read(args.data / 'plugins' / PLUGIN / '_conf_schema.json')
    original = dest.read_bytes() if dest.is_file() and not dest.is_symlink() else None
    if original is None:
        raise ValueError('请先安装丛雨工具箱并保存一次配置，再停用旧插件。')
    current = read(dest)
    changes = 0
    for key in args.only or OLD:
        name = OLD[key]
        names = ['azusa_plugin', 'azusa_pt_agent', 'astrbot_plugin_azusa'] if key == 'azusa' else ['astrbot_plugin_' + name]
        paths = [folder / (n + '_config.json') for n in names]
        found = [p for p in paths if p.is_file()]
        if len(found) != 1:
            print(key, '未找到旧配置' if not found else '存在多份旧配置，跳过')
            continue
        source = read(found[0])
        spec = schema[key]['items']
        group = current.get(key)
        if not isinstance(group, dict):
            raise ValueError(f'{key} 分组缺失，请先在工具箱内保存配置。')
        if group.get('enabled') or any(k != 'enabled' and v != spec.get(k, {}).get('default')
                                      for k, v in group.items()):
            print(key, '已启用或已修改，保留整组配置')
            continue
        updates = {}
        skipped = 0
        for field, value in source.items():
            if field == 'enabled':
                continue
            if field not in spec or not compatible(value, spec[field]['type']):
                skipped += 1
                continue
            if value != group.get(field):
                updates[field] = value
        group.update(updates)
        changes += len(updates)
        print(f'{key}: 导入 {len(updates)} 项，忽略未知或类型不符 {skipped} 项')
    if not changes or not args.apply:
        print(f'共 {changes} 项变更，未写入。' + (' 确认后加 --apply 执行。' if changes else ''))
        return
    payload = (json.dumps(current, ensure_ascii=False, indent=2, allow_nan=False) + '\n').encode()
    if dest.read_bytes() != original or dest.is_symlink():
        raise ValueError('配置已被修改，请重新预览。')
    stamp = datetime.now().strftime('%Y%m%d-%H%M%S-%f')
    backup = dest.with_suffix('.json.' + stamp + '.bak')
    with os.fdopen(os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'wb') as f:
        f.write(original)
    with tempfile.NamedTemporaryFile(dir=folder, delete=False) as f:
        temp = Path(f.name)
        f.write(payload)
        f.flush()
        os.fsync(f.fileno())
    if hasattr(os, 'chown') and os.geteuid() == 0:
        owner = dest.stat()
        os.chown(temp, owner.st_uid, owner.st_gid)
    os.replace(temp, dest)
    print(f'已写入 {changes} 项；备份：{backup}。请重启 AstrBot，刷新设置并手动开启需要的模块。')


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, KeyError, TypeError) as exc:
        if isinstance(exc, json.JSONDecodeError):
            raise SystemExit(f'JSON 格式错误：行 {exc.lineno}，列 {exc.colno}。')
        raise SystemExit(f'迁移中止：{exc}')

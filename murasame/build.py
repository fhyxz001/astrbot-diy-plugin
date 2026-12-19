"""Build one installable plugin without modifying the independent plugin sources."""
import ast
import json
from pathlib import Path
import zipfile

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
PLUGIN = 'astrbot_plugin_murasame'
SOURCES = {
    'nga': ('NGA 帖子', 'nga_preview'),
    'forum': ('论坛推送', 'forum_poster'),
    'gpt': ('绘图 · ChatGPT2API', 'chatgpt2api_image'),
    'mengyu': ('绘图 · 梦羽', 'mengyu_ai'),
    'sharemoe': ('搜图 · ShareMoe', 'sharemoe_search'),
    'library': ('本地漫画库', 'mangalib'),
    'copy': ('拷贝漫画', 'copymanga'),
    'suread': ('Suwayomi 漫画阅读', 'suwayomi_reader'),
    'azusa': ('梓喵 PT', 'azusa_plugin'),
    'pan': ('盘搜与 115', 'pansou115'),
    'gofile': ('GoFile 下载', 'gofile'),
    'rank': ('排行榜', 'astrbot-rank-poster/astrbot_plugin_rank_poster'),
    'watch': ('文件监听', 'folder_watcher'),
    'weather': ('天气提醒', 'qweather'),
}


def constant(tree, name):
    for node in tree.body:
        if isinstance(node, ast.Assign) and ast.unparse(node.targets[0]) == name:
            return ast.literal_eval(node.value)
    raise ValueError(name)


def wrapper(key, method, decorator, folder, tree):
    """Use real class methods so AstrBot sees original argument types and tool docs."""
    name = method.name
    if decorator.startswith('filter.command_group('):
        return f'\n    @{decorator}\n    def {name}(self):\n        {ast.get_docstring(method)!r}\n'
    if decorator.startswith('filter.regex('):
        if key == 'nga':
            parser = ast.parse((folder / 'nga.py').read_text('utf-8'))
            pattern = '(?is)^.*?' + constant(parser, 'LINK').removeprefix('(?i)')
        else:
            pattern = constant(tree, method.decorator_list[0].args[0].id)
        decorator = f'filter.regex({pattern!r})'
    args = method.args
    if args.kwonlyargs or args.posonlyargs or args.kwarg or args.vararg:
        raise ValueError(f'Unsupported handler signature: {key}.{name}')
    params = ', '.join(a.arg for a in args.args[1:])
    call = f'target.{name}({params})'
    generator = any(isinstance(n, ast.Yield) for n in ast.walk(method))
    is_tool = decorator.startswith('filter.llm_tool(')
    missing = 'return'
    if is_tool and not generator:
        missing = "return '此功能未启用或启动失败。'"
    elif generator and decorator.startswith(('filter.command(', 'cp.command(')):
        missing = ("event.stop_event()\n            "
                   f"reason = '启动失败' if {key!r} in self.failed else '未启用'\n            "
                   f"yield event.plain_result(MODULES[{key!r}][0] + reason + '，请检查丛雨工具箱设置。')\n            return")
    guard = ''
    if decorator.startswith('filter.regex('):
        guard += '\n        if command_word(event.get_message_str() or "") in COMMANDS:\n            return'
        if key == 'forum' and name == 'author_subscribe_reply':
            guard += '''
        if (self.contexts.get(self._session(event), 'focus') and
                not (event.get_message_str() or '').strip().lstrip('/!！').startswith('关注作者')):
            return'''
    if not is_tool and decorator.startswith(('filter.command(', 'cp.command(', 'filter.regex(')) and key in {'library', 'copy', 'suread', 'azusa', 'gpt', 'mengyu', 'pan', 'nga', 'sharemoe'}:
        guard += f'\n        self._focus(event, {key!r})'
    body = (f'async for result in {call}:\n            yield result' if generator
            else f'return await {call}')
    return f'''
    @{decorator}
    async def {key}_{name}({ast.unparse(args)}):
        {ast.get_docstring(method) or ''!r}
        target = self.active.get({key!r})
        if target is None:
            {missing}{guard}
        {body}
'''


def adapt(folder, key, text):
    # Remove only the original Star registration and handler decorators. Keep
    # comments, method bodies, relative imports, helper classes and asset paths.
    tree = ast.parse(text)
    plugin, = [c for c in tree.body if isinstance(c, ast.ClassDef)
               and any(ast.unparse(b) == 'Star' for b in c.bases)]
    lines = text.splitlines(keepends=True)
    handlers = []
    def strip(node):
        for i in range(node.lineno - 1, node.end_lineno):
            lines[i] = ''
    for dec in plugin.decorator_list:
        assert ast.unparse(dec).startswith('register(')
        strip(dec)
    lines[plugin.lineno - 1] = f'class {plugin.name}:\n'
    for method in plugin.body:
        if not isinstance(method, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if method.name == '__init__':
            for stmt in method.body:
                if isinstance(stmt, ast.Expr) and ast.unparse(stmt).startswith('super().__init__('):
                    lines[stmt.lineno-1] = '        self.context = context\n        self.config = config\n'
        for dec in method.decorator_list:
            code = ast.unparse(dec)
            if code.startswith(('filter.', 'cp.command(')):
                if not code.startswith('filter.event_message_type('):
                    handlers.append(wrapper(key, method, code, folder, tree))
                strip(dec)
    return plugin.name, ''.join(lines), ''.join(handlers)


def build(dist):
    modules, schema, handlers = {}, {}, []
    schema['linkage'] = {'type': 'object', 'description': '智能联动', 'items': {
        'enabled': {'type': 'bool', 'default': False, 'description': '启用私聊漫画联动'},
        'local_check': {'type': 'bool', 'default': True, 'description': '提示本地相似目录'},
        'copy_first': {'type': 'bool', 'default': False, 'description': '默认优先拷贝漫画（关闭则优先梓喵）'},
        'pan_fallback': {'type': 'bool', 'default': False, 'description': '漫画搜索最后查询盘搜'},
        'pan_transfer': {'type': 'bool', 'default': False, 'description': '允许管理员私聊直接转存盘搜结果',
                         'hint': '需开启私聊漫画联动和盘搜兜底。转存1 使用原编号，只有一个目标目录时直接执行。'},
        'refresh_library': {'type': 'bool', 'default': False, 'description': '拷贝漫画下载后刷新本地漫画库',
                            'hint': '需要拷贝漫画和本地漫画库。重新读取目录，不触发服务端扫描。'},
        'forum_expand': {'type': 'bool', 'default': False, 'description': '按编号展开 NGA 热帖',
                         'hint': '需要论坛推送和 NGA 帖子。在绑定会话发送「展开2」，群聊限管理员。'},
        'image_bridge': {'type': 'bool', 'default': False, 'description': '搜图编号改图与跨引擎微调',
                         'hint': '改图3 描述、梦羽改图2 描述；微调使用上次生成图。图片会发送给所选引擎。'},
        'publish_image': {'type': 'bool', 'default': False, 'description': '允许梦羽通过公开图床中转本地图',
                          'hint': '仅私聊管理员。需图片联动及 ShareMoe 的 RangPic 配置。将生成公开直链，请求有效期 1 小时，实际由图床决定。'},
    }}
    schema['migration'] = {'type': 'object', 'description': '配置迁移', 'items': {
        'import_once': {'type': 'bool', 'default': False, 'description': '导入旧插件配置',
                        'hint': '保存并重载后执行一次。自动备份，跳过已启用或改动过的分组，不开启模块。完成后刷新页面。'}
    }}
    files = {'modules/__init__.py': '', '__init__.py': '',
             'migrate.py': (HERE / 'migrate.py').read_text('utf-8')}
    for key, (label, src) in SOURCES.items():
        folder = ROOT / (src if '/' in src or src == 'azusa_plugin' else 'astrbot_plugin_' + src)
        settings = json.loads((folder / '_conf_schema.json').read_text('utf-8-sig'))
        settings.pop('enabled', None)
        if key == 'rank':
            old_key = settings['open_download_key']['default']
            settings['open_download_key']['default'] = ''
            settings['open_download_key']['hint'] = '使用下载功能时填写服务端配置的密钥。'
        switch = {'type': 'bool', 'description': '启用' + label, 'default': False}
        schema[key] = {'type': 'object', 'description': label,
                       'items': {'enabled': switch, **settings}}
        prefix = f'modules/{key}/'
        files[prefix + '__init__.py'] = ''
        for path in sorted(folder.rglob('*.py')):
            rel = path.relative_to(folder)
            if any(part.startswith('.') or part in {'tests', 'venv', '__pycache__'} for part in rel.parts):
                continue
            text = path.read_text('utf-8-sig')
            if key == 'rank' and old_key:
                text = text.replace(old_key, '')
            if rel.as_posix() == 'main.py':
                cls, text, methods = adapt(folder, key, text)
                modules[key] = (label, cls)
                handlers.append(methods)
            files[prefix + rel.as_posix()] = text
        if key == 'mengyu':
            # Only ship the bundled dictionaries, not runtime caches or user files.
            for name in ('characters.json', 'danbooru.json'):
                rel = 'resources/' + name
                files[prefix + rel] = (folder / rel).read_bytes()
        if (folder / 'LICENSE').exists():
            files[prefix + 'LICENSE'] = (folder / 'LICENSE').read_text('utf-8')
    assert modules.keys() == SOURCES.keys()
    entry = (HERE / 'entry.py.in').read_text('utf-8').replace('__MODULES__', repr(modules))
    source = entry + ''.join(handlers)
    commands = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Call) and ast.unparse(node.func) in ('filter.command', 'filter.command_group'):
            names = {ast.literal_eval(node.args[0])}
            for kw in node.keywords:
                if kw.arg == 'alias':
                    names.update(ast.literal_eval(kw.value))
            if commands.intersection(names):
                raise ValueError(f'Duplicate command: {commands.intersection(names)}')
            commands.update(names)
    files['main.py'] = source.replace('__COMMANDS__', repr(tuple(sorted(commands))))
    files['_conf_schema.json'] = json.dumps(schema, ensure_ascii=False, indent=2)
    for asset in sorted((HERE / 'views' / '设置').iterdir()):
        if asset.is_file() and asset.suffix in {'.html', '.css', '.js', '.svg', '.png', '.webp', '.woff2', '.txt'}:
            files[asset.relative_to(HERE).as_posix()] = asset.read_bytes()
    for name in ('metadata.yaml', 'requirements.txt', 'README.md', 'settings_view.py', 'linkage.py',
                 'contexts.py', 'images.py', 'forum_bridge.py', 'library_bridge.py'):
        files[name] = (HERE / name).read_text('utf-8')
    for path, source in files.items():
        if path.endswith('.py'):
            compile(source, path, 'exec')
    dist.mkdir(exist_ok=True, parents=True)
    output = dist / '丛雨工具箱.zip'
    with zipfile.ZipFile(output, 'w', compression=zipfile.ZIP_DEFLATED) as zf:
        for path, source in files.items():
            zf.writestr(f'{PLUGIN}/{path}', source)
    print(f'{output}: {len(modules)} modules, {len(files)} files, {len(schema)} groups')
    return output


if __name__ == '__main__':
    build(ROOT / 'dist')

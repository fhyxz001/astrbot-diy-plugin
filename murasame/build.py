"""Build one installable plugin from murasame/modules."""
import ast
import json
from pathlib import Path
import zipfile

HERE = Path(__file__).resolve().parent
MODULES_DIR = HERE / 'modules'
PLUGIN = 'astrbot_plugin_murasame'
SOURCES = {
    'nga': 'NGA 帖子',
    'forum': '论坛推送',
    'gpt': '绘图 · ChatGPT2API',
    'sharemoe': '搜图 · ShareMoe',
    'library': '本地漫画库',
    'copy': '拷贝漫画',
    'suread': 'Suwayomi 漫画阅读',
    'azusa': '梓喵 PT',
    'pan': '盘搜与 115',
    'gofile': 'GoFile 下载',
    'rank': '排行榜',
    'watch': '文件监听',
    'weather': '天气提醒',
}
PROMPT_CORE_FILES = (
    'core/__init__.py', 'core/errors.py', 'core/prompt_templates.py',
    'core/llm_converter.py', 'core/tag_validator.py', 'core/tag_processor.py',
    'core/character_manager.py',
)
PROMPT_RESOURCE_FILES = ('resources/characters.json', 'resources/danbooru.json')


def constant(tree, name):
    for node in tree.body:
        if isinstance(node, ast.Assign) and ast.unparse(node.targets[0]) == name:
            return ast.literal_eval(node.value)
    raise ValueError(name)


# Only these LLM tools can create a numbered list, confirmation, draft or
# editable image. Details, weather, prompt-only tools etc. stay observational.
INTERACTIVE_TOOLS = {
    ('azusa', 'lt_search'), ('azusa', 'lt_push_qb'), ('library', 'llm_query_manga'),
    ('gpt', 'llm_generate_image'),
}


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
    interactive = (key, name) in INTERACTIVE_TOOLS if is_tool else (
        key in {'azusa', 'library', 'suread', 'gpt'}
        or (key == 'copy' and name in {'search', 'catalog', 'detail', 'download'})
        or (key == 'pan' and name != 'on_status')
        or (key == 'sharemoe' and name == 'search'))
    if interactive:
        helper = '_interact' if generator else '_tool_result'
        call = f'self.{helper}(event, {key!r}, {call})'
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
        'enabled': {'type': 'bool', 'default': False, 'description': '私聊多源搜漫画',
                    'hint': '发「搜漫画 书名」启用多源搜索与试读。'},
        'search_mode': {'type': 'string', 'default': '快速', 'options': ['快速', '综合', '智能'],
                        'description': '默认搜索策略',
                        'hint': '快速先命中；综合并行查；智能按后缀选源。'},
        'natural_mode': {'type': 'string', 'default': '智能', 'options': ['严格', '智能', '宽松'],
                         'description': '自然语言识别',
                         'hint': '严格需提「漫画」；智能识书名号；宽松兼容省略。'},
        'local_check': {'type': 'bool', 'default': True, 'description': '本地查重',
                        'hint': '搜前先查本地漫画库，避免重复下载。'},
        'local_first': {'type': 'bool', 'default': False, 'description': '本地命中暂停外搜',
                        'hint': '快速/智能命中本地后，回「继续搜索」再外搜。'},
        'copy_first': {'type': 'bool', 'default': False, 'description': '优先搜拷贝漫画',
                       'hint': '开：先搜拷贝；关：先搜梓喵。'},
        'pan_fallback': {'type': 'bool', 'default': False, 'description': '允许盘搜兜底',
                         'hint': '快速/智能最后查；综合与其他源并行。'},
        'pan_transfer': {'type': 'bool', 'default': False, 'description': '允许转存 115',
                         'hint': '仅管理员私聊回「转存1」（需开盘搜兜底）。'},
        'refresh_library': {'type': 'bool', 'default': False, 'description': '下完刷新本地书架',
                            'hint': '拷贝下载完成后自动更新本地目录。'},
        'forum_expand': {'type': 'bool', 'default': False, 'description': 'NGA 列表展开编号',
                         'hint': '收到清单后回「展开2」预览（群聊限管理员）。'},
        'image_bridge': {'type': 'bool', 'default': False, 'description': '图片互通（GPT 创作）',
                         'hint': '开启创作历史、素材收藏、「GPT画」与重试。'},
        'image_cache_mib': {'type': 'int', 'default': 256, 'description': '素材缓存上限（MiB）',
                            'slider': {'min': 1, 'max': 4096, 'step': 1},
                            'hint': '单会话每人限 20 张 / 64 MiB，超额淘汰旧图。'},
        'vision_provider': {'type': 'string', 'default': '', 'description': '视觉模型提供商 ID',
                            'hint': '留空禁用；仅提取描述、配色或风格时调用。'},
        'download_center': {'type': 'bool', 'default': False, 'description': '资源下载中心',
                            'hint': '汇总多源任务，支持进度、取消与重试（仅私聊）。'},
        'download_notify': {'type': 'bool', 'default': False, 'description': '下载与监听联动通知',
                            'hint': '任务完成或匹配文件时私聊提醒。'},
        'manga_updates': {'type': 'bool', 'default': False, 'description': '漫画追更',
                          'hint': '私聊发「追更 书名」定期检测新章节。'},
        'daily_briefing': {'type': 'bool', 'default': False, 'description': '每日综合简报',
                           'hint': '私聊「订阅简报」后定时推送摘要。'},
        'briefing_time': {'type': 'string', 'default': '08:00', 'description': '简报发送时间',
                          'hint': '格式 HH:MM，受免打扰限制。'},
        'quiet_hours': {'type': 'string', 'default': '02:00-07:00', 'description': '免打扰时段',
                        'hint': '格式 HH:MM-HH:MM，留空不启用。'},
        'timezone': {'type': 'string', 'default': 'Asia/Shanghai', 'description': '时区',
                     'hint': '如 Asia/Shanghai。'},
        'notify_polish': {'type': 'bool', 'default': False, 'description': '通知 AI 润色',
                          'hint': '润色 1–2 句开场白，失败回退原文。'},
        'notify_provider': {'type': 'string', 'default': '', 'description': '润色模型提供商 ID',
                            'hint': '留空跟随当前会话模型。'},
    }}
    schema['prompt'] = {'type': 'object', 'description': '提示词工坊', 'items': {
        'enabled': {'type': 'bool', 'default': True, 'description': '启用提示词工坊'},
        'default_strategy': {
            'type': 'string', 'default': 'english_natural',
            'options': ['english_natural', 'danbooru', 'illustration', 'pixel', 'pencil', 'natural_zh', 'moss'],
            'labels': ['英文自然语言（推荐）', '二次元标签', '唯美插画标签', '像素画标签', '铅笔淡彩标签', '中文自然语言', '写实自然语言'],
            'description': '默认风格',
        },
        'enhancement_level': {'type': 'int', 'default': 2, 'description': '创意增强等级',
                              'hint': '0 关闭 · 1 忠实 · 2 智能 · 3 扩写',
                              'slider': {'min': 0, 'max': 3, 'step': 1}},
        'converter_provider': {'type': 'string', 'default': '', 'description': '转换模型提供商 ID',
                               'hint': '留空跟随当前会话模型。'},
        'convert_timeout': {'type': 'int', 'default': 30, 'description': '转换超时（秒）',
                            'slider': {'min': 5, 'max': 180, 'step': 5}},
        'convert_retries': {'type': 'int', 'default': 1, 'description': '失败重试次数',
                            'slider': {'min': 0, 'max': 2, 'step': 1}},
        'convert_cache': {'type': 'bool', 'default': True, 'description': '缓存转换结果'},
        'detect_tags': {'type': 'bool', 'default': True, 'description': '英文标签跳过转换'},
        'use_characters': {'type': 'bool', 'default': True, 'description': '启用内置角色词典'},
        'custom_characters': {'type': 'text', 'default': '', 'description': '自定义角色词典（JSON）',
                              'hint': '留空仅使用内置词典。'},
        'tag_validation': {'type': 'string', 'default': 'standard', 'options': ['standard', 'strict', 'loose'],
                           'labels': ['标准', '严格', '宽松'], 'description': '标签校验模式'},
        'online_tag_check': {'type': 'bool', 'default': False, 'description': '在线校验未知标签',
                             'hint': '会向外部查询未知标签。'},
        'tag_dedup': {'type': 'bool', 'default': True, 'description': '标签去重'},
        'tag_normalize': {'type': 'bool', 'default': True, 'description': '标签统一格式'},
        'tag_conflicts': {'type': 'bool', 'default': True, 'description': '检查冲突标签'},
        'max_tags': {'type': 'int', 'default': 50, 'description': '标签数量上限',
                     'slider': {'min': 5, 'max': 100, 'step': 1}},
        'tag_whitelist': {'type': 'text', 'default': '', 'description': '标签白名单',
                          'hint': '英文逗号分隔，避免被过滤。'},
        'allow_group': {'type': 'bool', 'default': True, 'description': '允许群聊使用'},
        'template_enhancement': {'type': 'text', 'default': '', 'description': '通用补充规则',
                                 'hint': '附加在所有风格的转换提示词后。'},
        'template_english_natural': {'type': 'text', 'default': '', 'description': '英文自然语言补充规则'},
        'template_danbooru': {'type': 'text', 'default': '', 'description': '二次元标签补充规则'},
    }}
    schema['rangpic'] = {'type': 'object', 'description': '公共图床 · RangPic', 'items': {
        'enabled': {'type': 'bool', 'default': False, 'description': '启用公共图床'},
        'base_url': {'type': 'string', 'default': '', 'description': '图床地址',
                     'hint': '完整 http(s) 地址，不与模块配置混用。'},
        'token': {'type': 'string', 'default': '', 'description': '图床令牌（优先）', 'secret': True},
        'username': {'type': 'string', 'default': '', 'description': '图床账号'},
        'password': {'type': 'string', 'default': '', 'description': '图床密码', 'secret': True},
        'proxy_url': {'type': 'string', 'default': '', 'description': '上传代理', 'secret': True},
        'timeout': {'type': 'int', 'default': 30, 'description': '上传超时（秒）',
                    'slider': {'min': 1, 'max': 300, 'step': 1}},
        'expires_hours': {'type': 'int', 'default': 72, 'description': '默认有效期（小时）',
                          'slider': {'min': 0, 'max': 87600, 'step': 1},
                          'hint': '供搜图使用，0 为不过期。'},
    }}
    for key, title in [('sharemoe', '搜图'), ('forum', '论坛推送'), ('rank', '排行榜'), ('gpt', 'GPT 生图')]:
        schema['rangpic']['items'][key] = {
            'type': 'string', 'default': '自动', 'options': ['自动', '公共', '独立'],
            'description': title + '图床',
            'hint': '自动优先模块配置，未设则用公共图床。'}
    schema['mangapilot'] = {'type': 'object', 'description': 'MangaPilot 接口', 'items': {
        'enabled': {'type': 'bool', 'default': False, 'description': '启用 MangaPilot 接口',
                    'hint': '开启后可将本地漫画库与阅读路由至 NAS 中的 MangaPilot。'},
        'base_url': {'type': 'string', 'default': '', 'description': 'MangaPilot 地址',
                     'hint': '完整 http(s) 地址，如 http://192.168.1.10:3000。'},
        'username': {'type': 'string', 'default': '', 'description': '登录用户名',
                     'hint': '可选；无令牌且服务需要登录时填写。'},
        'password': {'type': 'string', 'default': '', 'description': '登录密码', 'secret': True},
        'token': {'type': 'string', 'default': '', 'description': 'Bearer 令牌（优先）', 'secret': True},
        'timeout': {'type': 'int', 'default': 20, 'description': '请求超时（秒）',
                    'slider': {'min': 5, 'max': 120, 'step': 1}},
        'use_for_library': {'type': 'bool', 'default': True, 'description': '漫库走 MangaPilot',
                            'hint': '查询系列与元数据，并在下载完成后触发增量扫描。'},
        'use_for_suread': {'type': 'bool', 'default': True, 'description': '在线阅读走代理',
                           'hint': 'Suwayomi 搜索/章节/图片通过 MangaPilot 代理请求。'},
        'local_reader': {'type': 'bool', 'default': True, 'description': '启用本地漫画阅读',
                         'hint': '阅读器搜索优先匹配 MangaPilot 本地书架并直接按页读取。'},
    }}
    schema['migration'] = {'type': 'object', 'description': '配置迁移', 'items': {
        'import_once': {'type': 'bool', 'default': False, 'description': '导入旧插件配置',
                        'hint': '保存并重载后执行一次。自动备份，跳过已启用或改动过的分组，不开启模块。完成后刷新页面。'}
    }}
    files = {'modules/__init__.py': '', '__init__.py': '',
             'migrate.py': (HERE / 'migrate.py').read_text('utf-8')}
    for key, label in SOURCES.items():
        folder = MODULES_DIR / key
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
        if (folder / 'LICENSE').exists():
            files[prefix + 'LICENSE'] = (folder / 'LICENSE').read_text('utf-8')
    # Bundle built-in prompt optimization engine & dictionaries.
    prompt_src = MODULES_DIR / 'prompt_core'
    files['modules/prompt_core/__init__.py'] = ''
    for rel in PROMPT_CORE_FILES:
        files[f'modules/prompt_core/{rel}'] = (prompt_src / rel).read_text('utf-8-sig')
    for rel in PROMPT_RESOURCE_FILES:
        files[f'modules/prompt_core/{rel}'] = (prompt_src / rel).read_bytes()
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
                 'contexts.py', 'manga_tasks.py', 'diagnostics.py', 'events.py', 'downloads.py',
                 'notifications.py', 'updates.py', 'briefing.py', 'prompt_studio.py',
                 'images.py', 'rangpic.py', 'forum_bridge.py', 'library_bridge.py', 'mangapilot.py'):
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
    build(HERE.parent / 'dist')

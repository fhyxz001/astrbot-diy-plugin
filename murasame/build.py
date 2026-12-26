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
        'enabled': {'type': 'bool', 'default': False, 'description': '私聊自动多源搜漫画',
                    'hint': '私聊发「搜漫画 书名」，可按编号试读，或在阅读与搜索之间切换。'},
        'search_mode': {'type': 'string', 'default': '快速', 'options': ['快速', '综合', '智能'],
                        'description': '默认漫画搜索策略',
                        'hint': '快速：首个命中即返回。综合：并行查询并按来源分组。智能：按书名后的「最新话」「单行本」等选择优先源。可用「搜漫画 综合 书名」临时切换。'},
        'natural_mode': {'type': 'string', 'default': '智能', 'options': ['严格', '智能', '宽松'],
                         'description': '漫画搜索与试读的自然语言识别模式',
                         'hint': '严格：需明确提到漫画。智能：也识别书名号和当前漫画上下文。宽松：兼容「帮我搜 书名」「我要看 书名」。不影响显式指令。'},
        'local_check': {'type': 'bool', 'default': True, 'description': '搜漫画前先看本地有没有',
                        'hint': '先检查本地漫画库里是否已有同名漫画，避免重复下载。'},
        'local_first': {'type': 'bool', 'default': False, 'description': '本地命中时暂停外部搜索',
                        'hint': '需开启本地查重。快速或智能搜索命中相似目录后，回复「继续搜索」才访问外部来源。综合搜索仍查询所有已启用来源。'},
        'copy_first': {'type': 'bool', 'default': False, 'description': '优先搜拷贝漫画',
                       'hint': '打开先搜拷贝（看连载更快）；关闭先搜梓喵（找单行本更全）。'},
        'pan_fallback': {'type': 'bool', 'default': False, 'description': '允许漫画搜索使用盘搜',
                         'hint': '快速与智能搜索最后才查盘搜；综合搜索与其他来源同时查询。'},
        'pan_transfer': {'type': 'bool', 'default': False, 'description': '允许把盘搜结果存进 115',
                         'hint': '仅私聊管理员有效：回复「转存1」就能保存（需同时开启上面那项）。'},
        'refresh_library': {'type': 'bool', 'default': False, 'description': '拷贝下载完后刷新本地书架',
                            'hint': '下完自动更新本地漫画目录，方便接着查重或阅读。'},
        'forum_expand': {'type': 'bool', 'default': False, 'description': '支持回复「展开编号」看 NGA 热帖',
                         'hint': '收到 NGA 推送列表后，回复「展开2」直接预览第 2 帖详情（群里限管理员）。'},
        'image_bridge': {'type': 'bool', 'default': False, 'description': '图片互通：GPT 创作中心',
                         'hint': '开启 GPT 创作历史、收藏搜图素材、提示词直连「GPT画」与失败重试。'},
        'image_cache_mib': {'type': 'int', 'default': 256, 'description': '搜图与素材全局缓存上限（MiB）',
                            'slider': {'min': 1, 'max': 4096, 'step': 1},
                            'hint': '每位发言人在每个会话最多 20 张、64 MiB。容量不足会淘汰旧图。'},
        'vision_provider': {'type': 'string', 'default': '', 'description': '素材理解：视觉模型提供商 ID',
                            'hint': '留空禁用。仅在明确提取描述、配色或风格时，将缩略图发送给指定的 AstrBot 视觉模型。'},
        'download_center': {'type': 'bool', 'default': False, 'description': '启用资源下载中心',
                            'hint': '统一汇总拷贝漫画、梓喵、115、GoFile、排行榜下载任务，支持 /下载任务、下载进度N、取消任务N、重试任务N 与去重提醒（仅私聊）。'},
        'download_notify': {'type': 'bool', 'default': False, 'description': '下载完成与文件监听联动通知',
                            'hint': '开启后任务完成/失败或文件监听匹配到下载任务时主动私聊提醒（受免打扰时段限制）。'},
        'manga_updates': {'type': 'bool', 'default': False, 'description': '启用漫画追更',
                          'hint': '私聊发「追更 书名」「追更列表」「检查更新」，通过拷贝漫画检测新章节并支持主动提醒。'},
        'daily_briefing': {'type': 'bool', 'default': False, 'description': '启用每日综合简报',
                           'hint': '仅私聊手动发送「订阅简报」后按时推送天气、漫画、下载、论坛与文件变化摘要，绝不自动发送到群聊。'},
        'briefing_time': {'type': 'string', 'default': '08:00', 'description': '每日简报发送时间（HH:MM）',
                          'hint': '例如 08:00，受免打扰时段约束。'},
        'quiet_hours': {'type': 'string', 'default': '02:00-07:00', 'description': '主动通知免打扰时段',
                        'hint': '格式 HH:MM-HH:MM，留空不启用免打扰。'},
        'timezone': {'type': 'string', 'default': 'Asia/Shanghai', 'description': '简报与免打扰时区',
                     'hint': '如 Asia/Shanghai。'},
        'notify_polish': {'type': 'bool', 'default': False, 'description': '主动通知启用 AI 开场润色',
                          'hint': '调用 AstrBot 当前或指定模型润色 1–2 句开场白，失败自动回退原文。'},
        'notify_provider': {'type': 'string', 'default': '', 'description': '通知润色模型提供商 ID',
                            'hint': '留空跟随会话当前模型。'},
    }}
    schema['prompt'] = {'type': 'object', 'description': '提示词工坊', 'items': {
        'enabled': {'type': 'bool', 'default': True, 'description': '启用提示词生成与优化'},
        'default_strategy': {
            'type': 'string', 'default': 'english_natural',
            'options': ['english_natural', 'danbooru', 'illustration', 'pixel', 'pencil', 'natural_zh', 'moss'],
            'labels': ['英文自然语言（推荐 GPT）', '二次元标签（Danbooru）', '唯美插画标签', '像素画标签', '铅笔淡彩标签', '中文自然语言', '写实自然语言'],
            'description': '默认提示词风格',
        },
        'enhancement_level': {'type': 'int', 'default': 2, 'description': '创意增强等级（0 关闭 / 1 忠实 / 2 智能 / 3 扩写）',
                              'slider': {'min': 0, 'max': 3, 'step': 1}},
        'converter_provider': {'type': 'string', 'default': '', 'description': '提示词转换模型提供商 ID',
                               'hint': '留空跟随当前会话的聊天模型。'},
        'convert_timeout': {'type': 'int', 'default': 30, 'description': '转换超时（秒）',
                            'slider': {'min': 5, 'max': 180, 'step': 5}},
        'convert_retries': {'type': 'int', 'default': 1, 'description': '失败重试次数',
                            'slider': {'min': 0, 'max': 2, 'step': 1}},
        'convert_cache': {'type': 'bool', 'default': True, 'description': '缓存近期转换结果'},
        'detect_tags': {'type': 'bool', 'default': True, 'description': '已写好英文标签时跳过转换'},
        'use_characters': {'type': 'bool', 'default': True, 'description': '启用内置角色词典'},
        'custom_characters': {'type': 'text', 'default': '', 'description': '自定义角色词典（JSON）',
                              'hint': '留空仅使用内置词典。'},
        'tag_validation': {'type': 'string', 'default': 'standard', 'options': ['standard', 'strict', 'loose'],
                           'labels': ['标准', '严格', '宽松'], 'description': '标签词典校验模式'},
        'online_tag_check': {'type': 'bool', 'default': False, 'description': '在线校验未知标签'},
        'tag_dedup': {'type': 'bool', 'default': True, 'description': '标签去重'},
        'tag_normalize': {'type': 'bool', 'default': True, 'description': '标签统一格式'},
        'tag_conflicts': {'type': 'bool', 'default': True, 'description': '检查明显冲突标签'},
        'max_tags': {'type': 'int', 'default': 50, 'description': '标签数量上限',
                     'slider': {'min': 5, 'max': 100, 'step': 1}},
        'tag_whitelist': {'type': 'text', 'default': '', 'description': '标签自定义白名单（逗号分隔）'},
        'allow_group': {'type': 'bool', 'default': True, 'description': '允许在群聊中使用'},
        'template_enhancement': {'type': 'text', 'default': '', 'description': '通用补充提示词规则'},
        'template_english_natural': {'type': 'text', 'default': '', 'description': '英文自然语言补充规则'},
        'template_danbooru': {'type': 'text', 'default': '', 'description': '二次元标签补充规则'},
    }}
    schema['rangpic'] = {'type': 'object', 'description': '公共图床 · RangPic', 'items': {
        'enabled': {'type': 'bool', 'default': False, 'description': '启用公共图床'},
        'base_url': {'type': 'string', 'default': '', 'description': 'RangPic 图床地址',
                     'hint': '填写完整 http(s) 地址。凭据和地址整组使用，不与模块独立配置混用。'},
        'token': {'type': 'string', 'default': '', 'description': '图床令牌（优先）', 'secret': True},
        'username': {'type': 'string', 'default': '', 'description': '图床账号'},
        'password': {'type': 'string', 'default': '', 'description': '图床密码', 'secret': True},
        'proxy_url': {'type': 'string', 'default': '', 'description': '上传代理（HTTP / SOCKS5）', 'secret': True},
        'timeout': {'type': 'int', 'default': 30, 'description': '上传超时（秒）',
                    'slider': {'min': 1, 'max': 300, 'step': 1}},
        'expires_hours': {'type': 'int', 'default': 72, 'description': '默认有效期（小时）',
                          'slider': {'min': 0, 'max': 87600, 'step': 1},
                          'hint': '搜图使用此值，0 为不过期。论坛和排行榜沿用各自配置。'},
    }}
    for key, title in [('sharemoe', '搜图'), ('forum', '论坛推送'), ('rank', '排行榜')]:
        schema['rangpic']['items'][key] = {
            'type': 'string', 'default': '自动', 'options': ['自动', '公共', '独立'],
            'description': title + '图床选择',
            'hint': '自动优先使用模块已有配置，未设置时使用公共图床。'}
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
        if (folder / 'LICENSE').exists():
            files[prefix + 'LICENSE'] = (folder / 'LICENSE').read_text('utf-8')
    # Bundle only the prompt optimization engine & dictionaries, without Mengyu drawing code.
    prompt_src = ROOT / 'astrbot_plugin_mengyu_ai'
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
                 'images.py', 'rangpic.py', 'forum_bridge.py', 'library_bridge.py'):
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

"""Local capability checks. Never contact endpoints or expose config values."""
import re
from urllib.parse import urlsplit


def http_configured(value):
    try:
        url = urlsplit(str(value or '').strip())
        _ = url.port  # also reject malformed ports
        return url.scheme in ('http', 'https') and bool(url.hostname) and url.username is None
    except ValueError:
        return False


def library_configured(library):
    from .modules.library.main import normalize_base_url
    return bool(normalize_base_url(getattr(library, 'config', {}).get('baseurl')))


def diagnostics(bot, event=None):
    active = bot.active
    opts = bot.settings.get('linkage') or {}
    notes = []

    def config(key):
        return getattr(active.get(key), 'config', None) or bot.settings.get(key) or {}

    def check(label, *missing):
        problems = [message for message in missing if message]
        notes.append(f'⚠️ {label}：' + '、'.join(problems) if problems else f'✅ {label}：配置满足')

    library = active.get('library')
    local = ('未启用本地漫画库' if not library else
             '' if library_configured(library) else '缺有效的本地库地址')
    pan = config('pan')
    if opts.get('enabled'):
        sources = bot.manga_router.sources()
        problems = []
        if not sources:
            problems.append('未启用拷贝、梓喵或盘搜兜底')
        elif len(sources) == 1:
            problems.append('仅一个来源，无法换源')
        if 'azusa' in sources and not getattr(active['azusa'], 'client', None):
            problems.append('梓喵未授权')
        if opts.get('pan_fallback'):
            if 'pan' not in active:
                problems.append('未启用盘搜')
            elif not http_configured(pan.get('pansou_url')):
                problems.append('盘搜服务地址无效')
        check('多源漫画搜索', *problems)
        if opts.get('local_check', True):
            check('本地漫画查重', local)
        if opts.get('local_first'):
            check('本地优先（快速、智能）', local, not opts.get('local_check', True) and '未开启本地查重')
    if 'suread' in active:
        read = config('suread')
        check('在线试读', not http_configured(read.get('server_url')) and '缺有效的服务地址',
              read.get('auth_mode') in ('basic', 'jwt') and not read.get('username') and '缺认证用户名')
    if opts.get('refresh_library'):
        check('下载后刷新书架', 'copy' not in active and '未启用拷贝漫画', local)
    if opts.get('pan_transfer'):
        cookie = str(pan.get('cookie_115') or '')
        dirs = pan.get('target_dirs') or pan.get('target_dir') or []
        if isinstance(dirs, str):
            dirs = [dirs]
        check('115 转存', not (opts.get('enabled') and opts.get('pan_fallback')) and '未开启漫画搜索及盘搜兜底',
              'pan' not in active and '未启用盘搜', not http_configured(pan.get('pansou_url')) and '盘搜地址无效',
              not all(re.search(rf'(?:^|;\s*){name}=[^;\s]+', cookie) for name in ('UID', 'CID', 'SEID')) and '缺完整的 115 凭据',
              not any(str(d).strip() for d in dirs) and '未指定目标目录，将使用默认目录')
    if opts.get('image_bridge'):
        def editor(key, name):
            if key not in active:
                return '未启用' + name
            client = getattr(active[key], 'client', None)
            return '' if getattr(client, 'configured', False) else name + '配置不完整'

        gpt = editor('gpt', 'GPT')
        mengyu = editor('mengyu', '梦羽')
        share = active.get('sharemoe')
        settings = share._settings() if share else None
        search = ('未启用搜图' if not share else '' if settings.configured else '搜图未配置令牌')
        check('搜图 → GPT 改图', search, gpt)
        check('搜图 → 梦羽改图', search, mengyu)
        check('GPT ↔ 梦羽微调', gpt, mengyu)
        check('梦羽提示词 → GPT 生成', mengyu, gpt)
        if opts.get('publish_image'):
            check('临时图床中转', mengyu, not share and '未启用搜图',
                  settings and not settings.rangpic_configured and '未配置 RangPic')
        else:
            notes.append('临时图床中转：未开启（梦羽改图需公网链接）')
    if opts.get('forum_expand') or 'forum' in active:
        forum = active.get('forum')
        bound = getattr(getattr(forum, 'state', None), 'bound_umos', ())
        binding = ('未启用论坛推送' if not forum else
                   '当前会话未绑定' if event and event.unified_msg_origin not in bound else '')
        if opts.get('forum_expand'):
            cookie = str(config('nga').get('cookie') or '').strip()
            check('NGA 帖子展开', binding, 'nga' not in active and '未启用 NGA 帖子',
                  'nga' in active and ('=' not in cookie or len(cookie.splitlines()) != 1) and '缺有效的 NGA 配置')
        if forum:
            check('作者订阅', binding, not config('forum').get('author_subscribe_enabled', True) and '订阅已关闭')
    if notes:
        notes.append('以上仅核对模块和配置，未联网探测服务。')
        if event:
            recent = bot.contexts.get(bot._session(event), 'source_status')
            if recent:
                notes.append('本会话近 5 分钟最近一次联动请求：' + recent)
    return notes

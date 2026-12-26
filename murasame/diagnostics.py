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
    if bot.rangpic.config.get('enabled'):
        check('公共 RangPic', not bot.rangpic.configured() and '请检查图床地址、认证及代理')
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
        check('创作历史', (mengyu and gpt) and '至少配置一个绘图引擎')
        check('双引擎对比与失败接力', mengyu, gpt)
        check('搜图素材库', search)
        if opts.get('vision_provider'):
            check('素材视觉理解', search, not callable(getattr(bot.context, 'llm_generate', None)) and '当前宿主不支持')
        else:
            notes.append('素材视觉理解：未指定视觉模型，不发送缩略图')
        if opts.get('publish_image'):
            if bot.rangpic.shared('mengyu'):
                check('临时图床中转', mengyu, not bot.rangpic.configured() and '未配置公共 RangPic')
            else:
                from .modules.sharemoe.main import Settings
                local_host = Settings.from_config(config('sharemoe'))
                check('临时图床中转', mengyu, not share and '未启用搜图',
                      not local_host.rangpic_configured and '未配置独立 RangPic')
        else:
            notes.append('临时图床中转：未开启（梦羽改图需公网链接）')
    if opts.get('forum_expand') or 'forum' in active:
        forum = active.get('forum')
        bound = getattr(getattr(forum, 'state', None), 'bound_umos', ())
        binding = ('未启用论坛推送' if not forum else
                   '当前会话未绑定' if event and event.unified_msg_origin not in bound else '')
        if opts.get('forum_expand'):
            cookie = str(config('nga').get('cookie') or '').strip()
            check('NGA 帖子展开与总结', binding, 'nga' not in active and '未启用 NGA 帖子',
                  'nga' in active and ('=' not in cookie or len(cookie.splitlines()) != 1) and '缺有效的 NGA 配置')
        if forum:
            check('作者订阅', binding, not config('forum').get('author_subscribe_enabled', True) and '订阅已关闭')
    if opts.get('download_center'):
        dl_sources = [k for k in ('copy', 'azusa', 'pan', 'gofile', 'rank') if k in active]
        check('资源下载中心', not dl_sources and '未启用任何下载模块')
        if opts.get('download_notify'):
            check('文件监听联动', 'watch' not in active and '未启用文件监听（仅通过下载器事件通知）')
        if event and event.is_private_chat():
            act, done, failed, _ = bot.downloads.summary_for_owner(bot._session(event))
            notes.append(f'📥 下载中心：进行中 {act} / 近 24h 完成 {done} / 失败 {failed}')
    if opts.get('manga_updates'):
        check('漫画追更', 'copy' not in active and '未启用拷贝漫画')
    if opts.get('daily_briefing'):
        check('每日综合简报', not any(k in active for k in ('weather', 'library', 'forum', 'watch'))
              and not opts.get('download_center') and not opts.get('manga_updates') and '无可用信息源')
    if opts.get('notify_polish'):
        check('通知 AI 润色', not callable(getattr(bot.context, 'llm_generate', None)) and '当前宿主不支持')
    if notes:
        notes.append('以上仅核对模块和配置，未联网探测服务。')
        if event:
            recent = bot.contexts.get(bot._session(event), 'source_status')
            if recent:
                notes.append('本会话近 5 分钟最近一次联动请求：' + recent)
    return notes

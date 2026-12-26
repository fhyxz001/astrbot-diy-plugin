"""Shared RangPic profile. Credentials and endpoint are always selected together."""
import asyncio
import http.cookiejar
import urllib.request
from dataclasses import replace
from io import BytesIO
from urllib.parse import urlsplit
from uuid import uuid4


class RangPic:
    def __init__(self, bot):
        self.bot = bot

    @property
    def config(self):
        return self.bot.settings.get('rangpic') or {}

    def shared(self, key):
        cfg = self.config
        if not cfg.get('enabled'):
            return False
        mode = cfg.get(key, '自动')
        if mode != '自动':
            return mode == '公共'
        local = self.bot.settings.get(key) or {}
        if key == 'mengyu':
            # Preserve an existing ShareMoe relay unless explicitly overridden.
            return 'sharemoe' not in self.bot.active or self.shared('sharemoe')
        if key == 'rank':
            from .modules.rank.core.config import PluginSettings
            defaults = PluginSettings()
            return not any(local.get(k) and local[k] != getattr(defaults, k) for k in
                           ('image_host_url', 'image_host_username', 'image_host_password'))
        prefix = 'rangpic_' if key == 'sharemoe' else 'image_host_'
        return not any(str(local.get(prefix + k) or '').strip() for k in
                       ('base_url', 'token', 'username', 'password'))

    def bind(self, key, instance):
        if key in ('rank', 'forum', 'sharemoe') and self.shared(key):
            instance._shared_host = self

    def _profile(self):
        from .modules.sharemoe.main import Settings
        cfg = self.config
        base = str(cfg.get('base_url') or '').strip().rstrip('/')
        try:
            url = urlsplit(base)
            valid = (url.scheme in ('http', 'https') and url.hostname and url.username is None
                     and not url.query and not url.fragment and url.port != 0)
        except ValueError:
            valid = False
        return Settings(rangpic_base_url=base if valid else '',
                        rangpic_token=str(cfg.get('token') or '').strip(),
                        rangpic_username=str(cfg.get('username') or '').strip(),
                        rangpic_password=str(cfg.get('password') or ''),
                        proxy_url=str(cfg.get('proxy_url') or '').strip(),
                        rangpic_use_proxy=bool(cfg.get('proxy_url')))

    def _validated(self):
        profile = self._profile()
        if not self.config.get('enabled') or not profile.rangpic_configured:
            raise ValueError('请检查公共 RangPic 配置。')
        try:
            return profile, profile.proxy_config()
        except Exception:
            # The proxy parser includes the original input in some errors.
            raise ValueError('请检查公共 RangPic 代理。') from None

    def configured(self):
        try:
            self._validated()
            return True
        except ValueError:
            return False

    def share_settings(self, settings):
        # Do not change the proxy used for ShareMoe searches and downloads.
        p = self._profile()
        return replace(settings, rangpic_base_url=p.rangpic_base_url, rangpic_token=p.rangpic_token,
                       rangpic_username=p.rangpic_username, rangpic_password=p.rangpic_password,
                       rangpic_use_proxy=p.rangpic_use_proxy)

    def forum_settings(self, settings):
        p = self._profile()
        return replace(settings, image_host_base_url=p.rangpic_base_url, image_host_token=p.rangpic_token,
                       image_host_username=p.rangpic_username, image_host_password=p.rangpic_password)

    @property
    def timeout(self):
        return max(1, min(300, int(self.config.get('timeout', 30))))

    def client(self):
        from .modules.sharemoe.main import RangPicClient
        profile, proxy = self._validated()
        return RangPicClient(profile, timeout=self.timeout, proxy=proxy,
                             expires_hours=max(0, min(87600, int(self.config.get('expires_hours', 72)))))

    def forum_client(self, settings):
        # Keep forum-specific retry/backoff, privacy and retention semantics.
        from .modules.forum.main import ImageHostClient
        from .modules.sharemoe.main import build_opener
        _, proxy = self._validated()
        opener = build_opener(proxy, urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        return ImageHostClient(settings, timeout=self.timeout, opener=opener)

    async def poster(self, data, filename, hours):
        from .modules.rank.core.image_host import ImageHostError, UploadResult
        try:
            link = await asyncio.to_thread(self.client().upload_bytes, data, filename, expires_hours=hours)
            return UploadResult(url=link, provider='rangpic')
        except Exception as exc:
            raise ImageHostError('公共 RangPic 上传失败，请检查配置或服务状态。') from exc

    async def relay(self, event, data):
        from PIL import Image
        from .modules.sharemoe.main import RangPicClient
        source = self.bot.active.get('sharemoe')
        settings = source._settings() if source else None
        if source and not source._allowed(settings, event):
            return ''
        if self.shared('mengyu'):
            client = self.client()
        elif source:
            # Independent relay uses the *original* local profile, not a
            # public profile that may have been selected for searches only.
            if self.shared('sharemoe'):
                from .modules.sharemoe.main import Settings
                settings = Settings.from_config(source.config)
            if not settings.rangpic_configured:
                return ''
            client = RangPicClient(settings, proxy=settings.proxy_config())
        else:
            return ''
        with Image.open(BytesIO(data)) as image:
            ext = {'PNG': 'png', 'JPEG': 'jpg', 'WEBP': 'webp'}.get(image.format)
        if not ext or not self.bot.contexts.is_current():
            return ''
        return await asyncio.to_thread(client.upload_bytes, data, f'{uuid4().hex}.{ext}', expires_hours=1)

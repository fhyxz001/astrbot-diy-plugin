"""AstrBot dashboard bridge for the toolbox. Never return stored credentials."""
import asyncio
import copy
import hashlib
import hmac
import json
import math
import secrets
from pathlib import Path

from .migrate import PLUGIN, compatible


def protected(key, spec):
    return bool(spec.get('secret') or key.endswith('_key') or key.startswith('cookie')
                or key.endswith(('password', 'token')) or key in ('proxy', 'proxy_url'))


def validate(value, spec):
    kind = spec['type']
    if not compatible(value, kind):
        raise ValueError
    if spec.get('options') and value not in spec['options']:
        raise ValueError
    if kind in ('string', 'text') and (len(value) > 65536 or '\x00' in value):
        raise ValueError
    if kind in ('float', 'int'):
        slider = spec.get('slider', {})
        if abs(value) > 2**53 - 1 or not math.isfinite(value):
            raise ValueError
        if not slider.get('min', -math.inf) <= value <= slider.get('max', math.inf):
            raise ValueError
    if kind == 'list' and (len(value) > 4096 or not all(type(i) is str and len(i) <= 8192 for i in value)):
        raise ValueError
    if kind == 'template_list':
        if len(value) > 256:
            raise ValueError
        for item in value:
            if not isinstance(item, dict):
                raise ValueError
            name = item.get('__template_key') or item.get('template')
            fields = spec['templates'][name]['items']
            for key, val in item.items():
                if key not in ('template', '__template_key'):
                    validate(val, fields[key])


class SettingsView:
    def __init__(self, config):
        self.config = config
        self.lock = asyncio.Lock()
        self.key = secrets.token_bytes(32)
        self.closed = False

    def mount(self, context):
        context.register_web_api(f'/{PLUGIN}/settings', self.get, ['GET'], '丛雨工具箱设置')
        context.register_web_api(f'/{PLUGIN}/settings/save', self.post, ['POST'], '保存丛雨工具箱设置')

    def unmount(self, context):
        self.closed = True
        routes = getattr(context, 'registered_web_apis', None)
        if isinstance(routes, list):
            routes[:] = [row for row in routes if getattr(row[1], '__self__', None) is not self]

    def revision(self):
        raw = json.dumps(dict(self.config), sort_keys=True, ensure_ascii=False).encode()
        return hmac.new(self.key, raw, hashlib.sha256).hexdigest()

    def snapshot(self):
        schema = copy.deepcopy(self.config.schema)
        values, configured = {}, {}
        for module, section in schema.items():
            group = self.config.get(module, {})
            values[module], configured[module] = {}, []
            for key, spec in section['items'].items():
                value = group.get(key, spec.get('default'))
                if protected(key, spec):
                    spec['secret'] = True
                    spec.pop('default', None)
                    spec.pop('hint', None)
                    if value:
                        configured[module].append(key)
                    value = None
                values[module][key] = copy.deepcopy(value)
        return {'values': values, 'configured': configured, 'schema': schema,
                'revision': self.revision(), 'version': '2.0.0'}

    async def get(self):
        from astrbot.api.web import request
        if self.closed or not request.username or request.username.startswith('api_key:'):
            return {'status': 'error', 'message': '请重新打开管理面板'}
        async with self.lock:
            return {'status': 'ok', 'data': self.snapshot()}

    async def post(self):
        from astrbot.api.web import request
        if (self.closed or not request.username or request.username.startswith('api_key:')
                or (request.content_type or '').split(';')[0].strip().lower() != 'application/json'):
            return {'status': 'error', 'message': '请求无效'}
        body = await request.json()
        async with self.lock:
            return await self.apply(body)

    async def apply(self, body):
        stale = {'status': 'error', 'message': '配置已变动，请刷新页面'}
        if self.closed or not isinstance(body, dict) or body.get('revision') != self.revision():
            return stale
        before = copy.deepcopy(dict(self.config))
        try:
            patch = body['patch']
            if not isinstance(patch, dict) or not patch or len(json.dumps(patch)) > 1024*1024:
                raise ValueError
            updated = {}
            for module, edits in patch.items():
                fields = self.config.schema[module]['items']
                if not isinstance(edits, dict):
                    raise ValueError
                # A pre-upgrade config may not have the new RangPic section yet.
                group = copy.deepcopy(before.get(module, {}))
                for field, value in edits.items():
                    spec = fields[field]
                    validate(value, spec)
                    if protected(field, spec) and ('\n' in value or '\r' in value):
                        raise ValueError
                    group[field] = value
                updated[module] = group
        except (ValueError, KeyError, TypeError, OverflowError):
            return {'status': 'error', 'message': '字段或数值不符合要求'}
        try:
            path = Path(self.config.config_path)
            disk = await asyncio.to_thread(path.read_text, encoding='utf-8-sig')
            if self.closed or json.loads(disk) != before or dict(self.config) != before:
                return stale
            if not await self.config.save_config_async(updated):
                return stale
        except (OSError, TypeError, ValueError):
            for key, group in updated.items():
                if self.config.get(key) == group:
                    self.config[key] = before[key]
            return {'status': 'error', 'message': '写入失败，请检查文件权限'}
        return {'status': 'ok', 'data': self.snapshot()}

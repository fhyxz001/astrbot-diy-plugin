"""Offline contract check for the dashboard view in the built ZIP."""
import asyncio
import json
import sys
import tempfile
from pathlib import Path
from zipfile import ZipFile


class FixtureConfig(dict):
    async def save_config_async(self, updates):
        self.update(updates)
        self.config_path.write_text(json.dumps(self), encoding='utf-8')
        return True


async def check(folder):
    archive = Path(__file__).resolve().parents[1] / 'dist' / '丛雨工具箱.zip'
    prefix = 'astrbot_plugin_murasame/'
    sys.path.insert(0, str(archive))
    from astrbot_plugin_murasame.settings_view import SettingsView

    config = FixtureConfig()
    config.config_path = folder / 'demo.json'
    with ZipFile(archive) as zf:
        config.schema = json.loads(zf.read(prefix + '_conf_schema.json'))
        for name in ['index.html', 'app.js', 'style.css', 'murasame.webp', 'crest.svg', 'brush.woff2']:
            assert zf.getinfo(prefix + 'views/设置/' + name).file_size > 0
    for key, section in config.schema.items():
        config[key] = {k: field['default'] for k, field in section['items'].items()}
    marker = 'test-private-value'
    for group, field in [('nga', 'cookie'), ('weather', 'amap_key'), ('azusa', 'qb_password'),
                         ('rank', 'open_download_key'), ('pan', 'cookie_115'), ('gofile', 'proxy'),
                         ('rangpic', 'token'), ('rangpic', 'password'), ('rangpic', 'proxy_url')]:
        config[group][field] = marker
    await config.save_config_async({})
    view = SettingsView(config)
    snap = view.snapshot()
    assert 'mengyu' not in config.schema
    assert 'prompt' in config.schema and config.schema['prompt']['items']['enabled']['default'] is True
    assert 'publish_image' not in config.schema['linkage']['items']
    assert 'mengyu' not in config.schema['rangpic']['items']
    assert snap['version'] == '2.0.0'
    assert snap['values']['linkage']['search_mode'] == '快速'
    assert snap['values']['linkage']['natural_mode'] == '智能'
    switches = ('refresh_library','forum_expand','image_bridge','pan_transfer','local_first',
                'download_center','download_notify','manga_updates','daily_briefing','notify_polish')
    assert all(snap['values']['linkage'][key] is False for key in switches)
    assert snap['values']['linkage']['briefing_time'] == '08:00'
    assert snap['values']['linkage']['quiet_hours'] == '02:00-07:00'
    assert not snap['values']['rangpic']['enabled']
    assert snap['values']['linkage']['image_cache_mib'] == 256 and not snap['values']['linkage']['vision_provider']
    assert marker not in json.dumps(snap)
    rev = snap['revision']
    for bad in [{'rangpic': {'timeout': 0}}, {'linkage': {'image_cache_mib': -1}},
                {'rangpic': {'forum': 'wrong'}}, {'linkage': {'natural_mode': 'invalid'}}, {'linkage': {'search_mode': 'invalid'}},
                {'nga': {'hot_count': 0}}, {'nga': {'hot_count': True}}, {'weather': {'missing': 1}},
                {'unknown': {'enabled': True}}, {'rank': {'default_type': 'unknown'}},
                {'nga': {'cookie': None}}, {'watch': {'watch_items': [{'__template_key': 'unknown'}]}}]:
        result = await view.apply({'revision': rev, 'patch': bad})
        assert result['status'] == 'error' and view.revision() == rev
    valid = {'nga': {'hot_count': 10}, 'weather': {'city': '杭州'},
             'linkage': {key: True for key in switches},
             'watch': {'watch_items': [{'__template_key': 'folder', 'folder_path': '/demo', 'enabled': True}]}}
    result = await view.apply({'revision': rev, 'patch': valid})
    assert result['status'] == 'ok' and config['nga']['cookie'] == marker
    assert all(config['linkage'][key] is True for key in switches)
    assert config['weather']['city'] == '杭州' and config['nga']['hot_count'] == 10
    assert marker not in json.dumps(result)
    assert (await view.apply({'revision': rev, 'patch': valid}))['status'] == 'error'
    del config['rangpic']
    await config.save_config_async({})
    result = await view.apply({'revision': view.revision(), 'patch': {'rangpic': {'timeout': 18}}})
    assert result['status'] == 'ok' and result['data']['values']['rangpic']['timeout'] == 18
    assert not result['data']['values']['rangpic']['enabled']
    config.config_path.write_text('{}', encoding='utf-8')
    assert (await view.apply({'revision': view.revision(), 'patch': valid}))['status'] == 'error'
    print('Dashboard ZIP assets, protected fields, validation and concurrent-edit checks OK')


if __name__ == '__main__':
    with tempfile.TemporaryDirectory() as tmp:
        asyncio.run(check(Path(tmp)))

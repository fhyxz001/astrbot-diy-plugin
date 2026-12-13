import asyncio

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.provider import ProviderRequest
from astrbot.api.star import Context, Star

from .downloader import DownloadError, Transfer, links


class GoFilePlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.config = config
        self.tasks = {}
        self.slot = asyncio.Semaphore(1)

    @filter.on_llm_request()
    async def on_request(self, event: AstrMessageEvent, req: ProviderRequest):
        sender = str(event.get_sender_id())
        if not sender or sender == str(event.get_self_id()):
            return
        if not event.is_admin() and sender not in self.config.get('allowed_users', []):
            return
        for key in dict.fromkeys(links(event.message_str or '')):
            if key in self.tasks:
                continue
            if len(self.tasks) >= 20:
                asyncio.create_task(self.notify(event.unified_msg_origin, '队列已满，剩余链接未加入'))
                break
            task = asyncio.create_task(self.download(key, event.unified_msg_origin))
            self.tasks[key] = task
            task.add_done_callback(lambda _, k=key: self.tasks.pop(k, None))

    async def download(self, key, origin):
        transfer = None
        label = key.split('/')[5] if key.startswith('https://') else key
        async with self.slot:
            try:
                if not self.config.get('download_dir', '').strip():
                    raise DownloadError('请先配置下载目录')
                transfer = Transfer(self.config)
                await asyncio.wait_for(transfer.run(key), timeout=6 * 3600)
                status = '完成'
            except DownloadError as exc:
                status = str(exc)
            except asyncio.TimeoutError:
                status = '下载超时'
            except Exception as exc:
                status = '下载失败，请检查代理、网络和目录权限'
                logger.warning('GoFile 下载异常：%s', type(exc).__name__)
            if transfer:
                status += f'（已保存 {transfer.saved}，跳过同名 {transfer.skipped}）'
        await self.notify(origin, f'{label}：{status}')

    async def notify(self, origin, text):
        if self.config.get('notify', True):
            try:
                await self.context.send_message(origin, MessageChain().message('GoFile ' + text))
            except Exception as exc:
                logger.warning('GoFile 结果通知失败：%s', type(exc).__name__)

    async def terminate(self):
        pending = list(self.tasks.values())
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)

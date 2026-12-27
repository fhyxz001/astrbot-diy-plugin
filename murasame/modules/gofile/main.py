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

    def can_download(self, event: AstrMessageEvent) -> bool:
        sender = str(event.get_sender_id())
        if not sender or sender == str(event.get_self_id()):
            return False
        return bool(event.is_admin() or sender in self.config.get('allowed_users', []))

    @filter.on_llm_request()
    async def on_request(self, event: AstrMessageEvent, req: ProviderRequest):
        if not self.can_download(event):
            return
        center = getattr(self, 'download_center', None)
        for key in dict.fromkeys(links(event.message_str or '')):
            if key in self.tasks:
                continue
            if len(self.tasks) >= 20:
                asyncio.create_task(self.notify(event.unified_msg_origin, '队列已满，剩余链接未加入'))
                break
            label = key.split('/')[5] if key.startswith('https://') else key
            job, duplicate = center.begin(event, 'gofile', ('gofile', key), label) if center else (None, '')
            if duplicate:
                asyncio.create_task(self.notify(event.unified_msg_origin, duplicate))
                continue
            if job is not None:
                job.retry = key
            task = asyncio.create_task(self.download(key, event.unified_msg_origin, job=job))
            if job is not None:
                job.attach(task)
            self.tasks[key] = task
            task.add_done_callback(lambda _, k=key: self.tasks.pop(k, None))

    async def retry_download(self, event: AstrMessageEvent, key: str) -> str:
        if not self.can_download(event):
            return '当前用户没有 GoFile 下载权限。'
        if key in self.tasks:
            return '该 GoFile 任务已在队列中。'
        if len(self.tasks) >= 20:
            return 'GoFile 队列已满，请稍后再试。'
        center = getattr(self, 'download_center', None)
        label = key.split('/')[5] if key.startswith('https://') else key
        job, duplicate = center.begin(event, 'gofile', ('gofile', key), label) if center else (None, '')
        if duplicate:
            return duplicate
        if job is not None:
            job.retry = key
        task = asyncio.create_task(self.download(key, event.unified_msg_origin, job=job))
        if job is not None:
            job.attach(task)
        self.tasks[key] = task
        task.add_done_callback(lambda _, k=key: self.tasks.pop(k, None))
        return f'已重新加入 GoFile 下载队列：{label}'

    async def download(self, key, origin, *, job=None):
        transfer = None
        label = key.split('/')[5] if key.startswith('https://') else key
        center = getattr(self, 'download_center', None)
        final_state = '失败'
        note = ''
        async with self.slot:
            try:
                if not self.config.get('download_dir', '').strip():
                    raise DownloadError('请先配置下载目录')
                transfer = Transfer(self.config)
                if job is not None:
                    job.state = '下载中'
                    job.progress = transfer
                await asyncio.wait_for(transfer.run(key), timeout=6 * 3600)
                status = '完成'
                final_state = '已完成'
            except asyncio.CancelledError:
                final_state = '已取消'
                note = '用户已取消'
                if center and job is not None:
                    center.finish(job, final_state, note=note, notify=False)
                raise
            except DownloadError as exc:
                status = str(exc)
                note = status
            except asyncio.TimeoutError:
                status = '下载超时'
                note = status
            except Exception as exc:
                status = '下载失败，请检查代理、网络和目录权限'
                note = status
                logger.warning('GoFile 下载异常：%s', type(exc).__name__)
            if transfer:
                extra = f'已保存 {transfer.saved}，跳过同名 {transfer.skipped}'
                status += f'（{extra}）'
                note = extra if final_state == '已完成' else f'{note}；{extra}'
        if center and job is not None:
            center.finish(job, final_state, note=note, notify=final_state in ('已完成', '失败'))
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

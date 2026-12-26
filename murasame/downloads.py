"""Private, in-memory download ledger. Source plugins own the transfers."""
import asyncio
import hashlib
import itertools
import re
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from urllib.parse import parse_qs

from astrbot.api import logger


SOURCES = {'copy': '拷贝漫画', 'azusa': '梓喵', 'pan': '115', 'gofile': 'GoFile', 'rank': '排行榜'}
COMMAND = re.compile(
    r'^[/!！]?(?:(下载任务|查看最近下载|最近下载|查看下载)|(?P<action>下载进度|取消任务|重试任务)\s*(?P<number>[0-9]{1,12}))$'
)
TERMINAL = {'已完成', '失败', '已取消'}
RANK_STATUS = {'pending': '排队中', 'running': '下载中', 'success': '已完成',
               'failed': '失败', 'cancelled': '已取消', 'canceled': '已取消'}
TTL = 3600
MAX_RECORDS = 1024
POLL_INTERVAL = 20
MAX_FILE_EVENTS = 100


def label(value, fallback):
    # Resource names can themselves be share URLs. Don't echo links or raw errors.
    text = ' '.join(str(value or '').split())
    if not text or re.search(r'://|magnet:|(?:token|key|password|cookie)=', text, re.I):
        return fallback
    return text[:80]


def fingerprint(value):
    return hashlib.sha256(repr(value).encode('utf-8', 'replace')).digest()


def _normalize_match(text):
    return re.sub(r'[\s_\-\.\[\]【】()（）《》「」『』·:：/\\]+', '', str(text or '').casefold())


def offline_id(url):
    if url.lower().startswith('magnet:?'):
        for xt in parse_qs(url.partition('?')[2]).get('xt', []):
            if re.fullmatch(r'urn:btih:(?:[a-z2-7]{32}|[0-9a-f]{40})', xt, re.I):
                return xt.lower()
    match = re.match(r'ed2k://\|file\|[^|]*\|\d+\|([0-9a-f]{32})\|', url, re.I)
    return 'ed2k:' + match[1].lower() if match else url


@dataclass
class Download:
    number: int
    owner: tuple
    source: str
    title: str
    created: float = field(default_factory=time.monotonic)
    state: str = '排队中'
    note: str = ''
    identity: bytes = b''
    ended: float = 0
    worker: asyncio.Task | None = None
    progress: object = None
    retry: object = field(default=None, repr=False)
    remote_id: str = field(default='', repr=False)
    server: bytes = b''
    checking: bool = False
    detected: bool = False
    notified: bool = False

    def detail(self):
        p = self.progress
        if p is not None and self.source == 'copy':
            return f'已处理 {p.done}/{p.total} 章，新下 {p.downloaded}，已有 {p.existed}，失败 {p.failed}'
        if p is not None and self.source == 'gofile':
            return f'已保存 {p.saved}，跳过同名 {p.skipped}'
        return self.note

    def line(self):
        detail = self.detail()
        return (f'{self.number}. [{SOURCES[self.source]}] {self.title} · {self.state}'
                + (f'（{detail}）' if detail else ''))

    def finish(self, state, note=''):
        if self.ended:
            return False
        self.note = note or self.detail()
        self.state = state
        self.ended = time.monotonic()
        self.worker = self.progress = None
        if state not in ('失败', '已取消'):
            self.retry = None
        return True

    def attach(self, worker):
        self.worker = worker
        # Cancellation can happen before the coroutine's first line.
        worker.add_done_callback(self._worker_done)

    def _worker_done(self, worker):
        if not self.ended:
            self.finish('已取消' if worker.cancelled() else '失败')


class DownloadCenter:
    def __init__(self, bot):
        self.bot = bot
        self.records = {}
        self.numbers = itertools.count(1)
        self.poller = None
        self.slots = asyncio.Semaphore(4)
        self.closed = False
        self._file_log = {}  # umo -> deque[(ts, description, count, samples)]

    @property
    def options(self):
        return self.bot.settings.get('linkage') or {}

    def enabled(self):
        return not self.closed and self.options.get('download_center') is True

    def matches(self, text):
        return bool(COMMAND.fullmatch((text or '').strip()))

    def bind(self, key, instance):
        if key in SOURCES:
            instance.download_center = self
        if key == 'watch':
            instance.on_stable_files = self.files_added

    def start(self):
        if self.closed or not self.enabled():
            return
        if self.poller is None or self.poller.done():
            self.poller = asyncio.create_task(self._poll_loop(), name='murasame_download_poller')

    async def close(self):
        self.closed = True
        if self.poller is not None and not self.poller.done():
            self.poller.cancel()
            await asyncio.gather(self.poller, return_exceptions=True)
        self.poller = None
        self.records.clear()
        self._file_log.clear()

    def _prune(self):
        now = time.monotonic()
        for number, job in list(self.records.items()):
            if not job.worker and now - (job.ended or job.created) >= TTL:
                del self.records[number]

    def _emit(self, name, payload, *, dedup_key=None):
        events = getattr(self.bot, 'events', None)
        if not events:
            return
        try:
            task = asyncio.create_task(events.emit(name, payload, dedup_key=dedup_key))
            task.add_done_callback(lambda t: t.exception() if not t.cancelled() else None)
        except RuntimeError:
            pass

    def claim(self, job, resource):
        """No await between looking up and reserving a source-specific ID."""
        identity = fingerprint(resource)
        for other in self.records.values():
            if (other is not job and other.source == job.source and other.owner == job.owner
                    and other.identity == identity and other.state not in ('失败', '已取消')):
                return f'重复任务，已跳过。可查看「下载进度{other.number}」。'
        job.identity = identity
        return ''

    def similar_warning(self, event, title, *, exclude_job=None):
        """Warn on similar in-flight/recent jobs without blocking submission."""
        if not self.enabled() or not event or not event.is_private_chat():
            return ''
        norm = _normalize_match(title)
        if len(norm) < 2:
            return ''
        owner = self.bot._session(event)
        hits = []
        for job in self.records.values():
            if job is exclude_job or job.owner != owner or job.state in ('失败', '已取消'):
                continue
            jnorm = _normalize_match(job.title)
            if jnorm and (norm in jnorm or jnorm in norm):
                hits.append(f'{job.number}.[{SOURCES[job.source]}] {job.title}（{job.state}）')
        if not hits:
            return ''
        return '提示：发现相似下载记录：' + '；'.join(hits[:3])

    def begin(self, event, source, resource, title):
        if not self.enabled() or not event or not event.is_private_chat():
            return None, ''
        owner = self.bot._session(event)
        if not all(owner):
            return None, ''
        self._prune()
        job = Download(0, owner, source, label(title, SOURCES[source]))
        if resource is not None:
            duplicate = self.claim(job, resource)
            if duplicate:
                return None, duplicate
        if len(self.records) >= MAX_RECORDS:
            oldest = next((n for n, t in self.records.items() if t.ended), None)
            if oldest is None:
                return None, '下载中心任务已满，请稍后再试。'
            del self.records[oldest]
        job.number = next(self.numbers)
        self.records[job.number] = job
        return job, ''

    def record_submitted(self, event, source, resource, title, *,
                         state='已提交', note='', remote_id='', server='', ended=False):
        """Convenience helper for fire-and-forget external downloaders (Azusa/115/Rank)."""
        if isinstance(resource, tuple) and len(resource) == 2 and resource[0] == 'offline':
            resource = ('offline', offline_id(str(resource[1])))
        job, duplicate = self.begin(event, source, resource, title)
        if not job:
            return None, duplicate
        job.state = state
        job.note = label(note, '') if note else ''
        if remote_id:
            job.remote_id = str(remote_id)
        if server:
            job.server = fingerprint(str(server).rstrip('/'))
        if ended:
            job.finish(state, note=job.note)
        self._emit('download.submitted', {'job': job, 'source': source, 'owner': job.owner},
                   dedup_key=f'dl:sub:{job.number}')
        if remote_id and not self.poller and not self.closed:
            self.start()
        return job, ''

    def finish(self, job, state, note='', *, notify=False, manga_title=''):
        if not job or not job.finish(state, note=note):
            return
        payload = {'job': job, 'source': job.source, 'owner': job.owner,
                   'state': state, 'title': job.title, 'note': job.note}
        self._emit('download.completed', payload, dedup_key=f'dl:done:{job.number}')
        if manga_title and state == '已完成':
            self._emit('manga.downloaded', {'title': manga_title, 'owner': job.owner, 'job': job},
                       dedup_key=f'manga:dl:{job.number}')
        if notify and not job.notified and self.options.get('download_notify', False):
            job.notified = True
            self._notify_job(job)

    def _notify_job(self, job):
        notifier = getattr(self.bot, 'notifier', None)
        if not notifier:
            return
        umo = job.owner[0]
        text = f'📥 下载任务状态更新\n{job.line()}'
        try:
            task = asyncio.create_task(notifier.send(
                umo, text, category='download', dedup_key=f'dl:notify:{job.number}:{job.state}',
                polish=self.options.get('notify_polish', False),
            ))
            task.add_done_callback(lambda t: t.exception() if not t.cancelled() else None)
        except RuntimeError:
            pass

    async def _poll_loop(self):
        try:
            while not self.closed:
                await asyncio.sleep(POLL_INTERVAL)
                if not self.enabled():
                    continue
                self._prune()
                pending = [j for j in list(self.records.values())
                           if j.remote_id and not j.ended and not j.checking]
                for job in pending[:10]:
                    await self._check_rank(job)
        except asyncio.CancelledError:
            return

    async def _check_rank(self, job):
        if job.source != 'rank' or not job.remote_id or job.checking or self.closed:
            return
        rank = self.bot.active.get('rank')
        if not rank:
            return
        settings = rank._settings()
        if job.server and fingerprint(str(settings.server_url).rstrip('/')) != job.server:
            job.note = '下载服务地址已变更，无法继续查询'
            return
        job.checking = True
        try:
            async with self.slots:
                from .modules.rank.core.open_download import OpenDownloadClient
                client = OpenDownloadClient(rank._ensure_session(), settings)
                data = await asyncio.wait_for(client.get_status(job.remote_id), timeout=10)
            status = str(data.get('status') or '').lower()
            mapped = RANK_STATUS.get(status, '状态未知')
            if mapped in TERMINAL:
                self.finish(job, mapped, note=str(data.get('error') or '')[:80], notify=True)
            else:
                job.state = mapped
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.debug('下载中心查询排行榜任务失败：%s', type(exc).__name__)
        finally:
            job.checking = False

    async def files_added(self, item, added):
        """Auxiliary confirmation from folder_watcher; never blindly marks partial files done."""
        if not added:
            return False
        umo = getattr(item, 'bind_umo', '')
        desc = getattr(item, 'description', '')
        samples = sorted(str(p) for p in added)[:5]
        if umo:
            bucket = self._file_log.setdefault(umo, deque(maxlen=MAX_FILE_EVENTS))
            bucket.append((time.time(), desc, len(added), samples))
        self._emit('file.detected', {'umo': umo, 'description': desc, 'added': tuple(sorted(added))})
        if not self.enabled():
            return False

        names = [PurePosixPath(str(p).replace('\\', '/')).name for p in added]
        norm_names = [_normalize_match(PurePosixPath(n).stem or n) for n in names]
        matched = []
        for job in list(self.records.values()):
            if job.owner[0] != umo or job.state in ('失败', '已取消') or job.detected:
                continue
            jnorm = _normalize_match(job.title)
            if len(jnorm) < 2:
                continue
            if any(jnorm in nm or (len(nm) >= 4 and nm in jnorm) for nm in norm_names if nm):
                job.detected = True
                if job.state == '已提交':
                    job.note = (job.note + '；' if job.note else '') + f'检测到 {len(added)} 个新增文件（待下载器确认）'
                matched.append(job)
        if not matched:
            return False

        refreshed = ''
        if self.options.get('refresh_library') and any(j.source in ('copy', 'azusa') for j in matched):
            note = await self.bot.library_bridge.refresh(matched[0].title)
            if note:
                refreshed = '\n' + note

        if self.options.get('download_notify', False):
            notifier = getattr(self.bot, 'notifier', None)
            if notifier:
                lines = [f'📂 文件监听匹配到 {len(matched)} 个下载任务（新增 {len(added)} 个文件）：']
                lines.extend(f'· {j.line()}' for j in matched[:5])
                if refreshed:
                    lines.append(refreshed.strip())
                lines.append('注：文件出现不代表下载完全结束，请以对应下载器状态为准。')
                return bool(await notifier.send(
                    umo, '\n'.join(lines), category='download',
                    dedup_key=f'dl:file:{umo}:{matched[0].number}:{len(added)}',
                    polish=self.options.get('notify_polish', False),
                ))
        return False

    def visible(self, event):
        if not self.enabled() or not event.is_private_chat():
            return []
        self._prune()
        owner = self.bot._session(event)
        jobs = []
        for job in reversed(self.records.values()):
            module = self.bot.active.get(job.source)
            if job.owner != owner or not module:
                continue
            if job.source == 'azusa' and not module._is_authorized_session(event):
                continue
            if job.source == 'gofile' and not module.can_download(event):
                continue
            jobs.append(job)
        return jobs

    def summary_for_owner(self, owner, *, since_seconds=86400):
        """Return (active, completed, failed, recent_lines) for briefing. Private owner only."""
        self._prune()
        cutoff = time.monotonic() - since_seconds
        active = completed = failed = 0
        lines = []
        for job in reversed(self.records.values()):
            if job.owner != owner:
                continue
            if job.state in TERMINAL:
                if (job.ended or job.created) < cutoff:
                    continue
                if job.state == '已完成':
                    completed += 1
                elif job.state == '失败':
                    failed += 1
            else:
                active += 1
            if len(lines) < 5:
                lines.append(job.line())
        return active, completed, failed, lines

    def recent_files(self, umo, *, since_seconds=86400):
        cutoff = time.time() - since_seconds
        bucket = self._file_log.get(umo) or ()
        total = 0
        samples = []
        for ts, desc, count, names in bucket:
            if ts >= cutoff:
                total += count
                if len(samples) < 5:
                    samples.extend(f'{desc}: {n}' if desc else n for n in names[:2])
        return total, samples[:5]

    async def reply(self, event, command):
        if not event.is_private_chat():
            return '下载中心仅限私聊使用。'
        if not self.enabled():
            return '请在「智能联动」中开启资源下载中心。'
        match = COMMAND.fullmatch(command) if isinstance(command, str) else command
        if not match:
            return '用法：/下载任务、下载进度N、取消任务N、重试任务N。'
        jobs = self.visible(event)
        if not match['action']:
            if not jobs:
                return '📥 丛雨下载中心：暂无近期下载任务。'
            lines = ['📥 丛雨下载中心']
            if '最近' in (match[1] or ''):
                lines.extend(job.line() for job in jobs[:20])
            else:
                for heading, ended in [('进行中 / 待确认', False), ('最近结束', True)]:
                    group = [job for job in jobs if (job.state in TERMINAL) == ended]
                    if group:
                        lines.append(heading)
                        lines.extend(job.line() for job in group[:20])
            lines.append('下载进度N / 取消任务N / 重试任务N（N 为任务号）')
            return '\n'.join(lines)
        job = next((j for j in jobs if j.number == int(match['number'])), None)
        if not job:
            return '没有此下载任务或已过期，请发 /下载任务。'
        if match['action'] == '下载进度':
            if job.remote_id:
                await self._check_rank(job)
            return job.line()
        if match['action'] == '取消任务':
            if not job.worker or job.worker.done():
                return '仅可取消排队或下载中的拷贝漫画、GoFile 任务；外部任务请到对应服务操作。'
            if job.source == 'copy' and job.progress:
                job.progress.cancelled_by_user = True
            job.worker.cancel()
            return f'正在取消下载任务 {job.number}。'
        if job.state not in ('失败', '已取消') or not job.retry:
            return '仅可重试有原始目标的失败或已取消本地任务。其他任务请核对后从原入口重新提交。'
        return await self.bot.active[job.source].retry_download(event, job.retry)

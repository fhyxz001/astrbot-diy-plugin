"""推送中转队列：Web API 入队、持久化、状态机与退避策略。

纯逻辑模块，不依赖 AstrBot，方便单元测试。发送动作由 main.py 的
worker 执行，本模块只管记录的存取与状态流转：

    queued -> sending -> sent
                      -> queued（失败退避，next_retry_at 到期再试）
                      -> failed（尝试次数达上限）

插件重启时 sending 记录恢复为 queued（发送结果未知，宁可重发一遍
也不能丢；逐会话/逐段送达记录在记录里，重试只补没发成功的部分）。
"""

from __future__ import annotations

import json
import os
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

try:  # 生产环境走 AstrBot 日志；测试环境退回标准库。
    from astrbot.api import logger
except Exception:  # pragma: no cover
    import logging

    logger = logging.getLogger("forum_push_queue")

# 队列记录保留上限：超出时先删最旧的已完成（sent/failed）记录。
MAX_RECORDS = 500
# 单条推送最多发送尝试次数，达到后标记 failed 不再重试。
MAX_PUSH_ATTEMPTS = 12
# 失败退避（分钟）：第 1 次失败等 1 分钟，之后 5/15，封顶 60。
BACKOFF_MINUTES = (1, 5, 15, 60)

MAX_TITLE_CHARS = 200
MAX_BODY_CHARS = 20000
MAX_SOURCE_CHARS = 64
MAX_IDEMPOTENCY_KEY_CHARS = 200

STATUS_QUEUED = "queued"
STATUS_SENDING = "sending"
STATUS_SENT = "sent"
STATUS_FAILED = "failed"
_DONE_STATUSES = (STATUS_SENT, STATUS_FAILED)


def backoff_delay(attempts: int) -> timedelta:
    """第 attempts 次尝试失败后的等待时长（attempts 从 1 起）。"""
    index = min(max(attempts, 1), len(BACKOFF_MINUTES)) - 1
    return timedelta(minutes=BACKOFF_MINUTES[index])


def validate_push_payload(body: Any) -> tuple[dict[str, str] | None, str]:
    """校验 POST /push 的 JSON body，返回 (字段, 错误信息)。

    字段：idempotency_key / source / title / body 均必填且为字符串；
    title ≤200 字、body ≤20000 字（按字符数）。title/source/
    idempotency_key 去首尾空白后不能为空，body 原样保留（只要求
    去空白后非空）。
    """
    if not isinstance(body, dict):
        return None, "请求体必须是 JSON 对象"
    fields: dict[str, str] = {}
    limits = {
        "idempotency_key": MAX_IDEMPOTENCY_KEY_CHARS,
        "source": MAX_SOURCE_CHARS,
        "title": MAX_TITLE_CHARS,
        "body": MAX_BODY_CHARS,
    }
    for name, limit in limits.items():
        value = body.get(name)
        if not isinstance(value, str):
            return None, f"{name} 必填且必须是字符串"
        if len(value) > limit:
            return None, f"{name} 超过 {limit} 字上限"
        fields[name] = value if name == "body" else value.strip()
        if not fields[name].strip():
            return None, f"{name} 不能为空"
    return fields, ""


def public_record(record: dict[str, Any], *, include_body: bool = True) -> dict[str, Any]:
    """对外返回的记录视图（不含逐会话送达等内部字段）。"""
    view = {
        "id": record.get("id", ""),
        "idempotency_key": record.get("idempotency_key", ""),
        "source": record.get("source", ""),
        "title": record.get("title", ""),
        "status": record.get("status", ""),
        "attempts": int(record.get("attempts") or 0),
        "created_at": record.get("created_at", ""),
        "updated_at": record.get("updated_at", ""),
        "sent_at": record.get("sent_at") or None,
        "next_retry_at": record.get("next_retry_at") or None,
        "last_error": record.get("last_error", ""),
    }
    if include_body:
        view["body"] = record.get("body", "")
    return view


class PushQueueStore:
    """push_queue.json 持久化：推送记录列表（按创建时间升序存）。"""

    def __init__(self, path: Path):
        self.path = path
        self.records: list[dict[str, Any]] = []
        self.load()

    # ------------------------------------------------------------ 存取
    def load(self) -> None:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if isinstance(raw, dict):
            raw = raw.get("records")
        if not isinstance(raw, list):
            return
        recovered = False
        for item in raw:
            if not isinstance(item, dict) or not item.get("id"):
                continue
            if item.get("status") == STATUS_SENDING:
                # 上次发送途中插件重启，结果未知：恢复为 queued 重试，
                # 已确认送达的会话/分段记录保留，不会整条重发。
                item["status"] = STATUS_QUEUED
                item["next_retry_at"] = ""
                recovered = True
            self.records.append(item)
        if recovered:
            self.save()

    def save(self) -> None:
        self._prune()
        payload = json.dumps(
            {"version": 1, "records": self.records},
            ensure_ascii=False,
            indent=1,
        )
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".json.tmp")
            tmp.write_text(payload, encoding="utf-8")
            os.replace(tmp, self.path)
        except OSError:
            logger.exception("推送队列保存失败：%s", self.path)

    def _prune(self) -> None:
        """记录超上限时删最旧的已完成记录；未完成的不删。"""
        excess = len(self.records) - MAX_RECORDS
        if excess <= 0:
            return
        kept: list[dict[str, Any]] = []
        for record in self.records:  # 升序存，靠前的是最旧的
            if excess > 0 and record.get("status") in _DONE_STATUSES:
                excess -= 1
                continue
            kept.append(record)
        self.records = kept

    # ------------------------------------------------------------ 入队与查询
    def enqueue(
        self, fields: dict[str, str], now: datetime | None = None
    ) -> tuple[dict[str, Any], bool]:
        """入队一条推送，返回 (记录, 是否重复)。

        相同 idempotency_key 已存在（任何状态）时不重复入队，
        直接返回已有记录——发送方重试 POST 不会造成微信重复推送。
        """
        key = fields["idempotency_key"]
        for record in self.records:
            if record.get("idempotency_key") == key:
                return record, True
        now = now or datetime.now(timezone.utc)
        record = {
            "id": uuid.uuid4().hex,
            "idempotency_key": key,
            "source": fields["source"],
            "title": fields["title"],
            "body": fields["body"],
            "status": STATUS_QUEUED,
            "attempts": 0,
            "created_at": now.isoformat(),
            "updated_at": now.isoformat(),
            "sent_at": "",
            "next_retry_at": "",
            "last_error": "",
            # 逐会话送达记录：重试只补没发成功的会话/分段。
            "sent_umos": [],
            "sent_parts": {},
        }
        self.records.append(record)
        self.save()
        return record, False

    def get(self, record_id: str) -> dict[str, Any] | None:
        for record in self.records:
            if record.get("id") == record_id:
                return record
        return None

    def list_recent(
        self, source: str = "", limit: int = 20
    ) -> list[dict[str, Any]]:
        """最近记录（创建时间降序），可按 source 过滤。"""
        limit = max(1, min(int(limit or 20), 100))
        items = [
            r for r in reversed(self.records)
            if not source or r.get("source") == source
        ]
        return items[:limit]

    def due_records(self, now: datetime) -> list[dict[str, Any]]:
        """到期可发送的 queued 记录（创建时间升序，先到先发）。"""
        due = []
        for record in self.records:
            if record.get("status") != STATUS_QUEUED:
                continue
            retry_at = _parse_time(record.get("next_retry_at"))
            if retry_at is not None and retry_at > now:
                continue
            due.append(record)
        return due

    # ------------------------------------------------------------ 状态流转
    def mark_sending(self, record: dict[str, Any], now: datetime) -> None:
        record["status"] = STATUS_SENDING
        record["attempts"] = int(record.get("attempts") or 0) + 1
        record["updated_at"] = now.isoformat()
        self.save()

    def mark_sent(self, record: dict[str, Any], now: datetime) -> None:
        record["status"] = STATUS_SENT
        record["sent_at"] = now.isoformat()
        record["next_retry_at"] = ""
        record["last_error"] = ""
        record["updated_at"] = now.isoformat()
        self.save()

    def mark_attempt_failed(
        self, record: dict[str, Any], error: str, now: datetime
    ) -> str:
        """一次发送尝试失败：退避排队或标记 failed，返回新状态。"""
        attempts = int(record.get("attempts") or 0)
        record["last_error"] = error
        record["updated_at"] = now.isoformat()
        if attempts >= MAX_PUSH_ATTEMPTS:
            record["status"] = STATUS_FAILED
            record["next_retry_at"] = ""
        else:
            record["status"] = STATUS_QUEUED
            record["next_retry_at"] = (now + backoff_delay(attempts)).isoformat()
        self.save()
        return record["status"]


def _parse_time(raw: Any) -> datetime | None:
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)

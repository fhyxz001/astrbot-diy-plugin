"""插件运行时持久化状态（已推送日期、已播报预警去重、私聊绑定列表）。"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .utils import is_valid_umo

_ALERT_RETENTION_SECONDS = 7 * 24 * 60 * 60


@dataclass(frozen=True)
class ChatSubscription:
    """通过私聊指令绑定的地区推送订阅。"""

    bind_umo: str
    province: str
    city: str


class PluginStateStore:
    """基于 JSON 文件的轻量状态存储。"""

    def __init__(self, state_file: Path) -> None:
        self.state_file = state_file
        self._last_daily_push: dict[str, str] = {}
        self._evening_forecast_warned: dict[str, dict[str, float]] = {}
        self._seen_alerts: dict[str, dict[str, float]] = {}
        self._subscriptions: dict[str, ChatSubscription] = {}
        self.load()

    def load(self) -> None:
        """从磁盘加载状态；文件损坏或不存在时安全初始化。"""
        if not self.state_file.is_file():
            return
        try:
            raw = json.loads(self.state_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(raw, dict):
            return

        daily = raw.get("last_daily_push")
        if isinstance(daily, dict):
            self._last_daily_push = {
                str(k): str(v) for k, v in daily.items() if k and v
            }

        evening = raw.get("evening_forecast_warned")
        if isinstance(evening, dict):
            cleaned_evening: dict[str, dict[str, float]] = {}
            for target_key, entries in evening.items():
                if not isinstance(entries, dict):
                    continue
                valid_entries: dict[str, float] = {}
                for fx_date, ts in entries.items():
                    try:
                        valid_entries[str(fx_date)] = float(ts)
                    except (TypeError, ValueError):
                        continue
                if valid_entries:
                    cleaned_evening[str(target_key)] = valid_entries
            self._evening_forecast_warned = cleaned_evening

        seen = raw.get("seen_alerts")
        if isinstance(seen, dict):
            cleaned_seen: dict[str, dict[str, float]] = {}
            for target_key, entries in seen.items():
                if not isinstance(entries, dict):
                    continue
                valid_entries: dict[str, float] = {}
                for alert_key, ts in entries.items():
                    try:
                        valid_entries[str(alert_key)] = float(ts)
                    except (TypeError, ValueError):
                        continue
                if valid_entries:
                    cleaned_seen[str(target_key)] = valid_entries
            self._seen_alerts = cleaned_seen

        subs = raw.get("subscriptions")
        if isinstance(subs, list):
            for entry in subs:
                if not isinstance(entry, dict):
                    continue
                umo = str(entry.get("bind_umo") or "").strip()
                province = str(entry.get("province") or "").strip()
                city = str(entry.get("city") or "").strip()
                if is_valid_umo(umo) and (city or province):
                    self._subscriptions[umo] = ChatSubscription(
                        bind_umo=umo,
                        province=province,
                        city=city,
                    )
        self._prune_expired_alerts()

    def save(self) -> None:
        """将当前状态写入磁盘。"""
        self._prune_expired_alerts()
        payload: dict[str, Any] = {
            "last_daily_push": self._last_daily_push,
            "evening_forecast_warned": self._evening_forecast_warned,
            "seen_alerts": self._seen_alerts,
            "subscriptions": [
                {
                    "bind_umo": sub.bind_umo,
                    "province": sub.province,
                    "city": sub.city,
                }
                for sub in self._subscriptions.values()
            ],
        }
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        self.state_file.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    def _prune_expired_alerts(self, now_ts: float | None = None) -> None:
        cutoff = (now_ts if now_ts is not None else time.time()) - _ALERT_RETENTION_SECONDS
        for bucket_map in (self._seen_alerts, self._evening_forecast_warned):
            for target_key in list(bucket_map):
                entries = {
                    k: v for k, v in bucket_map[target_key].items() if v >= cutoff
                }
                if entries:
                    bucket_map[target_key] = entries
                else:
                    del bucket_map[target_key]

    def get_last_daily_date(self, target_key: str) -> str:
        return self._last_daily_push.get(target_key, "")

    def mark_daily_done(self, target_key: str, date_str: str) -> None:
        self._last_daily_push[target_key] = date_str
        self.save()

    def has_evening_forecast_warned(
        self, target_key: str, fx_date: str
    ) -> bool:
        return fx_date in self._evening_forecast_warned.get(target_key, {})

    def mark_evening_forecast_warned(
        self, target_key: str, fx_date: str, now_ts: float | None = None
    ) -> None:
        if not fx_date:
            return
        stamp = now_ts if now_ts is not None else time.time()
        bucket = self._evening_forecast_warned.setdefault(target_key, {})
        bucket[fx_date] = stamp
        self.save()

    def is_alert_seen(
        self, target_key: str, dedup_keys: tuple[str, ...] | list[str]
    ) -> bool:
        seen = self._seen_alerts.get(target_key, {})
        return any(key in seen for key in dedup_keys if key)

    def filter_unseen_alerts(
        self, target_key: str, alert_keys: list[str]
    ) -> list[str]:
        seen = self._seen_alerts.get(target_key, {})
        return [key for key in alert_keys if key and key not in seen]

    def mark_alerts_seen(
        self, target_key: str, alert_keys: list[str], now_ts: float | None = None
    ) -> None:
        if not alert_keys:
            return
        stamp = now_ts if now_ts is not None else time.time()
        bucket = self._seen_alerts.setdefault(target_key, {})
        for key in alert_keys:
            if key:
                bucket[key] = stamp
        self.save()

    def list_subscriptions(self) -> list[ChatSubscription]:
        return list(self._subscriptions.values())

    def get_subscription(self, umo: str) -> ChatSubscription | None:
        return self._subscriptions.get((umo or "").strip())

    def upsert_subscription(
        self, bind_umo: str, province: str, city: str
    ) -> ChatSubscription:
        sub = ChatSubscription(
            bind_umo=bind_umo.strip(),
            province=province.strip(),
            city=city.strip(),
        )
        self._subscriptions[sub.bind_umo] = sub
        self.save()
        return sub

    def remove_subscription(self, bind_umo: str) -> bool:
        removed = self._subscriptions.pop((bind_umo or "").strip(), None)
        if removed is not None:
            self.save()
            return True
        return False

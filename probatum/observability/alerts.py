"""Bounded operational alert rules and in-process alert snapshot."""
from __future__ import annotations
import threading, time, uuid
from collections import deque
from dataclasses import dataclass

ALERT_TYPES = {"stuck_task", "expired_lease", "repeated_failure", "queue_backlog", "provider_outage", "budget_exhaustion", "storage_failure", "security_event", "backup_failure"}
@dataclass(frozen=True)
class Alert:
    alert_id: str; kind: str; severity: str; created_at: float; fingerprint: str; details: dict
class AlertManager:
    def __init__(self, max_items: int = 1000): self._lock=threading.RLock(); self._items=deque(maxlen=max_items); self._seen={}
    def emit(self, kind: str, *, severity: str="warning", fingerprint: str="global", details: dict|None=None, cooldown_seconds: int=300) -> Alert|None:
        if kind not in ALERT_TYPES or severity not in {"info","warning","critical"}: raise ValueError("unsupported alert classification")
        now=time.time(); key=(kind,str(fingerprint)[:128])
        with self._lock:
            if now-self._seen.get(key,0)<cooldown_seconds: return None
            self._seen[key]=now
            # Details are deliberately allowlisted and bounded; never accept arbitrary payloads.
            safe={k:v for k,v in (details or {}).items() if k in {"count","age_seconds","resource","status","component"} and isinstance(v,(str,int,float,bool))}
            item=Alert(f"alt_{uuid.uuid4().hex}",kind,severity,now,key[1],safe); self._items.append(item); return item
    def list(self, limit: int=100) -> list[dict]:
        with self._lock: return [a.__dict__.copy() for a in list(self._items)[-max(1,min(limit,500)):]]

alerts=AlertManager()

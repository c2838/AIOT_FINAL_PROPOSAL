"""B → A 候選事件同步（依《B 到 A 候選事件同步契約確認稿》）。

做法
- 從 event_versions 依版本順序取出尚未確認的版本，每個事件各自前進：
  先送 synced_version + 1，收到 201／200／204 才送下一版。
- PUT {A_EVENT_PUT_URL}（{id} 換成 event_id），內容是該版保存當下的 JSON 原文，重送時一字不差，
  A 才能用「內容完全相同」回 204。
- 回應處理：
    201 Created／200 OK／204 No Content → 這一版已保存，synced_version 前進一版
    409 event_version_conflict          → 記錄衝突，保留原進度，暫停這個事件的後續版本
    409 event_version_gap（提案）       → A 只連續保存到 expected_version − 1，從那一版重新補送
    其他 409／無法解讀的 409             → 當作衝突處理（不可能把未確認的版本記為已同步）
    逾時、連線失敗、5xx                 → A 暫時不可用：保留待同步狀態，結束本輪，下次重送同一版
    其他 4xx、非預期的 2xx              → 記錄錯誤，下次重送；其他事件照常繼續
- 補送入口與定期同步共用同一個 SyncRunner，同一時間只會有一輪在跑；跑的期間又被觸發，
  結束後會再跑一輪，A 中途恢復的版本不會漏送。
"""
from __future__ import annotations

import json
import logging
import socket
import threading
import urllib.error
import urllib.request
from typing import Any

from b_analytics.event_store import EventStore
from b_analytics.timeutil import fmt, utcnow

log = logging.getLogger("b_analytics.sync")

CONFIRMED = {200: "updated", 201: "created", 204: "already_saved"}
CONFLICT_CODE = "event_version_conflict"
GAP_CODE = "event_version_gap"
MAX_BODY = 64 * 1024


class _Unavailable(Exception):
    """A 暫時不可用（斷線、逾時、5xx）：本輪停止，所有進度保留。"""


def _put(url: str, body: bytes, timeout: float) -> tuple[int, Any]:
    req = urllib.request.Request(url, method="PUT", data=body,
                                 headers={"Content-Type": "application/json; charset=utf-8",
                                          "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, _json(resp.read(MAX_BODY))
    except urllib.error.HTTPError as e:
        try:
            payload = _json(e.read(MAX_BODY))
        finally:
            e.close()
        if e.code >= 500:
            raise _Unavailable(f"HTTP {e.code}") from None
        return e.code, payload
    except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError, OSError) as e:
        reason = getattr(e, "reason", e)
        raise _Unavailable(type(reason).__name__ if not isinstance(reason, str) else reason) from None


def _json(raw: bytes) -> Any:
    if not raw:
        return None
    try:
        return json.loads(raw)
    except ValueError:
        return raw[:200].decode("utf-8", "replace")


def _error_code(payload: Any) -> str | None:
    """接受契約的 {"code": ...}，也接受 C 慣用的 {"error": {"code": ...}} 與 FastAPI 的 {"detail": {...}}。"""
    if not isinstance(payload, dict):
        return None
    for d in (payload, payload.get("error"), payload.get("detail")):
        if isinstance(d, dict) and isinstance(d.get("code"), str):
            return d["code"]
    return None


def _field(payload: Any, name: str) -> Any:
    if not isinstance(payload, dict):
        return None
    for d in (payload, payload.get("error"), payload.get("detail")):
        if isinstance(d, dict) and name in d:
            return d[name]
    return None


def event_url(put_url: str, event_id: str) -> str:
    return put_url.replace("{id}", urllib.request.quote(event_id, safe=""))


def sync_once(store: EventStore, put_url: str, timeout: float = 4.0) -> dict:
    """跑一輪逐版補送，回傳統計。只會讓 synced_version 一版一版前進。"""
    stats: dict[str, Any] = {"versions_confirmed": 0, "events_completed": 0, "conflicts": [], "errors": [],
                             "rewinds": [], "a_unavailable": None}
    for item in store.pending_sync():
        eid, latest = item["event_id"], item["event_version"]
        url = event_url(put_url, eid)
        rewound = False
        version = item["synced_version"] + 1
        while version <= latest:
            now_s = fmt(utcnow())
            body = store.version_body(eid, version)
            if body is None:                        # 版本表缺這一版：不能跳過，停在這裡等人工檢查
                store.mark_error(eid, f"missing local version {version}", now_s)
                store.log_sync(eid, version, now_s, None, "missing_local_version")
                stats["errors"].append({"event_id": eid, "event_version": version, "error": "missing_local_version"})
                break
            try:
                status, payload = _put(url, body.encode("utf-8"), timeout)
            except _Unavailable as e:
                store.mark_error(eid, f"A unavailable: {e}", now_s)
                store.log_sync(eid, version, now_s, None, "unavailable", str(e))
                stats["a_unavailable"] = {"event_id": eid, "event_version": version, "error": str(e)}
                return _finish(stats, store)
            code = _error_code(payload)
            if status in CONFIRMED:
                if store.mark_synced(eid, version, now_s):
                    store.log_sync(eid, version, now_s, status, CONFIRMED[status])
                    stats["versions_confirmed"] += 1
                    version += 1
                    continue
                # 另一個執行緒改了進度（理論上 SyncRunner 會避免）：交給下一輪
                store.log_sync(eid, version, now_s, status, "progress_changed")
                break
            if status == 409 and code == GAP_CODE and not rewound:
                expected = _field(payload, "expected_version")
                if isinstance(expected, int) and 1 <= expected <= version and \
                        store.rewind_sync(eid, expected - 1, now_s):
                    store.log_sync(eid, version, now_s, status, "rewind", f"A expects version {expected}")
                    stats["rewinds"].append({"event_id": eid, "sent": version, "expected_version": expected})
                    rewound, version = True, expected
                    continue
            if status == 409:
                detail = {"http_status": 409, "event_version": version, "code": code, "response": payload,
                          "at": now_s}
                store.mark_conflict(eid, detail, now_s)
                store.log_sync(eid, version, now_s, status, "conflict", json.dumps(payload, ensure_ascii=False))
                stats["conflicts"].append({"event_id": eid, "event_version": version, "code": code})
                break
            err = f"HTTP {status}" + (f" {code}" if code else "")
            store.mark_error(eid, err, now_s)
            store.log_sync(eid, version, now_s, status, "error", json.dumps(payload, ensure_ascii=False))
            stats["errors"].append({"event_id": eid, "event_version": version, "error": err})
            break
        else:
            stats["events_completed"] += 1
    return _finish(stats, store)


def _finish(stats: dict, store: EventStore) -> dict:
    s = store.sync_status(limit=0)
    stats["remaining"] = {k: s[k] for k in ("events_pending", "events_error", "events_conflict", "versions_pending")}
    return stats


class SyncRunner:
    """定期同步與補送入口共用。同一時間只跑一輪；跑的期間被觸發，結束後再補跑一輪。"""

    def __init__(self, store: EventStore, put_url: str, timeout: float = 4.0, enabled: bool = True):
        self.store, self.put_url, self.timeout = store, put_url, timeout
        self.enabled = enabled and bool(put_url) and "{id}" in put_url
        self._lock = threading.Lock()
        self._again = False
        self.status: dict[str, Any] = {"enabled": self.enabled, "put_url": put_url or None, "running": False,
                                       "runs": 0, "last_trigger": None, "last_started_at": None,
                                       "last_finished_at": None, "last_result": None, "last_error": None}

    def run(self, trigger: str = "periodic") -> dict:
        if not self.enabled:
            return {"status": "disabled"}
        self.status["last_trigger"] = trigger
        self._again = True
        result: dict = {"status": "already_running"}
        while self._again:
            if not self._lock.acquire(blocking=False):
                return result               # 正在跑的那一輪結束後會看到 _again，再跑一次
            try:
                self._again = False
                self.status.update(running=True, last_started_at=fmt(utcnow()))
                try:
                    result = {"status": "done", **sync_once(self.store, self.put_url, self.timeout)}
                    self.status["last_error"] = None
                except Exception as e:  # noqa: BLE001  資料庫錯誤等：記下來，不讓背景執行緒死掉
                    log.exception("event sync failed")
                    result = {"status": "failed", "error": f"{type(e).__name__}: {e}"}
                    self.status["last_error"] = result["error"]
                self.status.update(running=False, last_finished_at=fmt(utcnow()), last_result=result,
                                   runs=self.status["runs"] + 1)
            finally:
                self._lock.release()
        return result

    def trigger(self, trigger: str = "resync") -> bool:
        """背景執行一輪（補送入口用）。回傳 False 表示未啟用。"""
        if not self.enabled:
            return False
        threading.Thread(target=self.run, args=(trigger,), name="b-event-resync", daemon=True).start()
        return True

"""B 的事件儲存與版本管理（SQLite，在 B_DATA_DIR/b_events.db）。

- 每次重新判定時，用「同房間、時間重疊或開始時間在合併間隔內」比對已存事件，沿用原 event_id。
- features 是判斷當下的值，第一次保存後不再改。
- end_at 或 quality_flag 改變時，event_version + 1，舊版本保留在 event_versions。
- 每一版的 JSON 原文保存在 event_versions，之後不再改；同步給 A 時逐版送這份原文。
- 同步進度（synced_version、衝突、錯誤、嘗試紀錄）也記在這裡；實際 PUT 在 event_sync.py。
"""
from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timedelta
from pathlib import Path

from b_analytics.contracts import Event
from b_analytics.timeutil import fmt, parse, utcnow

DDL = """
CREATE TABLE IF NOT EXISTS events (
    event_id TEXT PRIMARY KEY, room_id TEXT NOT NULL, start_at TEXT NOT NULL, end_at TEXT,
    detected_at TEXT NOT NULL, features TEXT NOT NULL, quality_flag TEXT NOT NULL,
    event_version INTEGER NOT NULL, meta TEXT, first_saved_at TEXT NOT NULL, updated_at TEXT NOT NULL,
    synced_version INTEGER NOT NULL DEFAULT 0, sync_error TEXT, sync_conflict TEXT, sync_attempted_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_events_room_start ON events(room_id, start_at);
CREATE TABLE IF NOT EXISTS event_versions (
    event_id TEXT NOT NULL, event_version INTEGER NOT NULL, body TEXT NOT NULL, saved_at TEXT NOT NULL,
    PRIMARY KEY (event_id, event_version)
);
CREATE TABLE IF NOT EXISTS event_sync_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT, event_id TEXT NOT NULL, event_version INTEGER NOT NULL,
    attempted_at TEXT NOT NULL, http_status INTEGER, outcome TEXT NOT NULL, detail TEXT
);
"""
# 舊版資料庫（只有 synced_version、sync_error）啟動時補上的欄位
MIGRATE_COLUMNS = {"sync_conflict": "TEXT", "sync_attempted_at": "TEXT"}

EVENT_FIELDS = ("event_id", "room_id", "start_at", "end_at", "detected_at", "features", "quality_flag", "event_version")


class EventStore:
    def __init__(self, path: str | Path, merge_gap: timedelta = timedelta(minutes=20)):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.merge_gap = merge_gap
        self._lock = threading.Lock()
        with self._conn() as c:
            c.executescript(DDL)
            have = {r[1] for r in c.execute("PRAGMA table_info(events)")}
            for col, typ in MIGRATE_COLUMNS.items():
                if col not in have:
                    c.execute(f"ALTER TABLE events ADD COLUMN {col} {typ}")

    def _conn(self):
        c = sqlite3.connect(self.path, timeout=10)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA journal_mode=WAL")
        return c

    @staticmethod
    def _to_event(row) -> dict:
        d = {k: row[k] for k in EVENT_FIELDS}
        d["features"] = json.loads(d["features"])
        return d

    # ---- 查詢（給 C） -------------------------------------------------------
    def list(self, room_id: str, limit: int = 200) -> list[dict]:
        with self._conn() as c:
            rows = c.execute("SELECT * FROM events WHERE room_id=? ORDER BY start_at DESC LIMIT ?",
                             (room_id, limit)).fetchall()
        return [self._to_event(r) for r in rows]

    def get(self, event_id: str) -> dict | None:
        with self._conn() as c:
            r = c.execute("SELECT * FROM events WHERE event_id=?", (event_id,)).fetchone()
        return self._to_event(r) if r else None

    def versions(self, event_id: str) -> list[dict]:
        with self._conn() as c:
            rows = c.execute("SELECT body FROM event_versions WHERE event_id=? ORDER BY event_version",
                             (event_id,)).fetchall()
        return [json.loads(r["body"]) for r in rows]

    def all_with_meta(self) -> list[dict]:
        with self._conn() as c:
            rows = c.execute("SELECT * FROM events ORDER BY room_id, start_at").fetchall()
        return [{"event": self._to_event(r), "meta": json.loads(r["meta"] or "{}")} for r in rows]

    # ---- 寫入（背景判定） -----------------------------------------------------
    def _match(self, c, ev: dict) -> sqlite3.Row | None:
        s = parse(ev["start_at"])
        e = parse(ev["end_at"]) if ev["end_at"] else None
        lo = fmt(s - timedelta(days=1))
        for r in c.execute("SELECT * FROM events WHERE room_id=? AND start_at>=? ORDER BY start_at",
                           (ev["room_id"], lo)):
            rs, re = parse(r["start_at"]), (parse(r["end_at"]) if r["end_at"] else None)
            overlap = (re is None or s <= re + self.merge_gap) and (e is None or rs <= e + self.merge_gap)
            if overlap or abs(rs - s) <= self.merge_gap:
                return r
        return None

    def upsert(self, detected: list[dict], now: datetime | None = None) -> dict:
        """detected：events.merge_runs 的輸出。回傳 {inserted, updated, unchanged}。"""
        now_s = fmt(now or utcnow())
        stats = {"inserted": [], "updated": [], "unchanged": 0}
        with self._lock, self._conn() as c:
            for item in detected:
                ev, meta = item["event"], item.get("meta", {})
                Event.model_validate(ev)  # 存之前先確認符合契約
                old = self._match(c, ev)
                if old is None:
                    c.execute("INSERT INTO events (event_id, room_id, start_at, end_at, detected_at, features, "
                              "quality_flag, event_version, meta, first_saved_at, updated_at) "
                              "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                              (ev["event_id"], ev["room_id"], ev["start_at"], ev["end_at"], ev["detected_at"],
                               json.dumps(ev["features"], ensure_ascii=False), ev["quality_flag"], 1,
                               json.dumps(meta, ensure_ascii=False), now_s, now_s))
                    self._save_version(c, self._to_event(c.execute("SELECT * FROM events WHERE event_id=?",
                                                                   (ev["event_id"],)).fetchone()), now_s)
                    stats["inserted"].append(ev["event_id"])
                    continue
                flag = "gap" if "gap" in (old["quality_flag"], ev["quality_flag"]) else "ok"
                if old["end_at"] == ev["end_at"] and old["quality_flag"] == flag:
                    stats["unchanged"] += 1
                    continue
                c.execute("UPDATE events SET end_at=?, quality_flag=?, event_version=event_version+1, meta=?, "
                          "updated_at=? WHERE event_id=?",
                          (ev["end_at"], flag, json.dumps(meta, ensure_ascii=False), now_s, old["event_id"]))
                self._save_version(c, self._to_event(c.execute("SELECT * FROM events WHERE event_id=?",
                                                               (old["event_id"],)).fetchone()), now_s)
                stats["updated"].append(old["event_id"])
        return stats

    @staticmethod
    def _save_version(c, ev: dict, now_s: str) -> None:
        c.execute("INSERT OR IGNORE INTO event_versions VALUES (?,?,?,?)",
                  (ev["event_id"], ev["event_version"], json.dumps(ev, ensure_ascii=False), now_s))

    # ---- 同步到 A 的進度（實際傳送在 event_sync.py） ---------------------------------
    # synced_version：A 已連續確認到第幾版（0 = 還沒有）。只會一版一版往上加；
    # A 回報版本缺口時才往回調。sync_conflict 非空代表 A 回 409 衝突，該事件暫停同步。

    def pending_sync(self) -> list[dict]:
        """尚未同步完成、也沒有被衝突暫停的事件（舊到新）。"""
        with self._conn() as c:
            rows = c.execute("SELECT event_id, event_version, synced_version FROM events "
                             "WHERE synced_version < event_version AND sync_conflict IS NULL "
                             "ORDER BY start_at, event_id").fetchall()
        return [dict(r) for r in rows]

    def version_body(self, event_id: str, version: int) -> str | None:
        """某一版保存當下的 JSON 原文。重送時用同一份文字，A 才能判斷「內容完全相同」。"""
        with self._conn() as c:
            r = c.execute("SELECT body FROM event_versions WHERE event_id=? AND event_version=?",
                          (event_id, version)).fetchone()
        return r["body"] if r else None

    def mark_synced(self, event_id: str, version: int, now_s: str) -> bool:
        """A 確認第 version 版。只有在前一版已確認時才前進，避免跳版。"""
        with self._lock, self._conn() as c:
            cur = c.execute("UPDATE events SET synced_version=?, sync_error=NULL, sync_attempted_at=? "
                            "WHERE event_id=? AND synced_version=? AND event_version>=?",
                            (version, now_s, event_id, version - 1, version))
        return cur.rowcount == 1

    def mark_error(self, event_id: str, error: str, now_s: str) -> None:
        """暫時性失敗（斷線、逾時、5xx、非預期狀態碼）：保留進度，下次重送同一版。"""
        with self._lock, self._conn() as c:
            c.execute("UPDATE events SET sync_error=?, sync_attempted_at=? WHERE event_id=?",
                      (error, now_s, event_id))

    def mark_conflict(self, event_id: str, detail: dict, now_s: str) -> None:
        """A 回 409 衝突：記錄 A 的回應，保留原進度，暫停這個事件的後續版本。"""
        with self._lock, self._conn() as c:
            c.execute("UPDATE events SET sync_conflict=?, sync_error=NULL, sync_attempted_at=? WHERE event_id=?",
                      (json.dumps(detail, ensure_ascii=False), now_s, event_id))

    def rewind_sync(self, event_id: str, confirmed_version: int, now_s: str) -> bool:
        """A 表示只連續保存到 confirmed_version（例如版本缺口），從下一版重新補送。"""
        with self._lock, self._conn() as c:
            cur = c.execute("UPDATE events SET synced_version=?, sync_attempted_at=? "
                            "WHERE event_id=? AND ? >= 0 AND ? < synced_version + 1 AND ? < event_version",
                            (confirmed_version, now_s, event_id, confirmed_version, confirmed_version,
                             confirmed_version))
        return cur.rowcount == 1

    def resume_sync(self, event_id: str) -> bool:
        """人工處理衝突後解除暫停；下一輪從 synced_version + 1 重送。"""
        with self._lock, self._conn() as c:
            cur = c.execute("UPDATE events SET sync_conflict=NULL, sync_error=NULL WHERE event_id=?", (event_id,))
        return cur.rowcount == 1

    def log_sync(self, event_id: str, version: int, now_s: str, http_status: int | None, outcome: str,
                 detail: str | None = None) -> None:
        with self._conn() as c:
            c.execute("INSERT INTO event_sync_log (event_id, event_version, attempted_at, http_status, outcome, detail) "
                      "VALUES (?,?,?,?,?,?)", (event_id, version, now_s, http_status, outcome, detail))

    def sync_status(self, limit: int = 100) -> dict:
        """給 /internal/events/sync 與 /health：哪些事件還沒同步、哪些被衝突暫停。"""
        with self._conn() as c:
            rows = c.execute("SELECT event_id, room_id, event_version, synced_version, sync_error, sync_conflict, "
                             "sync_attempted_at FROM events WHERE synced_version < event_version "
                             "OR sync_conflict IS NOT NULL ORDER BY start_at, event_id").fetchall()
            total = c.execute("SELECT COUNT(*) FROM events").fetchone()[0]
            recent = c.execute("SELECT event_id, event_version, attempted_at, http_status, outcome, detail "
                               "FROM event_sync_log ORDER BY id DESC LIMIT 20").fetchall()
        items = []
        for r in rows:
            d = dict(r)
            d["sync_conflict"] = json.loads(d["sync_conflict"]) if d["sync_conflict"] else None
            d["state"] = "conflict" if d["sync_conflict"] else ("error" if d["sync_error"] else "pending")
            d["pending_versions"] = list(range(d["synced_version"] + 1, d["event_version"] + 1))
            items.append(d)
        return {
            "events_total": total,
            "events_synced": total - len(items),
            "events_pending": sum(i["state"] == "pending" for i in items),
            "events_error": sum(i["state"] == "error" for i in items),
            "events_conflict": sum(i["state"] == "conflict" for i in items),
            "versions_pending": sum(len(i["pending_versions"]) for i in items),
            "items": items[:limit],
            "recent_attempts": [dict(r) for r in recent],
        }

"""B 的事件儲存與版本管理（SQLite，在 B_DATA_DIR/b_events.db）。

- 每次重新判定時，用「同房間、時間重疊或開始時間在合併間隔內」比對已存事件，沿用原 event_id。
- features 是判斷當下的值，第一次保存後不再改。
- end_at 或 quality_flag 改變時，event_version + 1，舊版本保留在 event_versions。
- EVENT_SINK=a_api 時，把尚未同步的版本 PUT 到 A（冪等；A 回 409 代表 A 已有較新版本）。
"""
from __future__ import annotations

import json
import sqlite3
import threading
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path

from b_analytics.contracts import Event
from b_analytics.timeutil import fmt, parse, utcnow

DDL = """
CREATE TABLE IF NOT EXISTS events (
    event_id TEXT PRIMARY KEY, room_id TEXT NOT NULL, start_at TEXT NOT NULL, end_at TEXT,
    detected_at TEXT NOT NULL, features TEXT NOT NULL, quality_flag TEXT NOT NULL,
    event_version INTEGER NOT NULL, meta TEXT, first_saved_at TEXT NOT NULL, updated_at TEXT NOT NULL,
    synced_version INTEGER NOT NULL DEFAULT 0, sync_error TEXT
);
CREATE INDEX IF NOT EXISTS idx_events_room_start ON events(room_id, start_at);
CREATE TABLE IF NOT EXISTS event_versions (
    event_id TEXT NOT NULL, event_version INTEGER NOT NULL, body TEXT NOT NULL, saved_at TEXT NOT NULL,
    PRIMARY KEY (event_id, event_version)
);
"""

EVENT_FIELDS = ("event_id", "room_id", "start_at", "end_at", "detected_at", "features", "quality_flag", "event_version")


class EventStore:
    def __init__(self, path: str | Path, merge_gap: timedelta = timedelta(minutes=20)):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.merge_gap = merge_gap
        self._lock = threading.Lock()
        with self._conn() as c:
            c.executescript(DDL)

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
                    c.execute("INSERT INTO events VALUES (?,?,?,?,?,?,?,?,?,?,?,0,NULL)",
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

    # ---- 同步到 A ------------------------------------------------------------
    def sync_to_a(self, put_url: str, timeout: float = 4.0) -> dict:
        """PUT {put_url 中的 {id}} 。2xx 記為已同步；409 表示 A 已有相同或較新版本，也記為已同步。"""
        done, failed = 0, 0
        with self._lock, self._conn() as c:
            rows = c.execute("SELECT * FROM events WHERE synced_version < event_version").fetchall()
            for r in rows:
                ev = self._to_event(r)
                url = put_url.replace("{id}", urllib.request.quote(ev["event_id"], safe=""))
                req = urllib.request.Request(url, method="PUT", data=json.dumps(ev, ensure_ascii=False).encode(),
                                             headers={"Content-Type": "application/json"})
                err = None
                try:
                    with urllib.request.urlopen(req, timeout=timeout):
                        pass
                except urllib.error.HTTPError as e:
                    if e.code != 409:
                        err = f"HTTP {e.code}"
                except Exception as e:  # noqa: BLE001
                    err = type(e).__name__
                if err:
                    failed += 1
                    c.execute("UPDATE events SET sync_error=? WHERE event_id=?", (err, ev["event_id"]))
                else:
                    done += 1
                    c.execute("UPDATE events SET synced_version=?, sync_error=NULL WHERE event_id=?",
                              (ev["event_version"], ev["event_id"]))
        return {"synced": done, "failed": failed}

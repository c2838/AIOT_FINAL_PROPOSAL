"""A 端事件寫入端點的參考樁（依《B 到 A 候選事件同步契約確認稿》）。

只給 B 的測試用，不是 A 的正式程式；A 實作時可以對照這裡的判斷順序與 SQL。
跑在真的 HTTP 上（ThreadingHTTPServer + SQLite），B 用和正式環境相同的 urllib 程式碼呼叫。

PUT /api/events/{event_id}
    路徑與 JSON 的 event_id 不一致、event_version 不是正整數 → 422
    已有同 ID 同版本：內容完全相同 → 204（無內容）；不同 → 409 event_version_conflict
    新版本剛好是已保存最新版 + 1 → 保存；第 1 版 201，之後 200
    跳版（例如只有第 1 版卻收到第 3 版）→ 409 event_version_gap，附 expected_version（提案，待 A、B 定案）
GET /api/events/{event_id}            最新版本，查無 404
GET /api/events/{event_id}/versions   全部版本，由小到大
"""
from __future__ import annotations

import json
import sqlite3
import threading
import urllib.parse
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

DDL = """
CREATE TABLE IF NOT EXISTS event_versions (
    event_id TEXT NOT NULL, event_version INTEGER NOT NULL, room_id TEXT NOT NULL,
    body TEXT NOT NULL, saved_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    PRIMARY KEY (event_id, event_version)
);
"""


def canonical(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


class AEventStub:
    def __init__(self, db_path: Path, port: int = 0):
        self.db_path = Path(db_path)
        with closing(sqlite3.connect(self.db_path)) as db:
            db.executescript(DDL)
        self.port = port
        self.mode = "ok"            # ok｜drop_after_write（寫入後不回應就斷線）｜unavailable（503）
        self.drop_versions: set[tuple[str, int]] | None = None   # 只對這些版本 drop；None = 全部
        self.requests: list[tuple[str, int | None, int]] = []    # (event_id, version, status)
        self._server: ThreadingHTTPServer | None = None
        self._lock = threading.Lock()

    # ---- 啟停（模擬 A 離線與恢復） ---------------------------------------------
    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def put_url(self) -> str:
        return self.base_url + "/api/events/{id}"

    def start(self) -> "AEventStub":
        stub = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):  # 測試時不要印存取紀錄
                pass

            def do_PUT(self):
                stub._put(self)

            def do_GET(self):
                stub._get(self)

        ThreadingHTTPServer.allow_reuse_address = True
        self._server = ThreadingHTTPServer(("127.0.0.1", self.port), Handler)
        self.port = self._server.server_address[1]
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        return self

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None

    # ---- 查詢（給測試斷言） ----------------------------------------------------
    def versions(self, event_id: str) -> list[dict]:
        with closing(sqlite3.connect(self.db_path)) as db:
            rows = db.execute("SELECT body FROM event_versions WHERE event_id=? ORDER BY event_version",
                              (event_id,)).fetchall()
        return [json.loads(r[0]) for r in rows]

    def latest(self, event_id: str) -> dict | None:
        v = self.versions(event_id)
        return v[-1] if v else None

    def row_count(self, event_id: str, version: int) -> int:
        with closing(sqlite3.connect(self.db_path)) as db:
            return db.execute("SELECT COUNT(*) FROM event_versions WHERE event_id=? AND event_version=?",
                              (event_id, version)).fetchone()[0]

    def seed(self, event: dict) -> None:
        with closing(sqlite3.connect(self.db_path)) as db, db:
            db.execute("INSERT INTO event_versions (event_id, event_version, room_id, body) VALUES (?,?,?,?)",
                       (event["event_id"], event["event_version"], event["room_id"], canonical(event)))

    def delete_version(self, event_id: str, version: int) -> None:
        with closing(sqlite3.connect(self.db_path)) as db, db:
            db.execute("DELETE FROM event_versions WHERE event_id=? AND event_version=?", (event_id, version))

    # ---- HTTP ------------------------------------------------------------------
    @staticmethod
    def _send(h, status: int, payload=None) -> None:
        body = b"" if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
        h.send_response(status)
        if payload is not None:
            h.send_header("Content-Type", "application/json; charset=utf-8")
        h.send_header("Content-Length", str(len(body)))
        h.end_headers()
        if body:
            h.wfile.write(body)

    def _event_id_from_path(self, path: str, suffix: str = "") -> str | None:
        prefix = "/api/events/"
        path = urllib.parse.urlsplit(path).path
        if not path.startswith(prefix) or not path.endswith(suffix):
            return None
        raw = path[len(prefix):len(path) - len(suffix)] if suffix else path[len(prefix):]
        return urllib.parse.unquote(raw) if raw and "/" not in raw else None

    def _get(self, h) -> None:
        eid = self._event_id_from_path(h.path, "/versions")
        if eid is not None:
            v = self.versions(eid)
            return self._send(h, 200 if v else 404, v or {"code": "missing"})
        eid = self._event_id_from_path(h.path)
        e = self.latest(eid) if eid else None
        return self._send(h, 200 if e else 404, e or {"code": "missing"})

    def _put(self, h) -> None:
        length = int(h.headers.get("Content-Length") or 0)
        raw = h.rfile.read(length)
        eid = self._event_id_from_path(h.path)
        if self.mode == "unavailable":
            self.requests.append((eid, None, 503))
            return self._send(h, 503, {"code": "storage_unavailable", "message": "SQLite 暫時無法寫入"})
        try:
            ev = json.loads(raw)
            ver = ev["event_version"]
            if eid is None or ev.get("event_id") != eid or type(ver) is not int or ver < 1:
                raise ValueError
        except (ValueError, KeyError, TypeError):
            self.requests.append((eid, None, 422))
            return self._send(h, 422, {"code": "invalid_event", "message": "路徑與內容的 event_id 必須一致"})

        with self._lock, closing(sqlite3.connect(self.db_path)) as db, db:
            same = db.execute("SELECT body FROM event_versions WHERE event_id=? AND event_version=?",
                              (eid, ver)).fetchone()
            latest = db.execute("SELECT COALESCE(MAX(event_version), 0) FROM event_versions WHERE event_id=?",
                                (eid,)).fetchone()[0]
            if same is not None:
                status, payload = (204, None) if same[0] == canonical(ev) else (409, {
                    "code": "event_version_conflict", "message": "A 已保存同一版本但內容不同",
                    "event_id": eid, "event_version": ver})
            elif ver != latest + 1:
                status, payload = 409, {"code": "event_version_gap", "message": "前一版尚未保存",
                                        "event_id": eid, "event_version": ver, "expected_version": latest + 1}
            else:
                db.execute("INSERT INTO event_versions (event_id, event_version, room_id, body) VALUES (?,?,?,?)",
                           (eid, ver, ev["room_id"], canonical(ev)))
                status, payload = (201 if ver == 1 else 200), ev
        self.requests.append((eid, ver, status))

        drop = self.mode == "drop_after_write" and (self.drop_versions is None or (eid, ver) in self.drop_versions)
        if drop and status in (200, 201):
            h.close_connection = True      # 已寫入 SQLite，但回應在路上遺失
            h.connection.shutdown(2)
            return
        self._send(h, status, payload)

"""B → A 候選事件同步：確認稿的驗收案例（真的 HTTP，A 端用 tests/a_event_stub.py）。"""
import json
import sqlite3
import threading
import time
from contextlib import closing
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from b_analytics.config import Settings
from b_analytics.event_store import EventStore
from b_analytics.event_sync import SyncRunner, sync_once
from b_analytics.service import create_app
from b_analytics.sources import CsvSource
from b_analytics.timeutil import fmt, parse
from tests.a_event_stub import AEventStub
from tests.conftest import FIX, ROOT

FEATURES = {"feature_version": "b-features/1", "detector_version": "events/2.0.0", "config_version": "cfg-test",
            "temperature_delta_c": -0.95, "relative_humidity_delta_pct_points": 3.55}


def ev(start="2026-12-03T17:53:59.335Z", end=None, flag="ok", room="room-01"):
    eid = f"evt-{room}-" + start[:19].replace("-", "").replace(":", "") + "Z"
    detected = fmt(parse(start) + timedelta(minutes=13, seconds=30))
    return {"event": {"event_id": eid, "room_id": room, "start_at": start, "end_at": end, "detected_at": detected,
                      "features": FEATURES, "quality_flag": flag, "event_version": 1}, "meta": {}}


def ends_for(start):
    """v1 進行中 → v2 結束 → v3 又延續 → v4 結束（實測 12/03 除濕機關閉後的事件就是這樣）。"""
    s = parse(start)
    return [None, fmt(s + timedelta(minutes=20)), None, fmt(s + timedelta(minutes=37, seconds=30))]


def make_versions(store, start="2026-12-03T17:53:59.335Z", n=3):
    eid = None
    for end in ends_for(start)[:n]:
        r = store.upsert([ev(start, end)])
        eid = eid or r["inserted"][0]
    assert store.get(eid)["event_version"] == n
    return eid


def bump(store, start="2026-12-03T17:53:59.335Z", version=2):
    """把事件推進到第 version 版（end_at 依 ends_for 的順序變化）。"""
    store.upsert([ev(start, ends_for(start)[version - 1])])


@pytest.fixture
def a(tmp_path):
    stub = AEventStub(tmp_path / "a_events.sqlite3").start()
    yield stub
    stub.stop()


@pytest.fixture
def store(tmp_path):
    return EventStore(tmp_path / "b_events.db")


def synced(store, eid):
    with closing(sqlite3.connect(store.path)) as c:
        return c.execute("SELECT synced_version FROM events WHERE event_id=?", (eid,)).fetchone()[0]


def put_log(a, eid):
    return [(v, s) for e, v, s in a.requests if e == eid]


# ---- 驗收案例 1：A 有第 1 版，離線期間 B 產生第 2、3 版 ------------------------------

def test_offline_then_resync_sends_2_then_3(tmp_path, a, store):
    eid = make_versions(store, n=1)
    assert sync_once(store, a.put_url)["versions_confirmed"] == 1
    a.stop()                                              # A 離線
    bump(store, version=2)                                # 第 2 版
    bump(store, version=3)                                # 第 3 版
    r = sync_once(store, a.put_url, timeout=1)
    assert r["a_unavailable"] and r["versions_confirmed"] == 0 and synced(store, eid) == 1
    a.start()                                             # A 恢復（同一埠）
    r = sync_once(store, a.put_url)
    assert r["versions_confirmed"] == 2 and r["remaining"]["versions_pending"] == 0
    assert put_log(a, eid) == [(1, 201), (2, 200), (3, 200)]
    assert a.latest(eid)["event_version"] == 3
    assert [v["event_version"] for v in a.versions(eid)] == [1, 2, 3]
    assert a.versions(eid) == store.versions(eid)         # A 保存的每一版和 B 的版本表一字不差


# ---- 驗收案例 2：A 寫入第 2 版後回應遺失 ---------------------------------------------

def test_lost_response_then_204(a, store):
    eid = make_versions(store, n=3)
    a.mode, a.drop_versions = "drop_after_write", {(eid, 2)}
    r = sync_once(store, a.put_url, timeout=2)
    assert r["a_unavailable"]["event_version"] == 2 and synced(store, eid) == 1   # B 沒收到確認
    assert a.row_count(eid, 2) == 1                                                # 但 A 已寫入
    a.mode = "ok"
    r = sync_once(store, a.put_url)
    assert put_log(a, eid) == [(1, 201), (2, 200), (2, 204), (3, 200)]
    assert a.row_count(eid, 2) == 1 and synced(store, eid) == 3 and r["remaining"]["versions_pending"] == 0


# ---- 驗收案例 3：同 ID、同版本、不同內容 ----------------------------------------------

def test_conflict_is_recorded_and_pauses_event(a, store):
    eid = make_versions(store, n=2)
    other = {**store.versions(eid)[0], "detected_at": "2026-12-03T18:09:00.000Z"}  # A 手上的第 1 版內容不同
    a.seed(other)
    r = sync_once(store, a.put_url)
    assert r["conflicts"] == [{"event_id": eid, "event_version": 1, "code": "event_version_conflict"}]
    assert synced(store, eid) == 0                           # 不標記為已確認，原進度保留
    assert a.versions(eid) == [other]                        # A 的原內容仍可查到
    assert put_log(a, eid) == [(1, 409)]                     # 第 2 版暫停，沒有送出
    sync_once(store, a.put_url)
    assert put_log(a, eid) == [(1, 409)]                     # 下一輪也不重送
    st = store.sync_status()
    assert st["events_conflict"] == 1 and st["items"][0]["state"] == "conflict"
    assert st["items"][0]["sync_conflict"]["response"]["code"] == "event_version_conflict"
    # 人工處理：A 刪掉錯誤的保存後解除暫停
    a.delete_version(eid, 1)
    assert store.resume_sync(eid)
    sync_once(store, a.put_url)
    assert synced(store, eid) == 2 and [v["event_version"] for v in a.versions(eid)] == [1, 2]


# ---- 驗收案例 4：A 離線期間有兩個事件待同步 -------------------------------------------

def test_two_events_each_complete(a, store):
    e1 = make_versions(store, "2026-12-03T17:53:59.335Z", n=1)
    e2 = store.upsert([ev("2026-12-05T07:36:10.970Z")])["inserted"][0]
    sync_once(store, a.put_url)
    a.stop()
    bump(store, "2026-12-03T17:53:59.335Z", 2)
    bump(store, "2026-12-03T17:53:59.335Z", 3)
    bump(store, "2026-12-05T07:36:10.970Z", 2)
    a.start()
    sync_once(store, a.put_url)
    assert [v["event_version"] for v in a.versions(e1)] == [1, 2, 3]
    assert [v["event_version"] for v in a.versions(e2)] == [1, 2]
    assert store.sync_status()["versions_pending"] == 0


# ---- 確認稿第 3 點：A 收到第 3 版但第 2 版尚未保存（提案：409 event_version_gap） ----------

def test_gap_rewinds_to_expected_version(a, store):
    eid = make_versions(store, n=3)
    sync_once(store, a.put_url)
    a.delete_version(eid, 3)
    a.delete_version(eid, 2)                     # 例如 A 從備份還原，只剩第 1 版
    bump(store, version=4)                       # B 產生第 4 版，從 synced_version=3 接著送
    r = sync_once(store, a.put_url)
    assert r["rewinds"] == [{"event_id": eid, "sent": 4, "expected_version": 2}]
    assert put_log(a, eid)[-4:] == [(4, 409), (2, 200), (3, 200), (4, 200)]
    assert [v["event_version"] for v in a.versions(eid)] == [1, 2, 3, 4]
    assert a.row_count(eid, 2) == 1


def test_5xx_keeps_pending_and_does_not_204_unsaved(a, store):
    eid = make_versions(store, n=2)
    a.mode = "unavailable"
    r = sync_once(store, a.put_url)
    assert r["a_unavailable"]["error"] == "HTTP 503" and synced(store, eid) == 0
    assert store.sync_status()["items"][0]["state"] == "error"
    a.mode = "ok"
    sync_once(store, a.put_url)
    assert synced(store, eid) == 2 and [s for _, s in put_log(a, eid)] == [503, 201, 200]


def test_body_is_identical_on_retry(a, store):
    """重送用的是版本表裡的原文，不會因重新序列化而變成「內容不同」。"""
    eid = make_versions(store, n=1)
    body = store.version_body(eid, 1)
    assert json.loads(body) == store.versions(eid)[0]
    sync_once(store, a.put_url)
    with closing(sqlite3.connect(store.path)) as c:       # 假裝 B 沒收到確認
        c.execute("UPDATE events SET synced_version=0 WHERE event_id=?", (eid,))
        c.commit()
    sync_once(store, a.put_url)
    assert put_log(a, eid) == [(1, 201), (1, 204)]


def test_runner_coalesces_concurrent_triggers(a, store):
    eids = [make_versions(store, f"2026-12-0{d}T17:53:59.335Z", n=4) for d in (1, 2, 3)]
    runner = SyncRunner(store, a.put_url)
    ts = [threading.Thread(target=runner.run, args=("t",)) for _ in range(5)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    for eid in eids:
        assert [v for v, s in put_log(a, eid) if s in (200, 201)] == [1, 2, 3, 4]   # 每版只保存一次、依序
    assert store.sync_status()["versions_pending"] == 0


def test_old_database_is_migrated(tmp_path):
    p = tmp_path / "old.db"
    with closing(sqlite3.connect(p)) as c:
        c.executescript("""CREATE TABLE events (
            event_id TEXT PRIMARY KEY, room_id TEXT NOT NULL, start_at TEXT NOT NULL, end_at TEXT,
            detected_at TEXT NOT NULL, features TEXT NOT NULL, quality_flag TEXT NOT NULL,
            event_version INTEGER NOT NULL, meta TEXT, first_saved_at TEXT NOT NULL, updated_at TEXT NOT NULL,
            synced_version INTEGER NOT NULL DEFAULT 0, sync_error TEXT);""")
    st = EventStore(p)
    make_versions(st, n=2)
    assert st.sync_status()["versions_pending"] == 2


# ---- 服務端點：補送入口、定期同步、狀態 -------------------------------------------------

class EmptySource:
    name = "empty"

    def history(self, room_id, start, end):
        return []


class ListSource:
    name = "list"

    def __init__(self, rows):
        self.rows, self.ts = rows, [parse(r["measured_at"]) for r in rows]

    def history(self, room_id, start, end):
        return [r for r, t in zip(self.rows, self.ts) if r["room_id"] == room_id and start <= t < end]


def b_app(tmp_path, a, store, **kw):
    s = Settings(data_dir=str(tmp_path), event_poll_s=0, event_sink="a_api", a_event_put_url=a.put_url, **kw)
    return create_app(s, source=EmptySource(), store=store, start_worker=False)


def wait_idle(client, min_runs=1, headers=None, timeout=10):
    t0 = time.time()
    while time.time() - t0 < timeout:
        r = client.get("/internal/events/sync", headers=headers).json()
        if r["runner"]["runs"] >= min_runs and not r["runner"]["running"]:
            return r
        time.sleep(0.05)
    raise AssertionError("resync did not finish")


def test_resync_endpoint_after_a_recovers(tmp_path, a, store):
    app = b_app(tmp_path, a, store)
    eid = make_versions(store, n=1)
    a.stop()
    bump(store, version=2)
    bump(store, version=3)
    with TestClient(app) as c:
        a.start()
        r = c.post("/internal/events/resync")             # A 恢復後通知 B
        assert r.status_code == 202 and r.json()["accepted"] is True
        st = wait_idle(c)
        assert st["versions_pending"] == 0 and st["runner"]["last_trigger"] == "resync"
        assert c.get("/api/v1/health").json()["event_sync"]["versions_pending"] == 0
    assert [v["event_version"] for v in a.versions(eid)] == [1, 2, 3]


def test_periodic_sync_without_notification(tmp_path, a, store):
    """A 沒有通知 B：背景判定每一輪也會補送（即使量測讀不到）。"""
    app = b_app(tmp_path, a, store)
    eid = make_versions(store, n=3)
    a.stop()
    res = app.state.worker.run_once()
    assert res["sync_to_a"]["a_unavailable"]
    a.start()
    res = app.state.worker.run_once()
    assert res["sync_to_a"]["versions_confirmed"] == 3
    assert [v["event_version"] for v in a.versions(eid)] == [1, 2, 3]


def test_resync_wait_resume_and_token(tmp_path, a, store):
    app = b_app(tmp_path, a, store, b_internal_token="s3cret")
    eid = make_versions(store, n=1)
    a.seed({**store.versions(eid)[0], "detected_at": "2026-12-03T18:09:00.000Z"})
    h = {"X-B-Internal-Token": "s3cret"}
    with TestClient(app) as c:
        assert c.post("/internal/events/resync").status_code == 403
        r = c.post("/internal/events/resync", params={"wait": "true"}, headers=h)
        assert r.status_code == 200 and r.json()["conflicts"][0]["code"] == "event_version_conflict"
        st = c.get("/internal/events/sync", headers=h).json()
        assert st["events_conflict"] == 1 and st["items"][0]["pending_versions"] == [1]
        a.delete_version(eid, 1)
        runs = st["runner"]["runs"]
        assert c.post(f"/internal/events/{eid}/sync/resume", headers=h).status_code == 200
        assert c.post("/internal/events/evt-none/sync/resume", headers=h).status_code == 404
        wait_idle(c, runs + 1, h)
        assert c.get("/internal/events/sync", headers=h).json()["events_synced"] == 1


def test_resync_disabled_returns_503(tmp_path, store):
    s = Settings(data_dir=str(tmp_path), event_poll_s=0, event_sink="b_store")
    app = create_app(s, source=EmptySource(), store=store, start_worker=False)
    with TestClient(app) as c:
        r = c.post("/internal/events/resync")
        assert r.status_code == 503 and r.json()["error"]["code"] == "sync_disabled"
        assert c.get("/api/v1/health").json()["event_sync"]["enabled"] is False


# ---- 實測資料：12/03 除濕機關閉後的事件（第 1～4 版），A 在第 1 版之後離線 ---------------------

REAL = FIX / "measurements-20261203T1030Z-1900Z.csv"
SAMPLES = ROOT / "docs" / "examples" / "sync"


def test_real_measurements_offline_resync_matches_samples(tmp_path, a, store):
    rows = CsvSource(REAL).rows()
    eid = "evt-room-01-20261203T175359Z"
    app = b_app(tmp_path, a, store)
    worker = app.state.worker
    worker.source = ListSource(rows)
    now = parse("2026-12-03T16:55:39.591Z")

    def replay_until(t):
        nonlocal now
        while now <= parse(t):
            worker.run_once(now)
            now += timedelta(minutes=1)

    replay_until("2026-12-03T18:09:00Z")           # 第 1 版產生並同步
    assert [v["event_version"] for v in a.versions(eid)] == [1]
    a.stop()                                       # A 離線
    replay_until("2026-12-03T18:28:00Z")           # 期間 B 產生第 2、3 版
    assert store.get(eid)["event_version"] == 3 and synced(store, eid) == 1
    a.start()                                      # A 恢復並通知 B
    with TestClient(app) as c:
        assert c.post("/internal/events/resync", params={"wait": "true"}).json()["versions_confirmed"] == 2
        assert [v["event_version"] for v in a.versions(eid)] == [1, 2, 3]
        assert a.latest(eid)["event_version"] == 3
    replay_until("2026-12-03T18:40:00Z")           # 第 4 版照常同步
    for v in a.versions(eid):                      # A 保存的內容 = 聯測樣本檔
        sample = json.loads((SAMPLES / f"{eid}.v{v['event_version']}.json").read_text(encoding="utf-8"))
        assert v == sample
    assert [v["event_version"] for v in a.versions(eid)] == [1, 2, 3, 4]
    assert [v for v, s in put_log(a, eid)] == [1, 2, 3, 4]   # 每版各送一次（離線時沒有連上 A）

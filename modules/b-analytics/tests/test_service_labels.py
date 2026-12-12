import hashlib
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from b_analytics import contracts
from b_analytics.config import Settings
from b_analytics.contracts import Advice, Event, Weather
from b_analytics.event_store import EventStore
from b_analytics.forecast import ForecastService
from b_analytics.labels import link_labels, latest_versions
from b_analytics.service import create_app
from b_analytics.sources import CsvSource
from b_analytics.timeutil import fmt, parse
from experiments.evaluate import compare_classifiers, detector_coverage, metrics, time_split
from tests.conftest import DAY1, ac_drop, series


class ListSource:
    name = "list"

    def __init__(self, rows):
        self.rows = rows

    def history(self, room_id, start, end):
        return [r for r in self.rows if r["room_id"] == room_id and start <= parse(r["measured_at"]) < end]


@pytest.fixture
def client(tmp_path, cwa_bytes):
    rows = series(120, ac_drop)
    s = Settings(data_dir=str(tmp_path), event_poll_s=0, room_ids=["room-01"])
    app = create_app(s, source=ListSource(rows), store=EventStore(tmp_path / "e.db"),
                     forecast=ForecastService("k", None, fetcher=lambda u, t: cwa_bytes), start_worker=False)
    app.state.rows = rows
    with TestClient(app) as c:
        c.app_ = app
        yield c


def test_weather_endpoint(client):
    r = client.get("/api/v1/weather", params={"location_id": "臺中市南區", "target_time": "2026-11-19T10:00:00.000Z"})
    assert r.status_code == 200
    w = Weather.model_validate_json(r.text)
    assert w.valid_from <= parse("2026-11-19T10:00:00Z") < w.valid_to
    assert r.json()["valid_from"].endswith(".000Z")
    r = client.get("/api/v1/weather", params={"location_id": "臺中市不存在區", "target_time": "2026-11-19T10:00:00Z"})
    assert r.status_code == 404 and r.json()["error"]["code"] == "missing"
    assert client.get("/api/v1/weather", params={"location_id": "臺中市南區", "target_time": "明天"}).status_code == 422


def test_events_endpoints(client):
    assert client.get("/api/v1/events", params={"room_id": "room-01"}).json() == []
    res = client.post("/api/v1/events/detect", params={"at": "2026-12-02T04:00:00Z"}).json()
    assert len(res["room-01"]["inserted"]) == 1
    items = client.get("/api/v1/events", params={"room_id": "room-01", "since_hours": 24 * 30}).json()
    assert len(items) == 1
    ev = Event.model_validate(items[0])
    one = client.get(f"/api/v1/events/{ev.event_id}")
    assert one.status_code == 200 and Event.model_validate_json(one.text) == ev
    assert client.get("/api/v1/events/evt-none").status_code == 404
    assert client.get(f"/api/v1/events/{ev.event_id}/versions").json()[0]["event_version"] == 1
    # 預設只回最近 24 小時（C 的事件工具上限 10 筆）
    assert client.get("/api/v1/events", params={"room_id": "room-01"}).json() == []
    h = client.get("/api/v1/health").json()
    assert h["worker"]["runs"] == 1 and h["worker"]["last_error"] is None


def test_advice_endpoint_reads_trend_from_a(client):
    rows = client.app_.state.rows
    last = rows[-1]
    body = {"intent": "indoor", "weather": None, "device_state": None, "preferences": None,
            "indoor": {**last, "is_stale": False}}
    r = client.post("/api/v1/advice", json=body)
    assert r.status_code == 200
    a = Advice.model_validate_json(r.text)
    assert a.status == "ok" and any(e.source.startswith("B 趨勢") for e in a.evidence)
    bad = client.post("/api/v1/advice", json={**body, "extra": 1})
    assert bad.status_code == 422


def test_day1_through_service(tmp_path, cwa_bytes):
    s = Settings(data_dir=str(tmp_path), event_poll_s=0)
    app = create_app(s, source=CsvSource(DAY1), store=EventStore(tmp_path / "e.db"),
                     forecast=ForecastService("k", None, fetcher=lambda u, t: cwa_bytes), start_worker=False)
    with TestClient(app) as c:
        app.state.worker.run_once(now=parse("2026-12-02T18:57:00Z"))
        h = c.get("/api/v1/health").json()["worker"]["last_result"]["room-01"]
        assert 715 <= h["rows"] == h["valid"] <= 720 and h["events_in_window"] == 0   # 6 小時約 720 筆


# ---- 契約一致性 -----------------------------------------------------------------

def test_vendored_c_models_unchanged():
    p = Path(contracts.__file__).with_name("_c_models.py")
    assert hashlib.sha256(p.read_bytes()).hexdigest() == contracts.C_MODELS_SHA256


def test_c_models_match_repo_if_present():
    c = Path(__file__).resolve().parents[2] / "c-web-agent" / "backend" / "app" / "models" / "__init__.py"
    if not c.exists():
        pytest.skip("repo 內沒有 C 模組（C 的 PR 合併後自動檢查）")
    assert hashlib.sha256(c.read_bytes()).hexdigest() == contracts.C_MODELS_SHA256, \
        "C 的資料模型已更新：請重新複製到 b_analytics/_c_models.py 並檢查 B 的輸出"


# ---- 標記與評估 -----------------------------------------------------------------

EV = [{"event_id": f"e{i}", "room_id": "room-01", "start_at": f"2026-12-02T0{i}:00:00.000Z",
       "detected_at": f"2026-12-02T0{i}:10:00.000Z", "end_at": None, "quality_flag": "ok", "event_version": 1,
       "features": {}} for i in range(6)]


def fb(eid, status, label=None, v=2, replied="2026-12-02T09:00:00.000Z", fid=None):
    return {"feedback_id": fid or f"fb-{eid}", "event_id": eid, "status": status, "operation_label": label,
            "feedback_version": v, "replied_at": replied if status in ("confirmed", "uncertain") else None}


def test_labels_from_a_v1():
    feedback = [fb("e0", "pending", v=1), fb("e0", "confirmed", "ac", v=2), fb("e0", "confirmed", "mixed", v=3),
                fb("e1", "uncertain"), fb("e2", "expired"),
                fb("e3", "confirmed", "none", fid="a"), fb("e3", "confirmed", "ac", fid="b", replied="2026-12-02T03:30:00.000Z"),
                fb("e5", "confirmed", "dehumidifier")]
    logs = [{"operation_id": "op1", "room_id": "room-01", "operation_at": "2026-12-02T04:05:00.000Z",
             "operation_label": "ac", "action": "on"},
            {"operation_id": "op2", "room_id": "room-01", "operation_at": "2026-12-02T04:06:00.000Z",
             "operation_label": "window", "action": "open"},
            {"operation_id": "op3", "room_id": "room-01", "operation_at": "2026-12-02T05:10:00.000Z",
             "operation_label": "ac", "action": "off"}]
    assert len(latest_versions(feedback)) == 6
    lab = {e["event_id"]: e["label"] for e in link_labels(EV, feedback, logs)}
    assert lab == {"e0": "mixed", "e1": "unknown", "e2": "unknown", "e3": "none", "e4": "mixed", "e5": "conflict"}


def test_none_log_must_cover_event():
    log = [{"operation_id": "n1", "room_id": "room-01", "operation_at": "2026-12-02T00:30:00.000Z",
            "observation_end_at": "2026-12-02T02:05:00.000Z", "operation_label": "none", "action": None}]
    lab = {e["event_id"]: e["label"] for e in link_labels(EV[:3], [], log)}
    assert lab == {"e0": "unknown", "e1": "none", "e2": "unknown"}


def test_split_metrics_and_small_sample():
    tr, te, cut = time_split([{"start_at": f"2026-12-{d:02d}"} for d in range(1, 21)])
    assert len(te) == 6 and max(e["start_at"] for e in tr) < cut
    m = metrics([1, 1, 0, 0], [1, 0, 0, 0], [0, 1])
    assert m["confusion_matrix"] == [[2, 0], [1, 1]] and m["per_class"]["1"]["recall"] == 0.5
    f = {"temperature_delta_c": -2, "dew_point_delta_c": -2, "relative_humidity_delta_pct_points": -3}
    r = compare_classifiers([dict(e, features=f, label="ac") for e in EV], "binary")
    assert r["decision_tree"] is None and r["selected"] == "fixed_rule"


def test_detector_coverage():
    events = [{"event_id": "x", "room_id": "room-01", "start_at": "2026-12-02T04:10:00.000Z"}]
    logs = [{"room_id": "room-01", "operation_at": "2026-12-02T04:05:00.000Z", "operation_label": "ac", "action": "on"},
            {"room_id": "room-01", "operation_at": "2026-12-02T08:00:00.000Z", "operation_label": "ac", "action": "off"},
            {"room_id": "room-01", "operation_at": "2026-12-02T10:00:00.000Z", "observation_end_at": "2026-12-02T12:00:00.000Z",
             "operation_label": "none", "action": None}]
    c = detector_coverage(events, logs, "room-01")
    assert c["by_operation"] == {"ac:off": {"n": 1, "detected": 0, "recall": 0.0}, "ac:on": {"n": 1, "detected": 1, "recall": 1.0}}
    assert c["confirmed_none_hours"] == 2.0 and c["false_alarms_per_hour"] == 0.0

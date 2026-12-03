"""端對端：用 C 的實際程式（RealProvider、/api/chat）透過 HTTP 呼叫 B 的服務。

C 的 PR 合併後自動執行；在那之前可指定 C 的 backend 位置：
    C_BACKEND_DIR=/path/to/modules/c-web-agent/backend python -m pytest tests/test_c_integration.py
"""
import os
import socket
import sys
import threading
import time
from pathlib import Path

import pytest

from b_analytics.config import Settings as BSettings
from b_analytics.event_store import EventStore
from b_analytics.forecast import ForecastService
from b_analytics.service import create_app as create_b
from datetime import timedelta

from b_analytics.timeutil import parse, utcnow
from tests.conftest import ac_drop, series

C_DIR = Path(os.environ.get("C_BACKEND_DIR") or Path(__file__).resolve().parents[2] / "c-web-agent" / "backend")
pytestmark = pytest.mark.skipif(not (C_DIR / "app" / "providers" / "real.py").exists(), reason="找不到 C 的 backend")


class ListSource:
    name = "list"

    def __init__(self, rows):
        self.rows = rows

    def history(self, room_id, start, end):
        return [r for r in self.rows if r["room_id"] == room_id and start <= parse(r["measured_at"]) < end]


T0 = utcnow().replace(second=0, microsecond=0) - timedelta(minutes=121)   # 最後一筆約在 1.5 分鐘前
ROWS = series(120, ac_drop, t0=T0)


def _serve(app):
    import uvicorn
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    threading.Thread(target=server.run, daemon=True).start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.05)
    return server, f"http://127.0.0.1:{port}"


@pytest.fixture(scope="module")
def a_url():
    """最小的 A 替身：只提供 C 需要的最新、歷史與設備狀態（真正的 A 介面由高群軒實作）。"""
    from fastapi import FastAPI
    fake = FastAPI()

    @fake.get("/latest")
    def latest(room_id: str):
        return {**ROWS[-1], "is_stale": False}

    @fake.get("/history")
    def history(room_id: str, to: str):
        return [{**r, "is_stale": False} for r in ROWS if parse(r["measured_at"]) < parse(to)]

    @fake.get("/state")
    def state(room_id: str):
        return {"room_id": room_id, "state": "unknown", "operation": None, "valid_until": None}
    server, url = _serve(fake)
    yield url
    server.should_exit = True


@pytest.fixture(scope="module")
def b_url(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("b")
    cwa = (Path(__file__).parent / "fixtures" / "cwa_F-D0047-073_format_sample.json").read_bytes()
    app = create_b(BSettings(data_dir=str(tmp), event_poll_s=0), source=ListSource(ROWS),
                   store=EventStore(tmp / "e.db"), forecast=ForecastService("k", None, fetcher=lambda u, t: cwa),
                   start_worker=False)
    app.state.worker.run_once()
    server, url = _serve(app)
    yield url
    server.should_exit = True


@pytest.fixture(scope="module")
def c(b_url, a_url):
    sys.path.insert(0, str(C_DIR))
    from app.config import Settings
    cfg = Settings(data_mode="real", agent_mode="template", b_api_base_url=b_url, a_api_base_url=a_url, mock_db=Path("/tmp/c_mock.sqlite3"),
                   paths={"B_WEATHER_PATH": "/api/v1/weather", "B_ADVICE_PATH": "/api/v1/advice",
                          "B_EVENTS_PATH": "/api/v1/events", "B_EVENT_PATH": "/api/v1/events/{id}",
                          "A_INDOOR_PATH": "/latest", "A_HISTORY_PATH": "/history", "A_STATE_PATH": "/state"})
    return cfg


def test_c_real_provider_weather_advice_events(c):
    from app.models import Query
    from app.providers.real import RealProvider
    from app.services.queries import forecast
    p = RealProvider(c)
    q = Query(location_id="臺中市南區", target_time=parse("2026-11-19T10:00:00Z"))
    w = forecast(p, q, c)                       # C 自己的檢查：地點相同、target 在半開區間內、新鮮度
    assert w.status == "ok" and w.precipitation_probability_pct is not None
    a = p.advice("outing", None, w, None)
    assert a.status == "ok" and a.rule_version.startswith("rules/")
    evs = p.events("room-01")
    assert len(evs) == 1 and p.event(evs[0].event_id) == evs[0]
    from app.providers.interfaces import Problem
    with pytest.raises(Problem) as e:
        p.event("evt-none")
    assert e.value.code == "missing"
    with pytest.raises(Problem) as e:
        p.weather(Query(location_id="臺中市不存在區", target_time=parse("2026-11-19T10:00:00Z")))
    assert e.value.code == "missing"


def test_c_chat_outing_end_to_end(c):
    from fastapi.testclient import TestClient
    from app.main import create_app
    with TestClient(create_app(c)) as client:
        r = client.post("/api/chat", json={"session_id": "it", "message": "去臺中市南區要帶傘嗎？",
                                           "room_id": "room-01", "location_id": "臺中市南區",
                                           "target_time": "2026-11-19T08:00:00.000Z", "scenario": "normal"})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["data_mode"] == "real" and body["status"] == "ok", body
        assert body["rule_version"] == "rules/1.1.0" and body["rule_ids"] == ["DK-04"]
        assert any("F-D0047-073" in e["source"] for e in body["evidence"])
        assert [t["name"] for t in body["tools_used"]][:1] == ["get_weather_forecast"]


def test_c_chat_laundry_uses_a_and_b(c):
    """曬衣：C 讀 A 的室內量測、B 的預報，再請 B 套規則；B 自己讀趨勢。"""
    from fastapi.testclient import TestClient
    from app.main import create_app
    with TestClient(create_app(c)) as client:
        r = client.post("/api/chat", json={"session_id": "it2", "message": "衣服要晾室內還是戶外？",
                                           "room_id": "room-01", "location_id": "臺中市南區",
                                           "target_time": "2026-11-19T08:00:00.000Z", "scenario": "normal"})
        body = r.json()
        assert r.status_code == 200 and body["status"] == "ok", body
        assert body["intent"] == "laundry" and body["rule_ids"] == ["DK-04", "DK-05"]
        srcs = [e["source"] for e in body["evidence"]]
        assert any("F-D0047-073" in x for x in srcs) and any(x.startswith("B 趨勢") for x in srcs)
        names = [t["name"] for t in body["tools_used"]]
        assert {"get_indoor_readings", "get_weather_forecast", "get_lifestyle_advice"} <= set(names)

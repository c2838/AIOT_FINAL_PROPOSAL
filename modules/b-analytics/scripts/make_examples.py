"""重新產生 docs/examples/（B 服務的實際回應）。改欄位後執行：python -m scripts.make_examples
預報數值來自格式範例假資料（tests/fixtures），量測來自合成曲線；只示範格式。"""
import json
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from fastapi.testclient import TestClient

from b_analytics.config import Settings
from b_analytics.event_store import EventStore
from b_analytics.forecast import ForecastService
from b_analytics.service import create_app
from b_analytics.timeutil import parse
from tests.conftest import CWA, ac_drop, series

OUT = Path(__file__).resolve().parent.parent / "docs" / "examples"


class ListSource:
    name = "list"
    def __init__(self, rows): self.rows = rows
    def history(self, room_id, start, end):
        return [r for r in self.rows if r["room_id"] == room_id and start <= parse(r["measured_at"]) < end]


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    rows = series(120, ac_drop)
    with TemporaryDirectory() as tmp:
        app = create_app(Settings(data_dir=tmp, event_poll_s=0), source=ListSource(rows),
                         store=EventStore(Path(tmp) / "e.db"),
                         forecast=ForecastService("k", None, fetcher=lambda u, t: CWA.read_bytes()), start_worker=False)
        c = TestClient(app)
        ex = {}
        def save(name, req, resp):
            ex[name] = {"request": req, "status_code": resp.status_code, "response": resp.json()}
        q = {"location_id": "臺中市南區", "target_time": "2026-11-19T07:00:00.000Z"}
        save("weather_ok", {"GET": "/api/v1/weather", "params": q}, c.get("/api/v1/weather", params=q))
        for name, qq in (("weather_404_district", {**q, "location_id": "臺中市不存在區"}),
                         ("weather_404_out_of_range", {**q, "target_time": "2027-01-01T00:00:00.000Z"}),
                         ("weather_422_bad_time", {**q, "target_time": "明天下午"})):
            save(name, {"GET": "/api/v1/weather", "params": qq}, c.get("/api/v1/weather", params=qq))
        w = ex["weather_ok"]["response"]
        ind = {**rows[-1], "is_stale": False}
        bodies = {
            "advice_outing": {"intent": "outing", "indoor": None, "weather": w, "device_state": None, "preferences": None},
            "advice_indoor": {"intent": "indoor", "indoor": {**ind, "temperature_c": 28.6, "relative_humidity_pct": 66.0},
                              "weather": None, "device_state": {"room_id": "room-01", "state": "unknown", "operation": None, "valid_until": None},
                              "preferences": None},
            "advice_laundry": {"intent": "laundry", "indoor": ind, "weather": w, "device_state": None, "preferences": None},
            "advice_indoor_stale": {"intent": "indoor", "indoor": {**ind, "is_stale": True}, "weather": None,
                                    "device_state": None, "preferences": None},
        }
        for k, b in bodies.items():
            save(k, {"POST": "/api/v1/advice", "json": b}, c.post("/api/v1/advice", json=b))
        c.post("/api/v1/events/detect", params={"at": "2026-12-02T02:45:00Z"})   # 進行中
        c.post("/api/v1/events/detect", params={"at": "2026-12-02T04:00:00Z"})   # 已結束 → 第 2 版
        p = {"room_id": "room-01", "since_hours": 720}
        save("events_list", {"GET": "/api/v1/events", "params": p}, c.get("/api/v1/events", params=p))
        eid = ex["events_list"]["response"][0]["event_id"]
        save("event_one", {"GET": f"/api/v1/events/{eid}"}, c.get(f"/api/v1/events/{eid}"))
        save("event_versions", {"GET": f"/api/v1/events/{eid}/versions"}, c.get(f"/api/v1/events/{eid}/versions"))
        save("event_404", {"GET": "/api/v1/events/evt-none"}, c.get("/api/v1/events/evt-none"))
    for k, v in ex.items():
        (OUT / f"{k}.json").write_text(json.dumps(v, ensure_ascii=False, indent=2), encoding="utf-8")
    print("wrote", len(ex), "examples")


if __name__ == "__main__":
    main()

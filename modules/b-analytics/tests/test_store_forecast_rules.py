import json
import urllib.error
from datetime import timedelta

import pytest

from b_analytics.contracts import Advice, Measurement, OperationLog, State, Weather
from b_analytics.event_store import EventStore
from b_analytics.events import detect
from b_analytics.forecast import BError, ForecastService, to_weather
from b_analytics.rules import advise, device_status
from b_analytics.timeutil import parse
from tests.conftest import ac_drop, series

NOW = parse("2026-11-18T23:00:00Z")   # = 臺灣 11/19 07:00，fixture 預報從 11/19 06:00 開始


# ---- 事件儲存與版本 -----------------------------------------------------------

def test_store_versions_and_stable_id(tmp_path):
    st = EventStore(tmp_path / "e.db")
    ongoing = detect(series(45, ac_drop), "room-01")["events"]
    r1 = st.upsert(ongoing)
    eid = r1["inserted"][0]
    assert st.get(eid)["end_at"] is None and st.get(eid)["event_version"] == 1
    assert st.upsert(ongoing)["unchanged"] == 1                        # 重跑不變
    ended = detect(series(120, ac_drop), "room-01")["events"]
    r3 = st.upsert(ended)
    assert r3["updated"] == [eid] and r3["inserted"] == []             # 沿用原 ID
    e = st.get(eid)
    assert e["event_version"] == 2 and e["end_at"] is not None
    assert e["features"] == ongoing[0]["event"]["features"]            # features 不改
    assert [v["event_version"] for v in st.versions(eid)] == [1, 2]
    assert st.list("room-01")[0]["event_id"] == eid


def test_sync_to_a(tmp_path, monkeypatch):
    st = EventStore(tmp_path / "e.db")
    st.upsert(detect(series(120, ac_drop), "room-01")["events"])
    calls = []

    class R:
        def __enter__(self): return self
        def __exit__(self, *a): pass

    def ok(req, timeout):
        calls.append((req.get_method(), req.full_url, json.loads(req.data)))
        return R()
    monkeypatch.setattr("urllib.request.urlopen", ok)
    assert st.sync_to_a("http://a.local/api/events/{id}") == {"synced": 1, "failed": 0}
    assert calls[0][0] == "PUT" and calls[0][2]["event_version"] == 1
    assert st.sync_to_a("http://a.local/api/events/{id}") == {"synced": 0, "failed": 0}


# ---- 預報 ---------------------------------------------------------------------

def svc(cwa_bytes, **kw):
    return ForecastService("key", None, fetcher=lambda u, t: cwa_bytes, **kw)


def test_weather_slot(cwa_bytes):
    w = svc(cwa_bytes).weather("台中市南區", "2026-11-19T10:30:00+08:00", now=NOW)
    Weather.model_validate(w.model_dump())
    assert w.location_id == "台中市南區" and w.district == "臺中市南區"
    assert w.valid_from == parse("2026-11-19T09:00+08:00") and w.valid_to == parse("2026-11-19T12:00+08:00")
    assert w.valid_from <= parse("2026-11-19T10:30+08:00") < w.valid_to
    assert w.temperature_c == 24 and w.precipitation_probability_pct == 10 and w.relative_humidity_pct == 70
    assert w.published_at is None and w.status == "ok" and "F-D0047-073" in w.source


@pytest.mark.parametrize("loc,target,code,http", [
    ("臺中市不存在區", "2026-11-19T10:00+08:00", "missing", 404),
    ("火星市南區", "2026-11-19T10:00+08:00", "missing", 404),
    ("臺中市", "2026-11-19T10:00+08:00", "missing", 404),
    ("臺中市南區", "2026-12-25T10:00+08:00", "missing", 404),
    ("臺北市南區", "2026-11-19T10:00+08:00", "upstream_error", 502),     # 資料集縣市不符
])
def test_weather_errors(cwa_bytes, loc, target, code, http):
    with pytest.raises(BError) as e:
        svc(cwa_bytes).weather(loc, target, now=NOW)
    assert (e.value.code, e.value.http) == (code, http)


def test_weather_no_key_and_api_failure_and_stale_cache(cwa_bytes):
    with pytest.raises(BError) as e:
        ForecastService("", None).weather("臺中市南區", "2026-11-19T10:00+08:00", now=NOW)
    assert e.value.http == 503
    calls = {"n": 0}

    def flaky(u, t):
        calls["n"] += 1
        if calls["n"] > 1:
            raise urllib.error.URLError("down")
        return cwa_bytes
    s = ForecastService("k", None, fetcher=flaky, cache_min=30, max_age_min=360)
    assert s.weather("臺中市南區", "2026-11-19T10:00+08:00", now=NOW).status == "ok"
    assert s.weather("臺中市南區", "2026-11-19T10:00+08:00", now=NOW + timedelta(minutes=10)).status == "ok"  # 快取
    assert calls["n"] == 1
    assert s.weather("臺中市南區", "2026-11-19T10:00+08:00", now=NOW + timedelta(hours=2)).status == "ok"   # 失敗用舊快取
    w = s.weather("臺中市南區", "2026-11-19T10:00+08:00", now=NOW + timedelta(hours=7))
    assert w.status == "stale" and s.last_error
    with pytest.raises(BError) as e:
        ForecastService("k", None, fetcher=lambda u, t: (_ for _ in ()).throw(urllib.error.URLError("x"))) \
            .weather("臺中市南區", "2026-11-19T10:00+08:00", now=NOW)
    assert e.value.http == 502


def test_legacy_format():
    legacy = {"success": "true", "records": {"locations": [{"locationsName": "臺中市", "location": [{
        "locationName": "南區", "weatherElement": [
            {"elementName": "T", "time": [{"dataTime": "2026-11-19 09:00:00", "elementValue": [{"value": "25"}]}]},
            {"elementName": "PoP6h", "time": [{"startTime": "2026-11-19 06:00:00", "endTime": "2026-11-19 12:00:00",
                                               "elementValue": [{"value": "40"}]}]}]}]}]}}
    w = to_weather("臺中市南區", "臺中市", "南區", legacy, parse("2026-11-19T10:00+08:00"), NOW, "x")
    assert w.temperature_c == 25 and w.precipitation_probability_pct == 40 and w.relative_humidity_pct is None


# ---- 規則 ---------------------------------------------------------------------

def meas(T=29.0, RH=72.0, **kw):
    base = dict(measurement_id="m1", room_id="room-01", device_id="sensor-01", measured_at=NOW, received_at=NOW,
                temperature_c=T, relative_humidity_pct=RH, quality_flag="ok", is_stale=False)
    base.update(kw)
    return Measurement(**base)


def wx(pop=60, t=25.0, rh=70.0, status="ok"):
    return Weather(location_id="臺中市西區", district="臺中市西區", fetched_at=NOW, valid_from=NOW,
                   valid_to=NOW + timedelta(hours=3), temperature_c=t, relative_humidity_pct=rh,
                   precipitation_probability_pct=pop, source="CWA", status=status)


def state(label, action):
    op = OperationLog(operation_id="op-1", room_id="room-01", operation_at=NOW, operation_label=label,
                      action=action, recorded_at=NOW)
    return State(room_id="room-01", state="confirmed", operation=op, valid_until=NOW + timedelta(hours=1))


def test_indoor_rules():
    a = advise("indoor", meas())
    assert isinstance(a, Advice) and a.status == "ok" and a.rule_ids == ["DK-01", "DK-03"]
    assert "無法確認除濕機" in a.recommendation and a.rule_version == "rules/1.1.0"
    assert any("趨勢" in x or "30 分鐘" in x for x in a.limitations)
    a = advise("indoor", meas(), device_state=state("dehumidifier", "on"))
    assert "已開啟" in a.recommendation
    assert advise("indoor", meas(), preferences={"comfort_temp_max": 30}).rule_ids == ["DK-01"]
    a = advise("indoor", meas(25, 50))
    assert a.rule_ids == [] and "未達" in a.recommendation and a.evidence


def test_dk02_needs_trend():
    tr = {"from": NOW - timedelta(minutes=30), "to": NOW, "minutes": 30,
          "temperature_delta_c": 1.0, "relative_humidity_delta_pct_points": -4.0}
    a = advise("indoor", meas(25, 50), trend=tr)
    assert a.rule_ids == ["DK-02"] and any("不能據此判定" in x for x in a.limitations)
    assert any(e.source.startswith("B 趨勢") for e in a.evidence)


def test_indoor_bad_data():
    assert advise("indoor", None).status == "missing"
    assert advise("indoor", meas(is_stale=True)).status == "stale"
    assert advise("indoor", meas(RH=None, quality_flag="missing")).status == "missing"
    assert advise("indoor", meas(RH=120, quality_flag="invalid_range")).status == "invalid"


def test_outing_and_laundry():
    assert advise("outing", weather=wx(60)).rule_ids == ["DK-04"]
    assert "改排" in advise("outing", weather=wx(80)).recommendation
    a = advise("outing", weather=wx(10, 34))
    assert a.rule_ids == ["DK-06"] and "防曬" in a.recommendation
    a = advise("outing", weather=wx(10, 25))
    assert a.rule_ids == [] and "照常" in a.recommendation
    assert advise("outing", weather=None).status == "clarify"
    assert advise("outing", weather=wx(status="stale")).status == "stale"
    a = advise("laundry", meas(), wx(60))
    assert a.rule_ids == ["DK-04", "DK-05"] and "不建議戶外" in a.recommendation
    assert advise("laundry", None, wx()).status == "missing"
    assert advise("events").status == "clarify"


def test_device_status_mapping():
    assert device_status(None, "ac") == "unknown"
    assert device_status(State(room_id="room-01"), "ac") == "unknown"
    assert device_status(state("ac", "off"), "ac") == "off"
    assert device_status(state("ac", "on"), "dehumidifier") == "unknown"

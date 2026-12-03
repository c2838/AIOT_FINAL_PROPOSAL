import json
import sqlite3

from b_analytics.contracts import Event
from b_analytics.events import detect
from b_analytics.quality import trend, valid_segments
from b_analytics.sources import CsvSource, HttpSource, SourceError, SqliteSource
from b_analytics.timeutil import fmt, parse
from tests.conftest import DAY1, T0, ac_drop, series

flat = lambda m: (26.0, 65.0)  # noqa: E731
WIDE = (parse("2026-11-01T00:00Z"), parse("2026-12-31T00:00Z"))


# ---- 上游來源與品質 ----------------------------------------------------------

def test_day1_csv_quality():
    rows = CsvSource(DAY1).history("room-01", *WIDE)
    segs, rep = valid_segments(rows)
    assert len(rows) == 2880 and rep.valid == 2880 and len(segs) == 1
    assert rep.gaps == [] and rep.duplicates == 0 and 29.9 < rep.median_interval_s < 30.1
    assert CsvSource(DAY1).history("room-02", *WIDE) == []


def test_day1_regression_no_events_with_default_config():
    """2026-12-02 實測，預設門檻下 0 個事件（若改門檻，請同步更新此測試與 DESIGN 紀錄）。"""
    d = detect(CsvSource(DAY1).rows(), "room-01")
    assert d["events"] == [] and d["quality"]["valid"] == 2880


def test_half_open_range():
    rows = CsvSource(DAY1).rows()
    start = parse(rows[10]["measured_at"])
    end = parse(rows[20]["measured_at"])
    got = CsvSource(DAY1).history("room-01", start, end)
    assert len(got) == 10 and got[0]["measured_at"] == rows[10]["measured_at"]


def test_dedupe_conflict_and_flags():
    rows = series(10, flat)
    rows.append(dict(rows[0]))                                     # 重送
    rows.append(dict(rows[1], temperature_c=99.0))                 # 同 ID 不同內容
    rows.append(dict(rows[2], measurement_id="x1", relative_humidity_pct=None))
    rows.append(dict(rows[3], measurement_id="x2", relative_humidity_pct=120.0, quality_flag="ok"))
    rows.append(dict(rows[4], measurement_id="x3", temperature_c=None, relative_humidity_pct=150.0))
    segs, rep = valid_segments(rows)
    assert rep.duplicates == 1 and rep.conflicts == [rows[1]["measurement_id"]]
    assert rep.flags["missing"] == 1 and rep.flags["invalid_range"] == 2   # 越界優先於缺值
    assert rep.valid == 20


def test_sqlite_source_readonly(tmp_path):
    db = tmp_path / "a.db"
    rows = series(5, flat)
    with sqlite3.connect(db) as c:
        c.execute("CREATE TABLE measurements (schema_version INT, measurement_id TEXT PRIMARY KEY, room_id TEXT, "
                  "device_id TEXT, measured_at TEXT, received_at TEXT, temperature_c REAL, "
                  "relative_humidity_pct REAL, quality_flag TEXT)")
        c.executemany("INSERT INTO measurements VALUES (?,?,?,?,?,?,?,?,?)",
                      [tuple(r.values()) for r in rows])
    got = SqliteSource(db).history("room-01", *WIDE)
    assert len(got) == 10 and got[0]["temperature_c"] == 26.0
    try:
        SqliteSource(tmp_path / "none.db").history("room-01", *WIDE)
        raise AssertionError
    except SourceError:
        pass


def test_http_source_unwraps(monkeypatch):
    rows = series(2, flat)

    class R:
        def __init__(self, b): self.b = b
        def read(self, n): return self.b
        def __enter__(self): return self
        def __exit__(self, *a): pass
    seen = {}

    def fake(req, timeout):
        seen["url"] = req.full_url
        return R(json.dumps({"data": rows}).encode())
    monkeypatch.setattr("urllib.request.urlopen", fake)
    got = HttpSource("http://a.local/api/history").history("room-01", *WIDE)
    assert len(got) == 4 and "from=2026-11-01T00%3A00%3A00.000Z" in seen["url"]


def test_trend():
    rows = series(40, lambda m: (26 + 0.02 * m, 60 - 0.1 * m))
    t = trend(rows, parse(rows[-1]["measured_at"]))
    assert t["minutes"] == 30.0 and t["temperature_delta_c"] == 0.6 and t["relative_humidity_delta_pct_points"] == -3.0
    assert trend(rows, parse(rows[-1]["measured_at"]).replace(hour=23)) is None   # 資料太舊


# ---- 事件判定 -----------------------------------------------------------------

def test_flat_and_spikes_no_event():
    assert detect(series(120, flat), "room-01")["events"] == []
    assert detect(series(120, lambda m: (32.0, 40.0) if m == 60 else (26.0, 65.0)), "room-01")["events"] == []
    assert detect(series(120, lambda m: (31.0, 45.0) if 60 <= m < 61 else (26.0, 65.0)), "room-01")["events"] == []


def test_sustained_change_is_a_v1_event():
    d = detect(series(120, ac_drop), "room-01")
    assert len(d["events"]) == 1
    e = d["events"][0]["event"]
    Event.model_validate(e)                                    # 完全符合 A／C 契約
    assert set(e) == {"event_id", "room_id", "start_at", "end_at", "detected_at", "features", "quality_flag", "event_version"}
    assert e["event_version"] == 1 and e["quality_flag"] == "ok" and e["end_at"].endswith("Z")
    assert e["event_id"].startswith("evt-room-01-2026")
    f = e["features"]
    assert f["temperature_delta_c"] <= -0.8 and f["feature_version"] == "b-features/1"
    det = parse(e["detected_at"])
    assert T0.replace(minute=30) < det <= T0.replace(minute=55)
    total = d["events"][0]["meta"]["total"]["temperature_delta_c"]
    assert abs(f["temperature_delta_c"]) < abs(total)          # features 只到偵測當下


def test_ongoing_event_has_null_end():
    d = detect(series(45, ac_drop), "room-01")
    assert d["events"][0]["event"]["end_at"] is None


def test_reconnect_jump_not_event():
    rows = series(120, lambda m: (26.0, 65.0) if m < 40 else (24.0, 58.0), skip=range(40, 60))
    d = detect(rows, "room-01")
    assert d["events"] == [] and d["quality"]["gaps"][0]["minutes"] > 2


def test_change_cut_by_gap_flagged():
    rows = series(120, ac_drop, skip=range(45, 70))
    e = detect(rows, "room-01")["events"][0]["event"]
    assert e["quality_flag"] == "gap" and e["end_at"] is not None


def two_bumps(gap_min):
    b2 = 50 + gap_min

    def f(m):
        if m < 30:
            return 26.0, 65.0
        if 30 <= m < 50:
            return 26.0 - 0.1 * (m - 30), 65.0
        if 50 <= m < b2:
            return 24.0, 65.0
        if b2 <= m < b2 + 20:
            return 24.0 - 0.1 * (m - b2), 65.0
        return 22.0, 65.0
    return series(b2 + 60, f)


def test_merge_close_and_separate_far():
    d = detect(two_bumps(8), "room-01")
    assert d["n_runs"] == 2 and len(d["events"]) == 1 and d["events"][0]["meta"]["n_runs"] == 2
    assert len(detect(two_bumps(40), "room-01")["events"]) == 2

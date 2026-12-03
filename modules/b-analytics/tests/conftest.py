import sys
from datetime import timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from b_analytics.timeutil import fmt, parse  # noqa: E402

FIX = ROOT / "tests" / "fixtures"
DAY1 = FIX / "measurements-day1-20261201T185639Z.csv"
CWA = FIX / "cwa_F-D0047-073_format_sample.json"
T0 = parse("2026-12-02T02:00:00Z")


def series(minutes, f, skip=(), room="room-01", step_s=30, t0=T0):
    """f(minute_float) -> (T, RH)；skip 為缺掉的分鐘範圍（斷線）。"""
    out = []
    for i in range(int(minutes * 60 / step_s)):
        m = i * step_s / 60
        if any(int(m) == s for s in skip):
            continue
        t, h = f(m)
        out.append({"schema_version": 1, "measurement_id": f"sensor-01:boot-t:{i}", "room_id": room,
                    "device_id": "sensor-01", "measured_at": fmt(t0 + timedelta(seconds=i * step_s)),
                    "received_at": fmt(t0 + timedelta(seconds=i * step_s, milliseconds=200)),
                    "temperature_c": t, "relative_humidity_pct": h, "quality_flag": "ok"})
    return out


def ac_drop(m):
    if 30 <= m < 55:
        return 26.0 - 0.12 * (m - 30), 65.0 - 0.15 * (m - 30)
    if m >= 55:
        return 23.0, 61.25
    return 26.0, 65.0


@pytest.fixture
def cwa_bytes():
    return CWA.read_bytes()

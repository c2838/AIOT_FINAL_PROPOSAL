"""量測品質檢查與有效視窗切分。

- 以 measurement_id 去重：內容相同算重送，內容不同算衝突（保留第一筆）。
- 只使用 quality_flag = ok 的資料；B 會再檢查一次缺值與範圍（A 的旗標可能還沒套用新範圍）。
- 依時間缺口切段。實測取樣 30 秒，預設缺口門檻 2 分鐘（連續掉 3 筆以上）。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Iterable

from b_analytics.timeutil import fmt, parse

TEMP_RANGE = (-10.0, 60.0)
RH_RANGE = (0.0, 100.0)
DEFAULT_MAX_GAP = timedelta(minutes=2)


@dataclass
class Point:
    t: datetime
    temperature_c: float
    relative_humidity_pct: float


@dataclass
class QualityReport:
    total: int = 0
    valid: int = 0
    flags: dict = field(default_factory=dict)
    duplicates: int = 0
    conflicts: list = field(default_factory=list)
    gaps: list = field(default_factory=list)
    first_at: str | None = None
    last_at: str | None = None
    median_interval_s: float | None = None

    def as_dict(self) -> dict:
        return {"total": self.total, "valid": self.valid, "flags": self.flags, "duplicates": self.duplicates,
                "conflicts": self.conflicts[:20], "n_conflicts": len(self.conflicts), "gaps": self.gaps,
                "first_at": self.first_at, "last_at": self.last_at, "median_interval_s": self.median_interval_s}


def recheck_flag(r: dict) -> str:
    """A 的規則：越界優先於缺值。"""
    t, h = r.get("temperature_c"), r.get("relative_humidity_pct")
    oob = (t is not None and not TEMP_RANGE[0] <= t <= TEMP_RANGE[1]) or \
          (h is not None and not RH_RANGE[0] <= h <= RH_RANGE[1])
    if oob:
        return "invalid_range"
    if t is None or h is None:
        return "missing"
    return r.get("quality_flag") or "ok"


def valid_segments(rows: Iterable[dict], max_gap: timedelta = DEFAULT_MAX_GAP
                   ) -> tuple[list[list[Point]], QualityReport]:
    rep = QualityReport()
    seen: dict[str, tuple] = {}
    pts: list[Point] = []
    for r in rows:
        rep.total += 1
        mid = r.get("measurement_id")
        sig = (r.get("measured_at"), r.get("temperature_c"), r.get("relative_humidity_pct"))
        if mid is not None and mid in seen:
            if seen[mid] == sig:
                rep.duplicates += 1
            else:
                rep.conflicts.append(mid)
            continue
        if mid is not None:
            seen[mid] = sig
        flag = recheck_flag(r)
        rep.flags[flag] = rep.flags.get(flag, 0) + 1
        if flag != "ok":
            continue
        t = parse(r.get("measured_at"))
        if t is None:
            rep.flags["unparseable_time"] = rep.flags.get("unparseable_time", 0) + 1
            continue
        pts.append(Point(t, float(r["temperature_c"]), float(r["relative_humidity_pct"])))
    pts.sort(key=lambda p: p.t)
    rep.valid = len(pts)
    if pts:
        rep.first_at, rep.last_at = fmt(pts[0].t), fmt(pts[-1].t)
        diffs = sorted((b.t - a.t).total_seconds() for a, b in zip(pts, pts[1:]))
        if diffs:
            rep.median_interval_s = round(diffs[len(diffs) // 2], 3)
    segs: list[list[Point]] = []
    for p in pts:
        if segs and p.t - segs[-1][-1].t <= max_gap:
            segs[-1].append(p)
        else:
            if segs:
                prev = segs[-1][-1].t
                rep.gaps.append({"from": fmt(prev), "to": fmt(p.t),
                                 "minutes": round((p.t - prev).total_seconds() / 60, 1)})
            segs.append([p])
    return segs, rep


def trend(rows: list[dict], now: datetime, window: timedelta = timedelta(minutes=30),
          max_gap: timedelta = DEFAULT_MAX_GAP) -> dict | None:
    """最新一段有效資料在 window 內的變化。資料不足半個視窗或不在最近 window 內時回 None。"""
    segs, _ = valid_segments(rows, max_gap)
    if not segs:
        return None
    seg = segs[-1]
    last = seg[-1]
    if now - last.t > window:
        return None
    win = [p for p in seg if p.t >= last.t - window]
    if len(win) < 3 or (win[-1].t - win[0].t) < window / 2:
        return None
    return {"from": fmt(win[0].t), "to": fmt(win[-1].t),
            "minutes": round((win[-1].t - win[0].t).total_seconds() / 60, 1),
            "temperature_delta_c": round(win[-1].temperature_c - win[0].temperature_c, 2),
            "relative_humidity_delta_pct_points": round(win[-1].relative_humidity_pct - win[0].relative_humidity_pct, 2)}

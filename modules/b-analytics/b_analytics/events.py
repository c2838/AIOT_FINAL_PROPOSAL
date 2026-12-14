"""溫濕度持續變化事件判定（A v1 事件格式）。

流程（DESIGN.md Algorithm 2 第 01–06 行）
1. quality.valid_segments：去重、只用 ok、依 2 分鐘缺口切段；段與段之間不計算變化。
2. 段內 3 點中位數平滑，去掉單點跳動。
3. 每個時間點用過去 slope_window 內的最小平方法求溫度、濕度斜率（斷線恢復後先累積一個視窗）。
4. 斜率超標持續 >= min_duration 且累積變化 >= min_delta → 候選偵測（run），該時刻為 detected_at。
5. 間隔 <= merge_gap 的 run 合併為同一事件。

輸出每個事件分兩部分：
- event：恰好是 A v1／C 的 Event 欄位（給 A 保存、給 C 查詢）
- meta：事件結束後的總變化、合併次數等，只供報告，不進 features
"""
from __future__ import annotations

import math
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from statistics import median
from typing import Iterable

from b_analytics.quality import Point, valid_segments
from b_analytics.timeutil import TAIPEI, UTC, fmt

DETECTOR_VERSION = "events/2.0.0"
FEATURE_VERSION = "b-features/1"


@dataclass(frozen=True)
class EventConfig:
    version: str = "cfg-2026w5-default"
    max_gap_min: float = 2.0
    slope_window_min: float = 10.0
    temp_slope_thr: float = 0.05        # °C/分
    rh_slope_thr: float = 0.25          # 百分點/分
    min_duration_min: float = 5.0
    min_delta_temp: float = 0.8         # °C
    min_delta_rh: float = 3.0           # 百分點
    merge_gap_min: float = 20.0

    def as_dict(self) -> dict:
        return asdict(self)


def dew_point_c(t: float, rh: float) -> float:
    """Magnus 公式露點；只輔助解讀水氣，不能證明設備操作。"""
    a, b = 17.62, 243.12
    g = math.log(max(rh, 0.1) / 100.0) + a * t / (b + t)
    return b * g / (a - g)


def _smooth(seg: list[Point]) -> list[Point]:
    if len(seg) < 3:
        return list(seg)
    out = [seg[0]]
    for i in range(1, len(seg) - 1):
        w = seg[i - 1:i + 2]
        out.append(Point(seg[i].t, median(p.temperature_c for p in w), median(p.relative_humidity_pct for p in w)))
    out.append(seg[-1])
    return out


def _slope(ts: list[float], ys: list[float]) -> float:
    n = len(ts)
    mt, my = sum(ts) / n, sum(ys) / n
    den = sum((t - mt) ** 2 for t in ts)
    return 0.0 if den == 0 else sum((t - mt) * (y - my) for t, y in zip(ts, ys)) / den


@dataclass
class Run:
    room_id: str
    start_at: datetime
    detected_at: datetime
    end_at: datetime | None          # None = 資料最後一筆時仍在變化
    features: dict
    ended_by_gap: bool = False
    total: dict | None = None


def detect_runs(rows: Iterable[dict], room_id: str, cfg: EventConfig = EventConfig()) -> tuple[list[Run], dict]:
    segs, rep = valid_segments(rows, timedelta(minutes=cfg.max_gap_min))
    win = timedelta(minutes=cfg.slope_window_min)
    runs: list[Run] = []
    for si, raw in enumerate(segs):
        seg = _smooth(raw)
        has_next = si < len(segs) - 1
        active_since: int | None = None
        first_active_t: datetime | None = None
        cur: Run | None = None
        j0 = 0
        for i, p in enumerate(seg):
            if p.t - seg[0].t < win:
                continue
            while seg[j0].t <= p.t - win:
                j0 += 1
            w = seg[j0:i + 1]
            if len(w) < 3:
                continue
            ts = [(q.t - w[0].t).total_seconds() / 60 for q in w]
            sT = _slope(ts, [q.temperature_c for q in w])
            sH = _slope(ts, [q.relative_humidity_pct for q in w])
            active = abs(sT) >= cfg.temp_slope_thr or abs(sH) >= cfg.rh_slope_thr
            if not active:
                if cur is not None:
                    cur.end_at = seg[i - 1].t
                    cur.total = _total(seg[active_since], seg[i - 1])
                    runs.append(cur)
                cur, active_since, first_active_t = None, None, None
                continue
            if active_since is None:
                active_since, first_active_t = j0, p.t
            if cur is not None:
                continue
            s = seg[active_since]
            dT = p.temperature_c - s.temperature_c
            dH = p.relative_humidity_pct - s.relative_humidity_pct
            if p.t - first_active_t >= timedelta(minutes=cfg.min_duration_min) and \
                    (abs(dT) >= cfg.min_delta_temp or abs(dH) >= cfg.min_delta_rh):
                feats = {
                    "feature_version": FEATURE_VERSION,
                    "detector_version": DETECTOR_VERSION,
                    "config_version": cfg.version,
                    "temperature_delta_c": round(dT, 2),
                    "relative_humidity_delta_pct_points": round(dH, 2),
                    "temperature_slope_c_per_min": round(sT, 4),
                    "relative_humidity_slope_pct_points_per_min": round(sH, 4),
                    "dew_point_delta_c": round(dew_point_c(p.temperature_c, p.relative_humidity_pct)
                                               - dew_point_c(s.temperature_c, s.relative_humidity_pct), 2),
                    "start_temperature_c": round(s.temperature_c, 2),
                    "start_relative_humidity_pct": round(s.relative_humidity_pct, 2),
                    "minutes_to_detection": round((p.t - s.t).total_seconds() / 60, 1),
                    "hour_of_day_taipei": p.t.astimezone(TAIPEI).hour,
                }
                cur = Run(room_id, s.t, p.t, None, feats)
        if cur is not None:
            cur.total = _total(seg[active_since], seg[-1])
            if has_next:                # 變化途中斷線：以斷線前最後一筆結束，品質標 gap
                cur.end_at, cur.ended_by_gap = seg[-1].t, True
            runs.append(cur)
    return runs, rep.as_dict()


def _total(a: Point, b: Point) -> dict:
    return {"temperature_delta_c": round(b.temperature_c - a.temperature_c, 2),
            "relative_humidity_delta_pct_points": round(b.relative_humidity_pct - a.relative_humidity_pct, 2),
            "minutes": round((b.t - a.t).total_seconds() / 60, 1)}


def make_event_id(room_id: str, start: datetime) -> str:
    return f"evt-{room_id}-{start.astimezone(UTC).strftime('%Y%m%dT%H%M%SZ')}"


def merge_runs(runs: list[Run], cfg: EventConfig = EventConfig()) -> list[dict]:
    gap = timedelta(minutes=cfg.merge_gap_min)
    out: list[dict] = []
    for r in sorted(runs, key=lambda x: (x.room_id, x.start_at)):
        last = out[-1] if out and out[-1]["event"]["room_id"] == r.room_id else None
        if last is not None:
            last_end = last["_end"]
            if last_end is None or r.start_at - last_end <= gap:
                last["_end"] = None if (last_end is None or r.end_at is None) else max(last_end, r.end_at)
                last["event"]["end_at"] = fmt(last["_end"])
                if r.ended_by_gap:      # 先前 run 斷在缺口時，事件本身已是 gap，合併後維持
                    last["event"]["quality_flag"] = "gap"
                last["meta"]["n_runs"] += 1
                last["meta"]["run_detected_at"].append(fmt(r.detected_at))
                last["meta"]["total"] = r.total
                continue
        out.append({
            "event": {"event_id": make_event_id(r.room_id, r.start_at), "room_id": r.room_id,
                      "start_at": fmt(r.start_at), "end_at": fmt(r.end_at), "detected_at": fmt(r.detected_at),
                      "features": dict(r.features), "quality_flag": "gap" if r.ended_by_gap else "ok",
                      "event_version": 1},
            "meta": {"n_runs": 1, "run_detected_at": [fmt(r.detected_at)], "total": r.total},
            "_end": r.end_at,
        })
    for e in out:
        e.pop("_end")
    return out


def detect(rows: Iterable[dict], room_id: str, cfg: EventConfig = EventConfig()) -> dict:
    runs, quality = detect_runs(rows, room_id, cfg)
    return {"room_id": room_id, "detector_version": DETECTOR_VERSION, "config": cfg.as_dict(),
            "quality": quality, "n_runs": len(runs), "events": merge_runs(runs, cfg), "_runs": runs}

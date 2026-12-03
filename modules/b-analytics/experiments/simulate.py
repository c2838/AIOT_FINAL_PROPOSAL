"""合成資料（A v1 格式）——只用來測試流程，數值不能當作實驗結果。

輸出的每份資料都帶 data_origin = "synthetic"，報告標題會標示「合成資料」。
"""
from __future__ import annotations

import math
import random
from datetime import datetime, timedelta

from b_analytics.timeutil import UTC, fmt, parse

STEP_S = 30   # 與實測相同的取樣間隔
EFFECTS = {   # 每分鐘變化、持續分鐘數（粗略假設）
    "ac": (-0.12, -0.15, (18, 30)), "dehumidifier": (0.02, -0.35, (25, 40)),
    "window": (-0.06, 0.25, (12, 20)), "natural": (0.07, 0.40, (12, 20)),
}


def simulate(days: int = 14, seed: int = 7, room_id: str = "room-01", ops_per_day: int = 5,
             start: datetime | None = None) -> dict:
    rnd = random.Random(seed)
    start = start or datetime(2026, 12, 1, 16, 0, tzinfo=UTC)
    n = days * 24 * 3600 // STEP_S
    plan = sorted((d * 2880 + rnd.randint(7 * 120, 23 * 120),
                   rnd.choices(["ac", "dehumidifier", "window", "natural", "mixed"], [3, 3, 2, 3, 1])[0])
                  for d in range(days) for _ in range(ops_per_day))
    T, H, active, meas, ops, truth = 26.0, 62.0, [], [], [], []
    off_until, pi, boot = -1, 0, "boot-a1"
    for i in range(n):
        t = start + timedelta(seconds=i * STEP_S)
        while pi < len(plan) and plan[pi][0] == i:
            kind = plan[pi][1]
            kinds = ["ac", "dehumidifier"] if kind == "mixed" else [kind]
            for k in kinds:
                dT, dH, (lo, hi) = EFFECTS[k]
                active.append([i + rnd.randint(lo, hi) * 2, dT / 2, dH / 2])
            truth.append({"at": fmt(t), "kind": kind})
            if kind != "natural" and rnd.random() < 0.9:
                for k in kinds:
                    ops.append({"operation_id": f"op-{len(ops)+1:04d}", "room_id": room_id,
                                "operation_at": fmt(t + timedelta(seconds=rnd.randint(0, 120))),
                                "observation_end_at": None, "operation_label": k,
                                "action": "open" if k == "window" else "on",
                                "recorded_at": fmt(t + timedelta(minutes=2))})
            pi += 1
            if rnd.random() < 0.05:
                off_until, boot = i + rnd.randint(6, 60), f"boot-{rnd.randrange(16**4):04x}"
        frac = (i % 2880) / 2880
        T += 0.002 * math.sin(2 * math.pi * frac - math.pi / 2) + 0.0015 * (26 - T)
        H += -0.006 * math.sin(2 * math.pi * frac - math.pi / 2) + 0.002 * (62 - H)
        for a in active:
            T += a[1]
            H += a[2]
        active = [a for a in active if a[0] > i]
        H = min(max(H, 30), 95)
        if i <= off_until:
            continue
        nt, nh = rnd.gauss(0, 0.02), rnd.gauss(0, 0.14)
        if rnd.random() < 0.001:
            nt, nh = nt + rnd.choice([-3, 3]), nh + rnd.choice([-10, 10])
        meas.append({"schema_version": 1, "measurement_id": f"sensor-01:{boot}:{i}", "room_id": room_id,
                     "device_id": "sensor-01", "measured_at": fmt(t), "received_at": fmt(t + timedelta(milliseconds=300)),
                     "temperature_c": round(T + nt, 2), "relative_humidity_pct": round(H + nh, 2), "quality_flag": "ok"})
    # 確認無操作的觀察時段：每天 01:00–05:00（臺灣時間 09:00–13:00 之外的空檔不一定沒操作）
    for d in range(days):
        a = start + timedelta(days=d, hours=1)
        b = a + timedelta(hours=3)
        if not any(a <= parse(x["at"]) - timedelta(minutes=40) <= b or a <= parse(x["at"]) <= b for x in truth):
            ops.append({"operation_id": f"op-n{d:03d}", "room_id": room_id, "operation_at": fmt(a),
                        "observation_end_at": fmt(b), "operation_label": "none", "action": None,
                        "recorded_at": fmt(b)})
    return {"data_origin": "synthetic", "seed": seed, "measurements": meas, "op_logs": ops, "truth": truth}


def synth_feedback(events: list[dict], truth: list[dict], seed: int = 7) -> list[dict]:
    """依合成真值產生 A v1 回饋：約 70% confirmed、5% uncertain、其餘 expired；部分有更正版本。"""
    rnd = random.Random(seed + 1)
    out = []
    for e in events:
        d = parse(e["detected_at"])
        s = parse(e["start_at"]) - timedelta(minutes=15)
        kinds = {x["kind"] for x in truth if s <= parse(x["at"]) <= d}
        dev = kinds - {"natural"}
        lab = "mixed" if ("mixed" in kinds or len(dev) >= 2) else (next(iter(dev)) if dev else "none")
        asked = d + timedelta(seconds=20)
        base = {"feedback_id": f"fb-{e['event_id']}", "event_id": e["event_id"], "asked_at": fmt(asked),
                "expires_at": fmt(asked + timedelta(minutes=15)), "feedback_version": 1,
                "updated_at": fmt(asked), "status": "pending", "replied_at": None, "operation_at": None,
                "operation_label": None}
        r = rnd.random()
        if r < 0.70:
            rep = asked + timedelta(minutes=rnd.randint(1, 12))
            out.append({**base, "status": "confirmed", "replied_at": fmt(rep), "operation_label": lab,
                        "feedback_version": 2, "updated_at": fmt(rep)})
        elif r < 0.75:
            rep = asked + timedelta(minutes=3)
            out.append({**base, "status": "uncertain", "replied_at": fmt(rep), "feedback_version": 2, "updated_at": fmt(rep)})
        else:
            out.append({**base, "status": "expired", "feedback_version": 2, "updated_at": base["expires_at"]})
        out.append(base)  # 保留 v1（pending），測試「取最新版本」
    return out

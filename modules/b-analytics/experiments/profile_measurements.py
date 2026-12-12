"""實測量測剖析與事件門檻敏感度（期末報告「門檻選擇」的依據）。

python -m experiments.profile_measurements --measurements tests/fixtures/measurements-day1-20261201T185639Z.csv --tag day1
可給資料夾（讀所有 CSV）。可加 --op-logs 在圖上標出操作時間。
輸出 experiments/results/<tag>/：profile.md、profile.json、profile.png（有 matplotlib 才畫）
"""
from __future__ import annotations

import argparse
import json
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from statistics import median, pstdev

from b_analytics.events import EventConfig, detect
from b_analytics.quality import valid_segments
from b_analytics.sources import CsvSource
from b_analytics.timeutil import TAIPEI, fmt_taipei, parse
from experiments.run_all import load

SCALES = (0.3, 0.4, 0.5, 0.6, 0.8, 1.0)


def quantiles(xs: list[float], qs=(0.5, 0.9, 0.99, 1.0)) -> dict:
    if not xs:
        return {}
    s = sorted(xs)
    return {f"p{int(q*100)}": round(s[min(len(s) - 1, int(q * (len(s) - 1)))], 3) for q in qs}


def window_changes(seg, minutes: int) -> tuple[list[float], list[float]]:
    dT, dH, j = [], [], 0
    w = timedelta(minutes=minutes)
    for i, p in enumerate(seg):
        while seg[j].t < p.t - w:
            j += 1
        if p.t - seg[j].t >= w * 0.9:
            dT.append(abs(p.temperature_c - seg[j].temperature_c))
            dH.append(abs(p.relative_humidity_pct - seg[j].relative_humidity_pct))
    return dT, dH


def scaled(cfg: EventConfig, k: float) -> EventConfig:
    return replace(cfg, version=f"{cfg.version}-x{k}", temp_slope_thr=cfg.temp_slope_thr * k,
                   rh_slope_thr=cfg.rh_slope_thr * k, min_delta_temp=cfg.min_delta_temp * k,
                   min_delta_rh=cfg.min_delta_rh * k)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--measurements", required=True)
    ap.add_argument("--op-logs")
    ap.add_argument("--room", default="room-01")
    ap.add_argument("--tag", required=True)
    ap.add_argument("--out-root", default="experiments/results")
    a = ap.parse_args(argv)
    rows = [r for r in CsvSource(a.measurements).rows() if r.get("room_id") == a.room]
    ops = load(a.op_logs)[0] if a.op_logs else []
    segs, rep = valid_segments(rows)
    pts = [p for s in segs for p in s]
    hours = (pts[-1].t - pts[0].t).total_seconds() / 3600 if len(pts) > 1 else 0
    lag = [(parse(r["received_at"]) - parse(r["measured_at"])).total_seconds() for r in rows
           if r.get("received_at") and r.get("measured_at")]
    step_T = [abs(b.temperature_c - a.temperature_c) for s in segs for a, b in zip(s, s[1:])]
    step_H = [abs(b.relative_humidity_pct - a.relative_humidity_pct) for s in segs for a, b in zip(s, s[1:])]
    c10T, c10H, c30T, c30H = [], [], [], []
    for s in segs:
        t, h = window_changes(s, 10); c10T += t; c10H += h
        t, h = window_changes(s, 30); c30T += t; c30H += h
    base = EventConfig()
    sens = []
    for k in SCALES:
        d = detect(rows, a.room, scaled(base, k))
        sens.append({"scale": k, "temp_delta_thr": round(base.min_delta_temp * k, 2),
                     "rh_delta_thr": round(base.min_delta_rh * k, 2), "n_events": len(d["events"]),
                     "events_per_day": round(len(d["events"]) / hours * 24, 2) if hours else None,
                     "events": [{"start_taipei": fmt_taipei(parse(e["event"]["start_at"])),
                                 "dT": e["event"]["features"]["temperature_delta_c"],
                                 "dRH": e["event"]["features"]["relative_humidity_delta_pct_points"]}
                                for e in d["events"]][:12]})
    hourly = {}
    for p in pts:
        k = p.t.astimezone(TAIPEI).strftime("%m/%d %H")
        hourly.setdefault(k, []).append(p)
    hourly_rows = [{"hour": k, "n": len(v), "t_min": min(x.temperature_c for x in v), "t_max": max(x.temperature_c for x in v),
                    "rh_min": min(x.relative_humidity_pct for x in v), "rh_max": max(x.relative_humidity_pct for x in v)}
                   for k, v in hourly.items()]
    prof = {"tag": a.tag, "source": a.measurements, "room_id": a.room, "quality": rep.as_dict(),
            "hours": round(hours, 2), "expected_rows_at_30s": int(hours * 120) + 1,
            "temperature": {"min": min(p.temperature_c for p in pts), "max": max(p.temperature_c for p in pts)},
            "humidity": {"min": min(p.relative_humidity_pct for p in pts), "max": max(p.relative_humidity_pct for p in pts)},
            "noise_step_std": {"temperature_c": round(pstdev([b.temperature_c - a.temperature_c for s in segs for a, b in zip(s, s[1:])]), 3),
                               "relative_humidity_pct": round(pstdev([b.relative_humidity_pct - a.relative_humidity_pct for s in segs for a, b in zip(s, s[1:])]), 3)},
            "abs_step_change": {"temperature_c": quantiles(step_T), "relative_humidity_pct": quantiles(step_H)},
            "abs_change_10min": {"temperature_c": quantiles(c10T), "relative_humidity_pct": quantiles(c10H)},
            "abs_change_30min": {"temperature_c": quantiles(c30T), "relative_humidity_pct": quantiles(c30H)},
            "received_minus_measured_s": {"median": round(median(lag), 3) if lag else None,
                                          "min": round(min(lag), 3) if lag else None, "max": round(max(lag), 3) if lag else None},
            "event_config": base.as_dict(), "sensitivity": sens, "hourly": hourly_rows,
            "n_op_logs": len(ops)}
    out = Path(a.out_root) / a.tag
    out.mkdir(parents=True, exist_ok=True)
    (out / "profile.json").write_text(json.dumps(prof, ensure_ascii=False, indent=2), encoding="utf-8")
    png = _plot(pts, ops, out / "profile.png", a.tag)
    _report(prof, out / "profile.md", png)
    print(json.dumps({k: prof[k] for k in ("hours", "abs_change_10min", "noise_step_std")}, ensure_ascii=False))
    print("sensitivity:", [(s["scale"], s["n_events"]) for s in sens])
    return 0


def _plot(pts, ops, path: Path, tag: str) -> str | None:
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.dates as mdates
        import matplotlib.pyplot as plt
    except ImportError:
        return None
    from matplotlib import font_manager
    for f in ("Noto Sans CJK TC", "Noto Sans CJK JP", "Microsoft JhengHei", "PingFang TC"):
        if any(f in x.name for x in font_manager.fontManager.ttflist):
            plt.rcParams["font.family"] = f
            break
    xs = [p.t.astimezone(TAIPEI).replace(tzinfo=None) for p in pts]
    fig, ax1 = plt.subplots(figsize=(11, 4), dpi=150)
    ax1.plot(xs, [p.temperature_c for p in pts], color="#c2410c", lw=1, label="溫度 °C")
    ax1.set_ylabel("溫度 °C", color="#c2410c")
    ax2 = ax1.twinx()
    ax2.plot(xs, [p.relative_humidity_pct for p in pts], color="#1d4ed8", lw=1, label="相對濕度 %")
    ax2.set_ylabel("相對濕度 %", color="#1d4ed8")
    for o in ops:
        t = parse(o.get("operation_at"))
        if t:
            ax1.axvline(t.astimezone(TAIPEI).replace(tzinfo=None), color="#555", ls="--", lw=0.8)
    ax1.xaxis.set_major_formatter(mdates.DateFormatter("%m/%d %H:%M"))
    ax1.set_title(f"室內溫濕度實測（{tag}，臺灣時間）")
    for s in ("top",):
        ax1.spines[s].set_visible(False)
        ax2.spines[s].set_visible(False)
    fig.tight_layout()
    fig.savefig(path)
    plt.close(fig)
    return path.name


def _report(p: dict, path: Path, png: str | None) -> None:
    q = p["quality"]
    sens = "\n".join(f"| ×{s['scale']} | {s['temp_delta_thr']} °C／{s['rh_delta_thr']} 百分點 | {s['n_events']} | {s['events_per_day']} | "
                     + ("、".join(f"{e['start_taipei']}（{e['dT']:+.2f} °C, {e['dRH']:+.2f}）" for e in s["events"][:4]) or "—") + " |"
                     for s in p["sensitivity"])
    md = f"""# 實測量測剖析｜{p['tag']}

> 資料來源：`{p['source']}`（ESP32 實測，A 匯出）。

{f'![溫濕度]({png})' if png else ''}

## 資料品質

| 項目 | 值 |
| --- | --- |
| 期間（UTC） | {q['first_at']} ～ {q['last_at']}（{p['hours']} 小時） |
| 筆數 | {q['total']}（30 秒取樣應有約 {p['expected_rows_at_30s']}），有效 {q['valid']} |
| 取樣間隔中位數 | {q['median_interval_s']} 秒 |
| 缺口（> 2 分鐘） | {len(q['gaps'])} 處 |
| 重送／衝突 | {q['duplicates']}／{q['n_conflicts']} |
| 品質旗標 | {q['flags']} |
| 溫度範圍 | {p['temperature']['min']}～{p['temperature']['max']} °C |
| 濕度範圍 | {p['humidity']['min']}～{p['humidity']['max']} % |
| received_at − measured_at | 中位數 {p['received_minus_measured_s']['median']} 秒（{p['received_minus_measured_s']['min']}～{p['received_minus_measured_s']['max']}）；負值代表裝置時鐘比接收端快 |

## 自然變動幅度

| 指標 | 溫度 °C | 相對濕度 百分點 |
| --- | --- | --- |
| 相鄰兩筆差的標準差（雜訊） | {p['noise_step_std']['temperature_c']} | {p['noise_step_std']['relative_humidity_pct']} |
| 10 分鐘變化絕對值 p50／p90／p99／最大 | {'／'.join(str(v) for v in p['abs_change_10min']['temperature_c'].values())} | {'／'.join(str(v) for v in p['abs_change_10min']['relative_humidity_pct'].values())} |
| 30 分鐘變化絕對值 p50／p90／p99／最大 | {'／'.join(str(v) for v in p['abs_change_30min']['temperature_c'].values())} | {'／'.join(str(v) for v in p['abs_change_30min']['relative_humidity_pct'].values())} |

## 事件門檻敏感度

目前設定 `{p['event_config']['version']}`：斜率視窗 {p['event_config']['slope_window_min']} 分、斜率 {p['event_config']['temp_slope_thr']} °C/分或 {p['event_config']['rh_slope_thr']} 百分點/分、持續 {p['event_config']['min_duration_min']} 分、累積 {p['event_config']['min_delta_temp']} °C 或 {p['event_config']['min_delta_rh']} 百分點。下表把斜率與累積門檻一起乘上倍數。

| 倍數 | 累積門檻 | 事件數 | 每天 | 前幾個事件（臺灣時間、溫度變化、濕度變化） |
| --- | --- | --- | --- | --- |
{sens}

**怎麼讀：** 這段期間{'有' if p['n_op_logs'] else '沒有'}操作日誌（{p['n_op_logs']} 筆）。如果確定沒有操作，事件數就是誤報；如果有操作，要對照操作時間看有沒有被偵測到。門檻只能用訓練期資料調整，調整後改 `EventConfig.version`。
"""
    path.write_text(md, encoding="utf-8")


if __name__ == "__main__":
    raise SystemExit(main())

"""一鍵跑完 B 的評估，輸出可對回資料版本的結果與報告。

真實資料（A 第 3 週匯出；CSV 或 JSON 皆可）：
    python -m experiments.run_all --measurements export/measurements.csv --op-logs export/operation_logs.json \
        --feedback export/feedback.json --events-db data/b_events.db --tag real-w3
    --events-db：用服務實際產生並拿去詢問的事件（event_id 與回饋一致）；不給則用量測重新判定。

只測流程（合成資料，報告會標示）：
    python -m experiments.run_all --synthetic --tag dryrun

輸出：experiments/results/<tag>/ manifest.json、events.json、classification_*.json、coverage.json、ask_burden.json、report.md
"""
from __future__ import annotations

import argparse
import csv
import json
from pathlib import Path

from b_analytics.event_store import EventStore
from b_analytics.events import EventConfig, detect
from b_analytics.labels import LABEL_VERSION, counts, link_labels
from b_analytics.rules import RULESET_VERSION
from b_analytics.sources import normalize_row
from b_analytics.timeutil import fmt_taipei, parse
from experiments import evaluate as ev


def load(path: str | None) -> tuple[list[dict], str]:
    if not path:
        return [], "none"
    p = Path(path)
    if p.suffix.lower() == ".csv":
        with p.open(encoding="utf-8-sig", newline="") as f:
            rows = [{k: (None if v in ("", "null") else v) for k, v in r.items()} for r in csv.DictReader(f)]
        return rows, "real"
    data = json.loads(p.read_text(encoding="utf-8"))
    if isinstance(data, dict):
        return data.get("rows") or data.get("data") or [], data.get("data_origin", "real")
    return data, "real"


def _fmt(x):
    return "—" if x is None else f"{x:.3f}"


def cls_table(r: dict) -> str:
    if r.get("fixed_rule") is None:
        return "（沒有測試集）\n"
    lines = ["| 方法 | 測試數 | macro-F1 | accuracy | 各類 P／R（n） |", "| --- | --- | --- | --- | --- |"]
    for name in ("fixed_rule", "decision_tree"):
        m = r.get(name)
        if not m:
            lines.append(f"| {name} | — | — | — | 未訓練 |")
            continue
        per = "；".join(f"{k}: {v['precision']:.2f}／{v['recall']:.2f}（{v['support']}）" for k, v in m["per_class"].items())
        lines.append(f"| {name} | {m['n']} | {m['macro_f1']:.3f} | {m['accuracy']:.3f} | {per} |")
    out = "\n".join(lines) + "\n"
    for name in ("fixed_rule", "decision_tree"):
        if r.get(name):
            out += f"\n{name} 混淆矩陣（列=真實、欄=預測，{r[name]['labels']}）：`{r[name]['confusion_matrix']}`\n"
    return out


def write_report(out: Path, m: dict, lab: dict, b: dict, mc: dict, cov: dict, ask: dict) -> None:
    banner = ("> ⚠️ **合成資料，只用來驗證流程，數值不可作為實驗結果。**" if m["data_origin"] == "synthetic"
              else "> 資料來源：本組自蒐實測（A 匯出）。")
    bo = "；".join(f"{k} {v['detected']}/{v['n']}" for k, v in cov["by_operation"].items()) or "沒有設備操作日誌"
    md = f"""# B 評估報告｜{m['tag']}

{banner}

## 版本與資料

| 項目 | 值 |
| --- | --- |
| 資料來源 | {m['data_origin']} |
| 量測 | {m['n_measurements']} 筆，指紋 `{m['fingerprint']}` |
| 期間（臺灣時間） | {m['period_taipei'][0]} ～ {m['period_taipei'][1]}，{m['monitored_hours']} 小時 |
| 事件來源 | {m['events_from']} |
| 版本 | {m['env']['detector_version']}、{m['event_config']['version']}、{LABEL_VERSION}、{RULESET_VERSION}、{ev.EVAL_VERSION}、{ev.FIXED_RULE_VERSION} |
| 環境 | Python {m['env']['python']}、scikit-learn {m['env']['sklearn']} |

資料品質：有效 {m['quality'].get('valid')}／{m['quality'].get('total')}，缺口 {len(m['quality'].get('gaps', []))} 處，重送 {m['quality'].get('duplicates')}，衝突 {m['quality'].get('n_conflicts')}，旗標 {m['quality'].get('flags')}。

## 事件與標記

候選偵測 {m['n_runs']} 次，合併為 {m['n_events']} 個事件。標記分布：{lab}

unknown（未回覆、不確定、逾時、沒有紀錄）與 conflict（回饋和日誌不一致）不進入分類。

## 偵測器覆蓋率（以操作日誌為參考）

設備操作 {cov['n_device_ops']} 次，附近有事件的比例 {_fmt(cov['overall_recall'])}（{bo}）。
確認無操作時段共 {cov['confirmed_none_hours']} 小時，其間事件 {cov['events_in_confirmed_none']} 個（每小時 {_fmt(cov['false_alarms_per_hour'])}）。{cov['window']}。

## 事件辨識：有操作／無操作

切分：依事件開始時間，較晚 {int(b['split']['test_frac']*100)}% 作測試，切點 {b['split']['cutoff_start_at']}。
訓練 {b['split']['n_train']}（{b['split']['train_class_dist']}），測試 {b['split']['n_test']}（{b['split']['test_class_dist']}）。排除：{b['excluded_by_label']}。

{cls_table(b)}
採用：**{b['selected']}**。限制：{'；'.join(b['limitations']) or '無'}

## 事件辨識：多類別（探索性）

訓練 {mc['split']['n_train']}（{mc['split']['train_class_dist']}），測試 {mc['split']['n_test']}（{mc['split']['test_class_dist']}）。

{cls_table(mc)}
限制：{'；'.join(mc['limitations']) or '無'}

## 詢問負擔

| 方式 | 詢問數 | 每小時 | 重複詢問率 | 實際回覆率 |
| --- | --- | --- | --- | --- |
| 每次偵測都問 | {ask['baseline']['n_asks']} | {_fmt(ask['baseline']['asks_per_hour'])} | {_fmt(ask['baseline']['duplicate_ask_rate'])} | {_fmt(ask['baseline']['reply_rate_actual'])} |
| 同事件一次＋{ask['merged_cooldown']['cooldown_min']:.0f} 分鐘間隔 | {ask['merged_cooldown']['n_asks']} | {_fmt(ask['merged_cooldown']['asks_per_hour'])} | {_fmt(ask['merged_cooldown']['duplicate_ask_rate'])} | {_fmt(ask['merged_cooldown']['reply_rate_actual'])} |

冷卻間隔擋下 {ask['merged_cooldown']['n_suppressed_by_cooldown']} 個事件。{ask['note']}

## 待補

- [ ] 挑出測試集中判錯的事件，附曲線與回覆時間，說明原因
- [ ] 標明哪些是即時實測、哪些是資料回放
"""
    (out / "report.md").write_text(md, encoding="utf-8")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--measurements")
    ap.add_argument("--op-logs")
    ap.add_argument("--feedback")
    ap.add_argument("--events-db")
    ap.add_argument("--room", default="room-01")
    ap.add_argument("--synthetic", action="store_true")
    ap.add_argument("--days", type=int, default=14)
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--test-frac", type=float, default=0.3)
    ap.add_argument("--tag", default="run")
    ap.add_argument("--out-root", default="experiments/results")
    a = ap.parse_args(argv)
    cfg = EventConfig()

    if a.synthetic:
        from experiments.simulate import simulate, synth_feedback
        sim = simulate(a.days, a.seed, a.room)
        meas, op_logs, origin = sim["measurements"], sim["op_logs"], "synthetic"
    else:
        if not a.measurements:
            ap.error("需要 --measurements 或 --synthetic")
        meas, origin = load(a.measurements)
        meas = [normalize_row(r) for r in meas if r.get("room_id", a.room) == a.room]
        op_logs = load(a.op_logs)[0]
    det = detect(meas, a.room, cfg)
    runs = det["_runs"]
    if a.events_db:
        events = [x["event"] for x in EventStore(a.events_db).all_with_meta() if x["event"]["room_id"] == a.room]
        events_from = f"服務事件庫 {a.events_db}"
    else:
        events = [x["event"] for x in det["events"]]
        events_from = "以量測重新判定"
    feedback = synth_feedback(events, sim["truth"], a.seed) if a.synthetic else (load(a.feedback)[0] if a.feedback else None)

    labeled = link_labels(events, feedback, op_logs)
    times = sorted(parse(r["measured_at"]) for r in meas)
    hours = (times[-1] - times[0]).total_seconds() / 3600 if len(times) > 1 else 0.0
    out = Path(a.out_root) / a.tag
    out.mkdir(parents=True, exist_ok=True)
    manifest = {"tag": a.tag, "data_origin": origin, "n_measurements": len(meas), "fingerprint": ev.fingerprint(meas),
                "period_taipei": [fmt_taipei(times[0], "%Y-%m-%d %H:%M") if times else None,
                                  fmt_taipei(times[-1], "%Y-%m-%d %H:%M") if times else None],
                "monitored_hours": round(hours, 1), "quality": det["quality"], "n_runs": len(runs),
                "n_events": len(events), "events_from": events_from, "event_config": cfg.as_dict(),
                "env": ev.env_info(), "inputs": {k: getattr(a, k) for k in ("measurements", "op_logs", "feedback", "events_db")},
                "synthetic_seed": a.seed if a.synthetic else None}
    b = ev.compare_classifiers(labeled, "binary", a.test_frac)
    mc = ev.compare_classifiers(labeled, "multiclass", a.test_frac)
    cov = ev.detector_coverage(events, op_logs, a.room)
    ask = ev.ask_burden(runs, det["events"], hours, feedback)
    for name, obj in (("manifest", manifest), ("events", labeled), ("classification_binary", b),
                      ("classification_multiclass", mc), ("coverage", cov), ("ask_burden", ask)):
        (out / f"{name}.json").write_text(json.dumps(obj, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    write_report(out, manifest, counts(labeled), b, mc, cov, ask)
    print(f"[{origin}] events={len(events)} labels={counts(labeled)} recall={cov['overall_recall']} -> {out / 'report.md'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""第 3 週評估（A v1 資料格式）。

1. 事件辨識：固定規則 vs 簡單決策樹（有操作／無操作；樣本夠再做多類別）
2. 偵測器覆蓋率：操作日誌中的每次設備操作，附近有沒有事件；確認無操作時段內的事件數（誤報）
3. 詢問負擔：同一批候選偵測，回放「每次偵測都問」vs「同事件只問一次＋冷卻間隔」

原則：完整事件、依 start_at 時間切分、較晚的作測試；特徵只用 detected_at 前的值；unknown 不當負類；
樣本不足不訓練決策樹。
"""
from __future__ import annotations

import hashlib
import json
import platform
from dataclasses import dataclass
from datetime import timedelta

from b_analytics.events import DETECTOR_VERSION, EventConfig, Run, make_event_id
from b_analytics.labels import DEVICES, to_binary
from b_analytics.timeutil import fmt, parse, utcnow

EVAL_VERSION = "eval/2.0.0"
FIXED_RULE_VERSION = "fixed-rule/1.0.0"
NUMERIC_FEATURES = [
    "temperature_delta_c", "relative_humidity_delta_pct_points", "temperature_slope_c_per_min",
    "relative_humidity_slope_pct_points_per_min", "dew_point_delta_c", "start_temperature_c",
    "start_relative_humidity_pct", "minutes_to_detection", "hour_of_day_taipei",
]
MULTICLASS = ["ac", "dehumidifier", "window", "mixed", "none"]


@dataclass(frozen=True)
class SampleRule:
    min_train: int = 20
    min_train_per_class: int = 5
    min_test: int = 10
    min_test_per_class: int = 3


def fixed_rule_binary(f: dict) -> int:
    """看資料前訂定：設備操作多讓溫度或水氣下降；煮飯、洗澡、日照多讓兩者上升。"""
    return int(f["temperature_delta_c"] <= -1.0 or f["dew_point_delta_c"] <= -1.5)


def fixed_rule_multiclass(f: dict) -> str:
    dT, dH, dTd = f["temperature_delta_c"], f["relative_humidity_delta_pct_points"], f["dew_point_delta_c"]
    if dT <= -1.0 and dTd <= -1.5 and dH <= -3:
        return "ac" if dT <= -1.5 else "mixed"
    if dT <= -1.0:
        return "ac"
    if dTd <= -1.5:
        return "dehumidifier"
    if dT < 0 < dH:
        return "window"
    return "none"


def time_split(events: list[dict], test_frac: float = 0.3):
    ev = sorted(events, key=lambda e: e["start_at"])
    if len(ev) < 2:
        return ev, [], None
    k = min(max(1, round(len(ev) * (1 - test_frac))), len(ev) - 1)
    return ev[:k], ev[k:], ev[k]["start_at"]


def metrics(y_true: list, y_pred: list, labels: list) -> dict:
    cm = [[sum(1 for t, p in zip(y_true, y_pred) if t == a and p == b) for b in labels] for a in labels]
    per = {}
    for i, lab in enumerate(labels):
        tp = cm[i][i]
        fp = sum(cm[r][i] for r in range(len(labels))) - tp
        fn = sum(cm[i]) - tp
        p = tp / (tp + fp) if tp + fp else 0.0
        r = tp / (tp + fn) if tp + fn else 0.0
        per[str(lab)] = {"precision": round(p, 3), "recall": round(r, 3),
                         "f1": round(2 * p * r / (p + r), 3) if p + r else 0.0, "support": sum(cm[i])}
    present = [k for k, v in per.items() if v["support"] > 0]
    return {"labels": [str(x) for x in labels], "per_class": per,
            "macro_f1": round(sum(per[k]["f1"] for k in present) / len(present), 3) if present else 0.0,
            "accuracy": round(sum(t == p for t, p in zip(y_true, y_pred)) / len(y_true), 3) if y_true else 0.0,
            "confusion_matrix": cm, "n": len(y_true),
            "note": "列=真實、欄=預測；macro-F1 只平均測試集中有樣本的類別"}


def _dist(ys):
    d = {}
    for y in ys:
        d[str(y)] = d.get(str(y), 0) + 1
    return dict(sorted(d.items()))


def compare_classifiers(events: list[dict], task: str = "binary", test_frac: float = 0.3,
                        sr: SampleRule = SampleRule(), max_depth: int = 3, seed: int = 0) -> dict:
    if task == "binary":
        labeled = [e for e in events if to_binary(e["label"]) is not None]
        y_of, classes, rule = (lambda e: to_binary(e["label"])), [0, 1], fixed_rule_binary
    else:
        labeled = [e for e in events if e["label"] in MULTICLASS]
        y_of, classes, rule = (lambda e: e["label"]), MULTICLASS, fixed_rule_multiclass
    excluded = _dist([e["label"] for e in events if e not in labeled])
    train, test, cutoff = time_split(labeled, test_frac)
    ytr, yte = [y_of(e) for e in train], [y_of(e) for e in test]
    present = [c for c in classes if c in ytr or c in yte]
    res = {"task": task, "eval_version": EVAL_VERSION, "fixed_rule_version": FIXED_RULE_VERSION,
           "n_events": len(events), "n_labeled": len(labeled), "excluded_by_label": excluded,
           "split": {"method": "time_by_event_start", "test_frac": test_frac, "cutoff_start_at": cutoff,
                     "n_train": len(train), "n_test": len(test), "train_class_dist": _dist(ytr),
                     "test_class_dist": _dist(yte)},
           "features": NUMERIC_FEATURES, "fixed_rule": None, "decision_tree": None,
           "selected": "fixed_rule", "limitations": []}
    if not test:
        res["limitations"].append("有標籤的事件不足，切不出測試集。")
        return res
    res["fixed_rule"] = metrics(yte, [rule(e["features"]) for e in test], present)
    why = []
    if len(ytr) < sr.min_train:
        why.append(f"訓練樣本 {len(ytr)} < {sr.min_train}")
    if len(yte) < sr.min_test:
        why.append(f"測試樣本 {len(yte)} < {sr.min_test}")
    for c in present:
        if ytr.count(c) < sr.min_train_per_class:
            why.append(f"訓練集 {c} 只有 {ytr.count(c)} 筆")
        if yte.count(c) < sr.min_test_per_class:
            why.append(f"測試集 {c} 只有 {yte.count(c)} 筆")
    if why:
        res["limitations"].append("樣本不足，不訓練決策樹，維持規則版：" + "；".join(why))
        return res
    from sklearn.tree import DecisionTreeClassifier, export_text
    X = lambda es: [[e["features"][k] for k in NUMERIC_FEATURES] for e in es]  # noqa: E731
    params = {"max_depth": max_depth, "min_samples_leaf": 3, "class_weight": "balanced", "random_state": seed}
    clf = DecisionTreeClassifier(**params).fit(X(train), ytr)
    pred = [int(p) if task == "binary" else str(p) for p in clf.predict(X(test))]
    res["decision_tree"] = {**metrics(yte, pred, present), "params": params,
                            "tree_text": export_text(clf, feature_names=NUMERIC_FEATURES)}
    if res["decision_tree"]["macro_f1"] > res["fixed_rule"]["macro_f1"]:
        res["selected"] = "decision_tree"
    res["limitations"].append("只有一次時間切分，測試樣本少時差異可能來自隨機變動；不宣稱模型普遍優於規則。")
    return res


def detector_coverage(events: list[dict], op_logs: list[dict], room_id: str,
                      before: timedelta = timedelta(minutes=15), after: timedelta = timedelta(minutes=30)) -> dict:
    """操作日誌當參考：每次設備操作附近（操作前 15 分～後 30 分開始）有沒有事件；確認無操作時段的事件數。"""
    starts = [parse(e["start_at"]) for e in events if e["room_id"] == room_id]
    ops = [o for o in op_logs if o.get("room_id", room_id) == room_id]
    per: dict[str, dict] = {}
    for o in ops:
        lab = o.get("operation_label")
        if lab not in DEVICES:
            continue
        key = f"{lab}:{o.get('action')}"
        at = parse(o["operation_at"])
        hit = any(at - before <= s <= at + after for s in starts)
        d = per.setdefault(key, {"n": 0, "detected": 0})
        d["n"] += 1
        d["detected"] += int(hit)
    for d in per.values():
        d["recall"] = round(d["detected"] / d["n"], 3) if d["n"] else None
    none_h, none_ev = 0.0, 0
    for o in ops:
        if o.get("operation_label") == "none" and o.get("observation_end_at"):
            a, b = parse(o["operation_at"]), parse(o["observation_end_at"])
            none_h += (b - a).total_seconds() / 3600
            none_ev += sum(1 for s in starts if a <= s < b)
    n_ops = sum(d["n"] for d in per.values())
    return {"by_operation": dict(sorted(per.items())), "n_device_ops": n_ops,
            "overall_recall": round(sum(d["detected"] for d in per.values()) / n_ops, 3) if n_ops else None,
            "confirmed_none_hours": round(none_h, 2), "events_in_confirmed_none": none_ev,
            "false_alarms_per_hour": round(none_ev / none_h, 3) if none_h else None,
            "window": f"事件開始於操作前 {before.seconds//60} 分至後 {after.seconds//60} 分算偵測到"}


def ask_burden(runs: list[Run], merged_events: list[dict], monitored_hours: float,
               feedback: list[dict] | None = None, cooldown_min: float = 30.0) -> dict:
    """baseline：每個 run 偵測時就問；merged_cooldown：每個合併事件只問一次，且同房間距上次詢問 >= cooldown。"""
    def owner(run: Run) -> str:
        for e in merged_events:
            ev = e["event"] if "event" in e else e
            s, en = parse(ev["start_at"]), parse(ev["end_at"]) if ev["end_at"] else None
            if ev["room_id"] == run.room_id and s <= run.start_at and (en is None or run.start_at <= en):
                return ev["event_id"]
        return make_event_id(run.room_id, run.start_at)

    base = [{"event_id": owner(r), "asked_at": r.detected_at} for r in runs]
    merged, suppressed, last = [], 0, {}
    for e in sorted((x["event"] if "event" in x else x for x in merged_events), key=lambda x: x["detected_at"]):
        d = parse(e["detected_at"])
        prev = last.get(e["room_id"])
        if prev is not None and d - prev < timedelta(minutes=cooldown_min):
            suppressed += 1
            continue
        merged.append({"event_id": e["event_id"], "asked_at": d})
        last[e["room_id"]] = d
    replied = {f["event_id"] for f in (feedback or []) if f.get("status") in ("confirmed", "uncertain")}

    def summ(asks):
        per = {}
        for a in asks:
            per[a["event_id"]] = per.get(a["event_id"], 0) + 1
        dup = sum(c - 1 for c in per.values())
        return {"n_asks": len(asks), "n_events_asked": len(per),
                "asks_per_hour": round(len(asks) / monitored_hours, 3) if monitored_hours else None,
                "duplicate_ask_rate": round(dup / len(asks), 3) if asks else 0.0,
                "reply_rate_actual": round(len(set(per) & replied) / len(per), 3) if feedback is not None and per else None}

    return {"n_runs": len(runs), "monitored_hours": round(monitored_hours, 1), "baseline": summ(base),
            "merged_cooldown": {**summ(merged), "n_suppressed_by_cooldown": suppressed, "cooldown_min": cooldown_min},
            "note": "回覆率只用實際回覆（confirmed／uncertain）計算；實際只部署一種詢問方式時，另一種的回覆率不可觀察。"}


def fingerprint(rows: list[dict]) -> str:
    return hashlib.sha256(json.dumps(rows, sort_keys=True, ensure_ascii=False, default=str).encode()).hexdigest()[:16]


def env_info() -> dict:
    try:
        import sklearn
        skv = sklearn.__version__
    except ImportError:
        skv = None
    return {"python": platform.python_version(), "sklearn": skv, "detector_version": DETECTOR_VERSION,
            "eval_version": EVAL_VERSION, "generated_at": fmt(utcnow())}


__all__ = ["compare_classifiers", "detector_coverage", "ask_burden", "time_split", "metrics", "fingerprint",
           "env_info", "EventConfig"]

"""事件標記：A v1 的回饋（feedback）與主動操作日誌（operation_logs）→ 事件標籤。

回饋
- 每個 feedback_id 取 feedback_version 最大的版本（更正、晚到回覆）。
- 同一事件有多次詢問：取 status=confirmed 中 replied_at 最晚的一筆。
- uncertain、expired、pending → 不產生標籤（未知），不當作「無操作」。
操作日誌
- 設備操作（ac／dehumidifier／window，on／off／open／close 都算）在 [start_at − 15 分, detected_at + 5 分]
  內 → 該設備；兩種以上設備 → mixed。
- operation_label=none 的觀察區間完整涵蓋 [start_at, detected_at] → none。
合併
- 回饋與日誌一致或只有一方 → 採用；兩者不一致 → conflict（不進訓練，列入人工核對）。
- other → 排除並報告數量。
"""
from __future__ import annotations

from datetime import timedelta

from b_analytics.timeutil import parse

LABEL_VERSION = "labels/2.0.0"
DEVICES = {"ac", "dehumidifier", "window"}
OPERATED = DEVICES | {"mixed"}
BEFORE, AFTER = timedelta(minutes=15), timedelta(minutes=5)


def to_binary(label: str | None) -> int | None:
    if label in OPERATED:
        return 1
    if label == "none":
        return 0
    return None


def latest_versions(feedback: list[dict]) -> list[dict]:
    best: dict[str, dict] = {}
    for f in feedback:
        fid = f.get("feedback_id") or f"{f.get('event_id')}|{f.get('asked_at')}"
        v = int(f.get("feedback_version") or 1)
        if fid not in best or v >= int(best[fid].get("feedback_version") or 1):
            best[fid] = f
    return list(best.values())


def feedback_label(event_id: str, fb: list[dict]) -> tuple[str | None, dict]:
    mine = [f for f in fb if f.get("event_id") == event_id]
    statuses = sorted({f.get("status") for f in mine if f.get("status")})
    confirmed = [f for f in mine if f.get("status") == "confirmed" and f.get("operation_label")]
    if not confirmed:
        return None, {"n_asks": len(mine), "statuses": statuses}
    f = max(confirmed, key=lambda x: parse(x.get("replied_at")) or parse("1970-01-01T00:00Z"))
    return f["operation_label"], {"n_asks": len(mine), "statuses": statuses, "feedback_id": f.get("feedback_id"),
                                   "feedback_version": f.get("feedback_version")}


def log_label(event: dict, logs: list[dict]) -> tuple[str | None, list[str]]:
    s, d = parse(event["start_at"]), parse(event["detected_at"])
    room = event["room_id"]
    devs, ids = set(), []
    covered_none = False
    for o in logs:
        if o.get("room_id", room) != room:
            continue
        at = parse(o.get("operation_at"))
        lab = o.get("operation_label")
        if lab in DEVICES and at is not None and s - BEFORE <= at <= d + AFTER:
            devs.add(lab)
            ids.append(o.get("operation_id"))
        elif lab == "none":
            end = parse(o.get("observation_end_at"))
            if at is not None and end is not None and at <= s and d <= end:
                covered_none = True
                ids.append(o.get("operation_id"))
    if len(devs) >= 2:
        return "mixed", ids
    if devs:
        return next(iter(devs)), ids
    return ("none" if covered_none else None), ids


def link_labels(events: list[dict], feedback: list[dict] | None = None, op_logs: list[dict] | None = None) -> list[dict]:
    fb = latest_versions(feedback or [])
    out = []
    for e in events:
        e = dict(e)
        fl, finfo = feedback_label(e["event_id"], fb)
        ll, lids = log_label(e, op_logs or [])
        if fl and ll and fl != ll:
            label, src = "conflict", "both"
        elif fl:
            label, src = fl, ("both" if ll else "feedback")
        elif ll:
            label, src = ll, "op_log"
        else:
            label, src = "unknown", "none"
        e.update(label=label, label_source=src, label_feedback=fl, label_op_log=ll, label_op_ids=lids,
                 feedback_info=finfo, label_version=LABEL_VERSION)
        out.append(e)
    return out


def counts(events: list[dict]) -> dict[str, int]:
    c: dict[str, int] = {}
    for e in events:
        c[e["label"]] = c.get(e["label"], 0) + 1
    return dict(sorted(c.items()))

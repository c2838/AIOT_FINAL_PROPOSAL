"""用 A 的實測量測回放 B 的背景判定，輸出 B 會 PUT 給 A 的事件版本（B→A 聯測樣本）。

    python -m scripts.make_sync_samples --measurements <A 匯出的 CSV 或資料夾> [--step-s 60] [--out docs/examples/sync]

回放方式和正式服務相同：每 step 秒當作「現在」，讀最近 EVENT_LOOKBACK_H 小時的量測，判定後寫入事件庫。
輸出：
- <event_id>.v<N>.json：第 N 版的 PUT 內容（就是 event_versions 保存的原文，路徑 PUT /api/events/<event_id>）
- manifest.json：來源資料、回放參數，以及每個事件各版本在回放中的產生時間
"""
from __future__ import annotations

import argparse
import bisect
import hashlib
import json
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from b_analytics.config import Settings
from b_analytics.event_store import EventStore
from b_analytics.events import DETECTOR_VERSION, EventConfig, detect
from b_analytics.sources import CsvSource
from b_analytics.timeutil import fmt, parse

OUT = Path(__file__).resolve().parent.parent / "docs" / "examples" / "sync"


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--measurements", required=True, type=Path)
    ap.add_argument("--room-id", default="room-01")
    ap.add_argument("--step-s", type=int, default=60, help="回放間隔（秒），預設和 EVENT_POLL_S 相同")
    ap.add_argument("--out", type=Path, default=OUT)
    args = ap.parse_args()

    s = Settings.load()
    rows = [r for r in CsvSource(args.measurements).rows() if r.get("room_id") == args.room_id]
    ts = [parse(r["measured_at"]) for r in rows]
    look, step = timedelta(hours=s.event_lookback_h), timedelta(seconds=args.step_s)
    created: dict[str, dict[int, str]] = {}
    with TemporaryDirectory() as tmp:
        store = EventStore(Path(tmp) / "replay.db")
        now, last = ts[0] + step, ts[-1] + timedelta(minutes=2)
        while now <= last:
            lo, hi = bisect.bisect_left(ts, now - look), bisect.bisect_left(ts, now + timedelta(minutes=1))
            st = store.upsert(detect(rows[lo:hi], args.room_id, EventConfig())["events"], now)
            for eid in st["inserted"] + st["updated"]:
                created.setdefault(eid, {})[store.get(eid)["event_version"]] = fmt(now)
            now += step
        events = list(reversed(store.list(args.room_id, 10_000)))
        args.out.mkdir(parents=True, exist_ok=True)
        for old in args.out.glob("*.v*.json"):
            old.unlink()
        summary = []
        for e in events:
            for v in store.versions(e["event_id"]):
                body = store.version_body(e["event_id"], v["event_version"])
                (args.out / f"{e['event_id']}.v{v['event_version']}.json").write_text(
                    json.dumps(json.loads(body), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            summary.append({"event_id": e["event_id"], "start_at": e["start_at"], "latest_version": e["event_version"],
                            "versions": [{"event_version": v["event_version"], "end_at": v["end_at"],
                                          "quality_flag": v["quality_flag"],
                                          "produced_at_replay_now": created[e["event_id"]][v["event_version"]]}
                                         for v in store.versions(e["event_id"])]})
    src = sorted(args.measurements.glob("*.csv")) if args.measurements.is_dir() else [args.measurements]
    manifest = {
        "purpose": "B→A 事件同步聯測樣本：每個檔案是 B 對 PUT /api/events/{event_id} 送出的一個版本",
        "source": {"files": [p.name for p in src], "rows": len(rows), "room_id": args.room_id,
                   "first_measured_at": fmt(ts[0]), "last_measured_at": fmt(ts[-1]),
                   "sha256": {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in src}},
        "replay": {"step_s": args.step_s, "lookback_h": s.event_lookback_h, "detector_version": DETECTOR_VERSION,
                   "config": EventConfig().as_dict()},
        "events": summary,
    }
    (args.out / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps([(e["event_id"], e["latest_version"]) for e in summary], ensure_ascii=False))


if __name__ == "__main__":
    main()

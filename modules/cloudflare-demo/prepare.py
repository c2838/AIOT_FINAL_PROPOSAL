"""產生本機匯入檔。SQLite 來源唯讀，瀏覽器靜態目錄無匯入檔。"""

import argparse
import json
import math
import sys
from datetime import datetime
from pathlib import Path

MODULES = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(MODULES / "c-web-agent/backend"), str(MODULES / "b-analytics")]

from replay_demo import FIRST, LAST, OPENING, ROOM, WARMUP, load_source
from b_analytics.events import detect
from b_analytics.forecast import COUNTY_DATASET_3DAY
from b_analytics.rules import RULES, RULESET_VERSION


def millis(text):
    return round(datetime.fromisoformat(text).timestamp() * 1000)


def sql_number(value):
    if value is None:
        return "NULL"
    if not math.isfinite(value):
        raise ValueError("量測有非有限數值。")
    return str(value)


def prepare(source, output):
    rows = load_source(source)
    measured = [millis(row["measured_at"]) for row in rows]
    if len(set(measured)) != len(rows):
        raise ValueError("原始量測時間重複。")
    opening = datetime.fromisoformat(OPENING)
    sample = [
        row for row in rows
        if opening - WARMUP < datetime.fromisoformat(row["measured_at"]) <= opening
    ]
    featured, = detect(sample, ROOM)["events"]
    event = featured["event"]
    # 只輸出公開展示所需的分析證據。操作日誌、版本歷史、原始裝置 ID 都留在來源端。
    fields = ("event_id", "room_id", "start_at", "end_at", "detected_at", "quality_flag", "features")
    public_event = {field: event[field] for field in fields}
    public_event["event_version"] = 1
    keep_features = ("temperature_delta_c", "relative_humidity_delta_pct_points")
    public_event["features"] = {key: event["features"].get(key) for key in keep_features}
    metadata = {
        "first": FIRST, "last": LAST,
        "room": ROOM, "count": len(rows), "event": public_event,
        "rules": RULES, "ruleVersion": RULESET_VERSION, "countyDatasets": COUNTY_DATASET_3DAY,
    }

    output.mkdir(parents=True, exist_ok=True)
    with (output / "readings.sql").open("x", encoding="utf-8") as file:
        for row in rows:
            quality = row["quality_flag"]
            if quality not in {"ok", "missing", "invalid_range"}:
                raise ValueError("遇到未支援的量測品質值。")
            values = ", ".join((
                str(millis(row["measured_at"])), str(millis(row["received_at"])),
                sql_number(row["temperature_c"]), sql_number(row["relative_humidity_pct"]),
                "'" + quality + "'",
            ))
            # 同一批來源可安全重試，既有時間戳的匯入讀值保留原樣。
            file.write("INSERT OR IGNORE INTO demo_readings VALUES (" + values + ");\n")
    with (output / "project.mjs").open("x", encoding="utf-8") as file:
        file.write("export default " + json.dumps(metadata, ensure_ascii=False) + ";\n")
    print(f"已為 {len(rows)} 筆量測與 {public_event['event_id']} 產生展示匯入檔。")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", required=True, type=Path, help="完整採集 SQLite 的唯讀來源")
    parser.add_argument(
        "--output", type=Path, default=Path(__file__).parent / "generated",
        help="匯入檔與程式模組的本機目錄",
    )
    options = parser.parse_args()
    prepare(options.source, options.output)

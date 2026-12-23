"""以五天實測循環回放，啟動只接受本機連線的 A、B、C 展示服務。"""
import argparse
from bisect import bisect_left, bisect_right
from contextlib import closing
from datetime import datetime, timedelta
import os
from pathlib import Path
import sqlite3
import sys
from time import sleep
from unittest.mock import patch
from urllib.parse import quote
from urllib.request import urlopen

from fastapi.staticfiles import StaticFiles

from app.api.routes import ReplayInfo
from app.config import ROOT, Settings
from app.models import now, utc_string
from demo_stack import A, B, make_measurement_api, serve

ROOM = "room-01"
FIRST = "2026-12-01T18:56:39.591Z"
LAST = "2026-12-06T18:56:19.525Z"
OPENING = "2026-12-03T17:16:00.000Z"
WARMUP = timedelta(minutes=55)
SAMPLE_INTERVAL = timedelta(seconds=30)
FIELDS = ("schema_version", "measurement_id", "room_id", "device_id", "measured_at",
          "received_at", "temperature_c", "relative_humidity_pct", "quality_flag")


def load_source(path):
    # 保持原始 SQLite 唯讀，依五天聯測清單的起訖時間及房間選取資料。
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        rows = [dict(row) for row in db.execute(
            f"SELECT {', '.join(FIELDS)} FROM measurements "
            "WHERE room_id = ? AND measured_at BETWEEN ? AND ? ORDER BY measured_at, measurement_id",
            (ROOM, FIRST, LAST),
        )]
    if len(rows) != 14389 or rows[0]["measured_at"] != FIRST or rows[-1]["measured_at"] != LAST:
        raise ValueError("來源與已驗證的五天聯測範圍不符。")
    return rows


class MeasurementReplay:
    def __init__(self, path, rows):
        self.path = path
        self.rows = rows
        self.times = [datetime.fromisoformat(row["measured_at"]) for row in rows]
        self.cycle = 0
        # 建庫時要求檔案尚未存在，避免把既有的量測誤當成展示投影。
        with path.open("xb"):
            pass
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("""CREATE TABLE measurements (
                schema_version INTEGER NOT NULL, measurement_id TEXT PRIMARY KEY NOT NULL,
                room_id TEXT NOT NULL, device_id TEXT NOT NULL, measured_at TEXT NOT NULL,
                received_at TEXT NOT NULL, temperature_c REAL, relative_humidity_pct REAL,
                quality_flag TEXT NOT NULL
            )""")
            db.execute("CREATE INDEX replay_room_time ON measurements (room_id, measured_at)")

    def begin(self, wall_time, source_time):
        self.cycle += 1
        self.offset = wall_time - source_time
        # 暖身視窗包含起點，換輪時保留資料集的第一筆。
        self.next = bisect_left(self.times, source_time - WARMUP)
        self.publish(wall_time, replace_window=True)

    def publish(self, wall_time, *, replace_window=False):
        source_time = wall_time - self.offset
        if not replace_window and source_time >= self.times[-1] + SAMPLE_INTERVAL:
            # 換輪以新視窗取代舊視窗。B 單次查詢只看到其中一輪，斜率不會跨首尾。
            self.begin(wall_time, self.times[0] + WARMUP)
            return
        stop = bisect_right(self.times, source_time)
        if stop <= self.next and not replace_window:
            return
        with closing(sqlite3.connect(self.path)) as db, db:
            if replace_window:
                db.execute("DELETE FROM measurements")
            db.executemany(
                "INSERT INTO measurements VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (self.project(row) for row in self.rows[self.next:stop]),
            )
        self.next = stop

    def project(self, row):
        reading = dict(row)
        # 每輪有自己的量測 ID。溫濕度與品質原值保留，兩個時間以相同偏移平移。
        reading["measurement_id"] = f"replay:{self.cycle}:{row['measurement_id']}"
        reading["device_id"] = f"replay-{row['device_id']}"
        for field in ("measured_at", "received_at"):
            reading[field] = utc_string(datetime.fromisoformat(row[field]) + self.offset)
        return tuple(reading[field] for field in FIELDS)


def run(args):
    from b_analytics.config import Settings as BSettings
    from b_analytics.events import detect
    from b_analytics.service import create_app as make_analytics_api

    rows = load_source(args.source)
    opening = datetime.fromisoformat(OPENING)
    start = utc_string(opening - WARMUP)
    initial = [row for row in rows if start < row["measured_at"] <= OPENING]
    featured, = detect(initial, ROOM)["events"]
    event_id = featured["event"]["event_id"]

    folder = args.output_dir.resolve()
    folder.mkdir()
    replay = MeasurementReplay(folder / "measurements.sqlite3", rows)
    replay.begin(now(), opening)
    a_app = make_measurement_api(replay.path, folder / "events.sqlite3")

    with serve(a_app) as a_url:
        # 氣象署授權碼只從環境讀取。無授權時仍可查看室內與事件。
        b_settings = BSettings(
            cwa_api_key=os.environ.get("CWA_API_KEY", ""),
            a_source="http",
            a_history_url=a_url + "/api/measurements/history",
            data_dir=str(folder / "b-data"),
            event_sink="a_api",
            a_event_put_url=a_url + "/api/events/{id}",
        )
        analytics = make_analytics_api(b_settings, featured_event_id=event_id)
        # 歷史事件保留原始日期及固定 ID。它和其回覆永遠存在另一份展示庫。
        analytics.state.store.upsert([featured])
        analytics.state.worker.run_once()
        with urlopen(a_url + "/api/events/" + quote(event_id, safe=""), timeout=3):
            pass
        with serve(analytics) as b_url:
            cfg = Settings(data_mode="real", agent_mode="template", a_api_base_url=a_url,
                           b_api_base_url=b_url, upstream_timeout_s=12)
            # app.main 匯入時也會建立預設 app，將這個初始化的 SQLite 留在展示目錄。
            with patch.dict(os.environ, MOCK_DB=str(folder / "import.sqlite3"), DATA_MODE="mock"):
                from app.main import create_app
            c_app = create_app(cfg, replay=ReplayInfo(
                source_start=FIRST, source_end=LAST, featured_event_id=event_id))
            c_app.mount("/", StaticFiles(directory=args.frontend, html=True))
            with serve(c_app) as url:
                print(f"本機 Demo：{url}/", flush=True)
                while True:
                    replay.publish(now())
                    sleep(1)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", required=True, type=Path, help="含五天範圍的原始採集 SQLite")
    parser.add_argument("--output-dir", required=True, type=Path, help="本輪展示專用的新目錄")
    parser.add_argument("--frontend", type=Path, default=ROOT / "frontend/dist", help="已編譯的前端目錄")
    args = parser.parse_args()
    if not (args.frontend / "index.html").is_file():
        parser.error("缺少已編譯的前端 index.html。")
    try:
        with patch.object(sys, "path", [*sys.path, str(A), str(B)]):
            run(args)
    except KeyboardInterrupt:
        print("已停止本機回放，展示紀錄留在輸出目錄。")
    except (OSError, sqlite3.Error, ValueError) as exc:
        parser.error(f"啟動失敗：{exc}")


if __name__ == "__main__":
    main()

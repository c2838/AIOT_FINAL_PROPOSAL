import os
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Annotated, Literal

from fastapi import FastAPI, HTTPException, Query
from pydantic import BaseModel

from event_api import create_event_router
from feedback_api import create_feedback_router


ROOM_ID = Annotated[str, Query(min_length=1)]
STALE_AFTER = timedelta(seconds=120)
MEASUREMENT_COLUMNS = """
    schema_version, measurement_id, room_id, device_id, measured_at,
    received_at, temperature_c, relative_humidity_pct, quality_flag
"""


class Measurement(BaseModel):
    schema_version: Literal[1]
    measurement_id: str
    room_id: str
    device_id: str
    measured_at: str
    received_at: str
    temperature_c: float | None
    relative_humidity_pct: float | None
    quality_flag: Literal["ok", "missing", "invalid_range"]
    is_stale: bool


def parse_instant(value: str) -> datetime:
    instant = datetime.fromisoformat(value)
    if instant.utcoffset() is None:
        raise ValueError("timezone required")
    return instant.astimezone(timezone.utc)


def sqlite_bound(instant: datetime) -> str:
    # 庫內時間只有毫秒。兩個邊界都向上對齊，才能保留原本的 [from, to)。
    remainder = instant.microsecond % 1000
    if remainder:
        instant += timedelta(microseconds=1000 - remainder)
    return instant.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def read_rows(db_path: Path, sql: str, params: tuple[str, ...]) -> list[sqlite3.Row]:
    # 每次請求開一條唯讀連線。? 參數由 SQLite 綁定，避免拼接使用者輸入。
    try:
        with closing(sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            return db.execute(sql, params).fetchall()
    except sqlite3.Error as exc:
        raise HTTPException(503, "Measurement database unavailable") from exc


def as_measurement(row: sqlite3.Row, now: datetime) -> Measurement:
    age = now - parse_instant(row["measured_at"])
    return Measurement(**dict(row), is_stale=age > STALE_AFTER)


def create_app() -> FastAPI:
    # 啟動時明確指定資料庫，讓測試庫與實際採集庫使用同一份程式。
    db_file = os.environ.get("A_MEASUREMENTS_DB")
    if not db_file or not Path(db_file).is_file():
        raise RuntimeError("A_MEASUREMENTS_DB must point to an existing SQLite file")
    db_path = Path(db_file).resolve()
    app = FastAPI(title="A Measurement API")

    event_file = os.environ.get("A_EVENTS_DB")
    if event_file:
        event_path = Path(event_file).resolve()
        # 事件使用獨立的 SQLite，避免將事件資料表寫入量測採集庫。
        if event_path == db_path or (event_path.exists() and event_path.samefile(db_path)):
            raise RuntimeError("A_EVENTS_DB 必須使用與量測不同的 SQLite 檔案")
        app.include_router(create_event_router(event_path))
        app.include_router(create_feedback_router(event_path))

    @app.get("/api/measurements/latest")
    def latest(room_id: ROOM_ID) -> Measurement | None:
        rows = read_rows(db_path, f"""
            SELECT {MEASUREMENT_COLUMNS}
            FROM measurements
            WHERE room_id = ?
            ORDER BY measured_at DESC, measurement_id DESC
            LIMIT 1
        """, (room_id,))
        if not rows:
            return None
        return as_measurement(rows[0], datetime.now(timezone.utc))

    @app.get("/api/measurements/history")
    def history(
        room_id: ROOM_ID,
        start: Annotated[str, Query(alias="from")],
        end: Annotated[str, Query(alias="to")],
    ) -> list[Measurement]:
        try:
            start_at, end_at = parse_instant(start), parse_instant(end)
            if start_at >= end_at:
                raise ValueError("invalid time range")
            bounds = sqlite_bound(start_at), sqlite_bound(end_at)
        except (ValueError, OverflowError) as exc:
            raise HTTPException(422, "Use timezone-aware timestamps with from < to") from exc

        rows = read_rows(db_path, f"""
            SELECT {MEASUREMENT_COLUMNS}
            FROM measurements
            WHERE room_id = ? AND measured_at >= ? AND measured_at < ?
            ORDER BY measured_at, measurement_id
        """, (room_id, *bounds))
        now = datetime.now(timezone.utc)
        return [as_measurement(row, now) for row in rows]

    return app

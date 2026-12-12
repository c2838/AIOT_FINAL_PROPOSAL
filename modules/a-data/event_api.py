import json
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, Any, Literal

from fastapi import APIRouter, HTTPException, Query, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator


Identifier = Annotated[str, Field(min_length=1, max_length=100)]


class Event(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    event_id: Identifier
    room_id: Identifier
    start_at: str
    end_at: str | None = None
    detected_at: str
    features: dict[str, Any]
    quality_flag: Literal["ok", "gap"]
    event_version: Annotated[int, Field(strict=True, ge=1, le=2**63 - 1)]

    @field_validator("start_at", "end_at", "detected_at")
    @classmethod
    def timestamp(cls, value: str | None) -> str | None:
        # 統一事件時間為 UTC 毫秒格式，SQLite 可以直接用字串排序。
        if value is None:
            return None
        timestamp = datetime.fromisoformat(value)
        if "T" not in value or timestamp.utcoffset() is None or timestamp.microsecond % 1000:
            raise ValueError("時間須包含時區，並精確至毫秒")
        try:
            return timestamp.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        except OverflowError as exc:
            raise ValueError("時間超出可轉換範圍") from exc


def create_event_router(db_path: Path) -> APIRouter:
    router = APIRouter(prefix="/api/events")
    with closing(sqlite3.connect(db_path)) as db, db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS event_versions (
                event_id TEXT NOT NULL,
                event_version INTEGER NOT NULL,
                room_id TEXT NOT NULL,
                start_at TEXT NOT NULL,
                body TEXT NOT NULL,
                PRIMARY KEY (event_id, event_version)
            )
        """)
        db.execute("""
            CREATE INDEX IF NOT EXISTS event_versions_by_room
            ON event_versions (room_id, start_at, event_id)
        """)

    def read(sql: str, value: str) -> list[Event]:
        try:
            with closing(sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True)) as db:
                return [Event.model_validate_json(body) for (body,) in db.execute(sql, (value,))]
        except sqlite3.Error as exc:
            raise HTTPException(503, "事件資料庫暫時無法讀取") from exc

    @router.put("/{event_id}", response_model=Event, responses={
        201: {"model": Event}, 204: {"description": "相同版本已保存"},
        409: {"description": "版本內容衝突或前一版尚未保存"},
    })
    def put_event(event_id: str, event: Event) -> Response:
        if event_id != event.event_id:
            return JSONResponse(
                {"code": "invalid_event", "message": "路徑與內容的 event_id 必須一致"},
                status_code=422,
            )

        try:
            # 固定鍵的順序，讓 JSON 排版或鍵順序不影響重送比對。
            body = json.dumps(event.model_dump(), sort_keys=True, ensure_ascii=False, allow_nan=False)
        except ValueError as exc:
            raise HTTPException(422, "事件特徵必須是有效的 JSON 值") from exc

        version = event.event_version
        try:
            with closing(sqlite3.connect(db_path)) as db, db:
                # 先取得寫入鎖，再檢查版本。平行請求會在前一次提交後取得最新狀態。
                db.execute("BEGIN IMMEDIATE")
                existing = db.execute(
                    "SELECT body FROM event_versions WHERE event_id = ? AND event_version = ?",
                    (event_id, version),
                ).fetchone()
                if existing is not None:
                    if existing[0] == body:
                        return Response(status_code=204)
                    return JSONResponse({
                        "code": "event_version_conflict", "message": "同一事件版本已保存不同內容",
                        "event_id": event_id, "event_version": version,
                    }, status_code=409)

                latest, = db.execute(
                    "SELECT COALESCE(MAX(event_version), 0) FROM event_versions WHERE event_id = ?",
                    (event_id,),
                ).fetchone()
                if version != latest + 1:
                    return JSONResponse({
                        "code": "event_version_gap", "message": "前一版尚未保存",
                        "event_id": event_id, "event_version": version, "expected_version": latest + 1,
                    }, status_code=409)

                db.execute(
                    "INSERT INTO event_versions (event_id, event_version, room_id, start_at, body) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (event_id, version, event.room_id, event.start_at, body),
                )
            # 離開交易區塊後已提交，才回覆 B 這一版已保存。
            return JSONResponse(event.model_dump(), status_code=201 if version == 1 else 200)
        except sqlite3.Error as exc:
            raise HTTPException(503, "事件資料庫暫時無法寫入") from exc

    @router.get("")
    def list_events(room_id: Annotated[str, Query(min_length=1)]) -> list[Event]:
        # 每個事件只列最新版。比對版本時仍使用完整的歷史表。
        return read("""
            SELECT current.body FROM event_versions AS current
            WHERE current.room_id = ?
              AND current.event_version = (
                SELECT MAX(previous.event_version) FROM event_versions AS previous
                WHERE previous.event_id = current.event_id
              )
            ORDER BY current.start_at DESC, current.event_id
        """, room_id)

    @router.get("/{event_id}")
    def latest_event(event_id: str) -> Event:
        versions = read("""
            SELECT body FROM event_versions WHERE event_id = ?
            ORDER BY event_version DESC LIMIT 1
        """, event_id)
        if not versions:
            raise HTTPException(404, "查無此事件")
        return versions[0]

    @router.get("/{event_id}/versions")
    def event_history(event_id: str) -> list[Event]:
        versions = read("""
            SELECT body FROM event_versions WHERE event_id = ? ORDER BY event_version
        """, event_id)
        if not versions:
            raise HTTPException(404, "查無此事件")
        return versions

    return router

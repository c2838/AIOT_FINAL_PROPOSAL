import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, Literal

from fastapi import APIRouter
from fastapi.responses import JSONResponse
from pydantic import (
    AfterValidator, AwareDatetime, BaseModel, ConfigDict, Field, PlainSerializer,
    StringConstraints, model_validator,
)


def utc_milliseconds(value: datetime) -> datetime:
    try:
        value = value.astimezone(timezone.utc)
    except OverflowError as exc:
        raise ValueError("時間超出可轉換範圍") from exc
    return value.replace(microsecond=(value.microsecond // 1000) * 1000)


def utc_text(value: datetime) -> str:
    return value.isoformat(timespec="milliseconds").replace("+00:00", "Z")


Identifier = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
Timestamp = Annotated[
    AwareDatetime,
    AfterValidator(utc_milliseconds),
    PlainSerializer(utc_text, return_type=str, when_used="json"),
]
Version = Annotated[int, Field(strict=True, ge=1)]
OperationLabel = Literal["ac", "dehumidifier", "window", "mixed", "none", "other"]


class Inquiry(BaseModel):
    model_config = ConfigDict(extra="forbid")

    feedback_id: Identifier
    event_id: Identifier
    asked_at: Timestamp
    expires_at: Timestamp

    @model_validator(mode="after")
    def check_period(self):
        if self.expires_at <= self.asked_at:
            raise ValueError("期限必須晚於詢問時間")
        return self


class Ask(Inquiry):
    status: Literal["pending"] = "pending"
    replied_at: None = None
    operation_at: None = None
    operation_label: None = None


class Reply(BaseModel):
    model_config = ConfigDict(extra="forbid")

    feedback_version: Version
    status: Literal["confirmed", "uncertain"]
    replied_at: Timestamp
    operation_at: Timestamp | None = None
    operation_label: OperationLabel | None = None

    @model_validator(mode="after")
    def check_operation(self):
        if (self.status == "confirmed") != (self.operation_label is not None):
            raise ValueError("已確認須有操作分類，不確定時分類為空")
        if self.operation_at is not None and (
            self.operation_label in (None, "none") or self.operation_at > self.replied_at
        ):
            raise ValueError("請檢查實際操作時間")
        return self


class Feedback(Inquiry):
    status: Literal["pending", "confirmed", "uncertain", "expired"]
    replied_at: Timestamp | None
    operation_at: Timestamp | None
    operation_label: OperationLabel | None
    feedback_version: Version
    updated_at: Timestamp


def error(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse({"error": {"code": code, "message": message}}, status_code=status)


@contextmanager
def feedback_transaction(db_path: Path):
    # 讀取也可能追加逾時版本，先鎖定寫入，避免兩個請求同時追加。
    with closing(sqlite3.connect(db_path)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        yield db


def clock_now() -> datetime:
    return utc_milliseconds(datetime.now(timezone.utc))


def expire_if_due(db: sqlite3.Connection, item: Feedback) -> Feedback:
    now = clock_now()
    if item.status != "pending" or now < item.expires_at:
        return item
    expired = item.model_copy(update={
        "status": "expired",
        "feedback_version": item.feedback_version + 1,
        "updated_at": now,
    })
    save_revision(db, expired)
    return expired


def find_revision(db: sqlite3.Connection, feedback_id: str, version: int) -> Feedback | None:
    row = db.execute(
        "SELECT body FROM feedback_versions WHERE feedback_id = ? AND feedback_version = ?",
        (feedback_id, version),
    ).fetchone()
    return Feedback.model_validate_json(row[0]) if row is not None else None


def current_feedback(db: sqlite3.Connection, feedback_id: str) -> Feedback | None:
    row = db.execute(
        "SELECT body FROM feedback_versions WHERE feedback_id = ? "
        "ORDER BY feedback_version DESC LIMIT 1",
        (feedback_id,),
    ).fetchone()
    return expire_if_due(db, Feedback.model_validate_json(row[0])) if row is not None else None


def save_revision(db: sqlite3.Connection, feedback: Feedback) -> None:
    # 每次新增獨立版本，保留原始詢問與後續回覆。
    db.execute(
        "INSERT INTO feedback_versions (feedback_id, feedback_version, event_id, body) "
        "VALUES (?, ?, ?, ?)",
        (feedback.feedback_id, feedback.feedback_version, feedback.event_id, feedback.model_dump_json()),
    )


def create_feedback_router(db_path: Path) -> APIRouter:
    router = APIRouter(prefix="/api/feedback")
    with closing(sqlite3.connect(db_path)) as db, db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS feedback_versions (
                feedback_id TEXT NOT NULL,
                feedback_version INTEGER NOT NULL,
                event_id TEXT NOT NULL,
                body TEXT NOT NULL,
                PRIMARY KEY (feedback_id, feedback_version)
            )
        """)

        db.execute("""
            CREATE INDEX IF NOT EXISTS feedback_versions_by_event
            ON feedback_versions (event_id, feedback_id, feedback_version)
        """)

    @router.post("", status_code=201, response_model=Feedback)
    def create_feedback(ask: Ask):
        try:
            with feedback_transaction(db_path) as db:
                original = find_revision(db, ask.feedback_id, 1)
                if original is not None:
                    if original.model_dump(include=set(Ask.model_fields)) != ask.model_dump():
                        return error(409, "version_conflict", "詢問識別碼已被另一筆詢問使用")
                    # 重送仍用第 1 版比對原始發問，回傳目前最新的回覆。
                    return current_feedback(db, ask.feedback_id)

                event = db.execute(
                    "SELECT 1 FROM event_versions WHERE event_id = ? LIMIT 1",
                    (ask.event_id,),
                ).fetchone()
                if event is None:
                    return error(404, "missing", "查無此事件")

                created = Feedback(**ask.model_dump(), feedback_version=1, updated_at=clock_now())
                save_revision(db, created)
                result = expire_if_due(db, created)
            # 等 SQLite 提交交易後，才回覆 C。
            return result
        except sqlite3.Error:
            return error(503, "storage_unavailable", "回覆資料庫暫時無法寫入")

    @router.put("/{feedback_id}", response_model=Feedback)
    def reply_to_feedback(feedback_id: Identifier, reply: Reply):
        try:
            with feedback_transaction(db_path) as db:
                current = current_feedback(db, feedback_id)
                if current is None:
                    return error(404, "missing", "查無此詢問")

                changes = reply.model_dump(exclude={"feedback_version"})
                latest_changes = current.model_dump(include=set(changes))
                version_gap = current.feedback_version - reply.feedback_version
                if changes == latest_changes:
                    if version_gap in (0, 1):
                        return current
                    if version_gap == 2:
                        # 上次寫入若跨過逾時版本，重送同一答案仍回傳已保存的結果。
                        previous = find_revision(db, feedback_id, current.feedback_version - 1)
                        if previous is not None and previous.status == "expired":
                            return current
                # A 自動追加的逾時版沒有使用者回答，可接續前一版的送出。
                after_expiry = version_gap == 1 and current.status == "expired"
                if version_gap != 0 and not after_expiry:
                    return error(409, "version_conflict", "回覆已有新版本，請重新查詢後更正")
                if reply.replied_at < current.asked_at:
                    return error(422, "invalid", "回覆時間早於詢問時間")

                # 請求中的版本是 C 讀到的版本。只有 A 會為這筆修改加 1。
                updated = current.model_copy(update={
                    **changes,
                    "feedback_version": current.feedback_version + 1,
                    "updated_at": clock_now(),
                })
                save_revision(db, updated)
            return updated
        except sqlite3.Error:
            return error(503, "storage_unavailable", "回覆資料庫暫時無法寫入")

    @router.get("")
    def list_feedback(event_id: Identifier) -> list[Feedback]:
        try:
            with feedback_transaction(db_path) as db:
                # 每個詢問只取最高版號，再檢查是否需要追加逾時版。
                rows = db.execute("""
                    SELECT current.body
                    FROM feedback_versions AS current
                    WHERE current.event_id = ?
                      AND current.feedback_version = (
                          SELECT MAX(previous.feedback_version)
                          FROM feedback_versions AS previous
                          WHERE previous.feedback_id = current.feedback_id
                      )
                    ORDER BY current.feedback_id
                """, (event_id,)).fetchall()
                items = [expire_if_due(db, Feedback.model_validate_json(row[0])) for row in rows]
        except sqlite3.Error:
            return error(503, "storage_unavailable", "回覆資料庫暫時無法使用")
        return sorted(items, key=lambda item: item.asked_at, reverse=True)

    @router.get("/{feedback_id}", response_model=Feedback)
    def get_feedback(feedback_id: Identifier):
        try:
            with feedback_transaction(db_path) as db:
                item = current_feedback(db, feedback_id)
        except sqlite3.Error:
            return error(503, "storage_unavailable", "回覆資料庫暫時無法使用")
        if item is None:
            return error(404, "missing", "查無此詢問")
        return item

    @router.get("/{feedback_id}/history", response_model=list[Feedback])
    def get_feedback_history(feedback_id: Identifier):
        try:
            with feedback_transaction(db_path) as db:
                if current_feedback(db, feedback_id) is None:
                    return error(404, "missing", "查無此詢問")
                rows = db.execute(
                    "SELECT body FROM feedback_versions WHERE feedback_id = ? ORDER BY feedback_version",
                    (feedback_id,),
                ).fetchall()
        except sqlite3.Error:
            return error(503, "storage_unavailable", "回覆資料庫暫時無法使用")
        return [Feedback.model_validate_json(row[0]) for row in rows]

    return router

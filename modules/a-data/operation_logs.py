"""Import and query v1 operation logs in a separate SQLite database."""

import argparse
import hashlib
import json
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path


ACTIONS = {
    "ac": {"on", "off"},
    "dehumidifier": {"on", "off"},
    "window": {"open", "close"},
    "none": {None},
}
INPUT_FIELDS = {"room_id", "operation_at", "observation_end_at", "operation_label", "action"}


def utc_text(value):
    """Convert a timestamp with a timezone to the v1 UTC format."""
    if not isinstance(value, str) or "T" not in value:
        raise ValueError("timestamps must use ISO 8601 with a timezone")
    parsed = datetime.fromisoformat(value)
    if parsed.utcoffset() is None or parsed.microsecond % 1000:
        raise ValueError("timestamps need a timezone and at most millisecond precision")
    return parsed.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def normalize(item):
    if not isinstance(item, dict) or item.keys() - INPUT_FIELDS:
        raise ValueError("expected an operation object with v1 import fields")
    room = item.get("room_id")
    label, action = item.get("operation_label"), item.get("action")
    if not isinstance(room, str) or not 1 <= len(room.strip()) <= 100:
        raise ValueError("room_id must be a non-empty string of at most 100 characters")
    if not isinstance(label, str) or label not in ACTIONS:
        raise ValueError("unsupported operation_label")
    if (action is not None and not isinstance(action, str)) or action not in ACTIONS[label]:
        raise ValueError("action does not match operation_label")
    start = utc_text(item.get("operation_at"))
    end_input = item.get("observation_end_at")
    end = utc_text(end_input) if end_input is not None else None
    if label == "none" and (end is None or end <= start):
        raise ValueError("none needs an observation end after its start")
    if label != "none" and end is not None:
        raise ValueError("observation_end_at must be null for an action")
    return room.strip(), start, end, label, action


def import_logs(path, source):
    payload = json.loads(source.read_text(encoding="utf-8-sig"))
    if not isinstance(payload, list):
        raise ValueError("input must be a JSON array")
    rows = []
    recorded_at = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    # Validate the entire file before opening the database for writing.
    for index, item in enumerate(payload, start=1):
        try:
            fields = normalize(item)
        except ValueError as exc:
            raise ValueError(f"record {index}: {exc}") from exc
        # Equal normalized fields produce the same ID, including timestamps supplied in different zones.
        digest = hashlib.sha256(json.dumps(fields, ensure_ascii=False).encode("utf-8")).hexdigest()
        rows.append(("op-" + digest, *fields, recorded_at))

    with closing(sqlite3.connect(path)) as db, db:
        db.execute("BEGIN")
        db.execute("""
            CREATE TABLE IF NOT EXISTS operation_logs (
                operation_id TEXT PRIMARY KEY NOT NULL,
                room_id TEXT NOT NULL,
                operation_at TEXT NOT NULL,
                observation_end_at TEXT,
                operation_label TEXT NOT NULL,
                action TEXT,
                recorded_at TEXT NOT NULL
            )
        """)
        db.execute("""
            CREATE INDEX IF NOT EXISTS operation_logs_by_room_time
            ON operation_logs (room_id, operation_at)
        """)
        cursor = db.executemany("""
            INSERT INTO operation_logs (
                operation_id, room_id, operation_at, observation_end_at,
                operation_label, action, recorded_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(operation_id) DO NOTHING
        """, rows)
        return {"inserted": cursor.rowcount, "duplicates": len(rows) - cursor.rowcount}


def query_logs(path, room, start, end):
    start, end = utc_text(start), utc_text(end)
    if start >= end:
        raise ValueError("--from must be earlier than --to")
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        # Point actions use [from, to). Observation intervals are included when they overlap it.
        return [dict(row) for row in db.execute("""
            SELECT operation_id, room_id, operation_at, observation_end_at,
                   operation_label, action, recorded_at
            FROM operation_logs
            WHERE room_id = ? AND operation_at < ?
              AND (operation_at >= ? OR observation_end_at > ?)
            ORDER BY operation_at, operation_id
        """, (room.strip(), end, start, start))]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True, help="path to the operation log SQLite file")
    commands = parser.add_subparsers(dest="command", required=True)
    importer = commands.add_parser("import", help="import a UTF-8 JSON array of operation logs")
    importer.add_argument("source", type=Path, help="path to the input JSON file")
    query = commands.add_parser("query", help="query logs for a room and time interval")
    query.add_argument("--room-id", required=True)
    query.add_argument("--from", dest="start", required=True)
    query.add_argument("--to", dest="end", required=True)
    args = parser.parse_args()
    try:
        if args.command == "import":
            result = import_logs(args.db, args.source)
        else:
            result = query_logs(args.db, args.room_id, args.start, args.end)
    except (OSError, OverflowError, ValueError, sqlite3.Error) as exc:
        parser.exit(1, f"error: {exc}\n")
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

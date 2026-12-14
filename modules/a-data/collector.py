import json
import math
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

TOPIC = "aiot/v1/rooms/room-01/devices/sensor-01/measurements"
DB_PATH = Path(__file__).resolve().with_name("measurements.sqlite3")
FIELDS = (
    "schema_version", "measurement_id", "room_id", "device_id",
    "measured_at", "temperature_c", "relative_humidity_pct",
)


def utc_text(value):
    # 以固定的 UTC 毫秒格式存入，SQLite 就能依字串排序時間。
    if value.tzinfo is None:
        raise ValueError("measured_at requires a timezone")
    return value.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def save_measurement(db, line):
    received_at = utc_text(datetime.now(timezone.utc))
    item = json.loads(line)
    if not isinstance(item, dict):
        raise ValueError("measurement must be a JSON object")
    if type(item.get("schema_version")) is not int or item["schema_version"] != 1:
        raise ValueError("expected schema_version 1")
    if (item.get("room_id"), item.get("device_id")) != ("room-01", "sensor-01"):
        raise ValueError("room or device does not match the subscribed topic")
    measurement_id = item.get("measurement_id")
    if not isinstance(measurement_id, str) or not measurement_id.strip():
        raise ValueError("missing measurement_id")
    item["measured_at"] = utc_text(datetime.fromisoformat(item["measured_at"]))

    # null 保留為缺值。數字出界仍存原值，供分析端判斷是否使用。
    quality = "ok"
    for field, low, high in (("temperature_c", -40, 125), ("relative_humidity_pct", 0, 100)):
        value = item[field]
        if value is None:
            if quality == "ok":
                quality = "missing"
        elif type(value) not in (int, float) or not math.isfinite(value):
            raise ValueError(f"{field} must be a finite number or null")
        elif not low <= value <= high:
            quality = "invalid_range"

    values = tuple(item[field] for field in FIELDS)
    with db:
        result = db.execute("""
            INSERT INTO measurements (
                schema_version, measurement_id, room_id, device_id, measured_at,
                temperature_c, relative_humidity_pct, received_at, quality_flag
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(measurement_id) DO NOTHING
        """, values + (received_at, quality))
    if result.rowcount:
        print(f"SAVED {measurement_id} {item['measured_at']} "
              f"temperature={item['temperature_c']} humidity={item['relative_humidity_pct']} "
              f"quality={quality}", flush=True)
    else:
        old = db.execute("SELECT * FROM measurements WHERE measurement_id = ?", (measurement_id,)).fetchone()
        same = tuple(old[field] for field in FIELDS) == values
        print(f"{received_at} {'DUPLICATE' if same else 'CONFLICT'} {measurement_id}", flush=True)


def collect(db, subscriber):
    # 呼叫已安裝的 mosquitto_sub。-R 跳過 broker 留存的舊訊息。
    args = [str(subscriber), "-h", "127.0.0.1", "-p", "1884", "-q", "1", "-t", TOPIC, "-R"]
    while True:
        print(f"SUBSCRIBING {TOPIC}", flush=True)
        feed = subprocess.Popen(args, stdout=subprocess.PIPE, text=True, encoding="utf-8")
        try:
            for line in feed.stdout:
                try:
                    save_measurement(db, line)
                except (KeyError, TypeError, ValueError, OverflowError) as error:
                    print(f"{utc_text(datetime.now(timezone.utc))} REJECTED {error}", flush=True)
        finally:
            if feed.poll() is None:
                feed.terminate()
            feed.wait()
            feed.stdout.close()
        print("Subscriber exited. Retrying in 3 seconds.", flush=True)
        time.sleep(3)


if __name__ == "__main__":
    if len(sys.argv) != 2 or not Path(sys.argv[1]).is_file():
        raise SystemExit("Usage: py collector.py <path-to-mosquitto_sub.exe>")
    with closing(sqlite3.connect(DB_PATH, timeout=10)) as db:
        db.row_factory = sqlite3.Row
        db.execute("""
            CREATE TABLE IF NOT EXISTS measurements (
                schema_version INTEGER NOT NULL,
                measurement_id TEXT PRIMARY KEY NOT NULL,
                room_id TEXT NOT NULL,
                device_id TEXT NOT NULL,
                measured_at TEXT NOT NULL,
                temperature_c REAL,
                relative_humidity_pct REAL,
                received_at TEXT NOT NULL,
                quality_flag TEXT NOT NULL
            )
        """)
        print(f"SQLite: {DB_PATH}", flush=True)
        try:
            collect(db, Path(sys.argv[1]))
        except KeyboardInterrupt:
            print("Collector stopped.")

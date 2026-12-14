"""上游 A 的資料來源。三種來源回傳相同的 A v1 欄位（dict），後續流程不需要知道來源。

欄位（A《室內感測與回饋資料格式 v1》）：
    schema_version, measurement_id, room_id, device_id, measured_at, received_at,
    temperature_c, relative_humidity_pct, quality_flag
時間比較一律轉 UTC；查詢區間為半開 [start, end)。
"""
from __future__ import annotations

import csv
import json
import sqlite3
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Protocol

from b_analytics.timeutil import fmt, parse

NUMERIC = ("temperature_c", "relative_humidity_pct")


class SourceError(Exception):
    """上游來源無法讀取（檔案不存在、資料庫鎖住、API 失敗）。"""


class MeasurementSource(Protocol):
    name: str

    def history(self, room_id: str, start: datetime, end: datetime) -> list[dict]: ...


def _num(v):
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip()
    if s in ("", "null", "None", "NaN", "nan"):
        return None
    return float(s)


def normalize_row(r: dict) -> dict:
    out = dict(r)
    for k in NUMERIC:
        out[k] = _num(r.get(k))
    if out.get("schema_version") not in (None, ""):
        out["schema_version"] = int(out["schema_version"])
    return out


def _in_range(r: dict, room_id: str, start: datetime, end: datetime) -> bool:
    if r.get("room_id") != room_id:
        return False
    t = parse(r.get("measured_at"))
    return t is not None and start <= t < end


class CsvSource:
    """A 匯出的 CSV（單檔或資料夾內所有 *.csv）。檔案有變動才重讀。"""

    name = "csv"

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self._cache: tuple[tuple, list[dict]] | None = None

    def _files(self) -> list[Path]:
        if self.path.is_dir():
            return sorted(self.path.glob("*.csv"))
        if self.path.exists():
            return [self.path]
        raise SourceError(f"找不到量測檔 {self.path}")

    def rows(self) -> list[dict]:
        files = self._files()
        key = tuple((str(f), f.stat().st_mtime_ns) for f in files)
        if self._cache and self._cache[0] == key:
            return self._cache[1]
        rows: list[dict] = []
        for f in files:
            with f.open(encoding="utf-8-sig", newline="") as fh:
                rows.extend(normalize_row(r) for r in csv.DictReader(fh))
        rows.sort(key=lambda r: r.get("measured_at") or "")
        self._cache = (key, rows)
        return rows

    def history(self, room_id, start, end):
        return [r for r in self.rows() if _in_range(r, room_id, start, end)]


class SqliteSource:
    """A 的 SQLite，以唯讀模式開啟，不影響 A 寫入。欄位名稱沿用 A v1。"""

    name = "sqlite"
    COLS = ("schema_version", "measurement_id", "room_id", "device_id", "measured_at", "received_at",
            "temperature_c", "relative_humidity_pct", "quality_flag")

    def __init__(self, path: str | Path, table: str = "measurements"):
        self.path = Path(path)
        if not table.replace("_", "").isalnum():
            raise ValueError("表名只能包含英數與底線")
        self.table = table

    def history(self, room_id, start, end):
        if not self.path.exists():
            raise SourceError(f"找不到 A 的資料庫 {self.path}")
        uri = f"file:{self.path.as_posix()}?mode=ro"
        try:
            with sqlite3.connect(uri, uri=True, timeout=5) as conn:
                conn.row_factory = sqlite3.Row
                have = {r[1] for r in conn.execute(f"PRAGMA table_info({self.table})")}
                cols = [c for c in self.COLS if c in have]
                missing = {"measurement_id", "room_id", "measured_at", "temperature_c", "relative_humidity_pct"} - have
                if missing:
                    raise SourceError(f"{self.table} 缺少欄位：{sorted(missing)}")
                # 不用字串比較時間（A 可能混用 Z 與 +08:00 寫法）；取該房間全部後以解析後的時間過濾。
                # 兩週 30 秒取樣約 4 萬筆，負擔可接受；資料量變大時再改成 A 提供的區間查詢。
                cur = conn.execute(
                    f"SELECT {', '.join(cols)} FROM {self.table} WHERE room_id = ? ORDER BY measured_at",
                    (room_id,))
                rows = [normalize_row(dict(r)) for r in cur]
        except sqlite3.Error as e:
            raise SourceError(f"讀取 A 資料庫失敗：{e}") from None
        return [r for r in rows if _in_range(r, room_id, start, end)]


class HttpSource:
    """A 的歷史查詢 API（和 C 的 A_HISTORY_PATH 相同介面）。"""

    name = "http"

    def __init__(self, url: str, timeout: float = 4.0):
        self.url, self.timeout = url, timeout

    def history(self, room_id, start, end):
        q = urllib.parse.urlencode({"room_id": room_id, "from": fmt(start), "to": fmt(end)})
        url = self.url + ("&" if "?" in self.url else "?") + q
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers={"Accept": "application/json"}),
                                        timeout=self.timeout) as resp:
                data = json.loads(resp.read(20_000_001))
        except Exception as e:  # noqa: BLE001
            raise SourceError(f"A 歷史查詢失敗：{type(e).__name__}") from None
        if isinstance(data, dict):
            data = data.get("data") or data.get("items") or data.get("rows") or []
        return [normalize_row(r) for r in data if _in_range(r, room_id, start, end)]


def make_source(settings) -> MeasurementSource:
    if settings.a_source == "sqlite":
        return SqliteSource(settings.resolve(settings.a_sqlite_path), settings.a_table_measurements)
    if settings.a_source == "http":
        return HttpSource(settings.a_history_url, settings.upstream_timeout_s)
    if settings.a_source == "csv":
        return CsvSource(settings.resolve(settings.a_csv_path))
    raise ValueError(f"未知的 A_SOURCE：{settings.a_source}")

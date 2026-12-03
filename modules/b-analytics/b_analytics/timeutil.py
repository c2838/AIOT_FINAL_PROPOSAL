"""時間工具。對外一律 UTC、毫秒、Z（A v1 與 C 契約）；只有報告顯示臺灣時間。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

UTC = timezone.utc
TAIPEI = timezone(timedelta(hours=8))


def parse(value: str | datetime | None, *, naive_tz=TAIPEI) -> datetime | None:
    """解析 ISO 8601。沒有時區的字串依 naive_tz（預設臺灣時間）解讀，回傳 UTC aware datetime。"""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        s = str(value).strip().replace(" ", "T", 1)
        if s.endswith("Z") or s.endswith("z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=naive_tz)
    return dt.astimezone(UTC)


def fmt(dt: datetime | None) -> str | None:
    """UTC 毫秒 Z，例如 2026-12-02T03:10:00.000Z。"""
    if dt is None:
        return None
    return dt.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def fmt_taipei(dt: datetime | None, spec: str = "%m/%d %H:%M") -> str:
    return "—" if dt is None else dt.astimezone(TAIPEI).strftime(spec)


def utcnow() -> datetime:
    n = datetime.now(UTC)
    return n.replace(microsecond=(n.microsecond // 1000) * 1000)

"""中央氣象署鄉鎮預報（未來 3 天逐 3 小時）→ C 的 Weather。

給 C：GET /api/v1/weather?location_id=臺中市西區&target_time=2026-12-04T06:00:00.000Z
- location_id 原樣回傳；前 3 個字是縣市，其餘是行政區（「台」自動轉「臺」）。
- valid_from／valid_to：包含 target_time 的 3 小時降雨機率區間（半開區間）。
- temperature_c／relative_humidity_pct：區間內點預報的平均；沒有就取 90 分鐘內最近的一點；再沒有就是 null。
- published_at：來源有提供發布時間才填。
- 同一縣市快取 WEATHER_CACHE_MIN 分鐘；每次真的呼叫氣象署都保存壓縮快照，供評估追溯。
- 重新取得失敗但有舊快取時：舊快取未超過 WEATHER_MAX_AGE_MIN 回 ok，超過回 stale。
"""
from __future__ import annotations

import gzip
import json
import threading
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path
from statistics import mean
from typing import Any, Callable

from b_analytics.contracts import Weather
from b_analytics.timeutil import fmt, parse, utcnow

TOOL_VERSION = "forecast/2.0.0"
API_BASE = "https://opendata.cwa.gov.tw/api/v1/rest/datastore/"

# 各縣市「未來 3 天」鄉鎮預報資料集代碼（一週預報為代碼 +2）。程式會核對回傳的縣市名稱。
COUNTY_DATASET_3DAY: dict[str, str] = {
    "宜蘭縣": "F-D0047-001", "桃園市": "F-D0047-005", "新竹縣": "F-D0047-009",
    "苗栗縣": "F-D0047-013", "彰化縣": "F-D0047-017", "南投縣": "F-D0047-021",
    "雲林縣": "F-D0047-025", "嘉義縣": "F-D0047-029", "屏東縣": "F-D0047-033",
    "臺東縣": "F-D0047-037", "花蓮縣": "F-D0047-041", "澎湖縣": "F-D0047-045",
    "基隆市": "F-D0047-049", "新竹市": "F-D0047-053", "嘉義市": "F-D0047-057",
    "臺北市": "F-D0047-061", "高雄市": "F-D0047-065", "新北市": "F-D0047-069",
    "臺中市": "F-D0047-073", "臺南市": "F-D0047-077", "連江縣": "F-D0047-081",
    "金門縣": "F-D0047-085",
}
VALUE_KEYS = {"Temperature": "temperature_c", "RelativeHumidity": "relative_humidity_pct",
              "ProbabilityOfPrecipitation": "pop_pct", "Weather": "weather"}
LEGACY_ELEMENT = {"T": "temperature_c", "RH": "relative_humidity_pct", "PoP6h": "pop_pct", "Wx": "weather"}
NUMERIC = {"temperature_c", "relative_humidity_pct", "pop_pct"}
NEAREST_POINT = timedelta(minutes=90)

Fetcher = Callable[[str, float], bytes]


class BError(Exception):
    """對 C 回應的錯誤：code 對應 C 的 Status，http 為 HTTP 狀態碼。"""

    def __init__(self, code: str, message: str, http: int):
        super().__init__(message)
        self.code, self.message, self.http = code, message, http


def split_location(location_id: str) -> tuple[str, str]:
    s = location_id.strip().replace("台", "臺")
    county, district = s[:3], s[3:]
    if county not in COUNTY_DATASET_3DAY:
        raise BError("missing", f"不支援的縣市「{county}」，location_id 例如「臺中市西區」。", 404)
    if not district:
        raise BError("missing", "請提供行政區，例如「臺中市西區」。", 404)
    return county, district


def _g(d: Any, *keys: str, default: Any = None) -> Any:
    if not isinstance(d, dict):
        return default
    low = {k.lower(): v for k, v in d.items()}
    for k in keys:
        if k.lower() in low:
            return low[k.lower()]
    return default


def _list(x):
    return [] if x is None else (x if isinstance(x, list) else [x])


def _num(v):
    try:
        s = str(v).strip()
        return None if s in ("", "-", "--", "-99", "-999", "None") else float(s)
    except (TypeError, ValueError):
        return None


def find_location(payload: dict, county: str, district: str) -> tuple[dict | None, str | None, str | None]:
    rec = _g(payload, "records", default={})
    issued = _g(rec, "IssueTime", "issueTime")
    for locs in _list(_g(rec, "Locations", "locations")):
        cname = _g(locs, "LocationsName", "locationsName")
        for loc in _list(_g(locs, "Location", "location")):
            if _g(loc, "LocationName", "locationName") == district:
                return loc, cname, issued
    return None, None, issued


def parse_slots(loc: dict) -> list[dict]:
    slots = []
    for el in _list(_g(loc, "WeatherElement", "weatherElement")):
        name = _g(el, "ElementName", "elementName", default="")
        for t in _list(_g(el, "Time", "time")):
            dt = parse(_g(t, "DataTime", "dataTime"))
            st = parse(_g(t, "StartTime", "startTime")) or dt
            en = parse(_g(t, "EndTime", "endTime")) or dt
            if st is None:
                continue
            for ev in _list(_g(t, "ElementValue", "elementValue")):
                if not isinstance(ev, dict):
                    continue
                if name in LEGACY_ELEMENT and any(k.lower() == "value" for k in ev):
                    items = [(LEGACY_ELEMENT[name], _g(ev, "value"))]
                else:
                    items = [(VALUE_KEYS[k], v) for k, v in ev.items() if k in VALUE_KEYS]
                for field, raw in items:
                    val = _num(raw) if field in NUMERIC else (str(raw).strip() or None)
                    if val is not None:
                        slots.append({"field": field, "start": st, "end": en, "value": val})
    return slots


def to_weather(location_id: str, county: str, district: str, payload: dict, target: datetime,
               fetched_at: datetime, dataset_id: str, status: str = "ok") -> Weather:
    loc, src_county, issued = find_location(payload, county, district)
    if src_county and src_county.replace("台", "臺") != county:
        raise BError("upstream_error", f"資料集 {dataset_id} 的縣市是「{src_county}」，不是「{county}」；請更正對照表。", 502)
    if loc is None:
        raise BError("missing", f"{county}沒有「{district}」這個行政區。", 404)
    slots = parse_slots(loc)
    intervals = [s for s in slots if s["start"] < s["end"] and s["start"] <= target < s["end"]]
    pop = next((s for s in intervals if s["field"] == "pop_pct"), None)
    frame = pop or next(iter(intervals), None)
    if frame is None:
        raise BError("missing", "目標時間不在預報涵蓋範圍內（約未來 3 天）。", 404)
    vf, vt = frame["start"], frame["end"]

    def point(field: str) -> float | None:
        pts = [s for s in slots if s["field"] == field and s["start"] == s["end"]]
        inside = [s["value"] for s in pts if vf <= s["start"] < vt]
        if inside:
            return round(mean(inside), 1)
        near = sorted(pts, key=lambda s: abs(s["start"] - target))
        if near and abs(near[0]["start"] - target) <= NEAREST_POINT:
            return near[0]["value"]
        # 舊版格式或區間型溫度
        iv = [s["value"] for s in intervals if s["field"] == field]
        return round(mean(iv), 1) if iv else None

    return Weather(location_id=location_id, district=f"{county}{district}", fetched_at=fetched_at,
                   published_at=parse(issued) if issued else None, valid_from=vf, valid_to=vt,
                   temperature_c=point("temperature_c"), relative_humidity_pct=point("relative_humidity_pct"),
                   precipitation_probability_pct=pop["value"] if pop else None,
                   source=f"中央氣象署 {dataset_id} 鄉鎮天氣預報（未來3天逐3小時）", status=status)


def _default_fetcher(url: str, timeout: float) -> bytes:
    with urllib.request.urlopen(urllib.request.Request(url, headers={"Accept": "application/json"}),
                                timeout=timeout) as r:  # noqa: S310 固定官方網域
        return r.read()


class ForecastService:
    def __init__(self, api_key: str, snapshot_dir: str | Path | None, cache_min: int = 30,
                 max_age_min: int = 360, timeout: float = 10.0, fetcher: Fetcher | None = None):
        self.api_key, self.timeout = api_key, timeout
        self.snapshot_dir = Path(snapshot_dir) if snapshot_dir else None
        self.cache_ttl, self.max_age = timedelta(minutes=cache_min), timedelta(minutes=max_age_min)
        self.fetcher = fetcher or _default_fetcher
        self._cache: dict[str, tuple[datetime, dict]] = {}
        self._lock = threading.Lock()
        self.last_error: str | None = None

    def _fetch(self, dataset_id: str, now: datetime) -> dict:
        if not self.api_key:
            raise BError("upstream_error", "B 尚未設定 CWA_API_KEY。", 503)
        url = API_BASE + dataset_id + "?" + urllib.parse.urlencode({"Authorization": self.api_key, "format": "JSON"})
        try:
            raw = self.fetcher(url, self.timeout)
            payload = json.loads(raw)
        except urllib.error.HTTPError as e:
            raise BError("upstream_error", f"氣象署 API 回傳 HTTP {e.code}。", 502) from None
        except json.JSONDecodeError:
            raise BError("upstream_error", "氣象署 API 回應不是 JSON。", 502) from None
        except Exception as e:  # noqa: BLE001
            raise BError("upstream_error", f"氣象署 API 連線失敗（{type(e).__name__}）。", 502) from None
        if str(_g(payload, "success", default="true")).lower() != "true":
            raise BError("upstream_error", "氣象署 API 回應 success=false（請檢查授權碼）。", 502)
        if self.snapshot_dir:
            self.snapshot_dir.mkdir(parents=True, exist_ok=True)
            p = self.snapshot_dir / f"{dataset_id}_{now.strftime('%Y%m%dT%H%M%SZ')}.json.gz"
            with gzip.open(p, "wt", encoding="utf-8") as fh:
                json.dump({"dataset_id": dataset_id, "fetched_at": fmt(now), "tool_version": TOOL_VERSION,
                           "payload": payload}, fh, ensure_ascii=False)
        return payload

    def county_payload(self, county: str, now: datetime | None = None) -> tuple[dict, datetime, str]:
        """回傳 (payload, fetched_at, status)。"""
        now = now or utcnow()
        ds = COUNTY_DATASET_3DAY[county]
        with self._lock:
            cached = self._cache.get(ds)
            if cached and now - cached[0] < self.cache_ttl:
                return cached[1], cached[0], "ok"
            try:
                payload = self._fetch(ds, now)
                self._cache[ds] = (now, payload)
                self.last_error = None
                return payload, now, "ok"
            except BError as e:
                self.last_error = e.message
                if cached is None:
                    raise
                return cached[1], cached[0], ("stale" if now - cached[0] > self.max_age else "ok")

    def weather(self, location_id: str, target_time: str | datetime, now: datetime | None = None) -> Weather:
        try:
            target = parse(target_time)
        except (TypeError, ValueError):
            target = None
        if target is None:
            raise BError("invalid", "target_time 必須是有時區的 ISO 8601 時間。", 422)
        county, district = split_location(location_id)
        payload, fetched_at, status = self.county_payload(county, now)
        return to_weather(location_id, county, district, payload, target, fetched_at,
                          COUNTY_DATASET_3DAY[county], status)

    def load_snapshot(self, path: str | Path) -> None:
        """回放：把保存的快照放進快取（展示備援用，fetched_at 保留原值，所以過期會照實標 stale）。"""
        with gzip.open(path, "rt", encoding="utf-8") as fh:
            snap = json.load(fh)
        self._cache[snap["dataset_id"]] = (parse(snap["fetched_at"]), snap["payload"])
        self.cache_ttl = timedelta(days=36500)


def main(argv: list[str] | None = None) -> int:
    """第 1 週驗收：抓一筆真實預報並保存快照。
    python -m b_analytics.forecast --location 臺中市西區 --target 2026-12-04T15:00+08:00
    """
    import argparse
    from b_analytics.config import Settings
    ap = argparse.ArgumentParser()
    ap.add_argument("--location", required=True)
    ap.add_argument("--target", required=True)
    a = ap.parse_args(argv)
    s = Settings.load()
    svc = ForecastService(s.cwa_api_key, s.data_path / "forecast_snapshots", s.weather_cache_min, s.weather_max_age_min)
    try:
        w = svc.weather(a.location, parse(a.target))
    except BError as e:
        print(json.dumps({"error": {"code": e.code, "message": e.message}}, ensure_ascii=False))
        return 1
    print(w.model_dump_json(indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

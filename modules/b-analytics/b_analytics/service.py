"""B 的 HTTP 服務（跑在 A 的電腦上），並在背景定期判定事件。

啟動：uvicorn b_analytics.service:app --host 127.0.0.1 --port 8100
C 的 .env：
    B_API_BASE_URL=http://127.0.0.1:8100
    B_WEATHER_PATH=/api/v1/weather
    B_ADVICE_PATH=/api/v1/advice
    B_EVENTS_PATH=/api/v1/events
    B_EVENT_PATH=/api/v1/events/{id}
錯誤格式與 C 相同：{"error": {"code": "...", "message": "..."}}

給 A 的內部端點（EVENT_SINK=a_api 時啟用，見 docs/INTEGRATION_B.md 1.2）：
    POST /internal/events/resync               A 恢復後通知 B 立即逐版補送（202，背景執行）
    GET  /internal/events/sync                 同步進度：待送版本、錯誤、衝突、最近的嘗試
    POST /internal/events/{event_id}/sync/resume  人工處理 409 衝突後，解除該事件的暫停
"""
from __future__ import annotations

import logging
import threading
import time
import traceback
from contextlib import asynccontextmanager
from datetime import timedelta
from typing import Any

from fastapi import FastAPI, Header, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict

from b_analytics import __version__
from b_analytics.config import Settings
from b_analytics.contracts import Advice, Event, Measurement, State, Weather
from b_analytics.event_store import EventStore
from b_analytics.event_sync import SyncRunner
from b_analytics.events import DETECTOR_VERSION, EventConfig, detect
from b_analytics.forecast import BError, ForecastService
from b_analytics.rules import RULESET_VERSION, advise, trend_for
from b_analytics.sources import SourceError, make_source
from b_analytics.timeutil import fmt, parse, utcnow

log = logging.getLogger("b_analytics")


class AdviceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    intent: str
    indoor: Measurement | None = None
    weather: Weather | None = None
    device_state: State | None = None
    preferences: dict[str, Any] | None = None


class Worker:
    """背景事件判定：每 EVENT_POLL_S 秒讀最近 EVENT_LOOKBACK_H 小時，比對並寫入事件。"""

    def __init__(self, settings: Settings, source, store: EventStore, cfg: EventConfig = EventConfig(),
                 sync: SyncRunner | None = None):
        self.s, self.source, self.store, self.cfg, self.sync = settings, source, store, cfg, sync
        self.status: dict[str, Any] = {"last_run_at": None, "last_ok_at": None, "last_error": None, "runs": 0,
                                       "last_result": {}}
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def run_once(self, now=None) -> dict:
        now = now or utcnow()
        result = {}
        self.status["last_run_at"] = fmt(now)
        self.status["runs"] += 1
        try:
            for room in self.s.room_ids:
                rows = self.source.history(room, now - timedelta(hours=self.s.event_lookback_h), now + timedelta(minutes=1))
                det = detect(rows, room, self.cfg)
                st = self.store.upsert(det["events"], now)
                if not rows:
                    result.setdefault("warnings", []).append(
                        f"{room} 最近 {self.s.event_lookback_h:g} 小時沒有量測（檢查 A 的接收程式或 A_SOURCE 設定）")
                result[room] = {"rows": len(rows), "valid": det["quality"]["valid"], "gaps": len(det["quality"]["gaps"]),
                                "events_in_window": len(det["events"]), "inserted": st["inserted"], "updated": st["updated"]}
            self.status.update(last_ok_at=fmt(now), last_error=None, last_result=result)
        except SourceError as e:
            self.status["last_error"] = str(e)
        except Exception as e:  # noqa: BLE001
            self.status["last_error"] = f"{type(e).__name__}: {e}"
            log.error(traceback.format_exc())
        # 判定失敗（例如 A 的量測暫時讀不到）也照常補送已保存的版本
        if self.sync is not None and self.sync.enabled:
            result["sync_to_a"] = self.sync.run("periodic")
            self.status["last_result"] = result
        return result

    def start(self):
        if self.s.event_poll_s <= 0:
            return
        def loop():
            while not self._stop.is_set():
                self.run_once()
                self._stop.wait(self.s.event_poll_s)
        self._thread = threading.Thread(target=loop, name="b-event-worker", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()


def create_app(settings: Settings | None = None, *, source=None, forecast: ForecastService | None = None,
               store: EventStore | None = None, start_worker: bool = True,
               featured_event_id: str | None = None) -> FastAPI:
    s = settings or Settings.load()
    source = source or make_source(s)
    forecast = forecast or ForecastService(s.cwa_api_key, s.data_path / "forecast_snapshots",
                                           s.weather_cache_min, s.weather_max_age_min)
    store = store or EventStore(s.data_path / "b_events.db")
    sync = SyncRunner(store, s.a_event_put_url, s.upstream_timeout_s, enabled=s.event_sink == "a_api")
    if s.event_sink == "a_api" and not sync.enabled:
        log.warning("EVENT_SINK=a_api 但 A_EVENT_PUT_URL 未設定或缺少 {id}，不會同步事件給 A")
    worker = Worker(s, source, store, sync=sync)

    @asynccontextmanager
    async def lifespan(app):
        if start_worker:
            worker.start()
        yield
        worker.stop()

    app = FastAPI(title="B 氣象、分析與評估服務", version=__version__, lifespan=lifespan)
    app.state.worker, app.state.store, app.state.forecast, app.state.settings = worker, store, forecast, s
    app.state.sync = sync

    @app.exception_handler(BError)
    async def b_error(_: Request, e: BError):
        return JSONResponse({"error": {"code": e.code, "message": e.message}}, status_code=e.http)

    @app.get("/api/v1/health")
    def health():
        return {"status": "ok", "version": __version__, "detector_version": DETECTOR_VERSION,
                "ruleset_version": RULESET_VERSION, "a_source": s.a_source, "rooms": s.room_ids,
                "event_sink": s.event_sink, "weather_key_set": bool(s.cwa_api_key),
                "weather_last_error": forecast.last_error, "worker": worker.status,
                "event_sync": _sync_summary()}

    def _sync_summary():
        st = store.sync_status(limit=0)
        return {"enabled": sync.enabled, "put_url": sync.put_url or None, "running": sync.status["running"],
                "last_finished_at": sync.status["last_finished_at"], "last_error": sync.status["last_error"],
                **{k: st[k] for k in ("events_total", "events_synced", "events_pending", "events_error",
                                      "events_conflict", "versions_pending")}}

    # ---- 給 A 的內部端點 ------------------------------------------------------
    def _check_internal(token: str | None):
        if s.b_internal_token and token != s.b_internal_token:
            raise BError("forbidden", "內部端點需要正確的 X-B-Internal-Token。", 403)

    def _require_sync():
        if not sync.enabled:
            raise BError("sync_disabled", "B 沒有啟用事件同步（EVENT_SINK=a_api 且 A_EVENT_PUT_URL 含 {id}）。", 503)

    @app.post("/internal/events/resync", status_code=202)
    def resync(wait: bool = False, x_b_internal_token: str | None = Header(None)):
        """A 的事件寫入端點與 SQLite 都可用後呼叫。預設立即回 202、在背景逐版補送；
        wait=true 時等這一輪跑完再回 200 與結果（手動測試用）。"""
        _check_internal(x_b_internal_token)
        _require_sync()
        if wait:
            return JSONResponse(sync.run("resync"), status_code=200)
        sync.trigger("resync")
        return {"accepted": True, "status_url": "/internal/events/sync"}

    @app.get("/internal/events/sync")
    def sync_state(limit: int = Query(100, ge=0, le=1000), x_b_internal_token: str | None = Header(None)):
        _check_internal(x_b_internal_token)
        return {"runner": sync.status, **store.sync_status(limit)}

    @app.post("/internal/events/{event_id}/sync/resume")
    def sync_resume(event_id: str, x_b_internal_token: str | None = Header(None)):
        """409 衝突經人工處理（例如 A 刪除錯誤的保存）後，解除暫停並重送。"""
        _check_internal(x_b_internal_token)
        _require_sync()
        if not store.resume_sync(event_id):
            raise BError("missing", "查無候選事件。", 404)
        sync.trigger("resume")
        return {"accepted": True, "event_id": event_id}

    @app.get("/api/v1/weather", response_model=Weather)
    def weather(location_id: str, target_time: str):
        return forecast.weather(location_id, target_time)

    @app.post("/api/v1/advice", response_model=Advice)
    def advice(req: AdviceRequest):
        trend, note = None, None
        if req.indoor is not None and req.intent in ("indoor", "laundry"):
            trend, note = trend_for(source, req.indoor.room_id, req.indoor.measured_at, s.trend_window_min)
        return advise(req.intent, req.indoor, req.weather, req.device_state, req.preferences, trend, note)

    @app.get("/api/v1/events", response_model=list[Event])
    def events(room_id: str, since_hours: float = Query(24, gt=0, le=24 * 30), limit: int = Query(10, ge=1, le=500)):
        """預設只回最近 24 小時、最多 10 筆（C 的事件工具超過 10 筆會報錯）。評估請改用 since_hours／limit。"""
        cutoff = utcnow() - timedelta(hours=since_hours)
        items = [e for e in store.list(room_id, 1000)
                 if (parse(e["end_at"]) if e["end_at"] else utcnow()) >= cutoff]
        # Demo 可保留一個歷史範例，讓訪客隨時能操作回饋，清單仍遵守原本的筆數上限。
        if featured_event_id:
            featured = store.get(featured_event_id)
            if featured and featured["room_id"] == room_id:
                items = [featured, *(e for e in items if e["event_id"] != featured_event_id)]
        return items[:limit]

    @app.get("/api/v1/events/{event_id}", response_model=Event)
    def event(event_id: str):
        e = store.get(event_id)
        if e is None:
            raise BError("missing", "查無候選事件。", 404)
        return e

    @app.get("/api/v1/events/{event_id}/versions", response_model=list[Event])
    def event_versions(event_id: str):
        v = store.versions(event_id)
        if not v:
            raise BError("missing", "查無候選事件。", 404)
        return v

    @app.post("/api/v1/events/detect")
    def detect_now(at: str | None = None):
        """立即判定一次。at：以指定時間為「現在」（資料回放展示用），省略則用目前時間。"""
        try:
            now = parse(at) if at else None
        except ValueError:
            raise BError("invalid", "at 必須是有時區的 ISO 8601 時間。", 422) from None
        return worker.run_once(now)

    return app


def _lazy_app():
    return create_app()


class _LazyApp:
    """讓 `uvicorn b_analytics.service:app` 在啟動時才讀設定，匯入本模組（測試）不會建立服務。"""
    _app = None

    async def __call__(self, scope, receive, send):
        if _LazyApp._app is None:
            _LazyApp._app = _lazy_app()
        await _LazyApp._app(scope, receive, send)


app = _LazyApp()

"""Isolated loopback A/B/C stack. No production DB, credential or upstream URL is needed."""
import gc
import importlib.util
import json
import os
import socket
import sqlite3
import sys
import threading
import time
from contextlib import closing, contextmanager, ExitStack
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import uvicorn
from fastapi.staticfiles import StaticFiles

from app.config import ROOT, Settings
from app.models import now, utc_string

A = ROOT.parent / "a-data"
B = ROOT.parent / "b-analytics"


@contextmanager
def serve(app):
    # Keep the socket bound while Uvicorn starts. There is no free-port race.
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        server = uvicorn.Server(uvicorn.Config(app, log_level="warning", access_log=False))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            for _ in range(200):
                if server.started:
                    yield "http://127.0.0.1:" + str(sock.getsockname()[1])
                    return
                if not thread.is_alive():
                    break
                time.sleep(0.05)
            raise RuntimeError("Uvicorn 啟動失敗")
        finally:
            server.should_exit = True
            thread.join(10)


def sample(at, change=25):
    stamp = utc_string(at)
    return (1, "fixture:" + stamp, "room-01", "fixture-sensor", stamp, stamp,
            26 - .12 * change, 68 - .15 * change, "ok")


def make_a(folder):
    path = folder / "measurements.sqlite"
    start = now() - timedelta(hours=2)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("""CREATE TABLE measurements(schema_version INTEGER, measurement_id TEXT PRIMARY KEY,
            room_id TEXT, device_id TEXT, measured_at TEXT, received_at TEXT, temperature_c REAL,
            relative_humidity_pct REAL, quality_flag TEXT)""")
        db.executemany("INSERT INTO measurements VALUES (?,?,?,?,?,?,?,?,?)", (
            sample(start + timedelta(seconds=30*i), min(25, max(0, i/2 - 30))) for i in range(240)
        ))
        db.execute("INSERT INTO measurements VALUES (?,?,?,?,?,?,?,?,?)",
                   (1, "old", "room-02", "fixture-sensor", utc_string(start), utc_string(start), 27, 65, "ok"))
    return make_measurement_api(path, folder / "events.sqlite")


def make_measurement_api(path, event_file):
    # Both A and C are named app. Import A's factory by file under a private name.
    spec = importlib.util.spec_from_file_location("demo_a", A / "app.py")
    module = importlib.util.module_from_spec(spec)
    with patch.dict(os.environ, A_MEASUREMENTS_DB=str(path), A_EVENTS_DB=str(event_file)):
        spec.loader.exec_module(module)
        return module.create_app()


def make_b(folder, a):
    from b_analytics.config import Settings as BSettings
    from b_analytics.forecast import ForecastService
    from b_analytics.service import create_app

    def synthetic_weather(url, timeout):
        # Exercise B's real parser without a CWA request. Explicitly synthetic throughout C.
        start = now().replace(minute=0, second=0, microsecond=0)
        intervals = [{"StartTime": utc_string(start + timedelta(hours=i)),
                      "EndTime": utc_string(start + timedelta(hours=i+3)),
                      "ElementValue": [{"ProbabilityOfPrecipitation": "60"}]} for i in range(0, 72, 3)]
        places = [{"LocationName": district, "WeatherElement": [{"Time": intervals}]}
                  for district in ("西區", "南區")]
        return json.dumps({"records": {"Locations": [{"LocationsName": "臺中市", "Location": places}]}}).encode()

    cfg = BSettings(a_source="http", a_history_url=a + "/api/measurements/history",
                    data_dir=str(folder / "b"), event_poll_s=0, event_sink="a_api",
                    a_event_put_url=a + "/api/events/{id}")
    weather = ForecastService("fixture-only", None, fetcher=synthetic_weather)
    app = create_app(cfg, forecast=weather, start_worker=False)
    app.state.worker.run_once()
    return app


@contextmanager
def stack(gemini=False, web=False):
    options = {}
    if gemini:
        settings = Settings.load()
        if not settings.gemini_api_key.get_secret_value().strip():
            raise SystemExit("未設定 GEMINI_API_KEY，無法驗收 Gemini Live。")
        options = {k: getattr(settings, k) for k in
                   ("gemini_api_key", "gemini_model", "gemini_timeout_s", "gemini_budget_s")}
    with ExitStack() as resources:
        folder = Path(resources.enter_context(TemporaryDirectory(prefix="abc-demo-")))
        resources.enter_context(patch.object(sys, "path", [*sys.path, str(A), str(B)]))
        # B's sqlite context commits but does not close. Collect unreachable connections
        # after Uvicorn joins, before Windows removes the temporary directory.
        resources.callback(gc.collect)
        with serve(make_a(folder)) as a, serve(make_b(folder, a)) as b:
            cfg = Settings(data_mode="real", agent_mode="gemini" if gemini else "template",
                           a_api_base_url=a, b_api_base_url=b, source_profile="fixture", **options)
            with patch.dict(os.environ, MOCK_DB=str(folder / "import.sqlite"), DATA_MODE="mock"):
                from app.main import create_app
            app = create_app(cfg)
            if web:
                app.mount("/", StaticFiles(directory=ROOT / "frontend/dist", html=True))
            with serve(app) as c:
                stop = threading.Event()
                thread = threading.Thread(target=sample_loop, args=(folder, stop), daemon=True)
                thread.start()
                try:
                    yield cfg, c, folder
                finally:
                    stop.set()
                    thread.join()


def sample_loop(folder, stop):
    # Gemini verification may outlast A's 120s freshness limit.
    while not stop.wait(30):
        with closing(sqlite3.connect(folder / "measurements.sqlite")) as db, db:
            db.execute("INSERT INTO measurements VALUES (?,?,?,?,?,?,?,?,?)", sample(now()))

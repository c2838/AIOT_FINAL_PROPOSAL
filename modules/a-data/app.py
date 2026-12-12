import os
from pathlib import Path

from fastapi import FastAPI

from event_api import create_event_router
from feedback_api import create_feedback_router
from measurement_api import create_measurement_router
from state_api import router as state_router


def create_app() -> FastAPI:
    # 啟動時明確指定資料庫，讓測試庫與實際採集庫使用同一份程式。
    db_file = os.environ.get("A_MEASUREMENTS_DB")
    if not db_file or not Path(db_file).is_file():
        raise RuntimeError("A_MEASUREMENTS_DB must point to an existing SQLite file")
    db_path = Path(db_file).resolve()
    app = FastAPI(title="A Measurement API")
    app.include_router(state_router)

    event_file = os.environ.get("A_EVENTS_DB")
    if event_file:
        event_path = Path(event_file).resolve()
        # 事件使用獨立的 SQLite，避免將事件資料表寫入量測採集庫。
        if event_path == db_path or (event_path.exists() and event_path.samefile(db_path)):
            raise RuntimeError("A_EVENTS_DB 必須使用與量測不同的 SQLite 檔案")
        app.include_router(create_event_router(event_path))
        app.include_router(create_feedback_router(event_path))

    app.include_router(create_measurement_router(db_path))
    return app

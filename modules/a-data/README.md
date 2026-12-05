# A 模組｜室內量測 API

A 以 SQLite 唯讀模式查詢量測，提供 B 做歷史分析、C 顯示最新值和趨勢。下列步驟從本 repo 根目錄執行，使用 Python 3.12。

## 啟動（Windows PowerShell）

```powershell
$venv = Join-Path $env:TEMP 'aiot-a-data-venv'
py -3.12 -m venv "$venv"
& "$venv\Scripts\python.exe" -m pip install -r '.\modules\a-data\requirements.txt'
$env:A_MEASUREMENTS_DB = 'C:\Users\c2838\aiot-collector\measurements.sqlite3'
& "$venv\Scripts\python.exe" -m uvicorn 'measurement_api:create_app' --factory --app-dir '.\modules\a-data' --host 127.0.0.1 --port 8001
```

- `venv` 建立獨立 Python 環境，`pip install -r` 讀取依賴清單。C 聯測遇到 FastAPI 與 OpenTelemetry API 的相容性問題，A 的依賴先採用已驗證的 OpenTelemetry API `1.45.3`。
- `A_MEASUREMENTS_DB` 指向既有 SQLite。範例是採集桌機的路徑，在其他電腦請換成自己的測試庫或資料快照。
- `--factory` 讓 Uvicorn 呼叫 `create_app()`，`--app-dir` 指定 API 程式所在目錄。`127.0.0.1` 只接受本機連線。B、C 若在另一台電腦開發，可以各自啟動 A，再連自己電腦的 `127.0.0.1:8001`。
- macOS 或 Linux 使用 `python3.12 -m venv`，虛擬環境直譯器位於 `bin/python`。資料庫路徑用 `export A_MEASUREMENTS_DB=/path/to/measurements.sqlite3` 設定。

## API

| 端點 | 參數 | 回應 |
| --- | --- | --- |
| `GET /api/measurements/latest` | `room_id` | 一筆量測，查無資料為 `200 null` |
| `GET /api/measurements/history` | `room_id`、`from`、`to` | 量測陣列，查無資料為 `200 []` |

時間參數必須帶時區，且 `from < to`。歷史區間包含 `from`、排除 `to`，並按 `measured_at` 排序。缺值回 `null`。超過 120 秒的量測標為 `is_stale: true`，品質旗標照原值回傳。啟動後可開 [Swagger](http://127.0.0.1:8001/docs) 確認完整欄位。

## 沒有採集庫時的離線驗收

把下方 Python 存成暫存檔，例如 `make_aiot_fixture.py`。用上面虛擬環境的 Python 執行它，將輸出的路徑填入 `A_MEASUREMENTS_DB`，再啟動 A。

```python
import sqlite3
from contextlib import closing
from tempfile import mkdtemp
from pathlib import Path

# 建立唯一的暫存目錄。每次執行均使用新資料庫。
path = Path(mkdtemp(prefix="aiot-a-fixture-")) / "measurements.sqlite3"
with closing(sqlite3.connect(path)) as db:
    db.execute("""
        CREATE TABLE measurements (
            schema_version INTEGER, measurement_id TEXT PRIMARY KEY,
            room_id TEXT, device_id TEXT, measured_at TEXT, received_at TEXT,
            temperature_c REAL, relative_humidity_pct REAL, quality_flag TEXT
        )
    """)
    db.execute("INSERT INTO measurements VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", (
        1, "sample-1", "room-01", "fixture-01",
        "2026-12-04T15:30:30.000Z", "2026-12-04T15:30:31.000Z",
        27.9, 64.14, "ok",
    ))
    db.commit()
print(path)
```

`?` 由後面的資料依序填入。`commit()` 保存資料，最後印出測試庫路徑。用 [固定區間歷史查詢](http://127.0.0.1:8001/api/measurements/history?room_id=room-01&from=2026-12-04T15:30:00Z&to=2026-12-04T15:35:00Z) 應得一筆 `sample-1`。改用正式採集庫時，同一區間已驗收為 10 筆真實量測。

## B、C 串接設定

| 模組 | 設定 |
| --- | --- |
| B | `A_SOURCE=http`，`A_HISTORY_URL=http://127.0.0.1:8001/api/measurements/history` |
| C | `DATA_MODE=real`，`A_API_BASE_URL=http://127.0.0.1:8001`，`A_INDOOR_PATH=/api/measurements/latest`，`A_HISTORY_PATH=/api/measurements/history` |

已在桌機將 A 與 SQLite、C（`026bbf3`）逐筆比對。B 的 HTTP 聯測待驗。事件與版本化回覆屬後續交付。

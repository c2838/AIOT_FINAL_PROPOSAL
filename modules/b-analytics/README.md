# B 模組｜氣象、分析與評估（鍾易憲）

B 跑在 A（高群軒）的電腦上，負責三件事：

1. **讀 A 的量測，判定溫濕度持續變化事件**，依 A v1 格式產生 `event_id` 與判斷當下的特徵。
2. **提供 HTTP 服務給 C（蕭程勻）**：目的地預報、生活建議規則、候選事件查詢。
3. **評估**：事件辨識（固定規則 vs 決策樹）、偵測覆蓋率、詢問負擔，以及實測資料剖析。

所有回應都直接使用 C 的資料模型（`b_analytics/_c_models.py` 是 C 的 `app/models` 逐字複本），並用 C 的 RealProvider 與 `/api/chat` 做過端對端測試。

## 快速開始（Windows）

需要 Python 3.11 以上。在 `modules/b-analytics` 資料夾雙擊 `Start-B.cmd`，或在 PowerShell 執行：

```powershell
.\Start-B.cmd
```

第一次會建立 `.venv`、安裝套件，並把 `.env.example` 複製成 `.env`。啟動後開啟 <http://127.0.0.1:8100/api/v1/health> 確認狀態，<http://127.0.0.1:8100/docs> 可以測試每個端點。

預設設定讀取 `tests/fixtures` 裡的第 1 天實測 CSV，所以不用等 A 的介面就能啟動。正式運作前請修改 `.env`：

| 設定 | 說明 |
| --- | --- |
| `CWA_API_KEY` | 中央氣象署開放資料授權碼（沒設定時天氣查詢回 503） |
| `A_SOURCE` | `sqlite`（建議，唯讀開啟 A 的資料庫）、`http`（A 的歷史查詢 API）、`csv`（匯出檔或資料夾） |
| `A_SQLITE_PATH`、`A_TABLE_MEASUREMENTS` | A 的資料庫路徑與量測表名（欄位沿用 A v1） |
| `A_HISTORY_URL` | A 的歷史查詢網址，參數 `room_id`、`from`、`to` |
| `A_CSV_PATH` | 單一 CSV 或資料夾 |
| `ROOM_IDS` | 例如 `room-01` |
| `EVENT_POLL_S`、`EVENT_LOOKBACK_H` | 背景判定間隔（秒，0 為關閉）與往回看的時數 |
| `EVENT_SINK`、`A_EVENT_PUT_URL` | 事件要不要逐版 PUT 給 A 保存（見 `docs/B_TO_A_EVENT_SYNC.md`） |
| `B_INTERNAL_TOKEN` | 選填；設定後 `/internal/*` 需帶 `X-B-Internal-Token` |

C 的後端如果在另一台電腦，啟動前設定 `set B_HOST=0.0.0.0`，並在 Windows 防火牆開放 8100 埠（只限區網）。

## C 的設定

在 C 的 `modules/c-web-agent/.env`：

```
DATA_MODE=real
B_API_BASE_URL=http://127.0.0.1:8100
B_WEATHER_PATH=/api/v1/weather
B_ADVICE_PATH=/api/v1/advice
B_EVENTS_PATH=/api/v1/events
B_EVENT_PATH=/api/v1/events/{id}
```

路徑後面不要加 `?`，C 會自己附上查詢參數。

## 端點

| 方法與路徑 | 輸入 | 輸出 | 範例 |
| --- | --- | --- | --- |
| GET `/api/v1/weather` | `location_id`（例：臺中市西區）、`target_time`（含時區） | C 的 `Weather`；包含 `target_time` 的 3 小時區間 | `docs/examples/weather_*.json` |
| POST `/api/v1/advice` | `{intent, indoor, weather, device_state, preferences}` | C 的 `Advice`；`rule_ids` 為 DK-01～DK-06 | `docs/examples/advice_*.json` |
| GET `/api/v1/events` | `room_id`；選填 `since_hours`（預設 24）、`limit`（預設 10） | A v1／C 的 `Event[]`，新到舊 | `events_list.json` |
| GET `/api/v1/events/{id}` | | `Event`，查不到回 404 | `event_one.json` |
| GET `/api/v1/events/{id}/versions` | | 該事件的所有版本 | `event_versions.json` |
| POST `/api/v1/events/detect` | 選填 `at`（以指定時間為現在，回放展示用） | 本次判定結果 | |
| GET `/api/v1/health` | | 版本、來源設定、背景判定狀態、事件同步摘要 | |
| POST `/internal/events/resync` | 選填 `wait=true` | 202；A 恢復後通知 B 立即逐版補送 | |
| GET `/internal/events/sync` | 選填 `limit` | 同步進度：待送版本、錯誤、衝突、最近嘗試 | |
| POST `/internal/events/{id}/sync/resume` | | 人工處理 409 衝突後解除暫停 | |

錯誤格式和 C 相同：`{"error": {"code": "missing", "message": "…"}}`。404＝查無行政區或時段超出範圍，422＝輸入格式錯誤，502＝氣象署失敗，503＝沒有設定金鑰。

## 測試

```powershell
.\.venv\Scripts\python.exe -m pytest -q
```

C 的 PR 合併進同一個 repo 後，`tests/test_c_integration.py` 會自動用 C 的程式打 B 的服務（外出、曬衣兩條完整問答）。合併前可以用 `C_BACKEND_DIR` 指向 C 的 backend 資料夾來執行。

## 評估與分析

```powershell
# 實測量測剖析與門檻敏感度（期末報告「門檻選擇」的依據）
.\.venv\Scripts\python.exe -m experiments.profile_measurements --measurements <CSV 或資料夾> --op-logs <操作日誌> --tag <名稱>

# 完整評估：分類比較、偵測覆蓋率、詢問負擔
.\.venv\Scripts\python.exe -m experiments.run_all --measurements <CSV> --op-logs <JSON/CSV> --feedback <JSON/CSV> --events-db data\b_events.db --tag real-w3
```

結果在 `experiments/results/<tag>/`。`day1-20261202` 是第 1 天的實測剖析；`dryrun-synthetic` 是合成資料，只用來驗證流程，**不能寫進報告**。

## 檔案

| 路徑 | 內容 |
| --- | --- |
| `b_analytics/sources.py` | A 的三種量測來源 |
| `b_analytics/quality.py` | 去重、品質旗標、缺口切段、近期趨勢 |
| `b_analytics/events.py` | 事件判定（A v1 格式） |
| `b_analytics/event_store.py` | 事件保存、沿用 ID、版本、同步進度 |
| `b_analytics/event_sync.py` | 逐版 PUT 給 A、補送入口共用的執行器 |
| `tests/a_event_stub.py` | 依確認稿實作的 A 事件端點參考樁（測試用） |
| `scripts/make_sync_samples.py` | 以實測量測回放，輸出 B→A 聯測樣本到 `docs/examples/sync/` |
| `b_analytics/forecast.py` | 氣象署預報 → `Weather`，縣市快取與快照 |
| `b_analytics/rules.py` | DK-01～DK-06 → `Advice` |
| `b_analytics/labels.py` | A v1 回饋與操作日誌 → 事件標籤 |
| `b_analytics/service.py` | HTTP 服務與背景判定 |
| `experiments/` | 評估、剖析、合成資料 |
| `docs/INTEGRATION_B.md` | 和 A、C 的交接細節與待決事項 |
| `docs/B_TO_A_EVENT_SYNC.md` | B 對《B 到 A 候選事件同步契約確認稿》的回覆與聯測步驟 |
| `docs/DESIGN_B_section.md` | DESIGN.md 的 B 段更新稿 |

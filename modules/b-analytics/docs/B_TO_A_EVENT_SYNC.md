# B 對《B 到 A 候選事件同步契約確認稿》的回覆

B 同意確認稿的寫入路徑、回應碼與逐版補送規則，B 端已依此實作並通過驗收案例。確認稿第 3 點（跳版）由 B 提出回應格式，請 A 確認。第 4 點交由 C 決定，B 附上意見。

## B 已完成的修改

| 確認稿要求 | B 的做法 | 位置 |
| --- | --- | --- |
| 從版本表逐版發送 | 每個事件從 `synced_version + 1` 開始，依 `event_versions` 順序 PUT，收到 `201`、`200` 或 `204` 才送下一版。各事件的進度互不影響 | `b_analytics/event_sync.py` |
| 重送內容相同 | 送出的是該版保存當下的 JSON 原文。保存後不會再修改，重送時內容一字不差 | `event_store.version_body` |
| `409` 記為衝突 | 記錄 A 的回應，`synced_version` 不前進，並暫停該事件的後續版本。人工處理後呼叫 resume 才會重送 | `event_store.mark_conflict`、`resume_sync` |
| 逾時、斷線 | 保留待同步狀態，本輪停止，下一輪重送同一版。A 回 `5xx` 時也比照處理 | `event_sync._Unavailable` |
| 補送入口 | `POST /internal/events/resync` | `b_analytics/service.py` |
| 定期同步 | 背景判定每 `EVENT_POLL_S` 秒（預設 60 秒）同步一次，套用同一套逐版規則。量測讀取失敗時仍會照常補送 | `Worker.run_once` |
| 不重複發送 | 定期同步與補送入口共用同一個執行器，同一時間只跑一輪。執行期間再收到觸發，會在本輪結束後補跑一輪 | `SyncRunner` |

舊版的做法是只送最新版，並把 `409` 視為已同步。這兩點都已移除。已存在的 `b_events.db` 啟動時會自動補上新欄位。

## 回覆確認稿四點

### 1. 寫入路徑與補送入口（B 與 A）

- **寫入路徑**：同意使用 `PUT /api/events/{event_id}`。B 的設定為 `EVENT_SINK=a_api`、`A_EVENT_PUT_URL=http://127.0.0.1:8001/api/events/{id}`，`{id}` 會先做 URL 編碼再代入。
- **補送入口**：B 提供 `POST /internal/events/resync`。
  - 收到後立即回 `202 {"accepted": true, "status_url": "/internal/events/sync"}`，補送在背景執行。A 不必等補送完成，因此 A 在自己的服務啟動流程中呼叫也不會互相等待。前提是 A 的 PUT 端點已在服務中。
  - 加上 `?wait=true` 時，會等這一輪跑完，再回 `200` 與統計結果（手動測試用）。
  - B 未啟用同步時回 `503 {"error": {"code": "sync_disabled", ...}}`。
  - 若 B 設定了 `B_INTERNAL_TOKEN`，A 需帶 `X-B-Internal-Token` 標頭，否則回 `403`。預設不設定。
- **沒有收到啟動通知**：定期同步仍會補齊所有版本。測試 `test_periodic_sync_without_notification` 驗證了 A 離線又恢復、但未通知 B 的情況，下一輪即補齊第 1～3 版。
- **進度查詢**：`GET /internal/events/sync` 列出每個未完成事件的 `synced_version`、`pending_versions`、狀態（pending、error、conflict）、A 的衝突回應，以及最近 20 次嘗試。`/api/v1/health` 的 `event_sync` 欄位提供摘要。

### 2. 保留未確認版本與聯測樣本（B）

- **保留版本**：每一版都留在 B 的 `event_versions`，不會被覆蓋。同步只會讓 `synced_version` 一版一版前進。
- **聯測樣本**：使用 A 提供的 5 天實測資料（12/01 18:56Z～12/06 18:56Z，共 14,389 筆），以正式服務相同的方式回放（每 60 秒判定一次，往回看 6 小時）。產出放在 `docs/examples/sync/`，每個檔案就是 B 實際 PUT 的內容。
  - **建議用 `evt-room-01-20261203T175359Z`**：12/03 除濕機關閉前後的濕度上升事件，自然產生了 4 個版本。

| 版本 | `end_at` | 回放時產生的時間（UTC） | 意義 |
| --- | --- | --- | --- |
| 1 | `null` | 12/03 18:07 | 偵測到，仍在變化 |
| 2 | `2026-12-03T18:13:59.662Z` | 12/03 18:13 | 結束 |
| 3 | `null` | 12/03 18:26 | 20 分鐘內再次變化，同一事件延續 |
| 4 | `2026-12-03T18:31:29.887Z` | 12/03 18:31 | 再次結束 |

  - 樣本共 4 個事件、10 個版本，來源與參數記在 `manifest.json`。要重新產生，執行 `python -m scripts.make_sync_samples --measurements <CSV>`。
  - 只有 `end_at` 和 `event_version` 會隨版本改變；`features` 和 `detected_at` 從第 1 版起就固定。

### 3. 跳版時的回應（B 與 A，B 提案）

A 收到第 N 版，但尚未連續保存到第 N−1 版時，B 提議 A 回：

```json
HTTP/1.1 409 Conflict
{"code": "event_version_gap", "message": "前一版尚未保存", "event_id": "evt-…", "event_version": 3, "expected_version": 2}
```

- **`expected_version`**：A 已連續保存的最新版加 1。
- **B 的恢復方式**：把 `synced_version` 調回 `expected_version − 1`，從 `expected_version` 起依序重送。B 只會往回調，同一事件每輪最多調一次，避免兩端反覆來回。
- **使用時機**：正常逐版同步不會出現跳版。這個回應是為了 A 的資料庫從備份還原、遺失部分版本的情況。測試 `test_gap_rewinds_to_expected_version` 驗證了 A 只剩第 1 版、B 已記到第 3 版的情況，B 會重送 2、3，再送 4。
- **為何用 409**：請求本身合法，問題在於與 A 現有狀態衝突，所以不用 `422`。也不能回 `204`，因為該版尚未保存。
- **B 的安全預設**：A 回其他 `409`、沒有 `code`，或 `expected_version` 不合理時，B 一律當作衝突暫停，絕不會把未確認的版本記為已同步。

另外兩點請 A 一併確認：

- **錯誤格式**：B 接受三種寫法：`code` 在最外層（確認稿格式）、`{"error": {"code": ...}}`（C 的格式），以及 FastAPI `HTTPException(409, detail={...})` 產生的 `{"detail": {...}}`。
- **「內容完全相同」的比對方式**：建議 A 比對解析後的 JSON，不受鍵的順序與空白影響，而不是比對原始位元組。B 重送時本來就送同一份原文；`docs/examples/sync/` 的樣本為了方便閱讀有排版，用樣本手動測試時才會用到這種比對。

### 4. 詢問時是否記錄 `event_version`（C）

- **只做標記**：用 `event_id` 就足夠。各版本間 `features` 與 `detected_at` 不變，只有 `end_at`、`quality_flag` 會變。
- **要重現使用者當時看到的畫面**：建議在 C 的 `Ask` 加選填的 `event_version`，值取自 C 發問前查到的事件，由 A 一併保存。B 這邊不需要改動，`GET /api/v1/events/{id}/versions` 已可查回任何一版。由 C 決定是否採用。

## 驗收案例對照

測試在 `tests/test_event_sync.py`。A 端使用 `tests/a_event_stub.py`：這是依確認稿實作的參考樁（SQLite 加真實 HTTP），B 以正式程式碼呼叫它。A 實作時可對照其中的判斷順序。

| 確認稿案例 | 測試 | 結果 |
| --- | --- | --- |
| A 有第 1 版，離線期間 B 產生第 2、3 版 | `test_offline_then_resync_sends_2_then_3`、`test_resync_endpoint_after_a_recovers` | A 依序收到 2、3。最新為 3，歷史為 1、2、3 |
| 同上，使用實測資料 | `test_real_measurements_offline_resync_matches_samples` | A 保存的每一版都等於聯測樣本檔 |
| A 寫入第 2 版後，B 沒收到回應 | `test_lost_response_then_204` | B 重送，A 回 `204`。第 2 版只有一筆，之後送出第 3 版 |
| 同 ID、同版本、內容不同 | `test_conflict_is_recorded_and_pauses_event` | A 回 `409`，原內容仍在。B 不標記為已確認，第 2 版暫停 |
| A 離線期間有兩個事件待同步 | `test_two_events_each_complete` | 兩個事件各自補齊 |
| A 收到第 3 版、第 2 版未保存 | `test_gap_rewinds_to_expected_version` | 依第 3 點的提案恢復 |
| 未收到啟動通知 | `test_periodic_sync_without_notification` | 定期同步補齊 |
| A 回 `503` | `test_5xx_keeps_pending_and_does_not_204_unsaved` | 保留進度，恢復後補齊 |
| 補送與定期同步同時觸發 | `test_runner_coalesces_concurrent_triggers` | 每一版只保存一次，順序正確 |

執行方式：`.\.venv\Scripts\python.exe -m pytest -q tests\test_event_sync.py`

## A 完成 PUT 端點後的聯測步驟（Windows PowerShell）

**1. A 單獨驗證回應碼**：在 `modules/b-analytics` 執行，預期依序為 201、200、200、204。

```powershell
$id = 'evt-room-01-20261203T175359Z'
foreach ($v in 1, 2, 3, 2) {
  $r = Invoke-WebRequest -UseBasicParsing -Method Put -Uri "http://127.0.0.1:8001/api/events/$id" `
       -ContentType 'application/json; charset=utf-8' -InFile ".\docs\examples\sync\$id.v$v.json"
  "v$v -> $($r.StatusCode)"
}
```

**2. B 對 A 的離線補送**：B 的 `.env` 設定如下，`EVENT_POLL_S=0` 讓判定時間由手動指定。

```
A_SOURCE=csv
A_CSV_PATH=<5 天量測 CSV 路徑>
EVENT_POLL_S=0
EVENT_SINK=a_api
A_EVENT_PUT_URL=http://127.0.0.1:8001/api/events/{id}
```

依序操作：

1. `POST http://127.0.0.1:8100/api/v1/events/detect?at=2026-12-03T18:09:00Z`：A 收到 `evt-room-01-20261203T175359Z` 第 1 版。
2. 停止 A。
3. `POST .../events/detect?at=2026-12-03T18:20:00Z`，接著 `POST .../events/detect?at=2026-12-03T18:28:00Z`：B 產生第 2、3 版，同步失敗後保留。
4. 啟動 A，由 A 呼叫 `POST http://127.0.0.1:8100/internal/events/resync`。
5. 查 A 的事件歷史，應為第 1、2、3 版；查最新應為第 3 版。

## 附帶發現（A 上傳的三份資料）

- **量測**：5 天 14,389 筆，全部 `ok`，沒有缺值或重複。只有 12/05 10:06～10:10Z 一段 240 秒缺口。B 以 2 分鐘為界在此切段，沒有事件跨過這段缺口，因此沒有產生 `quality_flag=gap` 的版本。
- **事件與操作日誌的對照**：B 偵測到 4 個事件。
  - 12/03 16:45Z（濕度 −4.65 點）對到除濕機開啟（約略時間 16:40Z）。
  - 12/03 17:53Z（濕度 +3.55 點）對到除濕機關閉（18:00Z）。
  - 12/05 07:36Z（溫度 −0.93 °C）時間上接近電風扇開啟（07:45Z），但 `fan` 不在標記集合內，目前標為 unknown。
  - 12/04 02:46Z 的事件沒有對應紀錄。
  - 電風扇關閉（12/05 10:23Z）沒有偵測到事件。
- **操作日誌格式**：`operation_logs.csv` 使用 `fan`，並多了 `operation_at_local`、`is_approximate`、`note` 三欄，但沒有 `operation_id`、`recorded_at`。這和 A v1、A 的 `operation_logs.py`（只接受 ac、dehumidifier、window、none）以及 C 的 `OperationLog` 不一致。需要全組決定：把 `fan` 加入三方的標記集合，或改記為 `other`。`is_approximate` 若要保留，也需要寫進格式文件。

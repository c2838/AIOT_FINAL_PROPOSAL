# B 的上下游交接

依據：A《室內感測與回饋資料格式 v1》、C 的 `C_MODULE_API_v1.md` 與 `app/models`（commit 026bbf3）、ESP32 第 1 天實測。

## 1. 上游 A → B

### 1.1 B 需要 A 提供的東西

| 項目 | 現況 | B 的處理 |
| --- | --- | --- |
| 量測 | 有第 1 天 CSV（欄位符合 A v1） | `A_SOURCE=csv` 已可運作；正式運作建議改 `sqlite` 唯讀，或 `http` |
| 量測資料庫位置、表名 | **待 A 提供** | 欄位名稱沿用 A v1 就不用改程式，只要填 `.env` |
| 操作日誌 | **第 1 天沒有** | 評估時以 A v1 格式讀取（JSON 或 CSV） |
| 回饋 | 由 C 寫入 A | 評估時以 A v1 格式讀取，取每個 `feedback_id` 的最新版本 |
| 事件保存 | A 提出確認稿：B 逐版 PUT 給 A | 見 1.2 與 `B_TO_A_EVENT_SYNC.md` |

B 對量測的處理：以 `measurement_id` 去重（內容不同算衝突、保留第一筆）；只用 `quality_flag=ok`，並重新檢查缺值與範圍（越界優先於缺值，和 A 的規則相同）；超過 2 分鐘算缺口，不跨缺口計算變化。

### 1.2 事件交給 A 保存（依 A 的《B 到 A 候選事件同步契約確認稿》）

採 A 的冪等 PUT。完整說明、B 對確認稿四點的回覆與聯測方式見 [`B_TO_A_EVENT_SYNC.md`](B_TO_A_EVENT_SYNC.md)。

| 項目 | 內容 |
| --- | --- |
| B 端設定 | `EVENT_SINK=a_api`、`A_EVENT_PUT_URL=http://127.0.0.1:8001/api/events/{id}`（選填 `B_INTERNAL_TOKEN`） |
| 送法 | 每個事件從 `synced_version + 1` 起，依 `event_versions` 一版一版 PUT；收到 `201`／`200`／`204` 才送下一版 |
| `409 event_version_conflict` | 記為衝突，不前進、暫停該事件後續版本；人工處理後 `POST /internal/events/{event_id}/sync/resume` |
| 逾時、斷線、5xx | 保留待同步，本輪停止；下一輪（`EVENT_POLL_S`）或 A 的補送通知時重送同一版 |
| 補送入口 | A 恢復後呼叫 `POST /internal/events/resync`（202，背景執行）；進度看 `GET /internal/events/sync` |
| 不同步 | `EVENT_SINK=b_store`：事件只存在 B，C 的事件路徑指向 B |

B 端的事件規則（不變）：
- `event_id` 格式 `evt-room-01-20261202T031000Z`（開始時間，UTC）。重新判定時，時間重疊或開始時間在 20 分鐘內的事件沿用原 ID。
- `features` 只放 `detected_at` 前可取得的值，第一次保存後不再改。
- 事件結束（`end_at` 從 null 變成時間）、又延續（`end_at` 回到 null）或碰到缺口（`quality_flag` 變 `gap`）時，`event_version` + 1，舊版本保留。每一版的 JSON 原文保存後不再改，同步時送的就是這份原文。

### 1.3 第 1 天實測給 A 的回饋

- 24 小時、2,880 筆、取樣中位數 30.007 秒，**沒有缺口、重送或衝突**，全部 `ok`。
- `received_at` 減 `measured_at` 的中位數是 −0.46 秒（範圍 −1.02～+0.24 秒），也就是接收時間大多早於量測時間，代表 ESP32 時鐘比接收端快。C 只拒絕快超過 1 分鐘的資料，目前沒有影響；建議 ESP32 開機後與 NTP 校時，並定期重新同步。
- 請補上這一天的操作紀錄。圖上有幾段變化需要對照：12/02 03:00 起約 1.4 °C 的持續下降、15:30 前後濕度降到 52%、19:45 濕度突然上升約 1.5 個百分點（見 `experiments/results/day1-20261202/profile.png`）。

## 2. 下游 B → C

### 2.1 符合 C 契約的方式

- 回應全部用 C 的 Pydantic 模型建立（`_c_models.py` 逐字複製）。C 改模型時，`tests/test_service_labels.py::test_c_models_match_repo_if_present` 會失敗，提醒重新複製。
- 端對端測試 `tests/test_c_integration.py`：C 的 `RealProvider` 直接查詢天氣、建議、事件；C 的 `/api/chat` 在 real 模式完成外出與曬衣問答（曬衣同時讀 A 的量測與 B 的預報）。

### 2.2 請 C 留意

| 項目 | 說明 |
| --- | --- |
| 事件清單預設範圍 | C 的事件工具超過 10 筆會報錯，所以 B 預設只回最近 24 小時、最多 10 筆。C 的事件頁如果要看更多，請加 `since_hours`、`limit` 參數 |
| 路徑 | `B_EVENTS_PATH` 不能帶 `?`，C 會自己加查詢參數 |
| 證據 | C 已列出室內讀值和預報，B 的 `evidence` 只補「近 30 分鐘趨勢」和「規則門檻與依據」 |
| 規則 | `rule_ids` 為 DK-01～DK-06，`rule_version` 為 `rules/1.1.0`。C 的 mock（RH-65、OUT-RAIN、DRY-RAIN-RH）門檻和 B 不同，例如 B 的濕度門檻是 60% |
| `events`、`state` 意圖 | B 回 `clarify`（C 本來就自己處理這兩種） |
| 天氣描述 | C 的 `Weather` 沒有天氣描述欄位（例如「多雲短暫雨」），B 無法回傳；需要的話請 C 加欄位 |
| 時間 | 訊息中的「明天下午」「今天」會被 C 重新解析成目標時段；超出預報範圍（約 3 天）時 B 回 404，C 顯示 missing |

## 3. 共同驗收（INTEGRATION_GUIDE 六個情境）

| 情境 | B 的部分 | 狀態 |
| --- | --- | --- |
| 室內資料 | 去重、缺值、越界、缺口 | ✅ 單元測試；待 A 的真實介面 |
| 行政區與預報 | 半開區間、缺濕度、無發布時間、錯行政區、範圍外、服務中斷、快取過期 | ✅ 測試；**真實預報待填金鑰** |
| 三種建議 | 外出、曬衣經 C real 模式端對端；室內設備規則單元測試 | ✅ 外出、曬衣；室內待 A 的設備狀態介面 |
| 事件與回覆 | 事件產生、沿用 ID、版本、逐版同步給 A；標記讀 A v1 回饋 | ✅ B 端（含確認稿驗收案例，對 A 參考樁）；待 A 實作 PUT 端點後聯測 |
| 逾時與衝突 | 評估把 expired、uncertain 當未知；`other` 排除；回饋與日誌不一致標 conflict | ✅ |
| 失效與模式 | 沒有金鑰回 503、氣象署失敗回 502、沒有量測時 `/health` 警告 | ✅ |

## 4. 待決事項

| 對象 | 問題 |
| --- | --- |
| 高群軒 | 量測資料庫路徑與表名；ESP32 校時；缺口門檻 2 分鐘是否同意；事件 PUT 端點與 `event_version_gap` 回應（`B_TO_A_EVENT_SYNC.md` 第 3 點）；操作日誌的 `fan` 與額外欄位 |
| 蕭程勻 | 事件頁是否需要超過 24 小時的事件；`Weather` 是否加天氣描述；C 的後端是否和 B 同一台電腦 |
| 全組 | 安排有紀錄的冷氣、除濕機、開窗操作（每種 3～5 次），作為校正門檻的訓練期資料 |

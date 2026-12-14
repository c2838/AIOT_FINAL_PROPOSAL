# 居家環境與外出建議代理人

國立中興大學｜物聯網應用與資料分析｜第二組  
組員：高群軒、鍾易憲、蕭程勻

**目前階段：期末原型與整合驗收。** A 感測資料、B 氣象與事件分析、C Web 與代理人已合入 `main`。室內量測已在採集桌機驗收，事件同步、真實預報與回覆的整體驗收進度見下方。

## 專題簡介

本專題整合單一房間的溫濕度、中央氣象署鄉鎮預報及人工操作回饋，提供室內設備、外出和曬衣建議。介面呈現量測時間、預報適用區間與建議依據，家電由使用者操作。

| 模組 | 負責人與功能 | 文件 |
| --- | --- | --- |
| A 感測與資料 | 高群軒。SHT41／ESP32 經 MQTT 傳送量測，由 Python 存入 SQLite。FastAPI 提供最新與歷史量測、事件與回覆 API。 | [A 模組啟動說明](modules/a-data/README.md) |
| B 氣象、分析與評估 | 鍾易憲。依地區與時段查氣象署預報，套用室內、外出及曬衣規則，背景偵測溫濕度變化並逐版同步事件到 A。 | [B 模組說明](modules/b-analytics/README.md) · [B → A 事件同步](modules/b-analytics/docs/B_TO_A_EVENT_SYNC.md) |
| C Web 與代理人 | 蕭程勻。React Dashboard、FastAPI 查詢與 Gemini 工具呼叫。提供模板模式、來源與規則證據以及事件發問、確認與更正介面。 | [C 模組快速開始](modules/c-web-agent/docs/TEAM_QUICKSTART.md) · [API 契約](modules/c-web-agent/contracts/C_MODULE_API_v1.md) |

## 安裝與執行

### 模擬展示

依 [C 模組快速開始](modules/c-web-agent/docs/TEAM_QUICKSTART.md) 安裝 Python、Node.js 及套件，從 `modules/c-web-agent` 啟動 FastAPI 和 Vite，再開啟 <http://127.0.0.1:5173>。保留 `DATA_MODE=mock`，使用模板即可試用室溫、外出和曬衣建議，也能從候選事件發問、送出回覆及查看版本。前端已打包時，另可用 [離線展示入口](modules/c-web-agent/README.md) 在 <http://127.0.0.1:8000> 執行。

### 同機串接實測資料

在 Windows 採集桌機依 A → B → C 順序啟動，先核對單一模組再開 Web。使用同機的 `127.0.0.1`，以下為文件所列的預設連接埠。

1. **A（8001）**。依 [A 模組啟動說明](modules/a-data/README.md) 設定 `A_MEASUREMENTS_DB` 指向既有 SQLite。要測事件與回覆時，再設 `A_EVENTS_DB` 指向另一個可寫 SQLite 檔。先開 <http://127.0.0.1:8001/docs>，用 `room-01` 比對最新量測和歷史視窗。
2. **B（8100）**。依 [B 模組說明](modules/b-analytics/README.md) 啟動 `Start-B.cmd`。用真實採集資料時，將量測來源改為 A 的 SQLite 或 HTTP。即時天氣需在本機提供氣象署授權碼。測事件持久化時，依 [事件同步說明](modules/b-analytics/docs/B_TO_A_EVENT_SYNC.md) 設定 B 逐版向 A 寫入。先查 <http://127.0.0.1:8100/api/v1/health>。
3. **C（8000／5173）**。依 [A/B/C 整合指南](modules/c-web-agent/docs/INTEGRATION_GUIDE.md) 使用 `DATA_MODE=real`，將 A/B 的服務位址與各端點填入 C 的本機設定。啟動後核對 <http://127.0.0.1:8000/api/system/status>，再進 Dashboard。初次聯測可以用模板，模型模式可另行驗收。

| C 要查的資料 | 對應設定及路徑 |
| --- | --- |
| A 量測與設備狀態 | `A_INDOOR_PATH=/api/measurements/latest`、`A_HISTORY_PATH=/api/measurements/history`、`A_STATE_PATH=/api/device-state` |
| A 回覆 | `A_FEEDBACK_CREATE_PATH=/api/feedback`、`A_FEEDBACK_LIST_PATH=/api/feedback`、`A_FEEDBACK_ITEM_PATH=/api/feedback/{id}`、`A_FEEDBACK_HISTORY_PATH=/api/feedback/{id}/history` |
| B 預報、建議與事件 | `B_WEATHER_PATH=/api/v1/weather`、`B_ADVICE_PATH=/api/v1/advice`、`B_EVENTS_PATH=/api/v1/events`、`B_EVENT_PATH=/api/v1/events/{id}` |

## Demo 與驗收狀態

| 流程 | 已有證據與驗收範圍 |
| --- | --- |
| ESP32 → SQLite → Dashboard | A 模組文件記錄桌機使用真實量測，逐筆比對 SQLite、A API 與 C。固定五分鐘視窗查回 10 筆。 |
| 室內量測與預報 → 曬衣建議 | B 的測試透過 C 的 RealProvider 和聊天 API 驗證外出、曬衣，使用 A 測試服務及氣象署格式樣本。待補桌機以當下真實預報和實測量測驗收的紀錄。 |
| 候選事件 → 發問 → 版本化回覆 | A 實作了事件和回覆 API，B 提供逐版同步及回放樣本，C 提供發問、確認與更正。B 已對 A 參考樁驗證補送。待補以同一 `event_id` 貫穿真實 A、B、C 的實機紀錄。目前由使用者在 Web 點「開始詢問」。 |
| Gemini 工具呼叫 | C 模組文件記錄三類情境使用 Gemini 與模擬資料通過。實測展示時可核對每一則回覆的模式及證據。 |

期末展示先用曬衣案例核對室內量測和指定行政區的預報，再選一個候選事件送出並更正回覆，依 `event_id`、`feedback_id` 和版本查回。若使用模擬展示或實測回放，在畫面或講解中標註資料來源。

## 評估與結果

- [首日實測剖析](modules/b-analytics/experiments/results/day1-20261202/profile.md)記錄 2,880 筆有效量測，取樣間隔中位數 30.007 秒，超過兩分鐘的缺口為 0。首日缺操作日誌，剖析用於查看量測品質和門檻敏感度。
- [五天實測回放清單](modules/b-analytics/docs/examples/sync/manifest.json)記錄 14,389 筆量測，產出四個候選事件及十個版本，供 B → A 同步驗收。
- [合成資料試跑](modules/b-analytics/experiments/results/dryrun-synthetic/report.md)驗證分類、偵測覆蓋率與詢問負擔的評估流程。正式成效仍需用有操作日誌或人工確認的保留事件評估，並報告各類樣本量與限制。

單一房間的溫濕度變化可提示候選事件。設備目前是否仍在運轉，需有有效的狀態證據，現有 A 狀態端點回傳 `unknown`。未回覆或不確定也保留為未知。室內微氣候預測與多房間部署列為後續研究。

## 期末交付

依序補齊桌機兩條聯測的版本與驗收紀錄、實測資料與標記的評估摘要、期末系統設計與簡報影片入口。模組資料流與復現方式可先參考 [B 設計更新稿](modules/b-analytics/docs/DESIGN_B_section.md) 與 [A/B/C 整合指南](modules/c-web-agent/docs/INTEGRATION_GUIDE.md)。

## 提案資料

| 檔案 | 內容 |
| --- | --- |
| [期中專題提案文件](./物聯網應用與資料分析_第二組_居家環境與外出建議代理人_期中專題提案文件.pdf) | 研究動機、相關研究、系統方案與實驗規劃。 |
| [期中 DESIGN.md](./物聯網應用與資料分析_第二組_居家環境與外出建議代理人_期中%20DESIGN.md) | 需求、系統架構、資料流、流程圖、演算法與驗收準則。 |
| [期中專題提案簡報](./物聯網應用與資料分析_第二組_居家環境與外出建議代理人_期中專題提案簡報.pdf) | 專題構想、技術方案與分工摘要。 |
| [期中專題提案簡報影片](./物聯網應用與資料分析_第二組_居家環境與外出建議代理人_期中專題提案簡報影片.mp4) | 提案口頭說明。[影片 YT 連結](https://youtu.be/OzsGsudWIlw) |

# 居家環境與外出建議代理人

國立中興大學｜物聯網應用與資料分析｜第二組  
組員：高群軒、鍾易憲、蕭程勻

**[開啟公開 Demo](https://aiot-final-proposal-demo.c2838.workers.dev/)** ｜ [提案解析](./居家環境與外出建議代理人提案解析.pdf) ｜ [資訊圖表](./居家環境與外出建議代理人資訊圖表.png)

本專題整合單一房間的溫濕度、中央氣象署鄉鎮預報及人工操作回饋，提供室內設備、外出與室內外曬衣建議。介面呈現資料來源、量測時間、預報適用區間與建議依據。家電由使用者自行操作。

## 期末繳交成果

六項期末繳交成果皆已完成。下表整理各項成果的內容及查閱方式。

| 項次 | 繳交成果 | 內容與查閱方式 |
| --- | --- | --- |
| 1 | GitHub 與公開 Demo | 本儲存庫收錄程式碼、系統文件與重現步驟。[公開 Demo](https://aiot-final-proposal-demo.c2838.workers.dev/)可展示五天室內實測循環回放、即時中央氣象署預報、生活建議與事件回覆。 |
| 2 | 論文格式稿件（Conference-style Draft） | 依學術論文形式整理研究問題、相關研究、系統方法與成果，請見課程繳交附件。 |
| 3 | 10 分鐘專題影片 | 課程繳交的專題介紹與系統操作展示。 |
| 4 | 24 頁期末成果簡報 | 涵蓋系統架構、實測趨勢、公開 Demo、驗收結果與後續研究，請見課程繳交附件。 |
| 5 | DIC3 專案解析與資訊圖表 | [專案解析](./居家環境與外出建議代理人提案解析.pdf)與[資訊圖表](./居家環境與外出建議代理人資訊圖表.png)提供專題定位、資料流程與評估設計。 |
| 6 | 對話開發紀錄 PDF | 120 頁，含 499 則訊息與 11 張附圖，依臺灣時間標記 `colin` 與 `agent`，請見課程繳交附件。 |

## 三分鐘試用

1. 開啟公開 Demo，在客廳查看溫度、相對濕度和近一小時趨勢。頁首的「室內歷史實測回放」表示讀值來自先前採集的資料，圖上時間已平移到展示時段。
2. 選臺中市西區和目前時段，點「曬衣建議」。展開回答的證據，核對室內量測、室外降雨機率和預報適用時間。也可點「外出建議」查看目的地提醒。
3. 在候選事件點「開始詢問」，送出一個操作分類，例如「除濕機」。可以再用「更正回覆」改選「明確無操作」，重整後展開「查閱版本紀錄」，即可看到回覆與更正。回覆依瀏覽器的訪客 Cookie 保存，換用無痕視窗會開啟另一份紀錄。

**公開展示的資料範圍**為 14,389 筆室內實測，原始時段為 2026-12-02 02:56 至 12-07 02:56（臺灣時間）。每輪先顯示原始資料的前 55 分鐘，再按原採樣時間差推進，換輪時趨勢不跨接首尾。室外資料使用現在取得的中央氣象署預報，回答會列出地區、適用區間和取得時間。室內歷史回放與當下室外預報的組合用於展示建議流程。

## 系統架構

### A、B、C 開發環境

| 模組 | 負責人與功能 | 文件 |
| --- | --- | --- |
| A 感測與資料 | 高群軒。SHT41／ESP32 經 MQTT 發布量測，Python 寫入 SQLite；FastAPI 供最新量測、歷史、事件與回覆查詢。 | [A 啟動與採集說明](modules/a-data/README.md) |
| B 氣象與分析 | 鍾易憲。查氣象署預報、計算室內趨勢與建議，監測環境變化並逐版同步候選事件至 A。 | [B 模組](modules/b-analytics/README.md) · [B → A 事件同步](modules/b-analytics/docs/B_TO_A_EVENT_SYNC.md) |
| C Web 與代理人 | 蕭程勻。React Dashboard 與 FastAPI 整合 A/B，提供建議、證據與事件回覆介面。支援模板與 Gemini 工具呼叫。 | [C 快速開始](modules/c-web-agent/docs/TEAM_QUICKSTART.md) · [C API 契約](modules/c-web-agent/contracts/C_MODULE_API_v1.md) |

實機資料流為 **ESP32 → MQTT → A SQLite → B 分析 → C Dashboard**。B 也查詢氣象署，C 透過 A 保存事件回覆。C 用同一介面呈現量測、預報、建議依據及回覆版本。

### Cloudflare 公開 Demo

公開站沿用 C 的 React 畫面，Cloudflare Static Assets 提供頁面，Worker 處理同網域的 `/api/*`。D1 保存匯入的室內量測、展示詢問及回覆版本。Worker 接收請求時依固定時間起點計算當輪讀值，再查所需時段，讓頁面隨時間更新。建議使用模板規則，事件區提供由 B 偵測選出的一筆歷史候選事件。公開迴圈可獨立於採集桌機持續運作。部署與本機 Wrangler 重現方式見 [Cloudflare 模組](modules/cloudflare-demo/README.md)。

開發時先處理兩個整合問題。第一，舊量測直接查詢會過期，因此展示以同一時間偏移平移量測與接收時間，並在單輪內查詢趨勢。第二，行政區預報的上游查詢曾回傳 502，調整為氣象署的 `LocationName` 與 `ElementName` 參數後，由正式 Demo 驗證外出和曬衣都能取得真實預報。

## 本機執行

| 目的 | 入口 | 所需資料 |
| --- | --- | --- |
| 示範介面或離線備援 | [C 快速開始](modules/c-web-agent/docs/TEAM_QUICKSTART.md)及 [離線入口](modules/c-web-agent/README.md) | 內建模擬量測、預報和事件。模板模式免 API 金鑰。 |
| 以五天實測重現三模組 | [本機回放入口](#本機五天實測回放) | 組內原始採集 SQLite；查即時預報時另備氣象署授權碼。 |
| 聯測真實 ESP32 和三個服務 | [A/B/C 整合指南](modules/c-web-agent/docs/INTEGRATION_GUIDE.md) | ESP32、MQTT、採集用 SQLite、氣象署授權碼；Gemini 視展示需求另設。 |
| 開發公開 Demo | [Cloudflare 模組](modules/cloudflare-demo/README.md) | 組內採集 SQLite、已建置前端、Wrangler 本機 D1。 |

### 本機五天實測回放

從 repository 根目錄以 macOS 或 Linux 執行以下指令。使用 Python 3.11 以上、Node.js 22 LTS 以上。先把 `SOURCE_SQLITE` 設為組內採集 SQLite 的絕對路徑。需要即時預報時，先在執行環境中安全提供 `CWA_API_KEY`。以下命令以唯讀方式開啟採集庫，回放和互動寫入新的本機展示目錄。

```sh
# 建立隔離的 Python 環境，安裝 C 的後端相依。
python3 -m venv .venv
.venv/bin/python -m pip install -r modules/c-web-agent/backend/requirements.txt

# 使用鎖定套件版本建置 Dashboard。
(cd modules/c-web-agent/frontend && npm ci && npm run build)

# 先建立父目錄；每次展示使用一個新的子目錄，避免混用前一次的資料。
run_root="$(mktemp -d)"
.venv/bin/python modules/c-web-agent/backend/replay_demo.py \
  --source "$SOURCE_SQLITE" --output-dir "$run_root/replay"
```

開啟終端顯示的「本機 Demo」網址。查完可用 Ctrl+C 停止，事件與回覆仍留在該次展示目錄。

### 真實採集與三模組聯測

1. **A（8001）**。依 [A 模組啟動說明](modules/a-data/README.md) 開始採集，將 `A_MEASUREMENTS_DB` 指向採集庫，並將 `A_EVENTS_DB` 指向獨立的可寫庫。用 <http://127.0.0.1:8001/docs> 比對 `room-01` 的最新量測與歷史視窗。
2. **B（8100）**。依 [B 模組說明](modules/b-analytics/README.md) 啟動，選擇 A 的 SQLite 或 HTTP 資料來源。需要事件回寫時，依同步文件將 B 指向 A 的事件 API。用 <http://127.0.0.1:8100/api/v1/health> 檢查服務。
3. **C（8000／5173）**。依 [A/B/C 整合指南](modules/c-web-agent/docs/INTEGRATION_GUIDE.md) 將 `DATA_MODE` 設為 `real`，指向 A/B，先以模板驗證資料來源。用 <http://127.0.0.1:8000/api/system/status> 確認執行模式，再開 Dashboard。若啟用 Gemini，從回答證據核對每次實際採用的模式。

| C 向上游查詢 | 既有模組的路徑 |
| --- | --- |
| A 量測與設備狀態 | `/api/measurements/latest`、`/api/measurements/history`、`/api/device-state` |
| A 詢問與回覆 | `/api/feedback`、`/api/feedback/{id}`、`/api/feedback/{id}/history` |
| B 預報、建議與事件 | `/api/v1/weather`、`/api/v1/advice`、`/api/v1/events`、`/api/v1/events/{id}` |

## 驗收與評估

| 驗收項目 | 方法與結果 |
| --- | --- |
| 實體採集 | 採集桌機比對 SQLite、A API 和 C 顯示，固定五分鐘視窗查回 10 筆。 |
| 完整回放與跨輪 | 在本機核對完整 14,389 筆、首尾切換與第一筆保留，並在 Wrangler 跨輪與重啟後查回原回覆。正式 D1 查得同一筆數，公開 Dashboard 讀到近一小時趨勢。 |
| 真實預報與生活建議 | 在公開站查臺中市西區預報，確認外出回覆有氣象署證據，曬衣回覆同時使用室內回放與氣象署預報。 |
| 回覆、更正與訪客隔離 | 正式站以獨立訪客送出「除濕機」再更正為「明確無操作」。重新查詢回覆及版本，保有第 1 版待回覆、第 2 版除濕機、第 3 版明確無操作。新訪客的清單為空，查相同版本紀錄回傳 HTTP 404。 |
| Worker 正式站觀測 | 固定已部署版本的一小時窗口共 50 筆請求，CPU 時間第 95 百分位為 7 ms。這是展示期間的小樣本。 |

- [首日實測剖析](modules/b-analytics/experiments/results/day1-20261202/profile.md)包含 2,880 筆有效量測，取樣間隔中位數 30.007 秒，無超過兩分鐘的缺口。用於查看採樣品質與門檻敏感度。
- [五天實測聯測清單](modules/b-analytics/docs/examples/sync/manifest.json)包含 14,389 筆量測、四個候選事件及十個版本，用於驗證 B → A 同步。
- [合成資料試跑](modules/b-analytics/experiments/results/dryrun-synthetic/report.md)用於驗證分類、偵測覆蓋率與詢問負擔的計算。設備行為辨識的成效仍需以有操作日誌或人工確認的保留事件評估。

單一房間的溫濕度變化只能提示應詢問的事件，實際操作以使用者確認為準。設備即時狀態由 A 保留為未知，未回覆與不確定也維持未知。室內微氣候預測與多房間部署列為後續研究。

## 專案附件

| 文件 | 說明 |
| --- | --- |
| [提案解析](./居家環境與外出建議代理人提案解析.pdf)與[資訊圖表](./居家環境與外出建議代理人資訊圖表.png) | 專題定位、核心架構與評估規劃。 |
| [B 設計更新稿](modules/b-analytics/docs/DESIGN_B_section.md)及[A/B/C 整合指南](modules/c-web-agent/docs/INTEGRATION_GUIDE.md) | 實作中的資料契約、模組分工與整合方法。 |
| [期中提案文件](./物聯網應用與資料分析_第二組_居家環境與外出建議代理人_期中專題提案文件.pdf)及[期中設計](./物聯網應用與資料分析_第二組_居家環境與外出建議代理人_期中%20DESIGN.md) | 原始需求、文獻與研究方案。 |
| [期中提案簡報](./物聯網應用與資料分析_第二組_居家環境與外出建議代理人_期中專題提案簡報.pdf)及[提案影片](https://youtu.be/OzsGsudWIlw) | 期中專題簡介。 |

# C 模組整合驗收與期末 Demo

以 `integration/demo` 的 `1aa12f1` 為基準。先跑完整的隔離聯測，再驗 Gemini 或小組的部署。所有指令均在 Windows PowerShell 的 `modules\c-web-agent` 目錄執行。新開視窗時請重新設定 `$py`。

## 1. 一次性安裝及離線回歸

使用 Python 3.11+、Node 22.6+ 與 npm。A/B 的 API 路徑只需要 C 的執行期相依套件，這裡不執行 B 的研究繪圖或訓練。

```powershell
Set-Location D:\workspace\AIOT-demo-C\modules\c-web-agent
$env:PYTHONUTF8 = "1"
python -m venv .venv
$py = (Resolve-Path .\.venv\Scripts\python.exe).Path
& $py -m pip install -r backend\requirements.txt
npm.cmd --prefix frontend ci
npm.cmd --prefix frontend test
npm.cmd --prefix frontend run build
Push-Location backend
& $py -m pytest -q -rs --ignore=tests/test_gemini.py
Pop-Location
```

套件安裝可能需要網路。回歸僅連回本機，SDK 使用離線傳輸。單獨的 `tests/test_gemini.py` 是 **Mock + Live Gemini**，另需 `RUN_GEMINI_LIVE=1` 才會執行。執行離線測試時請保持關閉。

## 2. RealProvider + Template，不需金鑰

```powershell
& $py backend\verify_real.py
& $py backend\verify_real.py --serve
```

第一行自動驗收並結束。第二行在全新測試環境開站，請開啟終端印出的 **C 網址**。每次使用作業系統分配的三個本機連接埠，直接由 C 提供編譯後網頁。Ctrl+C 結束，暫存資料一併清除。要保留演示紀錄請先截圖。此入口不需另外啟動 Vite、A 或 B。

- 啟動真正的 A、B、C FastAPI。A 的量測庫與事件／回饋庫分離，B 有另一個資料目錄，C 預設應用初始化也使用暫存庫。測試不讀取正式量測庫，不會向既有 A 寫入。
- 合成量測每 30 秒新增一筆。B 透過 HTTP 查 A 歷史、執行事件偵測、逐版同步至 A。預報在 B 的下載層注入合成資料，經過 B 的實際解析與規則。限臺中市西區、南區及測試站啟動後約 72 小時內。測試用降雨機率 60%，未提供的欄位維持 null。
- 自動檢查 A/B OpenAPI、A 實際量測、B health、C health/status、資料時效、事件同步與明細、重送、409、更正及 v1–v3 歷史。四輪聊天逐題檢查來源、意圖、工具、地點、適用時間與規則。任一不符會以非零狀態結束。`--serve` 保留未詢問事件，略過自動寫回饋，供人工操作。
- `data_mode=real` 表示 C 走 A/B HTTP。測試站標示「A/B 合成測試資料」，不得當作即時感測或中央氣象署 Live 成果。啟動服務和通過健康檢查也不代表每題回答成功。

## 3. 建議的展示順序

| 操作 | 核對重點 |
| --- | --- |
| 開啟 C 網址，選客廳，確認來源標籤與時間 | 最近量測、品質、時效和查詢時間分開。臥室有過期範例，詢問室內時應回 stale，沒有命中規則 |
| 問「我房間適合開除濕機嗎？」 | 合成案例觸發 DK-01。設備狀態 unknown，不從溫濕度反推有開機 |
| 問「明天下午去臺中市西區適合嗎？」再問「那還要準備什麼？」 | 同一分頁、房間與情境。第二題不重填欄位，仍是外出、西區、同一預報時段，DK-04 |
| 追問「那晚上呢？」再問「那適合曬衣服嗎？」 | 明天 15 時改為明天 19 時。曬衣保留地點與時段，同時查看室內和預報，DK-04、DK-05 |
| 到待回饋點一次「開始詢問」，選冷氣並送出 | 轉入歷史回覆。使用「更正回覆」改為混合操作，展開版本紀錄比對 v1 pending、v2 ac、v3 mixed |
| 第二分頁先讀舊版，第一分頁更正後，第二分頁再寫 | 應收到 409，保留草稿和原紀錄。重新查詢、人工核對後再決定是否送出。斷線或歷史查詢失敗也要保留畫面與既有版本 |
| 展示模型與來源失敗 | 比對頁首設定和每題的實際來源。模板降級須有原因。無有效感測值時應停止據此建議 |

同一事件在這個 Web 介面只有一次開始入口。舊資料可能有多筆不同詢問，各自保留。過期可補交，不另開詢問。「歷史回覆」只涵蓋當次 B 候選清單的事件，離開查詢範圍不會刪除 A 的版本。未送出草稿保留在當前頁面，關閉或重整分頁、切換房間時不保證保留。回饋寫入時請使用隔離站。

### 意圖路由演練

在第 2 節的模板網站開啟新分頁，查詢條件留白，依序輸入以下問題。觀察聊天回應即可，儀表板載入時會另外查詢環境資料。

| 輸入 | 應看到的結果 |
| --- | --- |
| 對酒當歌，人生幾何 | 顯示「無法辨識」，請使用者重新描述。不列濕度、工具或規則 |
| 明天下午去臺中市西區適合嗎？ | 外出建議，西區，明天 15 時 |
| 今天心情很好 | 本機澄清，未改動前一次查詢 |
| 那還有什麼要注意的？ | 保留西區、日期、時段及外出意圖 |
| 那晚上呢？ | 保留西區及日期，改查 19 時 |
| 我房間濕度多少？ | 改查室內資料 |

系統先辨識本輪明確意圖。「去」單字不會觸發查詢。只有符合追問句型且有同一會話、房間和情境的有效歷史才延續意圖。單獨補行政區或時段只適用於外出和曬衣。若缺少條件，已辨識的意圖會保留並要求補充。規則採中文句型比對，未涵蓋的說法可參考提示重新提問。

## 4. RealProvider + Gemini Live

在新工作目錄的 C `.env` 填入自己帳戶可使用的 `GEMINI_API_KEY` 和支援工具的 `GEMINI_MODEL`。勿提交金鑰。指令只採用模型相關設定，固定使用隔離 A/B 與合成資料，會呼叫 Google 並消耗配額。

```powershell
if (!(Test-Path .env)) { Copy-Item .env.example .env }
notepad .env
& $py backend\verify_real.py --gemini
# 通過後才開啟網頁展示
if ($LASTEXITCODE -eq 0) { & $py backend\verify_real.py --gemini --serve }
```

逐題要求 `data_mode=real`、`agent_mode=gemini`、`agent_error=null`、`status=ok`、非空答案、工具、時間證據和預期規則。HTTP 200、頁首設定 Gemini、SDK 模擬或舊 Mock 驗收都不足以判定 Live 通過。記錄本次模型、問題、延遲、工具、evidence、rule_ids、rule_version 與限制，不記金鑰。失敗時可直接用第 2 節的模板展示。

`GEMINI_TIMEOUT_S` 預設每次請求 12 秒，最多三輪、五個工具呼叫。SDK 對 503／504 有一次重試。`GEMINI_BUDGET_S` 預設 45 秒，按剩餘時間縮短請求並拒收超時結果。這是模型回合預算，SDK 退避、工具及降級查詢可能讓 HTTP 總耗時更長。`UPSTREAM_TIMEOUT_S` 預設 4 秒，B 的首次氣象下載可能較久，必要時將 C 的值設為 12，再重啟。模型文字必須符合工具核准答案，模型未完成或意圖錯誤會回模板。降級紀錄可能含先前嘗試，最終規則與證據以本題結果為準。

## 5. 接上小組已啟動的服務

先核對 A 的 `serve.py --host/--port` 或 Uvicorn 實際輸出、B 的 `B_HOST/B_PORT` 或 Uvicorn 輸出。使用 C 所在電腦可連到的主機位址。若沒有 A/B 網址，請改用第 2 節，無須猜埠。

| 服務 | 設定與健康檢查 |
| --- | --- |
| A | `A_MEASUREMENTS_DB` 指向既有測試量測庫。`A_EVENTS_DB` 必須是另一個測試檔，未設定時不掛載事件及回饋。用 `/openapi.json`、`/api/measurements/latest?room_id=room-01`、`/api/device-state?room_id=room-01`，A 沒有獨立 health |
| B | `A_SOURCE=http`、`A_HISTORY_URL=<A>/api/measurements/history`、獨立 `DATA_DIR`、`EVENT_SINK=a_api`、`A_EVENT_PUT_URL=<A>/api/events/{id}`。CWA 實測需 `CWA_API_KEY`。檢查 `/api/v1/health` 的 worker、weather_last_error、event_sync 及 rooms。B 有候選而 A 沒有時先查同步 |
| C | `.env.example` 提供整合路徑。設定 `DATA_MODE=real`、`AGENT_MODE=template`、兩個 base URL，不含 /api。現有環境變數優先於 .env。改設定後重啟 |
| 回放 | `SOURCE_PROFILE=replay` 明示回放，合成資料用 `fixture`，未指定為 `unspecified`。B 查詢窗口 `B_EVENTS_SINCE_HOURS` 留空時不送參數，B 預設 24 小時、10 筆。僅需兩週回放時填 336，合法值大於 0 且最多 720。窗口不會重跑偵測，也不會修改資料時間 |

以下只查詢已部署的專用測試服務，不送回饋。兩個視窗都要能讀到 C 的同一份設定。第一個視窗執行以下命令，從輸出取得 C 網址。

```powershell
$env:A_API_BASE_URL = (Read-Host "A base URL").TrimEnd('/')
$env:B_API_BASE_URL = (Read-Host "B base URL").TrimEnd('/')
$env:DATA_MODE = "real"
$env:AGENT_MODE = "template"
Invoke-RestMethod "$env:A_API_BASE_URL/api/measurements/latest?room_id=room-01"
Invoke-RestMethod "$env:B_API_BASE_URL/api/v1/health"
& $py -m uvicorn app.main:app --app-dir backend --host 127.0.0.1 --port 0
```

第二個視窗在 C 目錄啟動，輸入相同的 A/B 網址。若以 `.env` 配好兩個網址，可省略前兩行設定。此流程不直接查回饋，避免 A 在讀取時自動追加 expired。既有 B 的氣象快取可能寫入其資料目錄，應使用隔離測試環境。

```powershell
$env:A_API_BASE_URL = (Read-Host "A base URL").TrimEnd('/')
$env:B_API_BASE_URL = (Read-Host "B base URL").TrimEnd('/')
$c = (Read-Host "C base URL").TrimEnd('/')
$py = (Resolve-Path .\.venv\Scripts\python.exe).Path
& $py backend\verify_real.py --existing $c
# 若第一個視窗已用 AGENT_MODE=gemini 和有效金鑰重新啟動，改用新網址
# & $py backend\verify_real.py --existing $c --gemini
```

既有服務驗收使用 room-01 和臺中市西區，需新鮮量測與可用預報。B 未達提醒門檻時可合法回空 rule_ids，須有規則證據與版本。確認兩個視窗設定一致，並由 A/B 日誌核對 C 實際呼叫的服務。這一段不測寫入、事件同步或實體感測器的校準。

## 6. 本次紀錄與待驗範圍

### 前一版 Windows 本機驗收（專案負責人回報，提交 7ebb680）

| 範圍 | 結果 | 驗收內容 |
| --- | --- | --- |
| Real + Template | PASS | A、B、C 三個實際服務透過 HTTP 串接，C 由 RealProvider 取得資料 |
| RealProvider + Gemini Live | PASS | 使用 `gemini-3.5-flash-lite`，同一會話四題均回傳 `agent_mode=gemini`、`status=ok`，沒有降級到模板 |
| B 規則與事件回饋 | PASS | `rules/1.1.0` 正常，B → A 事件同步、HTTP 409 衝突及版本更正通過 |
| 瀏覽器 | 已操作 | 已在 Windows 瀏覽器操作網站。跨分頁競爭與斷線恢復仍需逐項核對 |

**本次 Live 指 Google Gemini 的實際呼叫。** 量測和預報均為合成測試資料。上述結果未涵蓋 ESP32 即時感測或 CWA 即時預報。

### 可重現的離線回歸

2026-12-14 的意圖修正版通過 C 後端 72 項測試及 4 個子測試、前端狀態測試 4 項、TypeScript 與 Vite 正式建置。隔離的 A/B/C HTTP + Template 使用合成資料，四輪建議、事件同步、409 衝突與版本更正通過。TestClient 有一則 httpx 棄用提醒。

只驗路由時可在 backend 目錄執行 `..\.venv\Scripts\python -m pytest -q tests/test_routing.py`。測試以替身驗證 template、gemini、auto 設定下未知輸入皆未呼叫 Gemini 或資料工具。本版未重跑 Google Live。

### 三方現場核對

- A 確認 ESP32 實際上傳後，最新量測、歷史時間戳、品質與過期旗標一致。
- B 使用 CWA 實際下載的行政區預報，核對目標時間、預報有效區間、快取與失效處理。
- C 在三方部署下比對每題來源、證據與規則，確認真實資料下的多輪建議。用獨立測試庫複驗跨分頁 409、斷線重試及歷史版本保存。

詳見 [C API 契約](../contracts/C_MODULE_API_v1.md)。

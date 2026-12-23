# Cloudflare 公開展示

這個入口沿用 C 的 React 畫面、實測量測與 B 的規則門檻。Workers 提供公開 API，D1 保存回放量測和匿名瀏覽器的回覆版本。頁面與 API 使用同一個 HTTPS 網址。

- 室內資料回放完整 14,389 筆。每輪開場包含原始資料的前 55 分鐘，之後按原始的量測時間差推進。當輪的時間窗與前一輪分開，保留感測缺口。重新啟動後從同一個時間起點計算。
- 外出、室內設備與曬衣使用模板規則。曬衣合併實測室內讀值與中央氣象署即時取得的行政區預報。回應附預報有效區間和取得時間。同一 Cloudflare 節點最多重用 30 分鐘的預報，來源無法取得時畫面顯示錯誤。
- 事件區提供一筆由既有 B 偵測邏輯辨識的歷史實測事件，支援同一瀏覽器發問、回覆及更正。不同瀏覽器的紀錄依伺服器發出的 Cookie 隔離。操作日誌與設備狀態留在原專案。
- 公開 API 的歷史查詢以一小時為上限。對話每次依這一題和畫面查詢條件作答。連續自由對話、背景事件偵測和評估沿用原專案的本機入口。

## 本機重現

先於 `modules/c-web-agent/frontend` 執行 `npm ci` 和 `npm run build`。下列步驟在 `modules/cloudflare-demo` 執行。Python 環境須裝有 C 後端的執行相依套件。以下命令以已驗收的 Wrangler 4.177.0 為例。

```sh
# SOURCE_SQLITE 指向完整採集庫。僅讀取來源，匯入檔及編譯用資料寫到 generated/。
python prepare.py --source "$SOURCE_SQLITE"

# 建立本機模擬 D1，接著匯入去識別化的五天量測。
npx wrangler@4.177.0 d1 migrations apply DB --local
npx wrangler@4.177.0 d1 execute DB --local --file generated/readings.sql

# 單次啟動。回放起點使用 UTC，重啟前保持同一設定以接續進度。
npx wrangler@4.177.0 dev --local --var "REPLAY_EPOCH:$(date -u +%Y-%m-%dT%H:%M:%SZ)"
```

測真實氣象署預報時，在本機未納入 Git 的 `.dev.vars` 加入 `CWA_API_KEY`。公開站在 Cloudflare 後台設定同名 Secret。缺少授權碼時仍可驗證室內回放與事件回覆，室外預報會回報來源不可用。

本機使用 D1 模擬器檢查資料與版本行為。公開部署使用實際帳號、資料庫 UUID、設定檔及分支，另依執行預覽核對。設定範本使用空的資料庫 UUID 與關閉的公開網址，避免誤用本機設定。

## 部署概要

1. 準備前端建置與 `generated/`，在 Cloudflare 建立 D1，於本機忽略的 `wrangler.remote.jsonc` 綁定實際資料庫 UUID。
2. 將遷移與去識別化匯入檔套用到該 D1，查 `demo_readings` 的總筆數及時間範圍。公開資料庫只需要量測與 Demo 互動資料。
3. 在 Worker 設定固定的 UTC `REPLAY_EPOCH` 及 `CWA_API_KEY` Secret，將公開 HTTPS 網址啟用。後續用版本上傳和版本部署保留現有變數與網址設定。以正式流量版本、外部網址和預報查詢結果驗收。
4. 原始採集庫、匯入 SQL、產生的資料檔和正式設定留在部署環境。用 [公開 Demo](https://aiot-final-proposal-demo.c2838.workers.dev/) 試用，組內開發者可使用自己的本機 D1 重現。

若用 Dashboard 啟用公開網址，直接套用內含 `workers_dev: false` 的範本會關掉該網址。任何需要改動正式網址或變數的部署，先核對實際設定。

## 公開驗收

1. 外部網路開啟 HTTPS 並計時到溫濕度與趨勢出現。刷新確認回放推進，首尾換輪時趨勢線分開。
2. 查臺中市西區近期預報，核對 `F-D0047-073`、行政區、預報起訖與取得時間。至少一次外部請求須對上實際氣象署取數。曬衣回答應同時附室內實測與室外預報證據。
3. 同一瀏覽器發問、回覆、更正並重查第 1、2、3 版。另以新訪客查詢，確認原訪客的回覆無法讀取。
4. 用 Workers Logs 分開量測 `cpuTimeMs` 與 `wallTimeMs`，以 D1 指標核對實際讀寫列數。優先測趨勢圖、氣象快取未命中和曬衣整合。Free 方案的單次 CPU 預算 10 ms，目標各入口第 95 百分位小於 8 ms。到圖時間的目標為 3 秒，需在瀏覽器另行量測。

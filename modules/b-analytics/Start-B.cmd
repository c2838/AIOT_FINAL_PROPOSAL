@echo off
rem B 服務（氣象、分析與評估）：第一次執行會建立虛擬環境並安裝套件
cd /d "%~dp0"
rem 中文 Windows（cp950）下：讓畫面正常顯示中文，並讓 pip／Python 用 UTF-8 讀 requirements.txt 與 .env
chcp 65001 >nul
set PYTHONUTF8=1
if not exist .venv\Scripts\python.exe (python -m venv .venv || goto :err)
.venv\Scripts\python.exe -m pip install -q -r requirements.txt || goto :err
if not exist .env copy .env.example .env >nul
if "%B_HOST%"=="" set B_HOST=127.0.0.1
if "%B_PORT%"=="" set B_PORT=8100
echo B 服務：http://%B_HOST%:%B_PORT%/api/v1/health  （Ctrl+C 結束）
.venv\Scripts\python.exe -m uvicorn b_analytics.service:app --host %B_HOST% --port %B_PORT%
goto :eof
:err
echo 安裝或啟動失敗，請確認已安裝 Python 3.11 以上並加入 PATH。
pause

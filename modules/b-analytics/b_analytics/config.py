"""B 服務設定。讀環境變數，其次讀模組根目錄的 .env（作業系統環境變數優先，和 C 相同）。"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

MODULE_ROOT = Path(__file__).resolve().parent.parent


def _load_dotenv(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not path.exists():
        return out
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        out[k.strip()] = v.strip().strip('"').strip("'")
    return out


@dataclass
class Settings:
    cwa_api_key: str = ""
    # 量測來源：sqlite（A 的資料庫，唯讀）、http（A 的歷史查詢 API）、csv（匯出檔或資料夾）
    a_source: str = "csv"
    a_sqlite_path: str = ""
    a_table_measurements: str = "measurements"
    a_history_url: str = ""               # 例：http://127.0.0.1:8001/api/measurements/history
    a_csv_path: str = ""                  # 單一 CSV 檔或含多個 CSV 的資料夾
    room_ids: list[str] = field(default_factory=lambda: ["room-01"])
    # 事件
    event_poll_s: int = 60                # 0 = 不啟動背景判定
    event_lookback_h: float = 6.0
    event_sink: str = "b_store"           # b_store（只存 B）或 a_api（另外 PUT 到 A）
    a_event_put_url: str = ""             # 例：http://127.0.0.1:8001/api/events/{id}
    b_internal_token: str = ""            # 選填；設定後 /internal/* 需帶 X-B-Internal-Token
    # 預報
    weather_cache_min: int = 30
    weather_max_age_min: int = 360
    # 其他
    data_dir: str = str(MODULE_ROOT / "data")
    upstream_timeout_s: float = 4.0
    trend_window_min: int = 30
    stale_minutes: int = 15

    @classmethod
    def load(cls, env_file: Path | None = None) -> "Settings":
        env = _load_dotenv(env_file or MODULE_ROOT / ".env")
        env.update({k: v for k, v in os.environ.items()})
        s = cls()
        for f in s.__dataclass_fields__:
            key = f.upper()
            if key not in env or env[key] == "":
                continue
            cur = getattr(s, f)
            raw = env[key]
            if isinstance(cur, list):
                setattr(s, f, [x.strip() for x in raw.split(",") if x.strip()])
            elif isinstance(cur, bool):
                setattr(s, f, raw.lower() in ("1", "true", "yes"))
            elif isinstance(cur, int):
                setattr(s, f, int(raw))
            elif isinstance(cur, float):
                setattr(s, f, float(raw))
            else:
                setattr(s, f, raw)
        return s

    def resolve(self, value: str) -> Path:
        """相對路徑以模組根目錄為準（從哪個資料夾啟動都一樣）。"""
        p = Path(value)
        return p if p.is_absolute() else MODULE_ROOT / p

    @property
    def data_path(self) -> Path:
        p = self.resolve(self.data_dir)
        p.mkdir(parents=True, exist_ok=True)
        return p

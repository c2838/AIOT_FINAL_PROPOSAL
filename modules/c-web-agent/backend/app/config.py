import os
from pathlib import Path
from typing import Literal
from pydantic import BaseModel, Field, SecretStr

ROOT = Path(__file__).resolve().parents[2]


DEFAULT_PATHS = {
    "A_INDOOR_PATH": "/api/measurements/latest",
    "A_HISTORY_PATH": "/api/measurements/history",
    "A_STATE_PATH": "/api/device-state",
    "A_FEEDBACK_LIST_PATH": "/api/feedback",
    "A_FEEDBACK_CREATE_PATH": "/api/feedback",
    "A_FEEDBACK_ITEM_PATH": "/api/feedback/{id}",
    "A_FEEDBACK_HISTORY_PATH": "/api/feedback/{id}/history",
    "B_WEATHER_PATH": "/api/v1/weather",
    "B_ADVICE_PATH": "/api/v1/advice",
    "B_EVENTS_PATH": "/api/v1/events",
    "B_EVENT_PATH": "/api/v1/events/{id}"
}


class Settings(BaseModel):
    data_mode: Literal["mock", "real"] = "mock"
    agent_mode: Literal["auto", "template", "gemini"] = "auto"
    gemini_api_key: SecretStr = SecretStr("")
    gemini_model: str = "gemini-3.5-flash-lite"
    gemini_timeout_s: float = Field(default=12, gt=0, le=30)
    gemini_budget_s: float = Field(default=45, gt=0, le=90)
    source_profile: Literal["unspecified", "replay", "fixture"] = "unspecified"
    b_events_since_hours: float | None = Field(default=None, gt=0, le=720)
    upstream_timeout_s: float = Field(default=4, gt=0, le=15)
    stale_minutes: int = Field(default=15, gt=0)
    weather_max_age_minutes: int = Field(default=360, gt=0)
    mock_db: Path = ROOT / "backend/data/mock.sqlite3"
    a_api_base_url: str = ""
    b_api_base_url: str = ""
    paths: dict[str, str] = Field(default_factory=DEFAULT_PATHS.copy)

    @classmethod
    def load(cls):
        values = {}
        file = ROOT / ".env"
        if file.exists():
            for line in file.read_text(encoding="utf-8-sig").splitlines():
                if "=" in line and not line.lstrip().startswith("#"):
                    k, v = line.split("=", 1)
                    values[k.strip()] = v.strip().strip('"').strip("'")
        values.update(os.environ)
        args = {k: values[k.upper()] for k in cls.model_fields if k.upper() in values}
        if args.get("b_events_since_hours") == "":
            args.pop("b_events_since_hours")
        args["paths"] = {k: values.get(k) or default for k, default in DEFAULT_PATHS.items()}
        return cls(**args)

    @property
    def source_label(self):
        if self.data_mode == "mock":
            return "模擬資料"
        return {"replay": "A/B 歷史回放", "fixture": "A/B 合成測試資料",
                "unspecified": "A/B API（時效見各筆資料）"}[self.source_profile]

    @property
    def active_agent(self):
        return "gemini" if self.agent_mode != "template" and self.gemini_api_key.get_secret_value().strip() else "template"

"""A／C 共用的資料契約。

`_c_models.py` 是 C 模組 `modules/c-web-agent/backend/app/models/__init__.py` 的逐字複本
（來源 commit 026bbf3，sha256 見 C_MODELS_SHA256）。B 的所有 HTTP 回應都用這些型別建立，
C 改欄位時 tests/test_contract_drift.py 會失敗，提醒雙方同步。不要手動修改 `_c_models.py`。
"""
from b_analytics._c_models import (  # noqa: F401
    Advice, Event, Evidence, Feedback, Intent, Measurement, OperationLog, State, Status, Weather,
    now, utc_string, TAIPEI,
)

C_MODELS_SOURCE = "modules/c-web-agent/backend/app/models/__init__.py@026bbf3"
C_MODELS_SHA256 = "f2ca62cf41cab103b93c820f7b1f022129336e02bad71acb901068e45d0dc48b"

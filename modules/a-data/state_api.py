from typing import Annotated, Literal

from fastapi import APIRouter, Query
from pydantic import BaseModel


router = APIRouter()


class DeviceState(BaseModel):
    room_id: str
    state: Literal["unknown"] = "unknown"
    operation: None = None
    valid_until: None = None


@router.get("/api/device-state", response_model=DeviceState)
def device_state(room_id: Annotated[str, Query(min_length=1, max_length=100)]) -> DeviceState:
    # 操作日誌只記錄操作時間，沒有證據能確認設備在查詢時仍維持該狀態。
    return DeviceState(room_id=room_id)

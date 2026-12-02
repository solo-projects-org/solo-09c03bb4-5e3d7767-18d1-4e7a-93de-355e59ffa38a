"""Pydantic 请求模型。角度/秒数均使用 StrictInt，拒绝 12.5、"12" 之类。"""

from __future__ import annotations

from typing import List, Optional, Union

from pydantic import BaseModel, Field, StrictInt, StrictStr, model_validator


class StationIn(BaseModel):
    id: StrictStr = Field(min_length=1, max_length=64, description="测点编号，如 MG-W01")
    name: StrictStr = Field(default="", max_length=128)
    location: StrictStr = Field(default="", max_length=256)


class ReadingIn(BaseModel):
    """单条读数：测点 + UTC 秒 + 原始风向（0~359 整数，正北 0 顺时针）。"""

    station_id: StrictStr = Field(min_length=1, max_length=64)
    ts_utc: StrictInt = Field(ge=0, le=4_102_444_800, description="Unix UTC 秒")
    direction: StrictInt = Field(ge=0, le=359)


class ReadingItemIn(BaseModel):
    """批次内单条；station_id 可省略，由批次顶层 station_id 补齐。"""

    station_id: Optional[StrictStr] = Field(default=None, min_length=1, max_length=64)
    ts_utc: StrictInt = Field(ge=0, le=4_102_444_800)
    direction: StrictInt = Field(ge=0, le=359)


class ReportBatchIn(BaseModel):
    """报送批次。

    两种写法都支持：
    1) {"readings": [{"station_id": "S1", "ts_utc": ..., "direction": 12}, ...]}
    2) {"station_id": "S1", "readings": [{"ts_utc": ..., "direction": 12}, ...]}
    """

    station_id: Optional[StrictStr] = Field(default=None, min_length=1, max_length=64)
    readings: List[ReadingItemIn] = Field(min_length=1, max_length=20000)

    @model_validator(mode="after")
    def _ensure_station_present(self) -> "ReportBatchIn":
        if self.station_id is None and any(item.station_id is None for item in self.readings):
            raise ValueError("每条读数都需要 station_id，或在批次顶层提供 station_id")
        return self


class CorrectionItemIn(BaseModel):
    """一条偏角更正：指定测点的某个 UTC 小时 + 整数偏角（度，可负；计算时模 360）。"""

    station_id: StrictStr = Field(min_length=1, max_length=64)
    hour: Union[StrictInt, StrictStr] = Field(
        description="UTC 小时：整点起始 Unix 秒（整数）或 ISO 字符串，如 2026-11-15T08:00:00Z"
    )
    offset_deg: StrictInt = Field(description="整数偏角（度），未列出的测点/小时按 0")


class CorrectionBatchIn(BaseModel):
    operator: StrictStr = Field(default="", max_length=64, description="校准员标识（可选，审计用）")
    note: StrictStr = Field(default="", max_length=500)
    items: List[CorrectionItemIn] = Field(min_length=1, max_length=5000)


class AbortBatchIn(BaseModel):
    reason: StrictStr = Field(default="", max_length=500)

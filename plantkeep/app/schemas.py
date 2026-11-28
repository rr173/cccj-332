"""请求体模型（pydantic v2）。"""
from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel, Field


class GreenhouseIn(BaseModel):
    name: str = Field(min_length=1)


class MotherIn(BaseModel):
    code: str = Field(min_length=1)
    source_group: str = Field(min_length=1, description="来源分组")
    min_backups: int = Field(ge=0, description="指定的最低活体备份数")
    greenhouse_id: int = Field(description="母株本体所在温室")
    origin_plant_code: Optional[str] = Field(
        default=None, description="母株本体活体编号，缺省为 <code>-M0"
    )


class ChildIn(BaseModel):
    code: str = Field(min_length=1)
    greenhouse_id: int


class BatchIn(BaseModel):
    code: str = Field(min_length=1, description="来源批编号，不可重复登记")
    parent_plant_id: int = Field(description="被分株的植株（母株本体或子株）")
    children: list[ChildIn] = Field(min_length=1, description="同一次分株产生的子株")


class CorrectionIn(BaseModel):
    new_parent_plant_id: int
    reason: str = Field(min_length=1, description="明确的更正理由")


class PlantStatusIn(BaseModel):
    status: Literal["on_shelf", "unavailable"]
    reason: Optional[str] = None


class LoanIn(BaseModel):
    exhibition: str = Field(min_length=1, description="展览名称")
    plant_ids: list[int] = Field(min_length=1, description="请求借出的具体活体")
    note: Optional[str] = None


class ReturnIn(BaseModel):
    plant_ids: list[int] = Field(min_length=1, description="本次确认返架的植株")


class ContaminationEventIn(BaseModel):
    source_plant_ids: list[int] = Field(
        min_length=1, description="确认污染的源株，可多个"
    )
    code: Optional[str] = Field(default=None, description="事件编号（可选，唯一）")
    note: Optional[str] = None


class ContaminationSourcesIn(BaseModel):
    plant_ids: list[int] = Field(min_length=1, description="追加的源株")


class DispositionIn(BaseModel):
    plant_id: int
    status: Literal["pending", "quarantined", "confirmed_safe"] = Field(
        description="待排查 / 已隔离 / 确认安全"
    )
    reason: Optional[str] = None

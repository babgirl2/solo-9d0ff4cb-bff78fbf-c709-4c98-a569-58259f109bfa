"""请求/响应模型。"""
from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

from .planner import MAX_VOLUMES


class CopyIn(BaseModel):
    file: str = Field(min_length=1, description="待取文件名")
    volume: int = Field(ge=1, description="卷号")
    position: int = Field(ge=1, description="卷内序号")

    model_config = {"json_schema_extra": {"examples": [{"file": "A", "volume": 1, "position": 2}]}}


class JobIn(BaseModel):
    files: list[str] = Field(min_length=1, description="待取文件清单")
    copies: list[CopyIn] = Field(description=f"副本目录（不同卷号至多 {MAX_VOLUMES} 个）")

    model_config = {
        "json_schema_extra": {
            "examples": [
                {
                    "files": ["A", "B", "C", "D", "E", "F"],
                    "copies": [
                        {"file": "A", "volume": 1, "position": 2},
                        {"file": "A", "volume": 2, "position": 5},
                        {"file": "B", "volume": 1, "position": 6},
                        {"file": "C", "volume": 2, "position": 1},
                        {"file": "C", "volume": 3, "position": 4},
                        {"file": "D", "volume": 3, "position": 1},
                        {"file": "E", "volume": 3, "position": 6},
                        {"file": "F", "volume": 1, "position": 9},
                        {"file": "F", "volume": 3, "position": 8},
                    ],
                }
            ]
        }
    }


class ReceiptIn(BaseModel):
    """值班员回报：必须对应当前计划的第一个读带步骤。"""

    file: str = Field(min_length=1)
    volume: int = Field(ge=1)
    position: int = Field(ge=1)
    result: Literal["ok", "failed"] = Field(description="ok=读取成功；failed=读带失败（带头照样推进，副本停用）")

    model_config = {
        "json_schema_extra": {
            "examples": [{"file": "A", "volume": 1, "position": 2, "result": "ok"}]
        }
    }


class StepOut(BaseModel):
    seq: int
    action: str = Field(description="mount=装带 / rewind=回卷 / read=读带")
    volume: int | None = None
    file: str | None = None
    position: int | None = None
    location: str | None = Field(
        default=None,
        description="装带步骤的归架库位（来自生成该计划的已生效库位表）；查不到为 null",
    )


class PlanOut(BaseModel):
    volumes_used: list[int]
    mounts: int = Field(description="本计划装带次数")
    rewinds: int = Field(description="本计划回卷次数")
    cost: int = Field(description="装带 + 回卷总次数（已最小化）")
    next_step: StepOut | None = Field(description="下一个要回报的读带步骤")
    steps: list[StepOut]
    unretrievable: list[str] = Field(description="已无任何可用副本的待取文件")
    location_table_version: int = Field(
        description="生成本计划所用的已生效库位表版本（同一份计划只使用这一版）"
    )
    missing_locations: list[int] = Field(
        default_factory=list,
        description="计划内查不到归架库位的卷号，需要人工找带",
    )


class StateOut(BaseModel):
    current_volume: int | None = Field(description="当前已挂载的卷号（空机为 null）")
    head: int = Field(description="带头当前卷内序号")
    pending: list[str]
    done: list[str]
    unretrievable: list[str]
    disabled_copies: list[CopyIn]
    executed: dict[str, int] = Field(description="已确认的装带/回卷/成功/失败次数")
    history: list[dict]


class JobOut(BaseModel):
    state: StateOut
    plan: PlanOut


class ReceiptOut(BaseModel):
    applied: dict
    state: StateOut
    plan: PlanOut = Field(description="按带头新位置重排后的计划")


# ---------- 库位 / 盘点 ----------


class LocationEntryOut(BaseModel):
    location: str = Field(description="库位名")
    volume: int | None = Field(description="该库位上的卷号；null 表示空位")


class LocationTableView(BaseModel):
    version: int = Field(description="已生效库位表版本，每次成功变更 +1")
    entries: list[LocationEntryOut] = Field(description="按库位名排序的完整库位表")


class RegisterIn(BaseModel):
    volume: int = Field(ge=1, description="卷号")
    location: str = Field(min_length=1, description="目标库位（必须为空位）")

    model_config = {
        "json_schema_extra": {"examples": [{"volume": 1, "location": "A-01"}]}
    }


class SwapIn(BaseModel):
    volume_a: int = Field(ge=1)
    volume_b: int = Field(ge=1)

    model_config = {"json_schema_extra": {"examples": [{"volume_a": 1, "volume_b": 2}]}}


class InventoryStartedOut(BaseModel):
    inventory_id: str
    started_at: datetime
    snapshot_version: int = Field(description="盘点开始时冻结的库位表版本")
    entries: list[LocationEntryOut] = Field(description="盘点开始时拿到的库位表")


class InventoryViewOut(InventoryStartedOut):
    dirty_locations: list[str] = Field(
        description="盘点开始后被换位/对调过的库位（移回原位也算，不清除）"
    )


class SpotCheckIn(BaseModel):
    location: str = Field(min_length=1, description="抽查的库位")
    volume: int | None = Field(
        description="扫到的卷号；必须显式给出 null 表示该库位是空位（空位也可上报）",
    )

    model_config = {
        "json_schema_extra": {
            "examples": [
                {"location": "A-01", "volume": 1},
                {"location": "A-02", "volume": None},
            ]
        }
    }


class InventoryCompleteIn(BaseModel):
    checks: list[SpotCheckIn] = Field(min_length=1, description="整批抽查结果")

    model_config = {
        "json_schema_extra": {
            "examples": [
                {
                    "checks": [
                        {"location": "A-01", "volume": 2},
                        {"location": "A-02", "volume": None},
                    ]
                }
            ]
        }
    }


class ConflictOut(BaseModel):
    type: str = Field(description="location_changed_since_inventory_start / duplicate_volume")
    locations: list[str]
    volume: int | None = None
    message: str


class InventoryConflictResponse(BaseModel):
    error: str
    conflicts: list[ConflictOut]
    locations: list[str] = Field(description="涉及冲突的全部库位")
    location_table_version: int = Field(description="库位表版本（冲突时未改变）")


class InventoryConflictBody(BaseModel):
    """409 响应体：FastAPI 会把冲突详情放在 detail 字段里。"""

    detail: InventoryConflictResponse


class InventoryResultOut(BaseModel):
    inventory_id: str
    previous_version: int
    location_table_version: int = Field(description="整批更正后的库位表版本")
    checked_locations: list[str]
    cleared_locations: list[str] = Field(description="本次更正中被上报为空位的库位")
    unchecked_locations: list[str] = Field(description="未抽查、保留提交时登记的库位")
    entries: list[LocationEntryOut] = Field(description="更正后的完整库位表")

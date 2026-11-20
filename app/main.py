"""FastAPI 入口：模拟磁带机，支撑值班员逐步取回文件，并维护磁带归架库位。"""
from __future__ import annotations

from fastapi import FastAPI, HTTPException, Response, status
from fastapi.responses import RedirectResponse

from .archive import (
    InventoryActiveError,
    InventoryConflictError,
    InvalidLocationError,
    LocationOccupiedError,
    SpotCheck,
    UnknownInventoryError,
    UnknownVolumeError,
    archive,
)
from .planner import MAX_VOLUMES, Plan, Step
from .schemas import (
    ConflictOut,
    InventoryCompleteIn,
    InventoryConflictBody,
    InventoryConflictResponse,
    InventoryResultOut,
    InventoryStartedOut,
    InventoryViewOut,
    JobIn,
    JobOut,
    LocationEntryOut,
    LocationTableView,
    PlanOut,
    ReceiptIn,
    ReceiptOut,
    RegisterIn,
    StateOut,
    StepOut,
    SwapIn,
)
from .state import (
    CopyRecord,
    Job,
    MismatchError,
    NoJobError,
    NoPendingStepError,
    store,
)

app = FastAPI(
    title="磁带机取回模拟器",
    description=(
        "接收待取文件清单与副本目录（至多 12 卷），给出装带 + 回卷总次数最少的读取顺序。"
        "值班员逐步回报读带结果：失败同样推进带头并停用出错副本；"
        "每步按带头新位置重排剩余文件，并列出已无副本可读的文件。"
        "只有当前计划第一步的回执会推进进度。\n\n"
        "另提供磁带归架库位：日常登记/换位/对调，盘点时抽查校正。"
        "装带步骤会标出归架库位；同一份计划只使用一版已生效库位表。"
    ),
    version="1.1.0",
)


# ---------- 序列化 ----------

def _step_out(step: Step) -> StepOut:
    return StepOut(
        seq=step.seq,
        action=step.action,
        volume=step.volume,
        file=step.file,
        position=step.position,
        location=step.location,
    )


def _plan_out(plan: Plan) -> PlanOut:
    nxt = plan.next_read
    return PlanOut(
        volumes_used=plan.volumes_used,
        mounts=plan.mounts,
        rewinds=plan.rewinds,
        cost=plan.cost,
        next_step=_step_out(nxt) if nxt else None,
        steps=[_step_out(s) for s in plan.steps],
        unretrievable=plan.unretrievable,
        location_table_version=plan.location_table_version,
        missing_locations=plan.missing_locations,
    )


def _state_out(job: Job) -> StateOut:
    return StateOut(
        current_volume=job.current_volume,
        head=job.head,
        pending=sorted(job.pending()),
        done=sorted(job.done),
        unretrievable=job.unretrievable(),
        disabled_copies=[
            {"file": c.file, "volume": c.volume, "position": c.position}
            for c in job.copies
            if not c.enabled
        ],
        executed={
            "mounts": job.mounts_done,
            "rewinds": job.rewinds_done,
            "reads_ok": job.reads_ok,
            "reads_failed": job.reads_failed,
        },
        history=[vars(e) for e in job.history],
    )


def _job_or_404() -> Job:
    try:
        return store.get()
    except NoJobError:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "尚未创建取回作业，请先 POST /jobs") from None


# ---------- 接口 ----------

@app.get("/", include_in_schema=False)
def root() -> RedirectResponse:
    return RedirectResponse("/docs")


@app.post(
    "/jobs",
    status_code=status.HTTP_201_CREATED,
    response_model=JobOut,
    summary="创建取回作业（覆盖旧作业），返回初始状态与最优计划",
)
def create_job(body: JobIn) -> JobOut:
    files = [f.strip() for f in body.files]
    if any(not f for f in files):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "文件名不能为空")
    if len(set(files)) != len(files):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "文件清单存在重名")

    known = set(files)
    seen: set[tuple[str, int, int]] = set()
    copies: list[CopyRecord] = []
    for c in body.copies:
        if c.file not in known:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_CONTENT,
                f"副本指向未知文件: {c.file!r}",
            )
        key = (c.file, c.volume, c.position)
        if key in seen:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_CONTENT,
                f"重复副本: file={c.file} volume={c.volume} position={c.position}",
            )
        seen.add(key)
        copies.append(CopyRecord(file=c.file, volume=c.volume, position=c.position))

    volumes = {c.volume for c in copies}
    if len(volumes) > MAX_VOLUMES:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            f"副本目录涉及 {len(volumes)} 卷，超过上限 {MAX_VOLUMES} 卷",
        )

    job = store.create(files, copies)
    return JobOut(state=_state_out(job), plan=_plan_out(job.plan()))


@app.get("/state", response_model=StateOut, summary="查看当前状态（带头位置、待取/已取/无副本文件等）")
def get_state() -> StateOut:
    return _state_out(_job_or_404())


@app.get("/plan", response_model=PlanOut, summary="按当前带头位置重算最优读取计划")
def get_plan() -> PlanOut:
    return _plan_out(_job_or_404().plan())


@app.post(
    "/receipts",
    response_model=ReceiptOut,
    summary="回报当前计划第一步的读带结果，并按带头新位置重排剩余文件",
    responses={
        404: {"description": "尚未创建作业"},
        409: {"description": "回执与当前计划第一步不符，或没有待回报的步骤"},
    },
)
def post_receipt(body: ReceiptIn) -> ReceiptOut:
    try:
        job, _before, after = store.apply_receipt(
            body.file, body.volume, body.position, body.result
        )
    except NoJobError:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "尚未创建取回作业，请先 POST /jobs")
    except NoPendingStepError:
        raise HTTPException(
            status.HTTP_409_CONFLICT, "当前计划没有待回报的读带步骤（已全部完成或无副本可读）"
        )
    except MismatchError as exc:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            {
                "error": "回执与当前计划第一步不符，进度未更新",
                "expected": {
                    "file": exc.expected.file,
                    "volume": exc.expected.volume,
                    "position": exc.expected.position,
                },
            },
        )
    return ReceiptOut(
        applied={
            "file": body.file,
            "volume": body.volume,
            "position": body.position,
            "result": body.result,
            "copy_disabled": body.result == "failed",
        },
        state=_state_out(job),
        plan=_plan_out(after),
    )


@app.delete(
    "/job",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="作废当前作业（复位磁带机）",
)
def delete_job() -> Response:
    store.reset()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ---------- 库位维护 ----------

def _entries_out(entries) -> list[LocationEntryOut]:
    return [LocationEntryOut(location=e.location, volume=e.volume) for e in entries]


@app.get(
    "/locations",
    response_model=LocationTableView,
    summary="查看当前已生效库位表",
)
def get_locations() -> LocationTableView:
    table = archive.table()
    return LocationTableView(version=table.version, entries=_entries_out(table.entries))


@app.post(
    "/locations/register",
    response_model=LocationTableView,
    summary="登记库位或将一卷换到空库位（原库位变空位）",
    responses={409: {"description": "目标库位已被其他卷占用，需用 /locations/swap 对调"}},
)
def register_location(body: RegisterIn) -> LocationTableView:
    try:
        table = archive.register(body.volume, body.location)
    except InvalidLocationError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc))
    except LocationOccupiedError as exc:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"库位 {exc.location} 已被卷 {exc.occupant} 占用；如需互换请用 /locations/swap",
        )
    return LocationTableView(version=table.version, entries=_entries_out(table.entries))


@app.post(
    "/locations/swap",
    response_model=LocationTableView,
    summary="对调两卷的库位",
    responses={
        404: {"description": "有卷尚未登记库位"},
        422: {"description": "两卷相同"},
    },
)
def swap_locations(body: SwapIn) -> LocationTableView:
    try:
        table = archive.swap(body.volume_a, body.volume_b)
    except UnknownVolumeError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc))
    except ValueError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc))
    return LocationTableView(version=table.version, entries=_entries_out(table.entries))


@app.delete(
    "/locations",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="清空库位表并取消进行中的盘点（复位，供演示/测试）",
)
def reset_locations() -> Response:
    archive.reset()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ---------- 盘点 ----------

@app.post(
    "/inventory",
    response_model=InventoryStartedOut,
    status_code=status.HTTP_201_CREATED,
    summary="开始盘点：冻结库位表快照，此后库位改动都记为 dirty",
    responses={409: {"description": "已有盘点在进行"}},
)
def start_inventory() -> InventoryStartedOut:
    try:
        view = archive.start_inventory()
    except InventoryActiveError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc))
    return InventoryStartedOut(
        inventory_id=view.inventory_id,
        started_at=view.started_at,
        snapshot_version=view.snapshot_version,
        entries=_entries_out(view.entries),
    )


@app.get(
    "/inventory",
    response_model=InventoryViewOut,
    summary="查看进行中的盘点（快照与已改动库位）",
    responses={404: {"description": "当前没有进行中的盘点"}},
)
def get_inventory() -> InventoryViewOut:
    view = archive.current_inventory()
    if view is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "当前没有进行中的盘点")
    return InventoryViewOut(
        inventory_id=view.inventory_id,
        started_at=view.started_at,
        snapshot_version=view.snapshot_version,
        entries=_entries_out(view.entries),
        dirty_locations=list(view.dirty_locations),
    )


@app.delete(
    "/inventory/{inventory_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="取消盘点（库位表不变）",
)
def cancel_inventory(inventory_id: str) -> Response:
    try:
        archive.cancel_inventory(inventory_id)
    except UnknownInventoryError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc))
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@app.post(
    "/inventory/{inventory_id}/complete",
    response_model=InventoryResultOut,
    summary="提交整批抽查结果，按抽查校正库位表（有冲突则整批不更新）",
    responses={
        404: {"description": "盘点不存在或已结束"},
        409: {
            "description": "存在冲突：列出冲突库位，整批不更新",
            "model": InventoryConflictBody,
        },
    },
)
def complete_inventory(
    inventory_id: str, body: InventoryCompleteIn
) -> InventoryResultOut:
    checks = [SpotCheck(location=c.location, volume=c.volume) for c in body.checks]
    try:
        result = archive.apply_spot_checks(inventory_id, checks)
    except UnknownInventoryError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc))
    except InvalidLocationError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc))
    except ValueError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc))
    except InventoryConflictError as exc:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            InventoryConflictBody(
                detail=InventoryConflictResponse(
                    error=str(exc),
                    conflicts=[ConflictOut(**c) for c in exc.conflicts],
                    locations=exc.locations,
                    location_table_version=archive.table().version,
                )
            ).model_dump()["detail"],
        )
    return InventoryResultOut(
        inventory_id=result.inventory_id,
        previous_version=result.previous_version,
        location_table_version=result.location_table_version,
        checked_locations=list(result.checked_locations),
        cleared_locations=list(result.cleared_locations),
        unchecked_locations=list(result.unchecked_locations),
        entries=_entries_out(result.entries),
    )

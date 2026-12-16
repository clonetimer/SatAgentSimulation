"""Solve normal orbit transfers and preserve their original simulation frames."""

from datetime import datetime, timezone
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field

from .transfer_engine import Engine


class TransferEvent(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, strict=True)
    kind: Literal["closed", "loss"]
    unit: Literal[1, 2]
    burn: Literal[1, 2]
    loss_fraction: float = Field(default=0.2, gt=0, lt=1)


class TransferRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, strict=True)

    method: Literal["hohmann", "lambert"]
    initial_altitude_m: float = Field(gt=0, le=100_000_000)
    target_altitude_m: float = Field(gt=0, le=100_000_000)
    flight_time_s: float | None = Field(default=None, ge=1, le=1_209_600)
    target_phase_deg: float = Field(default=0, ge=0, lt=360)
    engine: Engine | None = None
    whole: bool = False
    initial_inclination_deg: float = Field(default=0.0, ge=0, le=180)
    target_inclination_deg: float = Field(default=0.0, ge=0, le=180)
    initial_raan_deg: float = Field(default=0.0, ge=0, lt=360)
    target_raan_deg: float = Field(default=0.0, ge=0, lt=360)
    initial_eccentricity: float = Field(default=0.0, ge=0, lt=1)
    target_eccentricity: float = Field(default=0.0, ge=0, lt=1)
    initial_arg_perigee_deg: float = Field(default=0.0, ge=0, lt=360)
    target_arg_perigee_deg: float = Field(default=0.0, ge=0, lt=360)
    initial_true_anomaly_deg: float = Field(default=0.0, ge=0, lt=360)
    elements_mode: bool = False
    j2: bool = False
    midcourse: bool = False
    compensate_j2: bool = False
    event: TransferEvent | None = None
    step_s: Literal[0.25, 0.5, 1.0] = 0.5
    solar_panel_structure_conductance_w_k: float = Field(default=2.0, gt=0.0, le=20.0)


def create_transfer_router(archive_root: Path) -> APIRouter:
    router = APIRouter(prefix="/workbench/orbit-transfers", tags=["orbit transfer"])

    def archive_path(archive_id: UUID) -> Path:
        path = archive_root / f"{archive_id.hex}.json"
        if not path.is_file():
            raise HTTPException(404, "找不到该轨道转移归档")
        return path

    def calculate(request: TransferRequest, preview: bool):
        try:
            from .transfer import run_transfer
            from .finite_transfer import finite_transfer

            result = run_transfer(
                **request.model_dump(
                    exclude={
                        "engine",
                        "whole",
                        "elements_mode",
                        "j2",
                        "compensate_j2",
                        "midcourse",
                        "event",
                        "step_s",
                        "solar_panel_structure_conductance_w_k",
                    }
                )
            )
            if request.midcourse and (not request.whole or request.event):
                raise ValueError("中途定轨修正仅支持整星无注入工况")
            result["plan"]["midcourse"] = request.midcourse
            if request.compensate_j2 and not request.j2:
                raise ValueError("迭代补偿需要启用 J2 摄动")
            result["plan"]["compensate_j2"] = request.compensate_j2
            if request.j2 and not request.whole:
                raise ValueError("J2 摄动需要整星执行")
            result["plan"]["elements_mode"] = request.elements_mode
            result["plan"]["j2"] = request.j2
            if request.event:
                if not request.whole:
                    raise ValueError("推力器故障与退化需要整星执行")
                result["plan"]["event"] = request.event.model_dump()
            if request.whole:
                from .whole_transfer import run_whole

                if not request.engine:
                    raise ValueError("整星姿轨联合控制需要推进配置")
                return run_whole(
                    finite_transfer(
                        result,
                        request.engine,
                        preview=True,
                        command_step=request.step_s,
                    ),
                    preview,
                    request.solar_panel_structure_conductance_w_k,
                    request.step_s,
                )
            if request.engine:
                return finite_transfer(result, request.engine, preview=preview)
            return {"plan": result["plan"]} if preview else result
        except ImportError as exc:
            raise HTTPException(503, "本机缺少轨道转移所需的求解组件") from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @router.post("/check")
    def check(request: TransferRequest):
        return calculate(request, True)

    @router.post("", status_code=201)
    def solve(request: TransferRequest):
        result = calculate(request, False)
        archive_id = uuid4().hex
        record = {
            "schema_version": 1,
            "archive_id": archive_id,
            "created_at": datetime.now(timezone.utc).isoformat(),
            **result,
        }
        archive_root.mkdir(parents=True, exist_ok=True)
        temporary_path = None
        try:
            with NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                suffix=".tmp",
                dir=archive_root,
                delete=False,
            ) as stream:
                temporary_path = Path(stream.name)
                json.dump(
                    record,
                    stream,
                    ensure_ascii=False,
                    allow_nan=False,
                    separators=(",", ":"),
                )
            os.replace(temporary_path, archive_root / f"{archive_id}.json")
        finally:
            if temporary_path is not None:
                temporary_path.unlink(missing_ok=True)
        return record

    @router.get("")
    def list_archives():
        paths = sorted(archive_root.glob("*.json"), key=os.path.getmtime, reverse=True)
        records = []
        for path in paths[:30]:
            with path.open(encoding="utf-8") as stream:
                record = json.load(stream)
            summary = {key: record[key] for key in ("archive_id", "created_at", "plan")}
            summary["plan"].pop("planned_positions_m", None)
            records.append(summary)
        return records

    @router.get("/{archive_id}")
    def replay(archive_id: UUID):
        return FileResponse(archive_path(archive_id), media_type="application/json")

    @router.get("/{archive_id}/original")
    def download(archive_id: UUID):
        return FileResponse(
            archive_path(archive_id),
            media_type="application/json",
            filename=f"orbit-transfer-{archive_id.hex}.json",
        )

    return router

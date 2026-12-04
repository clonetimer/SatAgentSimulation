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


class TransferRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, strict=True)

    method: Literal["hohmann", "lambert"]
    initial_altitude_m: float = Field(gt=0, le=100_000_000)
    target_altitude_m: float = Field(gt=0, le=100_000_000)
    flight_time_s: float | None = Field(default=None, ge=1, le=1_209_600)
    target_phase_deg: float = Field(default=0, ge=0, lt=360)


def create_transfer_router(archive_root: Path) -> APIRouter:
    router = APIRouter(prefix="/workbench/orbit-transfers", tags=["orbit transfer"])

    def archive_path(archive_id: UUID) -> Path:
        path = archive_root / f"{archive_id.hex}.json"
        if not path.is_file():
            raise HTTPException(404, "找不到该轨道转移归档")
        return path

    @router.post("", status_code=201)
    def solve(request: TransferRequest):
        try:
            from .transfer import run_transfer

            result = run_transfer(**request.model_dump())
        except ImportError as exc:
            raise HTTPException(503, "本机缺少轨道转移所需的求解组件") from exc
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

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
            with NamedTemporaryFile(mode="w", encoding="utf-8", suffix=".tmp", dir=archive_root, delete=False) as stream:
                temporary_path = Path(stream.name)
                json.dump(record, stream, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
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
            records.append({key: record[key] for key in ("archive_id", "created_at", "plan")})
        return records

    @router.get("/{archive_id}")
    def replay(archive_id: UUID):
        return FileResponse(archive_path(archive_id), media_type="application/json")

    @router.get("/{archive_id}/original")
    def download(archive_id: UUID):
        return FileResponse(archive_path(archive_id), media_type="application/json", filename=f"orbit-transfer-{archive_id.hex}.json")

    return router

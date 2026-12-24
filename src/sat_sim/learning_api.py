"""Opt-in V5 experiment worker. Never import a second Basilisk in the main process."""

import json
import os
import subprocess
import threading
import uuid
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field


class Experiment(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    seed: int = Field(42, ge=0, le=1000000)
    episodes: Literal[4, 12, 30] = 4
    steps: Literal[10, 30, 60] = 10


def learning_router(root: Path):
    router = APIRouter(prefix="/learning-v5")
    lock = threading.Lock()
    python = os.getenv("SAT_SIM_RL_PYTHON")

    @router.get("")
    def latest():
        files = sorted(root.glob("*.json"), key=lambda p: p.stat().st_mtime_ns)
        return {
            "enabled": bool(python and Path(python).is_file()),
            "latest": json.loads(files[-1].read_text(encoding="utf8"))
            if files
            else None,
        }

    @router.post("")
    def run(spec: Experiment):
        if not python or not Path(python).is_file():
            raise HTTPException(503, "请先配置独立的 BSK-RL 环境")
        if not lock.acquire(blocking=False):
            raise HTTPException(409, "已有训练进行中")
        try:
            worker = Path(__file__).with_name("learning_v5.py")
            proc = subprocess.run(
                [
                    python,
                    "-I",
                    str(worker),
                    str(spec.seed),
                    str(spec.episodes),
                    str(spec.steps),
                ],
                capture_output=True,
                timeout=300,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if proc.returncode:
                raise HTTPException(500, "训练失败，请检查 BSK-RL 依赖与星历缓存")
            result = json.loads(proc.stdout.splitlines()[-1])
            result["id"] = uuid.uuid4().hex
            root.mkdir(parents=True, exist_ok=True)
            path = root / (result["id"] + ".json")
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(result, allow_nan=False), encoding="utf8")
            tmp.replace(path)
            return result
        except subprocess.TimeoutExpired:
            raise HTTPException(504, "训练超时，请减少训练轮数")
        finally:
            lock.release()

    return router

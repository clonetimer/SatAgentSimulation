"""Opt-in V5 experiment worker. Never import a second Basilisk in the main process."""

import json
import os
import re
import subprocess
import tempfile
import threading
import uuid
from pathlib import Path
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field, model_validator


class Evaluation(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    seed: int = Field(ge=0, le=1000000)


class Reassessment(Evaluation):
    # Optional explicit P4 sample list, in replay order, including the anchor.
    samples: list[Annotated[int, Field(ge=0, le=1000000)]] | None = Field(
        default=None, min_length=1, max_length=10
    )

    @model_validator(mode="after")
    def distinct_samples(self):
        if self.samples and (
            self.samples[0] != self.seed or len(set(self.samples)) != len(self.samples)
        ):
            raise ValueError("首个样本应为复评种子，且样本不能重复")
        return self


class Experiment(Evaluation):
    task: Literal["pointing", "survey", "targets", "joint", "ppo", "dynamic"] = (
        "pointing"
    )
    seed: int = Field(42, ge=0, le=1000000)
    episodes: Literal[4, 12, 30, 300, 1000] = 4
    steps: Literal[10, 30, 60] = 10

    @model_validator(mode="after")
    def extended_training(self):
        if self.episodes > 30 and self.task not in ("ppo", "dynamic"):
            raise ValueError("仅 P3 和 P4 支持长训练")
        return self


def learning_router(root: Path):
    router = APIRouter(prefix="/learning-v5")
    lock = threading.Lock()
    python = os.getenv("SAT_SIM_RL_PYTHON")

    progress_path = None

    @router.get("/progress")
    def progress():
        path = progress_path
        try:
            completed = int(path.read_text("ascii")) if path else None
        except (OSError, ValueError):
            completed = None
        return dict(busy=lock.locked(), completed=completed)

    def archives():
        return sorted(
            (p for p in root.glob("*.json") if re.fullmatch(r"[0-9a-f]{32}", p.stem)),
            key=lambda p: p.stat().st_mtime_ns,
            reverse=True,
        )

    @router.get("/archives")
    def history():
        items = []
        for path in archives():
            data = json.loads(path.read_text(encoding="utf8"))
            items.append(
                dict(
                    id=path.stem,
                    task=data.get("task", "pointing"),
                    seed=data["seed"],
                    training_seed=data.get("training_seed", data["seed"]),
                    frozen=bool(data.get("policy_source")),
                    reserved="reserved" in data,
                    sample_count=1 + len(data.get("holdouts", [])),
                    episodes=len(data["training"]),
                    steps=data["steps"],
                    created_ms=path.stat().st_mtime_ns // 1_000_000,
                )
            )
        return items

    @router.get("/archives/{archive_id}")
    def replay(archive_id: str):
        if not re.fullmatch(r"[0-9a-f]{32}", archive_id):
            raise HTTPException(404, "找不到该评估")
        path = root / (archive_id + ".json")
        if not path.is_file():
            raise HTTPException(404, "找不到该评估")
        return json.loads(path.read_text(encoding="utf8"))

    @router.get("")
    def latest():
        files = archives()
        return {
            "enabled": bool(python and Path(python).is_file()),
            "latest": json.loads(files[0].read_text(encoding="utf8"))
            if files
            else None,
        }

    @router.post("/archives/{archive_id}/evaluate")
    def evaluate(archive_id: str, request: Reassessment):
        source = replay(archive_id)
        if not source.get("policy"):
            raise HTTPException(422, "该归档没有保存策略")
        spec = Experiment(
            task=source.get("task", "pointing"),
            seed=request.seed,
            episodes=len(source["training"]),
            steps=source["steps"],
        )
        origin = source.get("training_seed", source["seed"])
        if request.samples and spec.task != "dynamic":
            raise HTTPException(422, "仅 P4 支持指定复评样本")
        samples = request.samples or [spec.seed, *range(spec.seed + 31, spec.seed + 40)]
        if any(origin < n <= origin + spec.episodes for n in samples):
            raise HTTPException(422, "复评样本与原训练种子重叠，请更换评估种子")
        if spec.task == "dynamic":
            initial = {origin, *range(origin + 1001, origin + 1010)}
            if initial.intersection(samples):
                raise HTTPException(422, "请为 P4 独立复评选择与初评不同的种子")
        return execute(spec, source, request.samples)

    @router.post("")
    def run(spec: Experiment):
        return execute(spec)

    def save(result):
        result["id"] = uuid.uuid4().hex
        root.mkdir(parents=True, exist_ok=True)
        path = root / (result["id"] + ".json")
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(result, allow_nan=False), encoding="utf8")
        tmp.replace(path)

    def matched_p3(spec: Experiment):
        for path in archives():
            data = json.loads(path.read_text(encoding="utf8"))
            if (
                data.get("task") == "ppo"
                and not data.get("policy_source")
                and data["seed"] == spec.seed
                and data["steps"] == spec.steps
                and len(data["training"]) == spec.episodes
                and data.get("policy", {}).get("ppo")
            ):
                return dict(
                    id=path.stem,
                    seed=spec.seed,
                    episodes=spec.episodes,
                    policy=data["policy"],
                )
        return None

    def execute(
        spec: Experiment, source: dict | None = None, samples: list[int] | None = None
    ):
        nonlocal progress_path
        if not python or not Path(python).is_file():
            raise HTTPException(503, "请先配置独立的 BSK-RL 环境")
        if not lock.acquire(blocking=False):
            raise HTTPException(409, "已有训练进行中")
        try:
            worker = Path(__file__).with_name("learning_v5.py")
            env = os.environ.copy()
            # The packaged worker has its own SPICE kernels. Keep this cache
            # override local to the child so V2–V4 retain their native runtime.
            runtime = Path(python).resolve().parent
            if (runtime / "SUPPORT-DATA.json").is_file():
                env["BSK_SUPPORT_DATA_CACHE"] = str(runtime)
                env["OPENBLAS_NUM_THREADS"] = "1"
                env["OMP_NUM_THREADS"] = "1"
            if spec.episodes > 30 and source is None:
                progress_path = Path(tempfile.gettempdir()) / (
                    "v5-" + uuid.uuid4().hex + ".progress"
                )
                env.update(
                    SAT_SIM_PPO_PROGRESS=str(progress_path),
                    OPENBLAS_NUM_THREADS="1",
                    OMP_NUM_THREADS="1",
                )
            reference = (
                matched_p3(spec) if spec.task == "dynamic" and not source else None
            )
            payload = source["policy"] if source else reference
            proc = subprocess.run(
                [
                    python,
                    "-I",
                    str(worker),
                    str(spec.seed),
                    str(spec.episodes if source is None else 0),
                    str(spec.steps),
                    spec.task,
                    *(["paired"] if reference else []),
                    *map(str, samples or []),
                ],
                input=json.dumps(payload).encode() if payload else None,
                capture_output=True,
                env=env,
                timeout=7200
                if progress_path
                else 600
                if spec.task in ("ppo", "dynamic")
                else 300,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if proc.returncode:
                if (
                    spec.task in ("ppo", "dynamic")
                    and b"ModuleNotFoundError" in proc.stderr
                ):
                    raise HTTPException(
                        503, "请在 V5 独立环境安装 sb3-contrib 和 PyTorch"
                    )
                raise HTTPException(500, "训练失败，请检查 BSK-RL 依赖与星历缓存")
            result = json.loads(proc.stdout.splitlines()[-1])
            if (
                samples
                and [p["seed"] for p in [result, *result["holdouts"]]] != samples
            ):
                raise HTTPException(500, "复评工况不一致，结果未归档")
            if source:
                if result["policy"] != source["policy"] or result["training"]:
                    raise HTTPException(500, "复评策略发生变化，结果未归档")
                result.update(
                    policy_source=source.get("policy_source", source["id"]),
                    training_seed=source.get("training_seed", source["seed"]),
                    training=source["training"],
                )
            else:
                result["training_seed"] = spec.seed
            if partial := result.pop("checkpoint", None):
                partial["training_seed"] = spec.seed
                save(partial)
                result["checkpoint_id"] = partial["id"]
            save(result)
            return result
        except subprocess.TimeoutExpired:
            raise HTTPException(504, "训练超时，请减少训练轮数")
        finally:
            path, progress_path = progress_path, None
            lock.release()
            if path:
                path.unlink(missing_ok=True)

    return router

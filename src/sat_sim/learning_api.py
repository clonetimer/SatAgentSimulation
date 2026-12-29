"""Opt-in V5 experiment worker. Never import a second Basilisk in the main process."""

import json
import logging
import os
import re
import subprocess
import tempfile
import threading
import uuid
from contextlib import suppress
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, ConfigDict, Field, model_validator

from . import learning_autonomy_api as autonomy
from . import learning_momentum_api as momentum
from .learning_attitude_robust_core import BRANCHES, DEFAULTS, FORMAT, TASK

ATTITUDE_TASKS = ("attitude", TASK)


class Evaluation(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    seed: int = Field(ge=0, le=1000000)
    wheel_profile: Literal["normal", "preloaded"] = "normal"


class Reassessment(Evaluation):
    comparison: Literal["p4", "v4_dispatch", "centralized"] | None = None
    pressure: Literal["normal", "light", "medium", "heavy"] = "normal"
    with_solver: bool = False
    with_delivery: bool = False
    # Explicit attitude/P4/P5 sample list, in replay order, including the anchor.
    samples: list[Annotated[int, Field(ge=0, le=1000000)]] | None = Field(
        default=None, min_length=1, max_length=10
    )

    @model_validator(mode="after")
    def distinct_samples(self):
        if self.pressure != "normal" and self.comparison not in (
            "v4_dispatch",
            "centralized",
        ):
            raise ValueError("资源分级仅用于 P5 同星数复评")
        if self.samples and (
            self.samples[0] != self.seed or len(set(self.samples)) != len(self.samples)
        ):
            raise ValueError("首个样本应为复评种子，且样本不能重复")
        return self


class AttitudeTarget(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
    roll_deg: float = Field(60.0, ge=-180, le=180)
    pitch_deg: float = Field(10.0, ge=-90, le=90)
    yaw_deg: float = Field(-15.0, ge=-180, le=180)

    def angles(self):
        return [self.roll_deg, self.pitch_deg, self.yaw_deg]


class AttitudeUncertainty(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
    attitude_sigma_deg: float = Field(DEFAULTS["attitude_sigma_deg"], ge=0, le=0.5)
    gyro_sigma_dps: float = Field(DEFAULTS["gyro_sigma_dps"], ge=0, le=0.1)
    disturbance_mnm: float = Field(DEFAULTS["disturbance_mnm"], ge=0, le=10)


class MomentumRepeat(momentum.Repeat):
    # A new reference trajectory is opt-in. Training targets and the
    # frozen actor remain attached to the original checkpoint.
    targets: list[AttitudeTarget] | None = Field(
        default=None, min_length=1, max_length=6
    )

    @model_validator(mode="after")
    def complete_targets(self):
        if self.targets and any(len(t.model_fields_set) != 3 for t in self.targets):
            raise ValueError("新机动目标需要完整的滚转、俯仰和偏航角")
        return self


class MomentumTraining(momentum.Trial):
    joint_allocation: bool = False
    autonomous_switching: bool = False
    handover_cost: float | None = Field(default=None, gt=0, le=10)
    dynamic_cost: bool = False
    targets: list[AttitudeTarget] = Field(min_length=1, max_length=6)
    episodes: Literal[4, 12, 30, 60, 120, 300] = 30
    uncertainty: AttitudeUncertainty = Field(default_factory=AttitudeUncertainty)

    @model_validator(mode="after")
    def check_sequence_duration(self):
        if self.dynamic_cost and self.handover_cost is None:
            raise ValueError("动态切换代价需要指定基础扣分")
        if self.handover_cost is not None and not self.autonomous_switching:
            raise ValueError("切换代价仅适用于 RL-A 主用机构选择")
        # Keep the original longest training trajectory (6 × 300 s).
        if self.steps * 4 * len(self.targets) > 1800:
            raise ValueError("单轮训练最多 1800 秒，请缩短每段时长或减少目标")
        return self


class Experiment(Evaluation):
    task: Literal[
        "attitude",
        "robust_attitude",
        "pointing",
        "survey",
        "targets",
        "joint",
        "ppo",
        "dynamic",
        "cooperative",
        "distributed",
    ] = "pointing"
    seed: int = Field(42, ge=0, le=1000000)
    episodes: Literal[4, 12, 30, 120, 300, 1000] = 4
    steps: Literal[10, 30, 45, 60] = 10
    target: AttitudeTarget | None = None
    uncertainty: AttitudeUncertainty | None = None
    p4_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")
    resource_course: bool = False
    feedback_course: bool = False
    fleet_size: Literal[2, 3, 4] | None = None

    @model_validator(mode="after")
    def extended_training(self):
        if (
            self.resource_course or self.feedback_course
        ) and self.task != "cooperative":
            raise ValueError("资源受限课程仅用于双星协同训练")
        if self.resource_course and self.feedback_course:
            raise ValueError("请选择一种双星训练课程")
        if self.fleet_size is not None and self.task != "distributed":
            raise ValueError("只有 P5.2 支持选择卫星数量")
        if self.p4_id and self.task not in ("cooperative", "distributed"):
            raise ValueError("仅 P5 支持指定 P4 对照")
        if self.task == TASK:
            self.uncertainty = self.uncertainty or AttitudeUncertainty()
        elif self.uncertainty is not None or self.wheel_profile != "normal":
            raise ValueError("噪声、外扰和飞轮预载仅适用于鲁棒姿控")
        if self.task in ATTITUDE_TASKS:
            if "steps" not in self.model_fields_set:
                self.steps = 45
            if self.steps == 10 or self.episodes > 300:
                raise ValueError("姿控单轮支持 120、180 或 240 秒，最多训练 300 轮")
            self.target = self.target or AttitudeTarget()
            return self
        if self.target is not None or self.steps == 45 or self.episodes == 120:
            raise ValueError("目标姿态、45 步时长和 120 轮训练仅限姿控任务")
        if (
            self.episodes > 30
            and self.task not in ("ppo", "dynamic")
            and not (
                (self.feedback_course or self.task == "distributed")
                and self.episodes == 300
            )
        ):
            raise ValueError(
                "仅 P3、P4、双星容量反馈课程和多星分布式训练支持长训练，P5 最多 300 轮"
            )
        return self


def learning_router(root: Path):
    router = APIRouter(prefix="/learning-v5")
    lock = threading.Lock()
    python = os.getenv("SAT_SIM_RL_PYTHON")

    progress_path = None
    active = 0
    exclusive = False

    @router.get("/progress")
    def progress():
        path = progress_path
        try:
            completed = int(path.read_text("ascii")) if path else None
        except (OSError, ValueError):
            completed = None
        return dict(busy=bool(active), completed=completed)

    def archives():
        return sorted(
            (p for p in root.glob("*.json") if re.fullmatch(r"[0-9a-f]{32}", p.stem)),
            key=lambda p: p.stat().st_mtime_ns,
            reverse=True,
        )

    # Cache only the listing metadata. Replay always reads the original frames.
    @lru_cache(maxsize=512)
    def archive_info(path, modified_ns, size):
        data = json.loads(path.read_text(encoding="utf8"))
        return dict(
            id=path.stem,
            task=data.get("task", "pointing"),
            seed=data["seed"],
            training_seed=data.get("training_seed", data["seed"]),
            frozen=bool(data.get("policy_source")),
            wheel_profile=data.get("wheel_profile", "normal"),
            reserved="reserved" in data,
            comparison=data.get("comparison"),
            course=(data.get("policy") or {}).get("format")
            in ("v5-cooperative-2", "v5-cooperative-3"),
            feedback=(data.get("policy") or {}).get("format") == "v5-cooperative-3",
            fleet_size=data.get("fleet_size"),
            solver=(data.get("benchmark") or {}).get("format"),
            delivery=(data.get("delivery") or {}).get("format"),
            benchmark_id=data.get("benchmark_id"),
            pressure=data.get("pressure", "normal"),
            sample_count=len(data["cases"])
            if data.get("task") in ("momentum", "autonomy")
            else 1 + len(data.get("holdouts", [])),
            **(
                dict(
                    cycles=data["mission"]["cycles"],
                    new_targets=data.get("target_source") == "custom",
                    targets_deg=data["mission"].get("targets_deg", []),
                    duration_s=data["mission"]["duration_s"],
                    governed=data["mission"]["governed"],
                    brake_wheels=bool(data["mission"].get("wheel_brake")),
                    include_cmg=bool(data.get("cmg")),
                    steering_reserve=bool((data.get("cmg") or {}).get("steering")),
                    cruise_steering=bool((data.get("cmg") or {}).get("cruise")),
                    cruise_mode=((data.get("cmg") or {}).get("cruise") or {}).get(
                        "mode"
                    ),
                    adaptive_slew=(data.get("cmg") or {}).get("rate_law")
                    == "adaptive-v1",
                    joint_allocation=bool(data["settings"].get("joint_allocation")),
                    handover_cost=data["settings"].get("handover_cost"),
                    dynamic_cost=bool(data["settings"].get("dynamic_cost")),
                    autonomous_switching=bool(
                        data["settings"].get("autonomous_switching")
                    ),
                )
                if data.get("task") == "momentum"
                else dict(
                    stage=data["stage"],
                    policy_source=data["policy_source"],
                    scenario=data["settings"],
                    curriculum=data["policy"].get("curriculum"),
                    hierarchy=bool(data.get("hierarchy")),
                    arbitration=data.get("hierarchy", {}).get("version"),
                    joint=bool(data.get("joint")),
                    joint_source=data.get("joint", {}).get("source"),
                    joint_seed=data.get("joint", {}).get("training_seed"),
                    joint_episodes=data.get("joint", {}).get("episodes"),
                    energy_source=data.get("energy", {}).get("source"),
                    energy_seed=data.get("energy", {}).get("training_seed"),
                    energy_episodes=data.get("energy", {}).get("episodes"),
                )
                if data.get("task") == "autonomy"
                else {}
            ),
            episodes=len(data["training"]),
            steps=data["steps"],
            created_ms=modified_ns // 1_000_000,
        )

    # A paired run can exceed 20 MB. Keep the small listing across restarts,
    # but always enumerate the actual files and read the actual replay.
    index_lock = threading.Lock()
    index_path = root / ".v5-list-v1.cache"

    @router.get("/archives")
    def history():
        with index_lock:
            try:
                previous = json.loads(index_path.read_text(encoding="utf8"))
            except (ValueError, OSError):
                previous = {}
            if not isinstance(previous, dict):
                previous = {}
            current = {}
            for path in archives():
                stat = path.stat()
                key = f"{path.stem}:{stat.st_mtime_ns}:{stat.st_size}"
                info = previous.get(key)
                if (
                    not isinstance(info, dict)
                    or info.get("id") != path.stem
                    or (
                        info.get("task") == "autonomy"
                        and not {
                            "scenario",
                            "curriculum",
                            "hierarchy",
                            "arbitration",
                            "joint",
                            "energy_seed",
                        }
                        <= info.keys()
                    )
                    or (
                        info.get("task") == "momentum"
                        and not {
                            "joint_allocation",
                            "targets_deg",
                            "cruise_mode",
                            "autonomous_switching",
                            "handover_cost",
                        }
                        <= info.keys()
                    )
                ):
                    info = archive_info(path, stat.st_mtime_ns, stat.st_size)
                current[key] = info
            if current != previous:
                tmp = index_path.with_suffix(f".{uuid.uuid4().hex}.tmp")
                try:
                    tmp.write_text(json.dumps(current), encoding="utf8")
                    tmp.replace(index_path)
                except OSError:
                    # A read-only archive library remains usable without a cache.
                    with suppress(OSError):
                        tmp.unlink(missing_ok=True)
            return list(current.values())

    def archive_path(archive_id: str) -> Path:
        if not re.fullmatch(r"[0-9a-f]{32}", archive_id):
            raise HTTPException(404, "找不到该评估")
        path = root / (archive_id + ".json")
        if not path.is_file():
            raise HTTPException(404, "找不到该评估")
        return path

    def replay(archive_id: str):
        return json.loads(archive_path(archive_id).read_text(encoding="utf8"))

    @router.get("/archives/{archive_id}")
    def download(archive_id: str):
        # Atomically published JSON is already the complete response. In
        # particular, avoid traversing four branches of per-second records.
        return FileResponse(archive_path(archive_id), media_type="application/json")

    @router.get("")
    def latest(include_latest: bool = True):
        files = archives() if include_latest else []
        return JSONResponse(
            {
                "enabled": bool(python and Path(python).is_file()),
                "latest": json.loads(files[0].read_text(encoding="utf8"))
                if files
                else None,
            }
        )

    @router.get("/momentum/window")
    def momentum_window(
        seed: Annotated[int, Query(ge=0, le=1_000_000)],
        profile: Literal["normal", "preloaded"],
        roll: Annotated[float, Query(ge=-180, le=180)],
        pitch: Annotated[float, Query(ge=-90, le=90)],
        yaw: Annotated[float, Query(ge=-180, le=180)],
        disturbance: Annotated[float, Query(ge=0, le=10)],
    ):
        return momentum.cfg.first_window(seed, profile, [roll, pitch, yaw], disturbance)

    @router.post("/autonomy")
    def train_autonomy(spec: autonomy.Train):
        return execute(spec)

    @router.post("/archives/{archive_id}/autonomy")
    def evaluate_autonomy(archive_id: str, request: autonomy.Repeat):
        return execute(request, replay(archive_id))

    @router.get("/archives/{archive_id}/autonomy.zip")
    def download_autonomy(archive_id: str):
        return autonomy.response(archive_path(archive_id))

    @router.get("/archives/{archive_id}/autonomy/{seed}/ppo/contrast")
    def autonomy_contrast(archive_id: str, seed: int):
        return autonomy.contrast(archive_path(archive_id), seed)

    @router.get("/archives/{archive_id}/autonomy/{seed}/{branch}")
    def autonomy_trace(archive_id: str, seed: int, branch: str):
        return autonomy.response(archive_path(archive_id), seed, branch)

    @router.post("/momentum")
    def train_momentum(spec: MomentumTraining):
        return execute(spec)

    @router.post("/archives/{archive_id}/momentum")
    def evaluate_momentum(archive_id: str, request: MomentumRepeat):
        source = replay(archive_id)
        momentum.inputs(request, source)
        return execute(request, source)

    @router.get("/archives/{archive_id}/momentum.zip")
    def download_momentum(archive_id: str):
        return momentum.response(archive_path(archive_id))

    @router.get("/archives/{archive_id}/momentum/{seed}/{branch}")
    def momentum_trace(archive_id: str, seed: int, branch: str):
        return momentum.response(archive_path(archive_id), seed, branch)

    @router.post("/archives/{archive_id}/evaluate")
    def evaluate(archive_id: str, request: Reassessment):
        source = replay(archive_id)
        if source.get("task") == "autonomy":
            raise HTTPException(422, "请使用自主控制复评入口")
        if source.get("task") == "momentum":
            raise HTTPException(422, "请使用连续机动复评入口")
        if not source.get("policy"):
            raise HTTPException(422, "该归档没有保存策略")
        if request.wheel_profile != "normal" and source.get("task") != TASK:
            raise HTTPException(422, "飞轮预载仅适用于鲁棒姿控")
        spec = Experiment(
            wheel_profile=request.wheel_profile,
            task=source.get("task", "pointing"),
            seed=request.seed,
            episodes=len(source["training"]),
            feedback_course=source["policy"].get("format") == "v5-cooperative-3",
            fleet_size=source.get("fleet_size"),
            steps=source["steps"],
        )
        origin = source.get("training_seed", source["seed"])
        if spec.task == "distributed":
            if request.comparison not in (None, "centralized"):
                raise HTTPException(422, "P5.2 仅支持同星数集中式对照")
        elif request.with_solver or request.with_delivery:
            raise HTTPException(422, "优化基准仅支持 P5.2 多星独立复评")
        elif request.comparison == "centralized":
            raise HTTPException(422, "集中式对照仅适用于 P5.2")
        elif request.comparison and spec.task != "cooperative":
            raise HTTPException(422, "仅 P5 双星策略支持选择单星或双星对照")
        if request.samples and spec.task not in (
            "attitude",
            "robust_attitude",
            "dynamic",
            "cooperative",
            "distributed",
        ):
            raise HTTPException(422, "仅姿控、P4 和 P5 支持指定复评样本")
        samples = request.samples or [spec.seed, *range(spec.seed + 31, spec.seed + 40)]
        rounds = spec.episodes
        if spec.task in ("cooperative", "distributed"):
            rounds = max(rounds, source["policy"]["p4"]["episodes"])
        if any(origin < n <= origin + rounds for n in samples):
            raise HTTPException(422, "复评样本与原训练种子重叠，请更换评估种子")
        if spec.task == TASK and set(samples).intersection(range(43, 55)):
            raise HTTPException(422, "复评样本与传统姿控整定样本重叠，请更换种子")
        if spec.task in (*ATTITUDE_TASKS, "dynamic", "cooperative", "distributed"):
            initial = {origin, *range(origin + 1001, origin + 1010)}
            if initial.intersection(samples):
                raise HTTPException(422, "请为独立复评选择与初评不同的种子")
        comparison = "centralized" if spec.task == "distributed" else request.comparison
        return execute(
            spec,
            source,
            request.samples,
            comparison,
            request.pressure,
            with_solver=request.with_solver or request.with_delivery,
            with_delivery=request.with_delivery,
        )

    @router.post("")
    def run(spec: Experiment):
        return execute(spec)

    def save(result):
        result["id"] = uuid.uuid4().hex
        root.mkdir(parents=True, exist_ok=True)
        path = root / (result["id"] + ".json")
        tmp = path.with_suffix(".tmp")
        tmp.write_text(
            json.dumps(result, allow_nan=False, separators=(",", ":")), encoding="utf8"
        )
        tmp.replace(path)

    def matched_selector(spec: MomentumTraining, *, fixed=False):
        settings = momentum.inputs(spec, None)["settings"]
        settings.pop("dynamic_cost", None)
        if not fixed:
            settings.pop("handover_cost")
        expected = momentum.policy_format(settings)
        for item in history():
            if (
                not item.get("autonomous_switching")
                or item.get("dynamic_cost")
                or item.get("handover_cost") != settings.get("handover_cost")
                or item["frozen"]
                or item["seed"] != spec.seed
                or item["steps"] != spec.steps
                or item["episodes"] != spec.episodes
            ):
                continue
            prior = replay(item["id"])
            if (
                prior["settings"] == settings
                and prior["policy"]["format"] == expected
                and prior["mission"].get("integrator") == momentum.cfg.INTEGRATOR
                and prior["mission"].get("motor_work") == momentum.cfg.MOTOR_WORK
                and prior["mission"].get("switching") == momentum.cfg.SWITCHING
            ):
                keys = ["id", "policy", "training"]
                if fixed:
                    if prior["mission"].get(
                        "handover_cost"
                    ) != momentum.cfg.cost_contract(spec.handover_cost):
                        continue
                    keys.append("training_handovers")
                return {k: prior[k] for k in keys}
        return None

    def matched_attitude(spec: Experiment):
        for item in history():
            if (
                item["task"] != "attitude"
                or item["frozen"]
                or item["seed"] != spec.seed
                or item["steps"] != spec.steps
                or item["episodes"] != spec.episodes
            ):
                continue
            prior = replay(item["id"])
            if (
                prior["mission"]["target_deg"] == spec.target.angles()
                and prior["policy"]["format"] == "v5-attitude-1"
            ):
                return dict(id=prior["id"], policy=prior["policy"])
        return None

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

    def matched_benchmark(source, spec, pressure, samples):
        """Reuse prior paired controls only if the model lineage and cases match."""
        numbers = samples or [spec.seed, *range(spec.seed + 31, spec.seed + 40)]
        use_course = source["policy"]["format"] == "v5-cooperative-3"
        for meta in history():
            if (
                meta["task"] != "cooperative"
                or meta["comparison"] != "v4_dispatch"
                or meta["feedback"]
                or meta["course"] != use_course
                or meta["pressure"] != pressure
                or meta["seed"] != spec.seed
                or meta["steps"] != spec.steps
                or meta["training_seed"] != source["training_seed"]
                or meta["sample_count"] != len(numbers)
            ):
                continue
            old = replay(meta["id"])
            if (
                old["policy"].get("format")
                != ("v5-cooperative-2" if use_course else "v5-cooperative-1")
                or old["policy"]["p4"] != source["policy"]["p4"]
                or old["policy"]["phase_deg"] != source["policy"]["phase_deg"]
            ):
                continue
            cases = [old, *old["holdouts"]]
            if [p["seed"] for p in cases] == numbers:
                return old["id"], [
                    {k: p[k] for k in ("seed", "case", "baseline", "learned")}
                    for p in cases
                ]
        return None, None

    def matched_central(spec, reference):
        """Reuse weights only. Both evaluation trajectories run in new native worlds."""
        if (spec.fleet_size or 2) != 2 or not reference:
            return None
        for meta in history():
            if (
                meta["task"] != "cooperative"
                or not meta["feedback"]
                or meta["frozen"]
                or meta["training_seed"] != spec.seed
                or meta["steps"] != spec.steps
                or meta["episodes"] != spec.episodes
            ):
                continue
            old = replay(meta["id"])
            policy = old["policy"]
            if (
                policy["format"] == "v5-cooperative-3"
                and policy["p4"] == reference
                and policy["phase_deg"] == {"A": 0, "B": -4}
                and old["mission"]["receivers"] == 1
                and [e["seed"] for e in policy["curriculum"]]
                == list(range(spec.seed + 1, spec.seed + 1 + spec.episodes))
                and [e["score"] for e in policy["curriculum"]] == old["training"]
            ):
                return dict(
                    source=meta["id"], weights=policy["weights"], scores=old["training"]
                )
        return None

    def matched_solver(spec, pressure, samples, version):
        """Only deterministic, policy-independent runs can be reused.

        The worker also compares every initial frame, station plan, task,
        orbit, power budget and opportunity against a fresh native reset.
        """
        numbers = samples or [spec.seed, *range(spec.seed + 31, spec.seed + 40)]
        for meta in history():
            if (
                meta.get("solver") != "v5-schedule-1"
                or meta["task"] != "distributed"
                or not meta["frozen"]
                or meta["fleet_size"] != spec.fleet_size
                or meta["pressure"] != pressure
                or meta["steps"] != spec.steps
                or meta["seed"] != spec.seed
                or meta["sample_count"] != len(numbers)
            ):
                continue
            old = replay(meta["id"])
            cases = [old, *old["holdouts"]]
            if old["version"] != version or [p["seed"] for p in cases] != numbers:
                continue
            return meta["id"], [
                {
                    **{
                        k: p[k]
                        for k in ("case", "traditional", "planner", "volume")
                        if k in p
                    },
                    **{k: p["benchmark"][k] for k in ("format", "access", "bound")},
                }
                for p in cases
            ]
        return None, None

    def execute(
        spec: Experiment | MomentumTraining | momentum.Repeat | autonomy.Repeat,
        source: dict | None = None,
        samples: list[int] | None = None,
        comparison: str | None = None,
        pressure: str = "normal",
        *,
        with_solver: bool = False,
        with_delivery: bool = False,
    ):
        nonlocal progress_path, active, exclusive
        if not python or not Path(python).is_file():
            raise HTTPException(503, "请先配置独立的 BSK-RL 环境")
        # Only frozen paired course evaluations can share the service. Each
        # subprocess has its own simulator and atomically saves a new UUID.
        distributed = spec.task == "distributed"
        paired = bool(source and distributed)
        benchmarked = bool(
            source
            and comparison == "v4_dispatch"
            and source["policy"].get("format")
            in ("v5-cooperative-2", "v5-cooperative-3")
        )
        paired = paired or benchmarked
        with lock:
            if active and (exclusive or not paired or active >= 2):
                raise HTTPException(409, "已有训练或复评进行中")
            active += 1
            exclusive = not paired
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
            if (
                spec.task in ("momentum", "autonomy")
                or spec.episodes > 30
                or spec.task in (*ATTITUDE_TASKS, "cooperative")
                or distributed
            ) and (source is None or spec.task in ("momentum", "autonomy")):
                progress_path = Path(tempfile.gettempdir()) / (
                    "v5-" + uuid.uuid4().hex + ".progress"
                )
                env.update(
                    SAT_SIM_PPO_PROGRESS=str(progress_path),
                    OPENBLAS_NUM_THREADS="1",
                    OMP_NUM_THREADS="1",
                )
            if spec.task == "autonomy":
                return JSONResponse(autonomy.run(root, python, env, spec, source))
            if spec.task == "momentum":
                if not source and spec.handover_cost is not None:
                    return JSONResponse(
                        momentum.run(
                            root,
                            python,
                            env,
                            spec,
                            source,
                            reference=matched_selector(spec),
                            fixed_reference=matched_selector(spec, fixed=True)
                            if spec.dynamic_cost
                            else None,
                        )
                    )
                return JSONResponse(momentum.run(root, python, env, spec, source))
            reference = (
                matched_p3(spec) if spec.task == "dynamic" and not source else None
            )
            if spec.p4_id:
                prior = replay(spec.p4_id)
                if (
                    prior.get("task") != "dynamic"
                    or prior.get("policy_source")
                    or prior["seed"] != spec.seed
                    or prior["steps"] != spec.steps
                    or not prior.get("policy", {}).get("ppo")
                ):
                    raise HTTPException(422, "请选择相同起始种子和时长的 P4 训练归档")
                reference = dict(
                    id=spec.p4_id,
                    seed=spec.seed,
                    episodes=len(prior["training"]),
                    ppo=prior["policy"]["ppo"],
                )
            payload = source["policy"] if source else reference
            if spec.task == TASK:
                payload = dict(profile=spec.wheel_profile)
                if source:
                    payload["frozen"] = source["policy"]
                else:
                    payload.update(
                        config=spec.uncertainty.model_dump(),
                        nominal=matched_attitude(spec),
                    )
            solver_source = None
            if with_solver:
                solver_source, records = matched_solver(
                    spec, pressure, samples, source["version"]
                )
                payload = dict(policy=payload, references=records)
            benchmark_id = None
            if distributed and not source:
                if control := matched_central(spec, reference):
                    payload = dict(p4=reference, central=control)
            if benchmarked:
                benchmark_id, benchmarks = matched_benchmark(
                    source, spec, pressure, samples
                )
                if benchmark_id:
                    payload = dict(policy=payload, benchmarks=benchmarks)
            proc = subprocess.run(
                [
                    python,
                    "-I",
                    str(worker),
                    str(spec.seed),
                    str(spec.episodes if source is None else 0),
                    str(spec.steps),
                    spec.task,
                    *(
                        map(str, spec.target.angles())
                        if spec.target and not source
                        else []
                    ),
                    *(
                        ["--fleet-size", str(spec.fleet_size or 2)]
                        if distributed
                        else []
                    ),
                    *(["--resource-course"] if spec.resource_course else []),
                    *(["--feedback-course"] if spec.feedback_course else []),
                    *(["--benchmarks"] if benchmark_id else []),
                    *(["paired"] if reference else []),
                    *(["--v4-dispatch"] if comparison == "v4_dispatch" else []),
                    *(["--pressure", pressure] if pressure != "normal" else []),
                    *(["--solver"] if with_solver else []),
                    *(["--delivery"] if with_delivery else []),
                    *map(str, samples or []),
                ],
                input=json.dumps(payload).encode() if payload else None,
                capture_output=True,
                env=env,
                timeout=21600
                if progress_path and distributed
                else 7200
                if progress_path
                else 1800
                if distributed
                else 600
                if spec.task in ("ppo", "dynamic", "cooperative")
                else 300,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if proc.returncode:
                logging.getLogger(__name__).error(
                    "V5 worker stopped (%s) %s",
                    proc.returncode,
                    proc.stderr[-2048:].decode("utf-8", errors="replace"),
                )
                if spec.task in ATTITUDE_TASKS:
                    if b"ModuleNotFoundError" in proc.stderr:
                        raise HTTPException(
                            503,
                            "姿控训练需要独立环境中的 BSK-RL、Stable-Baselines3 和 PyTorch",
                        )
                    raise HTTPException(
                        500, "姿控试验未完成，未写入归档。请核对 V5 仿真日志"
                    )
                if with_solver:
                    if b"scipy" in proc.stderr and (
                        b"ImportError" in proc.stderr
                        or b"ModuleNotFoundError" in proc.stderr
                    ):
                        raise HTTPException(
                            503,
                            "请在 V5 独立环境安装支持整数规划的 SciPy（1.9 或更高版本）",
                        )
                    if b"Uncertified V5 relaxation" in proc.stderr:
                        raise HTTPException(
                            500,
                            "未能验证整数规划上界，本批未归档。请核对求解器日志后重试",
                        )
                    raise HTTPException(
                        500, "优化基准复评失败，本批未归档，原有策略和归档保持不变"
                    )
                if (
                    spec.task in ("ppo", "dynamic", "cooperative", "distributed")
                    and b"ModuleNotFoundError" in proc.stderr
                ):
                    raise HTTPException(
                        503, "请在 V5 独立环境安装 sb3-contrib 和 PyTorch"
                    )
                raise HTTPException(500, "训练失败，请检查 BSK-RL 依赖与星历缓存")
            result = json.loads(proc.stdout.splitlines()[-1])
            if spec.task in ATTITUDE_TASKS:
                expected = samples or (
                    [spec.seed, *range(spec.seed + 31, spec.seed + 40)]
                    if source
                    else [spec.seed, *range(spec.seed + 1001, spec.seed + 1010)]
                )
                runs = [result, *result["holdouts"]]
                names = BRANCHES if spec.task == TASK else ("baseline", "learned")
                if spec.task == TASK:
                    uncertainty = (
                        source["mission"]["uncertainty"]
                        if source
                        else spec.uncertainty.model_dump()
                    )
                    if (
                        result["wheel_profile"] != spec.wheel_profile
                        or result["mission"]["uncertainty"] != uncertainty
                        or (
                            payload.get("nominal")
                            and result["policy"]["reference"] != payload["nominal"]
                        )
                    ):
                        raise HTTPException(500, "鲁棒工况或对照策略不一致，结果未归档")
                target = (
                    source["mission"]["target_deg"] if source else spec.target.angles()
                )
                if (
                    result.get("task") != spec.task
                    or result["steps"] != spec.steps
                    or result["mission"]["target_deg"] != target
                    or result["policy"]["mission"] != result["mission"]
                    or result["policy"]["format"]
                    != (FORMAT if spec.task == TASK else "v5-attitude-1")
                    or [r["seed"] for r in runs] != expected
                    or len(result["training"]) != (0 if source else spec.episodes)
                    or result["evaluation"]["count"] != len(expected)
                    or any(
                        any(
                            r["baseline"]["frames"][0] != r[name]["frames"][0]
                            or len(r[name]["frames"]) != 1 + 8 * spec.steps
                            or len(r[name]["actions"]) != spec.steps
                            or r[name]["frames"][-1]["seconds"] != 4 * spec.steps
                            for name in names
                        )
                        for r in runs
                    )
                ):
                    raise HTTPException(500, "姿控初态、任务或原始帧不一致，结果未归档")
            if with_solver:
                scenarios = [result, *result["holdouts"]]
                summary = result["evaluation"].get("optimization", {})
                expected = samples or [
                    spec.seed,
                    *range(spec.seed + 31, spec.seed + 40),
                ]
                if (
                    summary.get("count") != len(scenarios)
                    or [p["seed"] for p in scenarios] != expected
                    or any(
                        not p.get("benchmark")
                        or not p.get("planner")
                        or not p.get("traditional")
                        or not p.get("baseline")
                        or not p.get("learned")
                        for p in scenarios
                    )
                ):
                    raise HTTPException(500, "缺少同工况优化基准，结果未归档")
                if solver_source:
                    result["solver_source"] = solver_source
                if with_delivery:
                    report = result["evaluation"].get("delivery", {})
                    if (
                        report.get("format") != "v5-delivery-2"
                        or report.get("count") != len(expected)
                        or "original" not in summary["scores"]
                        or result["policy"] != source["policy"]
                        or any(
                            not p.get("original")
                            or (p.get("delivery") or {}).get("format")
                            != report["format"]
                            for p in scenarios
                        )
                    ):
                        raise HTTPException(500, "冻结权重或交付对照不一致，结果未归档")
            if distributed and (
                result.get("fleet_size") != (spec.fleet_size or 2)
                or result.get("comparison") != "centralized"
            ):
                raise HTTPException(500, "多星对照配置不一致，结果未归档")
            if benchmark_id:
                if "previous" not in result:
                    raise HTTPException(500, "缺少原策略对照，结果未归档")
                result["benchmark_id"] = benchmark_id
            if comparison and result.get("comparison", "p4") != comparison:
                raise HTTPException(500, "对照策略不一致，结果未归档")
            if result.get("pressure", "normal") != pressure:
                raise HTTPException(500, "资源档位不一致，结果未归档")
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
            return JSONResponse(result)
        except subprocess.TimeoutExpired:
            if with_solver:
                raise HTTPException(
                    504, "优化基准复评超时，本批未归档。请减少一次复评的样本数"
                )
            raise HTTPException(504, "训练超时，请减少训练轮数")
        finally:
            with lock:
                path, progress_path = progress_path, None
                active -= 1
                if not active:
                    exclusive = False
            if path:
                path.unlink(missing_ok=True)

    return router

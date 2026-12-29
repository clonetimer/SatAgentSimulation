"""V5 autonomous-control API. Only a stored training run can supply weights."""

import json
import uuid
from typing import Annotated, Literal
from zipfile import BadZipFile, ZipFile

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, model_validator

from . import learning_autonomy as task, learning_autonomy_hierarchy as hierarchy
from . import learning_autonomy_joint as joint, learning_autonomy_energy as reserve
from .learning_momentum_api import run_trace_worker, trace_response

Seed = Annotated[int, Field(ge=0, le=999_999_999)]
Angle = Annotated[float, Field(ge=-180, le=180)]
Target = Annotated[list[Angle], Field(min_length=3, max_length=3)]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


class Outage(Strict):
    wheel: int = Field(ge=1, le=3)
    start_s: int = Field(ge=4, multiple_of=4)
    end_s: int = Field(ge=8, multiple_of=4)


class EnergyScenario(Strict):
    sun_start: Literal["step", "early"] | None = None
    turn_budget: Literal["measured", "recovery", "current"] | None = None
    blocks: int | None = Field(default=None, ge=1, le=2)
    initial_soc: float = Field(ge=0.30, le=0.95)
    eclipse_lead_s: int | None = Field(default=None, ge=0, le=4800)
    first_s: int | None = Field(default=None, ge=640, le=3600)
    spacing_s: int | None = Field(default=None, ge=120, le=480)

    @model_validator(mode="after")
    def windows(self):
        if self.turn_budget is not None and self.blocks != 2:
            raise ValueError("按实测角速率预留回转时间仅适用于两批连续任务")
        if (self.first_s is None) != (self.spacing_s is None):
            raise ValueError("请同时设置首个观测中心时刻和观测间隔")
        if self.first_s is not None and self.first_s + 2 * self.spacing_s > 3954:
            raise ValueError("第三个观测窗口应在首次过站前结束")
        return self


class Scenario(Strict):
    energy: EnergyScenario | None = None
    stage: Literal["A", "B", "C", "D", "E", "F"]
    targets_deg: list[Target] | None = Field(default=None, min_length=1, max_length=4)
    profile: Literal["normal", "preloaded"] | None = None
    window_s: Literal[120, 180, 240, 300, 600] | None = None
    initial_soc: float | None = Field(default=None, ge=0.30, le=0.95)
    fault: Outage | None = None
    delta_km: float | None = Field(default=None, ge=-2.0, le=2.0)

    @model_validator(mode="after")
    def physical(self):
        if self.energy is not None and self.stage != "F":
            raise ValueError("能源受限工况仅适用于 RL-F")
        if self.stage in task.ORBIT:
            if self.delta_km is None or abs(self.delta_km) < 0.5:
                raise ValueError("升降轨幅度应在 0.5 到 2 km 之间")
            if any(
                x is not None
                for x in (
                    self.targets_deg,
                    self.profile,
                    self.window_s,
                    self.initial_soc,
                    self.fault,
                )
            ):
                raise ValueError("轨道场景不接收姿控试验参数")
        else:
            if self.delta_km is not None or not (
                self.targets_deg and self.window_s and self.profile
            ):
                raise ValueError("请设置完整的姿态工况")
            if any(abs(t[1]) > 90 for t in self.targets_deg):
                raise ValueError("俯仰角应在 ±90° 以内")
            if (self.initial_soc is not None) != (self.stage == "C") or (
                self.fault is not None
            ) != (self.stage == "D"):
                raise ValueError("仅 RL-C 设置初始电量，仅 RL-D 设置电机失效区间")
            if (f := self.fault) and not f.start_s < f.end_s < self.window_s:
                raise ValueError("请在首段机动中设置失效和恢复时间，并留出恢复窗口")
        return self


class Evaluation(Strict):
    task: Literal["autonomy"] = "autonomy"
    settings: Scenario
    samples: list[Seed] = Field(min_length=1, max_length=10)

    @model_validator(mode="after")
    def distinct(self):
        if len(self.samples) != len(set(self.samples)):
            raise ValueError("复评种子不能重复")
        return self


class JointTraining(Strict):
    training_seed: Seed
    episodes: Literal[4, 12, 30]

    @model_validator(mode="after")
    def room_for_rollouts(self):
        if self.training_seed + self.episodes > 999_999_999:
            raise ValueError("训练种子与轮数之和超出上限")
        return self


class JointReference(Strict):
    source: str = Field(pattern=r"^[0-9a-f]{32}$")


class Repeat(Evaluation):
    energy: JointTraining | JointReference | None = None
    joint: JointTraining | JointReference | None = None
    experts: (
        dict[
            Literal["A", "B", "C", "D", "E"],
            Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")],
        ]
        | None
    ) = None

    @model_validator(mode="after")
    def complete_team(self):
        if (self.energy is None) != (self.settings.energy is None) or (
            self.energy and not isinstance(self.joint, JointReference)
        ):
            raise ValueError("能源受限训练或复评须选定原协同模型和能源工况")
        if self.joint is not None and not self.experts:
            raise ValueError("协同训练与复评需要完整的分层模型")
        if self.experts is not None and (
            self.settings.stage != "F"
            or set(self.experts) != set(hierarchy.EXPERTS)
            or len(set(self.experts.values())) != len(hierarchy.EXPERTS)
        ):
            raise ValueError(
                "仅 RL-F 分层复评可选模型，请分别指定 RL-A 至 RL-E 的训练归档"
            )
        return self


class Train(Evaluation):
    training_seed: Seed
    episodes: Literal[4, 12, 30]

    @model_validator(mode="after")
    def original_only(self):
        if self.settings.energy is not None:
            raise ValueError("请从 RL-F 分层协同训练归档进入能源受限训练")
        return self


def inputs(spec, source):
    settings = spec.settings.model_dump(exclude_none=True)
    if source is None:
        seed = spec.training_seed
        episodes = spec.episodes
        used = set()
        frozen = None
    else:
        if (
            source.get("task") != "autonomy"
            or source.get("format") != task.FORMAT
            or source.get("stage") != spec.settings.stage
            or source.get("policy_source")
        ):
            raise HTTPException(422, "请选择同一阶段的训练归档")
        try:
            frozen = {
                k: source[k] for k in ("id", "training", "training_settings", "policy")
            }
            seed = source["training_seed"]
            episodes = len(source["training"])
            used = {c["seed"] for c in source["cases"]}
            if (
                frozen["policy"].get("curriculum")
                not in (None, task.curriculum_for(source["stage"]))
                or frozen["policy"]["seed"] != seed
                or frozen["training_settings"] != source["settings"]
            ):
                raise ValueError("Wrong parent")
            for name in ("prior", "ppo"):
                task.actor(frozen["policy"][name], source["stage"])
        except (ValueError, KeyError, TypeError, AttributeError, OverflowError) as exc:
            raise HTTPException(422, "训练模型与当前任务不匹配") from exc
    if used.intersection(spec.samples) or any(
        seed <= n <= seed + episodes for n in spec.samples
    ):
        raise HTTPException(422, "复评请避开训练和初评使用的种子")
    return dict(
        settings=settings,
        training_seed=seed,
        episodes=episodes,
        samples=spec.samples,
        source=frozen,
    )


def joint_seeds(seed, episodes):
    return range(seed, seed + episodes + 1)


def bind_experts(root, spec, source):
    """Resolve IDs inside the server archive only. Don't accept client weights."""
    trained = {}
    requested = set(spec.samples)
    training = spec.energy or spec.joint
    if isinstance(training, JointTraining):
        sequence = joint_seeds(training.training_seed, training.episodes)
        if requested.intersection(sequence):
            raise HTTPException(422, "请选择未用于协同训练的初评种子")
        requested.update(sequence)
    for stage in (*hierarchy.EXPERTS, "F"):
        key = source["id"] if stage == "F" else spec.experts[stage]
        try:
            path = root / (key + ".json")
            data = source if stage == "F" else json.loads(path.read_bytes())
            task.require(
                data["id"] == key
                and data["stage"] == stage
                and data["mission"]["stage"] == stage
                and data["task"] == "autonomy"
                and data["format"] == task.FORMAT
                and not data["policy_source"]
                and data["settings"]["stage"] == stage
                and data["settings"] == data["training_settings"],
                "wrong archive",
            )
            policy = data["policy"]
            seed = data["training_seed"]
            episodes = len(data["training"])
            task.require(
                policy["seed"] == seed
                and policy["algorithm"] == "PPO"
                and policy["actor_change"] > 0
                and episodes in (4, 12, 30)
                and policy.get("curriculum") in (None, task.curriculum_for(stage)),
                "invalid training metadata",
            )
            task.actor(policy["ppo"], stage)
            with ZipFile(path.with_suffix(".zip")) as z:
                task.require(
                    json.loads(z.read("summary.json")) == data,
                    "inconsistent training summary",
                )
            if any(seed <= n <= seed + episodes for n in requested) or {
                c["seed"] for c in data["cases"]
            }.intersection(requested):
                raise HTTPException(422, f"请避开 RL-{stage} 训练和初评使用的种子")
            if stage != "F":
                trained[stage] = dict(
                    id=key,
                    training_seed=seed,
                    episodes=episodes,
                    curriculum=policy.get("curriculum"),
                    actor=policy["ppo"],
                    sha256=hierarchy.fingerprint(policy["ppo"]),
                )
        except (
            OSError,
            BadZipFile,
            ValueError,
            KeyError,
            TypeError,
            AttributeError,
            OverflowError,
        ) as exc:
            raise HTTPException(
                422, f"RL-{stage} 训练归档缺失或不匹配，请重新选择模型"
            ) from exc
    return dict(
        version=hierarchy.VERSION,
        experts=trained,
        mission_sha256=hierarchy.fingerprint(source["policy"]["ppo"]),
    )


def validate_joint(model):
    seed, count = model["training_seed"], model["episodes"]
    task.require(
        count in (4, 12, 30)
        and model["algorithm"] == "PPO"
        and model["costs"] == joint.COSTS
        and model["sha256"] == hierarchy.fingerprint(model["actor"])
        and model["actor_change"] > 0
        and model["steps"] == count * (hierarchy.g.DURATION // hierarchy.g.PERIOD)
        and [row["seed"] for row in model["history"]]
        == list(joint_seeds(seed, count))[1:],
        "Invalid joint checkpoint",
    )
    joint.actor(model["actor"])


def training_files(model):
    return [
        f"training/{row['seed']}/{arm}.json"
        for row in model["history"]
        for arm in ("hierarchy", "joint")
    ]


def bind_joint(root, params, request, energy=None):
    if isinstance(request, JointTraining):
        params["joint_train"] = request.model_dump()
        return
    # A repeat can only bind the original training run and its exact A–F team.
    key = request.source
    try:
        path = root / (key + ".json")
        data = json.loads(path.read_bytes())
        model = data["joint"]
        task.require(
            data["id"] == key
            and data["stage"] == "F"
            and data["task"] == "autonomy"
            and data["format"] == task.FORMAT
            and data["hierarchy"] == params["hierarchy"]
            and data["policy_source"] == params["source"]["id"]
            and data["policy"] == params["source"]["policy"]
            and model["source"] is None,
            "wrong team or archive",
        )
        validate_joint(model)
        with ZipFile(path.with_suffix(".zip")) as z:
            task.require(
                json.loads(z.read("summary.json")) == data
                and set(training_files(model)) <= set(z.namelist()),
                "incomplete training archive",
            )
        reserved = set(joint_seeds(model["training_seed"], model["episodes"]))
        reserved.update(row["seed"] for row in data["cases"])
        if isinstance(energy, JointTraining) and reserved.intersection(
            joint_seeds(energy.training_seed, energy.episodes)
        ):
            raise HTTPException(422, "能源训练请避开原协同训练和初评使用的种子")
        if reserved.intersection(params["samples"]):
            raise HTTPException(422, "请避开协同训练和初评使用的种子")
        params["joint_source"] = dict(model, source=key)
    except (
        OSError,
        BadZipFile,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
        OverflowError,
    ) as exc:
        raise HTTPException(
            422, "协同训练归档缺失、校验失败或与当前分层模型不一致"
        ) from exc


def validate_energy(model, settings):
    seed, count = model["training_seed"], model["episodes"]
    task.require(
        count in (4, 12, 30)
        and model["algorithm"] == "paired-fitted-q"
        and model["costs"] == reserve.COSTS
        and model["sha256"] == hierarchy.fingerprint(model["actor"])
        and len(model["history"]) == count,
        "Invalid energy checkpoint",
    )
    for expected, trial in zip(
        reserve.curriculum(seed, count, settings), model["history"], strict=True
    ):
        paths = {"00"}
        if "launch" in trial["decisions"]["00"]:
            paths.add("10")
        paths.update(
            a[0] + "1" for a in tuple(paths) if "daylight" in trial["decisions"][a]
        )
        task.require(
            all(trial[k] == v for k, v in expected.items())
            and set(trial["results"])
            == set(trial["utilities"])
            == set(trial["decisions"])
            == paths
            and all(
                abs(
                    reserve.training_utility(trial["results"][p])
                    - trial["utilities"][p]
                )
                < 1e-7
                for p in paths
            ),
            "Energy training rollout mismatch",
        )
    # Account for small BLAS differences between server and native Python.
    import numpy as np

    actor = model["actor"]
    refit = reserve.fit(model["history"])
    task.require(
        refit == dict(actor, weights=refit["weights"])
        and set(actor["weights"]) == set(reserve.STAGES)
        and all(
            len(actor["weights"][s]) == len(reserve.FEATURES)
            and np.allclose(refit["weights"][s], actor["weights"][s], rtol=0, atol=1e-9)
            for s in reserve.STAGES
        ),
        "Energy policy mismatch",
    )


def bind_energy(root, params, request):
    if isinstance(request, JointTraining):
        params["energy_train"] = request.model_dump()
        return
    key = request.source
    try:
        path = root / (key + ".json")
        data = json.loads(path.read_bytes())
        model = data["energy"]
        task.require(
            data["id"] == key
            and data["stage"] == "F"
            and data["task"] == "autonomy"
            and data["format"] == task.FORMAT
            and data["hierarchy"] == params["hierarchy"]
            and data["policy_source"] == params["source"]["id"]
            and data["policy"] == params["source"]["policy"]
            and data["joint"] == params["joint_source"]
            and model["source"] is None,
            "wrong energy team",
        )
        validate_energy(model, data["settings"])
        with ZipFile(path.with_suffix(".zip")) as z:
            task.require(
                json.loads(z.read("summary.json")) == data
                and set(reserve.files(model)) <= set(z.namelist()),
                "incomplete reserve training",
            )
        reserved = set(joint_seeds(model["training_seed"], model["episodes"]))
        reserved.update(c["seed"] for c in data["cases"])
        if reserved.intersection(params["samples"]):
            raise HTTPException(422, "请避开能源协同训练和初评使用的种子")
        params["energy_source"] = dict(model, source=key)
    except (
        OSError,
        BadZipFile,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
        OverflowError,
        IndexError,
    ) as exc:
        raise HTTPException(
            422, "能源协同模型与原协同归档不匹配，或训练记录不完整"
        ) from exc


def verify(report, job, path):
    stage = job["settings"]["stage"]
    frozen = job["source"]
    curriculum = (
        frozen["policy"].get("curriculum") if frozen else task.curriculum_for(stage)
    )
    ok = (
        report["mission"].get("curriculum")
        == report["policy"].get("curriculum")
        == curriculum
        and report.get("hierarchy") == job.get("hierarchy")
        and report["id"] == job["id"]
        and report["format"] == task.FORMAT
        and report["task"] == "autonomy"
        and report["training_seed"] == job["training_seed"]
        and report["settings"] == job["settings"]
        and report["stage"] == stage == report["mission"]["stage"]
        and len(report["training"]) == job["episodes"]
        and report["policy"]["actor_change"] > 0
        and report["policy_source"] == (frozen["id"] if frozen else None)
        and report["seed"] == job["samples"][0]
        and [r["seed"] for r in report["cases"]] == job["samples"]
        and report["evaluation"] == task.aggregate(stage, report["cases"])
    )
    if frozen:
        ok = ok and all(
            report[k] == frozen[k] for k in ("policy", "training_settings", "training")
        )
    for name in ("prior", "ppo"):
        task.actor(report["policy"][name], stage)
    arms = task.COMBINED if job.get("hierarchy") else task.ARMS
    model = report.get("joint")
    expected = job.get("joint_source")
    request = job.get("joint_train")
    ok = ok and bool(model) == bool(expected or request)
    if model:
        validate_joint(model)
        arms = task.COOPERATIVE
        if request:
            ok = (
                ok
                and model["source"] is None
                and all(model[k] == v for k, v in request.items())
            )
        else:
            ok = ok and model == expected
    energy = report.get("energy")
    train_energy, frozen_energy = job.get("energy_train"), job.get("energy_source")
    ok = ok and bool(energy) == bool(train_energy or frozen_energy)
    if energy:
        arms = task.ENERGY
        cfg = job["settings"]["energy"]
        mission = report["mission"]
        targets, stations = hierarchy.g.mission_windows(cfg)
        duration = cfg.get("blocks", 1) * hierarchy.g.DURATION
        ok = (
            ok
            and mission["energy"] == cfg
            and mission["duration_s"] == duration
            and report["steps"] * hierarchy.g.PERIOD == duration
            and mission["station_epochs_s"] == list(stations)
            and mission["minimum_soc"] == 0.25
            and mission["spacecraft"]["storedCharge_Init"]
            == cfg["initial_soc"] * 288000
            and mission["target_epochs_s"] == list(targets)
        )
        if train_energy:
            validate_energy(energy, job["settings"])
            ok = (
                ok
                and energy["source"] is None
                and all(energy[k] == v for k, v in train_energy.items())
            )
        else:
            ok = ok and energy == frozen_energy
    keys = ["summary.json"] + [
        f"{n}/{arm}.json" for n in job["samples"] for arm in arms
    ]
    if request and model:
        keys.extend(training_files(model))
    if train_energy and energy:
        keys.extend(reserve.files(energy))
    with ZipFile(path) as z:
        ok = (
            ok
            and sorted(z.namelist()) == sorted(keys)
            and json.loads(z.read("summary.json")) == report
            and z.testzip() is None
        )
    if not ok:
        raise HTTPException(500, "自主控制模型或归档不完整，本次未入库")


def run(root, python, env, spec, source):
    params = inputs(spec, source)
    if isinstance(spec, Repeat) and spec.experts is not None:
        params["hierarchy"] = bind_experts(root, spec, source)
        if spec.joint:
            bind_joint(root, params, spec.joint, spec.energy)
        if spec.energy:
            bind_energy(root, params, spec.energy)
    root.mkdir(parents=True, exist_ok=True)
    params["id"] = uuid.uuid4().hex
    return run_trace_worker(root, python, env, params, "autonomy", verify)


def contrast(path, seed):
    """Recompute the pre-PPO request at each *PPO* observation, without BSK-RL."""
    archive = path.with_suffix(".zip")
    if not archive.is_file():
        raise HTTPException(404, "未找到对应的原始帧")
    try:
        report = json.loads(path.read_bytes())
        if report.get("task") != "autonomy" or not any(
            row["seed"] == seed for row in report["cases"]
        ):
            raise HTTPException(404, "本次自主控制评估没有该样本")
        stage = report["stage"]
        with ZipFile(archive) as z:
            task.require(
                json.loads(z.read("summary.json")) == report, "summary mismatch"
            )
            trace = json.loads(z.read(f"{seed}/ppo.json"))
        task.require(
            trace["seed"] == seed
            and trace["stage"] == stage
            and trace["strategy"] == "ppo",
            "wrong branch",
        )
        prior = task.actor(report["policy"]["prior"], stage)
        ppo = task.actor(report["policy"]["ppo"], stage)
        changes = []
        for step, action in enumerate(trace["actions"]):
            obs = action["observation"]
            choice = ppo(obs)
            task.require(
                choice == action["choice"]
                and task.decision(stage, choice) == action["commands"],
                "recorded PPO decision differs",
            )
            alternative = prior(obs)
            if alternative != choice:
                changes.append(dict(step=step, prior=task.decision(stage, alternative)))
        return dict(steps=len(trace["actions"]), changes=changes)
    except (BadZipFile, KeyError, ValueError, TypeError, OSError) as exc:
        raise HTTPException(409, "归档与策略不一致，无法复算同一观测下的选择") from exc


def response(path, seed=None, branch=None):
    return trace_response(
        path,
        seed,
        branch,
        "autonomy",
        (*task.ARMS, "hierarchy", "joint", "fixed", "energy"),
    )

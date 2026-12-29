"""File-backed native traces and isolation boundary for V5 multi-slew trials."""

import json
import logging
import subprocess
import uuid
from bisect import bisect_left
from contextlib import suppress
from math import isfinite
from pathlib import Path
from typing import Annotated, Literal
from zipfile import ZipFile

from fastapi import HTTPException
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, model_validator

from . import learning_momentum_core as cfg, learning_cmg_steering as steering


class Trial(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    task: Literal["momentum"] = "momentum"
    seed: int = Field(ge=0, le=1_000_000)
    steps: Literal[30, 45, 60, 75, 90, 120, 150, 225] = 75
    include_cmg: bool = True
    adaptive_slew: bool = False
    steering_reserve: bool = False
    wheel_profile: Literal["normal", "preloaded"] = "preloaded"


class Repeat(Trial):
    samples: list[Annotated[int, Field(ge=0, le=1_000_000)]] | None = Field(
        default=None, min_length=1, max_length=10
    )
    cycles: int = Field(default=1, ge=1, le=16)
    rest_s: int = Field(default=0, ge=0, le=3600, multiple_of=4)
    governed: bool = True
    brake_wheels: bool = False
    cruise_steering: bool = False

    @model_validator(mode="after")
    def unique(self):
        if self.cruise_steering and not (
            self.include_cmg
            and self.adaptive_slew
            and self.steering_reserve
            and self.governed
        ):
            raise ValueError("CMG 快速转向需要自适应限速和转向余量保护")
        if self.brake_wheels and not self.governed:
            raise ValueError("纯飞轮提前制动需要启用动量限速")
        if self.samples and (
            self.samples[0] != self.seed or len(set(self.samples)) != len(self.samples)
        ):
            raise ValueError("样本不能重复，首样本须为复评种子")
        return self


def price(settings):
    if not (cost := settings.get("handover_cost")):
        return None
    if settings.get("dynamic_cost"):
        return cfg.dynamic_contract(cost, settings["uncertainty"])
    return cfg.cost_contract(cost)


def comparator_keys(settings):
    if settings.get("dynamic_cost"):
        return ("reference", "training_handovers", "fixed_reference", "training_events")
    return ("reference", "training_handovers") if settings.get("handover_cost") else ()


def verify_training_events(mission, episodes):
    """Check every PPO episode, including batches after the policies diverge."""
    ends = [leg["end"] * cfg.ac.PERIOD for leg in mission["timeline"]]
    goals = [mission["targets_mrp"][leg["target"]] for leg in mission["timeline"]]
    changes = [not cfg.same_reference(a, b) for a, b in zip(goals, goals[1:])]
    for events in episodes:
        last, previous = 0.0, None
        for i, event in enumerate(events):
            t = event["seconds"]
            angle, rate = event["measured_error_deg"], event["measured_rate_dps"]
            stage = bisect_left(ends, t)
            if (
                t - last < cfg.CMG_HOLD
                or t % cfg.ac.SAMPLE
                or stage == len(ends)
                or not 0 <= angle <= 180
                or not isfinite(rate)
                or rate < 0
                or event["cmg"] is not (i % 2 == 0)
            ):
                raise ValueError("Invalid training handover")
            if previous and any(changes[previous["stage"] : stage]):
                previous = None
            expected = cfg.charge_handover(
                mission["handover_cost"], previous, stage, t, event["cmg"], angle, rate
            )
            if expected != event:
                raise ValueError("Inconsistent training handover benefit")
            last, previous = t, expected


def verify_dynamic(report, settings):
    """Validate the two additional frozen records on training and reassessment."""
    fixed = report["fixed_reference"]
    model = report["policy"]
    episodes = model["episodes"]
    policy = fixed["policy"]
    events = report["training_events"]
    if (
        policy["format"] != cfg.COST_FORMAT
        or policy["training_seed"] != report["training_seed"]
        or policy["mission"]
        != dict(
            model["mission"], handover_cost=cfg.cost_contract(settings["handover_cost"])
        )
        or policy["episodes"] != episodes
        or len(fixed["training"]) != episodes
        or len(fixed["training_handovers"]) != episodes
        or len(events) != episodes
        or list(map(len, events)) != report["training_handovers"]
    ):
        raise ValueError("Wrong fixed selector or training event log")
    verify_training_events(model["mission"], events)
    for n, episode in enumerate(events[: 2 if episodes == 4 else 6]):
        # Before the first PPO update all three policies sample the same actions.
        if (
            fixed["training_handovers"][n] != len(episode)
            or abs(
                report["reference"]["training"][n]
                - report["training"][n]
                - sum(v["penalty"] for v in episode)
            )
            > 1e-7
            or abs(
                fixed["training"][n]
                - report["reference"]["training"][n]
                + len(episode) * settings["handover_cost"]
            )
            > 1e-7
        ):
            raise ValueError("First PPO batch is not paired")


def policy_format(settings):
    if settings.get("dynamic_cost"):
        return cfg.DYNAMIC_FORMAT
    if settings.get("autonomous_switching"):
        return cfg.COST_FORMAT if settings.get("handover_cost") else cfg.SWITCH_FORMAT
    return cfg.JOINT_FORMAT if settings.get("joint_allocation") else cfg.FORMAT


def inputs(spec, source):
    if spec.steering_reserve and not spec.adaptive_slew:
        raise HTTPException(422, "保留转向余量需要启用 CMG 自适应限速")
    if spec.adaptive_slew and (
        not spec.include_cmg or not getattr(spec, "governed", True)
    ):
        raise HTTPException(422, "自适应机动限速需要同时启用 CMG 和动量限速")
    if source is None:
        if spec.autonomous_switching and (
            not spec.include_cmg or spec.joint_allocation
        ):
            raise HTTPException(
                422, "RL-A 需要同时装配反作用轮和 CMG，不能同时训练力矩分配"
            )
        if spec.joint_allocation and not spec.include_cmg:
            raise HTTPException(422, "联合分配训练需要同时装配反作用轮和 CMG")
        settings = dict(
            joint_allocation=spec.joint_allocation,
            targets_deg=[t.angles() for t in spec.targets],
            episodes=spec.episodes,
            mixed_platforms=spec.include_cmg,
            adaptive_slew=spec.adaptive_slew,
            steering_reserve=spec.steering_reserve,
            uncertainty=spec.uncertainty.model_dump(),
        )
        if spec.autonomous_switching:
            settings.update(autonomous_switching=True, mixed_platforms=False)
            if spec.handover_cost is not None:
                settings["handover_cost"] = spec.handover_cost
                if spec.dynamic_cost:
                    settings["dynamic_cost"] = True
        return dict(
            settings=settings,
            cycles=1,
            rest_s=0,
            governed=True,
            samples=[spec.seed],
            include_cmg=spec.include_cmg,
        )
    if source.get("task") != cfg.TASK or source.get("policy", {}).get(
        "format"
    ) != policy_format(source.get("settings", {})):
        raise HTTPException(422, "请先选择连续机动训练归档")
    settings = source["settings"]
    if settings.get("handover_cost") and (
        not source.get("reference")
        or not source.get("training_handovers")
        or source["policy"]["mission"].get("handover_cost") != price(settings)
    ):
        raise HTTPException(422, "缺少原 RL-A 模型或切换代价记录，请重新选择训练归档")
    if settings.get("dynamic_cost"):
        try:
            verify_dynamic(source, settings)
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            raise HTTPException(
                422, "动态代价记录或固定代价对照缺失，请重新选择训练归档"
            ) from exc
    if settings.get("autonomous_switching") and (
        not spec.governed
        or spec.brake_wheels
        or not spec.include_cmg
        or spec.cruise_steering
        or settings.get("joint_allocation")
        or spec.adaptive_slew != settings["adaptive_slew"]
        or spec.steering_reserve != settings["steering_reserve"]
    ):
        raise HTTPException(422, "RL-A 复评须沿用训练时的双机构装机、限速和转向保护")
    custom = getattr(spec, "targets", None)
    targets = (
        [target.angles() for target in custom] if custom else settings["targets_deg"]
    )
    samples = spec.samples or [spec.seed]
    origin = source["training_seed"]
    if any(origin <= i <= origin + settings["episodes"] for i in samples):
        raise HTTPException(422, "请避开训练和初评使用的种子")
    duration = spec.cycles * (spec.steps * 4 * len(targets) + spec.rest_s)
    if duration > 14400 or duration * len(samples) > 28800:
        raise HTTPException(
            422, "单样本最长 4 小时，每批累计不超过 8 小时，请减少循环或样本数"
        )
    return dict(
        settings=settings,
        cycles=spec.cycles,
        rest_s=spec.rest_s,
        governed=spec.governed,
        brake_wheels=spec.brake_wheels,
        cruise_steering=spec.cruise_steering,
        include_cmg=spec.include_cmg,
        samples=samples,
        evaluation_targets_deg=targets,
        source=dict(
            id=source.get("policy_source", source["id"]),
            training_seed=origin,
            policy=source["policy"],
            training=source["training"],
            **{k: source[k] for k in comparator_keys(settings)},
        ),
    )


def check_report(report, params, archive):
    training = params["settings"]["targets_deg"]
    targets = params.get("evaluation_targets_deg", training)
    expected = cfg.timeline(
        targets,
        params["leg_steps"],
        params["cycles"],
        params["rest_s"],
    )
    actual = report["mission"]
    joint = params["settings"].get("joint_allocation", False)
    switching = params["settings"].get("autonomous_switching", False)
    cost = params["settings"].get("handover_cost")
    dynamic = params["settings"].get("dynamic_cost", False)
    branches = cfg.branches(params["include_cmg"], joint, switching, cost, dynamic)
    if dynamic:
        verify_dynamic(report, params["settings"])
        if (
            "fixed_reference" in params
            and params["fixed_reference"] != report["fixed_reference"]
        ):
            raise ValueError("Fixed selector changed")
    if cost:
        reference = report["reference"]
        original = reference["policy"]
        model = report["policy"]
        ledger = report["training_handovers"]
        if (
            original["mission"]
            != {k: v for k, v in model["mission"].items() if k != "handover_cost"}
            or original["training_seed"] != report["training_seed"]
            or original["format"] != cfg.SWITCH_FORMAT
            or original["episodes"] != model["episodes"]
            or len(reference["training"]) != model["episodes"]
            or model["mission"].get("handover_cost") != price(params["settings"])
            or len(ledger) != model["episodes"]
            or not all(
                type(n) is int
                and 0 <= n <= model["mission"]["duration_s"] // cfg.CMG_HOLD
                for n in ledger
            )
            or ("reference" in params and reference != params["reference"])
        ):
            raise ValueError("Different RL-A comparator or cost ledger")
    if (
        report["id"] != params["id"]
        or report["task"] != cfg.TASK
        or report["settings"] != params["settings"]
        or report["wheel_profile"] != params["wheel_profile"]
        or actual.get("integrator") != cfg.INTEGRATOR
        or actual.get("motor_work") != cfg.MOTOR_WORK
        or actual.get("wheel_brake")
        != (cfg.WHEEL_BRAKE if params.get("brake_wheels") else None)
        or actual["timeline"] != expected
        or actual.get("hold_history")
        != (cfg.HOLD_HISTORY if params["rest_s"] else None)
        or actual["targets_deg"] != targets
        or report["policy"]["mission"]["targets_deg"] != training
        or report.get("target_source") != ("custom" if targets != training else None)
        or actual["governed"] != params["governed"]
        or bool(report.get("cmg")) != params["include_cmg"]
        or ((report.get("cmg") or {}).get("rate_law") == "adaptive-v1")
        != params["adaptive_slew"]
        or bool((report.get("cmg") or {}).get("steering")) != params["steering_reserve"]
        or (report.get("cmg") or {}).get("cruise")
        != (steering.CRUISE if params.get("cruise_steering") else None)
        or set(report["evaluation"]) != {"count", *branches}
        or any(set(sample) != {"seed", "case", *branches} for sample in report["cases"])
        or report["policy"]["format"] != policy_format(params["settings"])
        or actual.get("switching") != (cfg.SWITCHING if switching else None)
        or actual.get("handover_cost") != price(params["settings"])
        or (
            switching
            and (
                report["policy"]["features"] != list(cfg.SWITCH_FEATURES)
                or report["policy"]["distribution"] != "categorical"
                or report["policy"]["ppo_steps"]
                != report["policy"]["mission"]["steps"] * params["settings"]["episodes"]
                or report["policy"]["ppo_actor_change_l2"] <= 0
                or actual["cmg_training"] != report["cmg"]
            )
        )
        or actual.get("allocation") != (cfg.ALLOCATION if joint else None)
        or actual["reward"] != cfg.FORMAT
        or report["policy"]["training_seed"] != report["training_seed"]
        or len(report["training"]) != params["settings"]["episodes"]
        or [c["seed"] for c in report["cases"]] != params["samples"]
    ):
        raise ValueError("Unexpected experiment identity or schedule")
    if source := params.get("source"):
        if (
            report["policy"] != source["policy"]
            or report["training"] != source["training"]
            or report["policy_source"] != source["id"]
            or (
                cost
                and any(
                    report[k] != source[k] for k in comparator_keys(params["settings"])
                )
            )
        ):
            raise ValueError("Frozen model changed")
    elif report["policy"]["mission"] != actual:
        raise ValueError("Wrong training mission")
    with ZipFile(archive) as z:
        wanted = {f"{n}/{k}.json" for n in params["samples"] for k in branches}
        if (
            set(z.namelist()) != wanted | {"summary.json"}
            or json.loads(z.read("summary.json")) != report
        ):
            raise ValueError("Incomplete trace bundle")


def run(root, python, env, spec, source, *, reference=None, fixed_reference=None):
    params = inputs(spec, source)
    if reference is not None:
        params["reference"] = reference
    if fixed_reference is not None:
        params["fixed_reference"] = fixed_reference
    root.mkdir(exist_ok=True, parents=True)
    ident = uuid.uuid4().hex
    params.update(
        id=ident,
        seed=spec.seed,
        leg_steps=spec.steps,
        wheel_profile=spec.wheel_profile,
        adaptive_slew=spec.adaptive_slew,
        steering_reserve=spec.steering_reserve,
    )
    timeout = (
        21600
        if params["settings"].get("dynamic_cost") and not source
        else 14400
        if params["settings"].get("handover_cost") and not source and not reference
        else 7200
    )
    return run_trace_worker(
        root, python, env, params, "momentum", check_report, timeout
    )


def run_trace_worker(root, python, env, params, family, verify, timeout=7200):
    """Isolate native BSK-RL, publish raw traces before listing their summary."""
    ident = params["id"]
    raw = root / (ident + ".zip")
    part = root / (ident + ".zip.partial")
    tmp = root / (ident + ".json.partial")
    summary = root / (ident + ".json")
    try:
        proc = subprocess.run(
            [
                python,
                "-I",
                str(Path(__file__).with_name(f"learning_{family}_worker.py")),
                str(part.resolve()),
            ],
            input=json.dumps(params).encode(),
            capture_output=True,
            env=env,
            timeout=timeout,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if proc.returncode:
            logging.getLogger(__name__).error(
                "V5 %s worker %s", family, proc.stderr[-2400:].decode(errors="replace")
            )
            name = "连续机动" if family == "momentum" else "自主控制"
            raise HTTPException(500, name + "未完成，请检查 BSK-RL 环境和仿真日志")
        blob = proc.stdout.splitlines()[-1]
        report = json.loads(blob)
        verify(report, params, part)
        tmp.write_bytes(blob)
        part.replace(raw)
        tmp.replace(summary)
        return report
    finally:
        for path in (tmp, part):
            with suppress(OSError):
                path.unlink(missing_ok=True)
        if not summary.exists():
            with suppress(OSError):
                raw.unlink(missing_ok=True)


def response(path, seed=None, branch=None):
    return trace_response(
        path,
        seed,
        branch,
        "momentum",
        cfg.branches(True, True) + cfg.SWITCH_BRANCHES + cfg.DYNAMIC_BRANCHES,
    )


def trace_response(path, seed, branch, family, branches):
    archive = path.with_suffix(".zip")
    if not archive.is_file() or not path.is_file():
        raise HTTPException(404, "未找到对应的原始帧")
    if json.loads(path.read_bytes()).get("task") != family:
        raise HTTPException(404, "归档类型与请求不匹配")
    if seed is None:
        return FileResponse(
            archive,
            media_type="application/zip",
            filename=f"v5-{family}-{path.stem}.zip",
        )
    key = f"{seed}/{branch}.json"
    if branch not in branches:
        raise HTTPException(404, "未知复评策略")
    with ZipFile(archive) as z:
        if key not in z.namelist():
            raise HTTPException(404, "本次复评没有该样本")

    def chunks():
        with ZipFile(archive) as package, package.open(key) as stream:
            while block := stream.read(262144):
                yield block

    return StreamingResponse(chunks(), media_type="application/json")

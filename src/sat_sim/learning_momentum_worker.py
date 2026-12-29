"""Isolated BSK-RL worker. Keep long native traces out of the web process."""

import json
import os
import sys
from pathlib import Path
from zipfile import ZipFile, ZIP_DEFLATED

if __package__:
    from .learning_momentum_native import MomentumEnv, cfg, slew
else:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    sys.path.insert(1, str(Path(__file__).resolve().parents[1]))
    from learning_momentum_native import MomentumEnv, cfg, slew


def serialize(data):
    return json.dumps(data, allow_nan=False, separators=(",", ":"))


def progress(n):
    if path := os.getenv("SAT_SIM_PPO_PROGRESS"):
        Path(path).write_text(str(n), encoding="ascii")


def evaluate(params, output):
    source = params.get("source")
    train = source is None
    seed = params["seed"]
    settings = params["settings"]
    targets = params.get("evaluation_targets_deg", settings["targets_deg"])
    changed = targets != settings["targets_deg"]
    if changed and train:
        raise ValueError("Only frozen evaluations can change the reference sequence")
    steps = params["leg_steps"]
    cycles = params["cycles"]
    rest = params["rest_s"]
    profile = params["wheel_profile"]
    origin = seed if train else source["training_seed"]
    episodes = settings["episodes"]
    joint = settings.get("joint_allocation", False)
    switching = settings.get("autonomous_switching", False)
    cost = settings.get("handover_cost", 0.0)
    dynamic = settings.get("dynamic_cost", False)
    if switching:
        if __package__:
            from . import learning_switching
        else:
            import learning_switching
        if (
            not params["governed"]
            or params.get("brake_wheels")
            or settings.get("mixed_platforms")
            or params.get("cruise_steering")
            or any(
                params[k] != settings[k] for k in ("adaptive_slew", "steering_reserve")
            )
        ):
            raise ValueError("RL-A requires identical handover hardware and protection")
    env = MomentumEnv(
        targets,
        steps,
        cycles,
        origin,
        settings["uncertainty"],
        profile,
        rest_s=rest,
        joint=joint,
        switching=switching,
    )
    env.governed = params["governed"]
    env.brake_wheels = params.get("brake_wheels", False)
    if env.brake_wheels and (train or not env.governed):
        raise ValueError("Wheel braking requires a governed reassessment")
    env.mixed_platforms = settings.get("mixed_platforms", False)
    env.adaptive_slew = params.get("adaptive_slew", False)
    env.steering_reserve = params.get("steering_reserve", False)
    env.cruise_steering = params.get("cruise_steering", False)
    if env.cruise_steering and (
        train
        or not (
            env.governed
            and params["include_cmg"]
            and env.adaptive_slew
            and env.steering_reserve
        )
    ):
        raise ValueError("Cruise steering requires a frozen, guarded CMG evaluation")
    branches = cfg.branches(params["include_cmg"], joint, switching, cost, dynamic)
    hardware = None
    if params["include_cmg"] or env.mixed_platforms:
        if __package__:
            from .learning_cmg_native import specification
        else:
            from learning_cmg_native import specification
        hardware = specification(
            env.adaptive_slew, env.steering_reserve, cruise=env.cruise_steering
        )
    try:
        mission = slew.base.mission_definition(env, targets[0], env.n_steps)
        mission.update(
            targets_deg=targets,
            timeline=env.timeline,
            targets_mrp=[t.tolist() for t in env.goals],
            leg_steps=steps,
            cycles=cycles,
            rest_s=rest,
            governed=env.governed,
            guard_rpm=slew.robust.GUARD_RPM,
            integrator=cfg.INTEGRATOR,
            motor_work=cfg.MOTOR_WORK,
            uncertainty=settings["uncertainty"],
            wheel_inertia=cfg.JS,
            magnetic=dict(
                limit_am2=cfg.M_MAX,
                gain=cfg.GAIN,
                am2_per_a=cfg.AM2_PER_A,
                coil_ohm=cfg.OHM,
                start=cfg.START,
                stop=cfg.STOP,
                field="Basilisk.centeredDipoleMagField.earth",
                rate_fraction=cfg.TORQUE_RESERVE,
            ),
            reward=cfg.FORMAT,
            benefit=cfg.BENEFIT,
            coil_cost=cfg.COST,
        )
        if env.brake_wheels:
            mission["wheel_brake"] = cfg.WHEEL_BRAKE
        if rest:
            mission["hold_history"] = cfg.HOLD_HISTORY
        if joint:
            mission["allocation"] = cfg.ALLOCATION
        if switching:
            mission["switching"] = cfg.SWITCHING
        if env.mixed_platforms or switching:
            # Keep the original steering contract in an older frozen
            # checkpoint. Only the evaluation plant uses the new guard.
            training_mode = (
                None
                if train
                else (
                    source["policy"]["mission"]["cmg_training"]
                    .get("steering", {})
                    .get("mode")
                )
            )
            mission["cmg_training"] = specification(
                settings.get("adaptive_slew", False),
                settings.get("steering_reserve", False),
                training_mode=training_mode,
            )
        reference = None
        if cost:
            reference = (params if train else source).get("reference")
            if reference is None:
                if not train:
                    raise ValueError(
                        "Cannot retrain an absent comparator during replay"
                    )
                # Fresh installations may not have a matching original run.
                # Restore the episode sequence and PPO RNG for the cost arm.
                env.report_progress = False
                original = learning_switching.train(env, seed, episodes, mission.copy())
                reference = dict(id=None, policy=original, training=env.training)
                env.episode = seed
                env.training = []
                env.report_progress = True
            expected = (
                mission
                if train
                else {
                    k: v
                    for k, v in source["policy"]["mission"].items()
                    if k != "handover_cost"
                }
            )
            expected = expected.copy()
            old = reference["policy"]
            if (
                old["format"] != cfg.SWITCH_FORMAT
                or old["mission"] != expected
                or old["training_seed"] != origin
                or old["episodes"] != episodes
                or len(reference["training"]) != episodes
            ):
                raise ValueError("Different original RL-A experiment")
            original_actor = learning_switching.actor(old)
            mission["handover_cost"] = cfg.cost_contract(cost)
            env.handover_cost = cost
            if dynamic:
                fixed = (params if train else source).get("fixed_reference")
                if fixed is None:
                    if not train:
                        raise ValueError("Cannot retrain the fixed selector on replay")
                    env.report_progress = False
                    fixed = dict(
                        id=None,
                        policy=learning_switching.train(
                            env, seed, episodes, mission.copy()
                        ),
                        training=env.training,
                        training_handovers=env.training_handovers,
                    )
                    env.episode = seed
                    env.training = []
                    env.training_handovers = []
                    env.report_progress = True
                fp = fixed["policy"]
                if (
                    fp["format"] != cfg.COST_FORMAT
                    or fp["mission"]
                    != dict(expected, handover_cost=cfg.cost_contract(cost))
                    or fp["training_seed"] != origin
                    or fp["episodes"] != episodes
                    or len(fixed["training"]) != episodes
                    or len(fixed["training_handovers"]) != episodes
                ):
                    raise ValueError("Different fixed-cost RL-A experiment")
                fixed_actor = learning_switching.actor(fp)
                env.dynamic_contract = cfg.dynamic_contract(
                    cost, settings["uncertainty"]
                )
                mission["handover_cost"] = env.dynamic_contract
        if train:
            if cycles != 1 or rest or not env.governed:
                raise ValueError("Training uses exactly one governed sequence")
            if switching:
                policy = learning_switching.train(env, seed, episodes, mission)
            else:
                policy = slew.base.train(
                    env,
                    seed,
                    episodes,
                    mission,
                    features=env.features,
                    schema=env.schema,
                )
            training = env.training
        else:
            policy = source["policy"]
            training = source["training"]
            if policy["training_seed"] != origin or len(training) != episodes:
                raise ValueError("Training identity changed")
            if policy["mission"]["targets_deg"] != settings["targets_deg"]:
                raise ValueError("Frozen reference sequence changed")
            for k, v in policy["mission"].items():
                if changed and k in (
                    "target_deg",
                    "target_mrp",
                    "targets_deg",
                    "targets_mrp",
                ):
                    continue
                if (
                    k
                    not in (
                        "steps",
                        "duration_s",
                        "timeline",
                        "cycles",
                        "rest_s",
                        "leg_steps",
                        "governed",
                    )
                    and v != mission[k]
                ):
                    raise ValueError(f"Incompatible reassessment parameter {k}")
        if switching:
            actor = learning_switching.actor(policy)
        else:
            frozen = slew.base.frozen_actor(
                policy,
                features=env.features,
                schema=env.schema,
                outputs=env.action_space.shape[0],
            )

            def actor(state):
                output = frozen(state)
                return output if joint else float(output[0])

        cases = []
        with ZipFile(output, "x", compression=ZIP_DEFLATED, compresslevel=2) as z:
            for number in params["samples"]:
                if not train and origin <= number <= origin + episodes:
                    raise ValueError("Training or initial sample reused")
                case = dict(seed=number)
                first = None
                for branch in branches:
                    controller = actor
                    if cost and branch == "cmg_rla":
                        controller = original_actor
                    elif dynamic and branch == "cmg_cost":
                        controller = fixed_actor
                    summary, raw = env.run(number, branch, mission, controller)
                    if first is None:
                        first = raw["frames"][0]
                        case["case"] = env.initial
                    elif any(
                        raw["frames"][0][k] != first[k]
                        for k in (
                            "sigma_bn",
                            "omega_rad_s",
                            "wheel_rad_s",
                            "measured_sigma_bn",
                            "measured_omega_rad_s",
                            "soc",
                            "position_m",
                        )
                    ):
                        raise RuntimeError("Initial states do not match")
                    case[branch] = summary
                    if (
                        len(raw["frames"])
                        != round(summary["elapsed_s"] / cfg.ac.SAMPLE) + 1
                    ):
                        raise RuntimeError("Lost a native sample")
                    z.writestr(f"{number}/{branch}.json", serialize(raw))
                    progress(
                        (episodes if train else 0)
                        + len(cases) * len(branches)
                        + branches.index(branch)
                        + 1
                    )
                cases.append(case)
            result = dict(
                id=params["id"],
                seed=seed,
                training_seed=origin,
                task=cfg.TASK,
                cmg=hardware if params["include_cmg"] else None,
                training=training,
                steps=steps,
                wheel_profile=profile,
                policy=policy,
                mission=mission,
                settings=settings,
                cases=cases,
                evaluation=cfg.aggregate(cases),
                version=slew.base.version("bsk-rl"),
                packages={
                    p: slew.base.version(p)
                    for p in (
                        "bsk",
                        "bsk-rl",
                        "stable-baselines3",
                        "torch",
                        "numpy",
                        "scipy",
                        "gymnasium",
                    )
                },
            )
            if cost:
                result["reference"] = reference
                result["training_handovers"] = (
                    env.training_handovers if train else source["training_handovers"]
                )
            if dynamic:
                result["fixed_reference"] = fixed
                result["training_events"] = (
                    env.training_events if train else source["training_events"]
                )
            if not train:
                result["policy_source"] = source["id"]
                if changed:
                    result["target_source"] = "custom"
            report = serialize(result)
            z.writestr("summary.json", report)
        return report
    finally:
        env.close()


if __name__ == "__main__":
    print(evaluate(json.load(sys.stdin.buffer), sys.argv[1]))

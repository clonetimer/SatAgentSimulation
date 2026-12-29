"""Isolated V5 experiment, fixed-seed evaluation and raw archive writer."""

import json
import os
import sys
from pathlib import Path
from zipfile import ZipFile, ZIP_DEFLATED
from importlib.metadata import version

import numpy as np

if __package__:
    from . import learning_autonomy as task
else:
    sys.path[:0] = [
        str(Path(__file__).resolve().parent),
        str(Path(__file__).resolve().parents[1]),
    ]
    import learning_autonomy as task


def serialize(obj):
    return json.dumps(
        obj,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
        default=lambda x: x.item() if isinstance(x, np.generic) else list(x),
    )


def make_env(settings, seed, curriculum=None):
    if settings["stage"] in task.ATTITUDE:
        if __package__:
            from .learning_autonomy_attitude import AttitudeTask
        else:
            from learning_autonomy_attitude import AttitudeTask
        return AttitudeTask(settings, seed, curriculum)
    if __package__:
        from .learning_autonomy_orbit import OrbitTask
    else:
        from learning_autonomy_orbit import OrbitTask
    return OrbitTask(settings, seed, curriculum)


def rollout(
    env, seed, branch, policy, experts=None, joint=None, energy=None, *, explore=None
):
    if branch in ("fixed", "energy"):
        if __package__:
            from . import learning_autonomy_energy as reserve
        else:
            import learning_autonomy_energy as reserve
        task.require(
            env.mode == "F" and experts and joint and env.energy,
            "Missing RL-F energy settings",
        )
        if branch == "fixed":
            env.pilot = reserve.FixedCoordinator(policy["ppo"], experts)
        else:
            env.pilot = reserve.ReserveCoordinator(
                policy["ppo"],
                experts,
                joint["actor"],
                energy["actor"] if energy else None,
                explore,
                duration=env.duration,
                segmented=env.energy.get("sun_start") == "step",
                prepoint=env.energy.get("sun_start") == "early",
                measured=env.energy.get("turn_budget") == "measured",
                recovery=env.energy.get("turn_budget") == "recovery",
                current_permission=env.energy.get("turn_budget") == "current",
            )
        pick = env.pilot.choose
    elif branch == "joint":
        if __package__:
            from .learning_autonomy_joint import JointCoordinator
        else:
            from learning_autonomy_joint import JointCoordinator
        task.require(env.mode == "F" and experts and joint, "Missing RL-F team")
        env.pilot = JointCoordinator(policy["ppo"], experts, joint["actor"])
        pick = env.pilot.choose
    elif branch == "hierarchy":
        if __package__:
            from .learning_autonomy_hierarchy import Coordinator
        else:
            from learning_autonomy_hierarchy import Coordinator
        task.require(env.mode == "F" and experts, "Missing RL-F specialists")
        env.pilot = Coordinator(policy["ppo"], experts)
        pick = env.pilot.choose
    else:
        if env.mode == "F":
            env.pilot = None
        pick = task.actor(policy[branch], env.mode) if branch != "rule" else env.nominal
    obs, _ = env.reset(options={"record": True, "case_seed": seed})
    total = 0.0
    for i in range(env.n_steps):
        previous = obs.copy()
        choice = pick(previous)
        obs, reward, done, truncated, _ = env.step(choice)
        total += reward
        record = env.actions[-1]
        record.update(
            observation=previous.tolist(),
            choice=choice,
            commands=task.decision(env.mode, choice),
        )
        task.require(
            not truncated and abs(record["cumulative"] - total) < 1e-7,
            "Incomplete decision record",
        )
        if done:
            break
    metrics = env.metrics()
    if experts:
        metrics["attitude_wh"] = sum(sum(f["wheel_w"]) for f in env.frames[1:]) / 3600
    return metrics, dict(
        seed=seed,
        strategy=branch,
        stage=env.mode,
        frames=env.frames,
        actions=env.actions,
    )


def run(job, archive):
    source = job.get("source")
    seed = job["training_seed"]
    stage = job["settings"]["stage"]
    curriculum = task.curriculum_for(stage)
    if source:
        curriculum = source["policy"].get("curriculum")
    env = make_env(job["settings"], seed, curriculum)
    try:
        if source:
            policy = source["policy"]
            history = source["training"]
            training_settings = source["training_settings"]
        else:
            if __package__:
                from .learning_autonomy_ppo import train
            else:
                from learning_autonomy_ppo import train
            policy = train(env, seed, job["episodes"])
            if curriculum:
                policy["curriculum"] = curriculum
            history = env.training
            training_settings = job["settings"]
        cases = []
        bundle = job.get("hierarchy")
        arms = task.COMBINED if bundle else task.ARMS
        joint = job.get("joint_source")
        trained = 0
        if request := job.get("joint_train"):
            if __package__:
                from .learning_autonomy_joint_ppo import train as train_joint
            else:
                from learning_autonomy_joint_ppo import train as train_joint

            def reference(key):
                return rollout(env, key, "hierarchy", policy, bundle["experts"])

            def save(trace):
                archive.writestr(
                    f"training/{trace['seed']}/{trace['strategy']}.json",
                    serialize(trace),
                )

            joint = train_joint(
                env, request, policy, bundle["experts"], reference, save
            )
            trained = len(joint["history"])
        if joint:
            arms = task.COOPERATIVE
        energy = job.get("energy_source")
        if request := job.get("energy_train"):
            if __package__:
                from .learning_autonomy_energy import train as train_energy
            else:
                from learning_autonomy_energy import train as train_energy

            def branch_rollout(key, path):
                return rollout(
                    env, key, "energy", policy, bundle["experts"], joint, explore=path
                )

            def save_branch(key, trace, episode):
                archive.writestr(
                    f"training/{trace['seed']}/energy{key}.json", serialize(trace)
                )
                if path := os.getenv("SAT_SIM_PPO_PROGRESS"):
                    Path(path).write_text(str(episode), encoding="ascii")

            energy = train_energy(
                env, request, job["settings"], branch_rollout, save_branch
            )
            trained = len(energy["history"])
        if energy:
            arms = task.ENERGY
        for i, number in enumerate(job["samples"]):
            row = dict(seed=number)
            for j, branch in enumerate(arms):
                result, trace = rollout(
                    env,
                    number,
                    branch,
                    policy,
                    bundle["experts"] if bundle else None,
                    joint,
                    energy,
                )
                row[branch] = result
                archive.writestr(f"{number}/{branch}.json", serialize(trace))
                if path := os.getenv("SAT_SIM_PPO_PROGRESS"):
                    done = len(arms) * i + j + 1 + (trained if source else len(history))
                    Path(path).write_text(str(done), encoding="ascii")
            cases.append(row)
        result = dict(
            id=job["id"],
            task="autonomy",
            format=task.FORMAT,
            stage=stage,
            mission=env.contract,
            seed=job["samples"][0],
            training_seed=seed,
            policy_source=source["id"] if source else None,
            settings=job["settings"],
            training_settings=training_settings,
            training=history,
            policy=policy,
            steps=env.n_steps,
            cases=cases,
            evaluation=task.aggregate(stage, cases),
            packages={
                name: version(name)
                for name in ("bsk", "bsk-rl", "stable-baselines3", "numpy", "torch")
            },
        )
        if bundle:
            result["hierarchy"] = bundle
        if joint:
            result["joint"] = joint
        if energy:
            result["energy"] = energy
        archive.writestr("summary.json", serialize(result))
        return result
    finally:
        env.close()


if __name__ == "__main__":
    with ZipFile(sys.argv[1], "x", ZIP_DEFLATED, compresslevel=3) as z:
        summary = run(json.loads(sys.stdin.buffer.read()), z)
    print(serialize(summary))

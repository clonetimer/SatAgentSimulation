# 用途为分离冻结策略中控制环节对结果的影响。
# 参数包括策略归档和任务输入复验选项。
# 输出为逐组复算对照表。
"""Measure the contribution of individual controls on frozen V5 policies.

Run in the V5 BSK-RL environment. The first pass must reproduce all original
PPO frames and decisions. In A the second pass masks the previous 4 s wheel
power for the frozen actor only, then lets it choose every action in closed
loop. The archived observation is still the actual measurement. In B/C/D only
the selected action is reset to its reference value. The remaining requests
stay fixed. In all cases the plant, feedback, interlocks and power evolve.
Both passes are checked with the independent archive calculations.
Alternatively --omit-training-tail reproduces the archived RL-A training,
then removes only the excess wheel cost during training and evaluates the
two policies with the same full reward and unmasked state feedback.
For RL-F, --mission-inputs probes the two derived time-to-window inputs and
the derived data-ready input in a 2x2 design. All raw observations remain
available in all four runs. No model is retrained or written to the archive.
"""

import argparse
from functools import lru_cache
import hashlib
import json
from pathlib import Path
import sys
from zipfile import ZipFile

import numpy as np

if __package__:
    from . import validate_v5_autonomy as audit
else:
    import validate_v5_autonomy as audit

ROOT = Path(__file__).resolve().parents[1]
CHANNEL = {"B": (1, "phase"), "C": (2, "wheel_share"), "D": (1, "redirect")}


def disable(stage, choice):
    idx, _ = CHANNEL[stage]
    result = list(choice)
    result[idx] = 0
    return result


def mask_wheel_load(obs):
    # At reset a zero denotes "no previous interval". Mask the actor's copy
    # only, never the measured power, energy, reward or low-level controller.
    masked = np.array(obs, dtype=np.float32, copy=True)
    masked[audit.task.ATT_OBS.index("wheel_load")] = 0.0
    return masked


def simulate(env, archived, override, selector=None):
    seed = archived["seed"]
    obs, _ = env.reset(options=dict(record=True, case_seed=seed))
    for a in archived["actions"]:
        choice = a["choice"]
        if selector is not None:
            choice = selector(obs)
        elif override:
            choice = disable(env.mode, choice)
        prev = obs.tolist()
        obs, _, done, truncated, _ = env.step(choice)
        audit.check(not truncated, "unexpected truncation")
        env.actions[-1].update(
            observation=prev,
            choice=choice,
            commands=audit.task.decision(env.mode, choice),
        )
        if done:
            break
    audit.check(done, "archive does not cover counterfactual horizon")
    return env.metrics(), dict(
        seed=seed,
        strategy="ppo",
        stage=env.mode,
        frames=env.frames,
        actions=env.actions,
    )


def verify(d, trial, stats):
    @lru_cache(None)
    def field(k):
        return np.array([f[k] for f in trial["frames"]])

    try:
        if d["stage"] == "F":
            return audit.orbit(
                d, {"seed": trial["seed"], "ppo": stats}, "ppo", trial, field
            )
        return audit.attitude(
            d, {"seed": trial["seed"], "fixed": stats}, "fixed", trial, field
        )
    finally:
        field.cache_clear()


def outcome(stats, trial):
    frames = trial["frames"]
    return {
        "passed": stats["passed"],
        "score": stats["score"],
        "total_wh": stats["total_wh"],
        "solar_wh": sum(f["solar_w"] for f in frames[1:]) / 7200,
        "final_soc": stats["final_soc"],
        "failed_rms_deg": stats.get("failed_rms_deg"),
        "unavailable_nms": stats.get("unavailable_nms"),
        "redirect_nms": stats.get("reassigned_nms"),
        "recovery_s": stats.get("recovery_s"),
        "first_leg_s": stats["legs"][0]["settled_s"],
        "switches": stats["switch_count"],
        "stopped": stats["stopped"],
    }


@lru_cache(maxsize=8)
def control_training(settings, seed, episodes):
    """Paired RL-A retraining. Both runs must start from the same demonstration."""
    from learning_autonomy_attitude import AttitudeTask
    from learning_autonomy_ppo import train
    from learning_autonomy_worker import serialize

    class NoExcessCost(AttitudeTask):
        def consume(self, raw, initial=False):
            terms = super().consume(raw, initial)
            if not initial and not self.record:
                # Retain the original capped electrical cost and all interlocks.
                terms.pop("wheel_work")
            return terms

    def fit(cls):
        env = cls(json.loads(settings), seed)
        try:
            model = train(env, seed, episodes)
            return json.loads(serialize((model, env.training)))
        finally:
            env.close()

    original, history = fit(AttitudeTask)
    reduced, _ = fit(NoExcessCost)
    audit.check(
        all(
            original[k] == reduced[k]
            for k in ("seed", "prior", "settings", "warm", "steps")
        ),
        "changed training control",
    )
    return original, history, reduced


def cost_control(d):
    original, history, reduced = control_training(
        json.dumps(d["training_settings"], sort_keys=True),
        d["training_seed"],
        len(d["training"]),
    )
    audit.check(
        original == d["policy"] and history == d["training"],
        "RL-A training did not reproduce archive weights and episode returns",
    )
    return reduced["ppo"]


def pairs(path, omit_training_tail=False):
    sys.path.insert(0, str(ROOT / "src" / "sat_sim"))
    from learning_autonomy_worker import make_env, serialize

    d = audit.read_summary(path)
    stage = d["stage"]
    audit.check(
        stage in audit.task.ATTITUDE and d["policy_source"], "A to D holdouts only"
    )
    if omit_training_tail:
        audit.check(stage == "A", "training control applies to A only")
        alternate_policy = cost_control(d)
        selector = audit.task.actor(alternate_policy, stage)
        label = "training_wheel_cost"
    elif stage == "A":
        policy = audit.task.actor(d["policy"]["ppo"], stage)

        def selector(obs):
            return policy(mask_wheel_load(obs))

        label = "wheel_load"
    else:
        selector = None
        idx, label = CHANNEL[stage]
    env = make_env(d["settings"], d["training_seed"], d["policy"].get("curriculum"))
    try:
        with ZipFile(path) as z:
            for c in d["cases"]:
                raw = z.read(str(c["seed"]) + "/ppo.json")
                original = json.loads(raw)
                audit.check(not c["ppo"]["stopped"], "full schedule required")
                audit.check_policy(stage, "ppo", original["actions"], d["policy"])
                before, actual = simulate(env, original, False)
                audit.check(
                    json.loads(serialize(actual)) == original,
                    "native re-run differs from the archived PPO trace",
                )
                audit.check(json.loads(serialize(before)) == c["ppo"], "metric drift")
                e0 = verify(d, original, c["ppo"])
                after, altered = simulate(env, original, True, selector)
                compare = serialize(altered).encode()
                alternate = json.loads(compare)
                e1 = verify(d, alternate, json.loads(serialize(after)))
                audit.check(
                    original["frames"][0] == alternate["frames"][0],
                    "different initial frame",
                )
                sequence = list(zip(original["actions"], alternate["actions"]))
                extra = {}
                if selector is not None:
                    audit.check(
                        all(
                            selector(a["observation"]) == a["choice"]
                            for a in alternate["actions"]
                        ),
                        "alternate actor request",
                    )
                    replaced = sum(a["choice"] != b["choice"] for a, b in sequence)
                    extra = dict(
                        decisions=len(original["actions"]),
                        changed_on_original=sum(
                            selector(a["observation"]) != a["choice"]
                            for a in original["actions"]
                        ),
                        active_frames_changed=sum(
                            f["cmg_active"] != g["cmg_active"]
                            for f, g in zip(original["frames"], alternate["frames"])
                        ),
                        high_work_wh=before["high_work_wh"],
                        without_high_work_wh=after["high_work_wh"],
                        low_return_count=before["low_return_count"],
                        without_low_return_count=after["low_return_count"],
                    )
                    if omit_training_tail:
                        extra["alternate_actor_sha256"] = hashlib.sha256(
                            serialize(alternate_policy).encode()
                        ).hexdigest()
                else:
                    audit.check(
                        all(
                            disable(stage, a["choice"]) == b["choice"]
                            for a, b in sequence
                        ),
                        "different schedule",
                    )
                    replaced = sum(a["choice"][idx] != 0 for a, b in sequence)
                common = [
                    (a["settled_s"], b["settled_s"])
                    for a, b in zip(before["legs"], after["legs"])
                    if a["settled_s"] is not None and b["settled_s"] is not None
                ]
                yield dict(
                    stage=stage,
                    channel=label,
                    archive=d["id"],
                    training_seed=d["training_seed"],
                    seed=c["seed"],
                    initial_soc=d["mission"]["initial_soc"],
                    failed_wheel=(d["settings"].get("fault") or {}).get("wheel"),
                    original_sha256=hashlib.sha256(raw).hexdigest(),
                    alternate_sha256=hashlib.sha256(compare).hexdigest(),
                    frames=len(original["frames"]),
                    alternate_frames=len(alternate["frames"]),
                    max_state_residual=max(
                        e0["peak_state_difference"], e1["peak_state_difference"]
                    ),
                    replaced=replaced,
                    **extra,
                    common=len(common),
                    delay_s=sum(a - b for a, b in common) / len(common)
                    if common
                    else None,
                    **outcome(before, original),
                    **{"without_" + k: v for k, v in outcome(after, alternate).items()},
                )
    finally:
        env.close()


def mission_actor(actor, windows, ready):
    """Zero selected derived inputs by masking only their first-layer weights."""
    audit.check(
        actor.get("feature_map") == audit.task.MISSION_MAP and actor["stage"] == "F",
        "requires the RL-F decision-window feature map",
    )
    first, *rest = actor["layers"]
    weights = np.array(first["weight"], copy=True)
    if not windows:
        weights[:, -3:-1] = 0
    if not ready:
        weights[:, -1] = 0
    return {**actor, "layers": [dict(first, weight=weights.tolist()), *rest]}


def mission_inputs(path):
    sys.path.insert(0, str(ROOT / "src" / "sat_sim"))
    from learning_autonomy_worker import make_env, rollout, serialize

    report = audit.read_summary(path)
    audit.check(
        report["stage"] == "F" and report["policy_source"], "RL-F holdouts only"
    )
    actor = report["policy"]["ppo"]
    cases = [(True, True), (False, True), (True, False), (False, False)]
    models = [(w, b, mission_actor(actor, w, b)) for w, b in cases]
    env = make_env(
        report["settings"], report["training_seed"], report["policy"]["curriculum"]
    )
    try:
        with ZipFile(path) as bundle:
            for case in report["cases"]:
                seed = case["seed"]
                raw = bundle.read(f"{seed}/ppo.json")
                original = json.loads(raw)
                for windows, ready, policy in models:
                    metrics, trial = rollout(env, seed, "ppo", {"ppo": policy})
                    encoded = serialize(trial).encode()
                    trace = json.loads(encoded)
                    stats = json.loads(serialize(metrics))
                    if windows and ready:
                        audit.check(
                            trace == original and stats == case["ppo"],
                            "RL-F replay drift",
                        )
                    audit.check(
                        trace["frames"][0] == original["frames"][0],
                        "different initial frame",
                    )
                    actions = trace["actions"]
                    audit.check_policy("F", "ppo", actions, {"ppo": policy})
                    residuals = verify(report, trace, stats)
                    actor_fn = audit.task.actor(policy, "F")
                    reference = original["actions"]
                    yield dict(
                        archive=report["id"],
                        training_seed=report["training_seed"],
                        seed=seed,
                        delta_km=report["settings"]["delta_km"],
                        windows=windows,
                        ready=ready,
                        original_sha256=hashlib.sha256(raw).hexdigest(),
                        replay_sha256=hashlib.sha256(encoded).hexdigest(),
                        frames=len(trace["frames"]),
                        decisions=len(actions),
                        changed_on_original=sum(
                            actor_fn(a["observation"]) != a["choice"] for a in reference
                        ),
                        changed_in_loop=sum(
                            a["choice"] != b["choice"]
                            for a, b in zip(actions, reference, strict=True)
                        ),
                        **stats,
                        **residuals,
                    )
    finally:
        env.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archives", nargs="+", type=Path)
    parser.add_argument("--csv", type=Path, required=True)
    options = parser.add_mutually_exclusive_group()
    options.add_argument(
        "--mission-inputs",
        action="store_true",
        help="RL-F only. Independently remove the derived decision-window and ready-data inputs.",
    )
    options.add_argument(
        "--omit-training-tail",
        action="store_true",
        help="RL-A only. Retrain without the extra high-power cost, then evaluate on the full score.",
    )
    args = parser.parse_args()
    out = []
    for path in args.archives:
        if args.mission_inputs:
            out.extend(mission_inputs(path))
        else:
            out.extend(pairs(path, args.omit_training_tail))
        print(path.stem, len(out), "paired", flush=True)
    audit.write_table(args.csv, out)


if __name__ == "__main__":
    main()

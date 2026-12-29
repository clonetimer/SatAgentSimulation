"""V5 P5.2 controlled experiment. Both branches use ConstellationTasking."""

from importlib.metadata import version
from statistics import mean

if __package__:
    from .learning_constellation import (
        Fleet,
        OpportunityEnv,
        curriculum,
        pressure_rules,
        sim,
        summarize,
        training_summary,
    )
    from .learning_distributed import DistributedPolicy
    from .learning_joint_policy import JointPolicy
    from .learning_ppo import PPOController, progress
    from .learning_protocol import STATUS, INTENT
    from .learning_team import imaging_stats, fleet_stats
else:
    from learning_constellation import (
        Fleet,
        OpportunityEnv,
        curriculum,
        pressure_rules,
        sim,
        summarize,
        training_summary,
    )
    from learning_distributed import DistributedPolicy
    from learning_joint_policy import JointPolicy
    from learning_ppo import PPOController, progress
    from learning_protocol import STATUS, INTENT
    from learning_team import imaging_stats, fleet_stats


FORMAT = "v5-distributed-1"


def configuration(count):
    if count not in (2, 3, 4):
        raise ValueError("P5.2 supports two to four satellites")
    return {n: -4.0 * k for k, n in enumerate("ABCD"[:count])}


def simulate(
    controller, steps, phases, number, level, profile, training=False, update=False
):
    limits = (
        pressure_rules.constraints(profile, steps * 60) if profile != "normal" else None
    )
    fleet = Fleet(
        steps,
        number,
        level,
        phases=phases,
        pressure=limits,
        local=isinstance(controller, DistributedPolicy),
    )
    try:
        if tuple(fleet.native.agents) != tuple(phases):
            raise RuntimeError("Each native satellite must be an independent agent")
        record = fleet.rollout(controller, training=training, update=update)
        imaging_stats(record)
        return dict(fleet.case, targets=fleet.locals["A"].targets), record
    finally:
        fleet.close()


def check_reset(a, b):
    if a["members"].keys() != b["members"].keys():
        raise RuntimeError("Different fleets")
    for n, member in a["members"].items():
        peer = b["members"][n]
        if member["frames"][0] != peer["frames"][0] or any(
            member[k] != peer[k] for k in ("targets", "orbit", "pass_budget")
        ):
            raise RuntimeError(f"Different initial state for {n}")


def diagnostics(record):
    steps = record["frames"][1:]
    return dict(
        payload_bytes=sum(f["decision"]["payload_bytes"] for f in steps),
        free_agents=sum(f["decision"]["free_agents"] for f in steps),
        claimed=sum(
            reason == "claimed"
            for m in record["members"].values()
            for f in m["frames"][1:]
            for reason in f["decision"]["excluded"].values()
        ),
        radio_conflicts=sum(
            sum(
                m["frames"][i]["decision"]["valid"][1]
                for m in record["members"].values()
            )
            > 1
            for i in range(1, len(steps) + 1)
        ),
    )


def train(actor, seed, episodes, steps, phases, reference, control):
    local = DistributedPolicy(actor, seed)
    central = JointPolicy(
        actor, seed, control["weights"] if control else None, feedback=True
    )
    initial_weights = local.snapshot()
    history = []
    central_scores = list(control["scores"]) if control else []
    progress(0)
    for i in range(episodes):
        number = seed + i + 1
        level = curriculum(i, episodes)
        profile = pressure_rules.course(i, episodes)
        update = (i + 1) % 6 == 0 or i + 1 == episodes
        case, record = simulate(
            local, steps, phases, number, level, profile, True, update
        )
        if not control:
            reference_case, central_record = simulate(
                central, steps, phases, number, level, profile, True, update
            )
            if case != reference_case:
                raise RuntimeError("Training mission mismatch")
            check_reset(record, central_record)
            central_scores.append(central_record["score"])
        history.append(
            dict(
                seed=number,
                level=level,
                profile=profile,
                targets=len(case["targets"]),
                completion=record["completion"],
                high_completion=record["high_completion"],
                score=record["score"],
                **training_summary(record),
                **diagnostics(record),
            )
        )
        progress(i + 1)
    if local.batch or central.batch or len(central_scores) != episodes:
        raise RuntimeError("Incomplete training run")
    return dict(
        format=FORMAT,
        p4=reference,
        phase_deg=phases,
        curriculum=history,
        initial_weights=initial_weights,
        weights=local.snapshot(),
        central=dict(
            weights=central.snapshot(),
            scores=central_scores,
            source=control["source"] if control else None,
        ),
    )


def distributed_experiment(
    seed,
    episodes,
    steps,
    *,
    fleet_size=2,
    reference=None,
    frozen=None,
    samples=None,
    pressure="normal",
    with_solver=False,
    solver_references=None,
    with_delivery=False,
):
    if bool(episodes) == bool(frozen):
        raise ValueError("Choose training or frozen evaluation")
    if with_delivery:
        if not with_solver or not frozen:
            raise ValueError("Delivery comparison requires frozen P5.2 and solver")
        if __package__:
            from .learning_priority import aggregate, comparison
        else:
            from learning_priority import aggregate, comparison
    if with_solver:
        if not frozen:
            raise ValueError("Schedule comparison requires frozen P5.2 weights")
        if __package__:
            from .learning_planner import solve_pair, summarize_benchmark
        else:
            from learning_planner import solve_pair, summarize_benchmark
    phases = configuration(fleet_size)
    if frozen:
        if (
            frozen["format"] != FORMAT
            or frozen["phase_deg"] != phases
            or len(frozen["central"]["scores"]) != len(frozen["curriculum"])
        ):
            raise ValueError("Incompatible distributed policy")
        reference = frozen["p4"]
    env = OpportunityEnv(steps)
    try:
        control = None
        if reference:
            if "central" in reference:
                control = reference["central"]
                reference = reference["p4"]
                if fleet_size != 2 or frozen:
                    raise ValueError("Only dual-satellite training can import P5.1")
            actor = PPOController(env, seed, reference["ppo"])
        else:
            prior = sim.experiment(seed, episodes, steps, "ppo")["policy"]
            actor = PPOController(env, seed, None)
            actor.train_dynamic(seed, episodes, prior["direct"])
            reference = dict(
                id=None, seed=seed, episodes=episodes, ppo=actor.snapshot()
            )
        head = actor.model.policy
        policy = frozen or train(
            head, seed, episodes, steps, phases, reference, control
        )
        policies = {
            "baseline": JointPolicy(
                head, seed, policy["central"]["weights"], feedback=True
            ),
            "learned": DistributedPolicy(
                head, seed, policy["weights"], delivery=with_delivery
            ),
        }
        if with_delivery:
            policies["original"] = DistributedPolicy(head, seed, policy["weights"])
        if frozen and not with_solver:
            policies["initial"] = DistributedPolicy(
                head, seed, policy["initial_weights"]
            )
        offset = 31 if frozen else 1001
        pairs = []
        numbers = samples or [seed, *range(seed + offset, seed + offset + 9)]
        if solver_references is not None and (
            not with_solver or len(numbers) != len(solver_references)
        ):
            raise ValueError("Unpaired solver references")
        for number in numbers:
            pair = dict(seed=number)
            for key, controller in policies.items():
                case, run = simulate(controller, steps, phases, number, 3, pressure)
                if key == "baseline":
                    pair["case"] = case
                else:
                    if pair["case"] != case:
                        raise RuntimeError("Independent mission mismatch")
                    check_reset(pair["baseline"], run)
                    run["coordination"] = diagnostics(run)
                pair[key] = run
            if with_solver:
                saved = solver_references[len(pairs)] if solver_references else None
                solve_pair(pair, steps, phases, saved)
                if with_delivery:
                    pair["delivery"] = comparison(pair)
            pairs.append(pair)
        if (
            policies["learned"].snapshot() != policy["weights"]
            or (with_delivery and policies["original"].snapshot() != policy["weights"])
            or policies["baseline"].snapshot() != policy["central"]["weights"]
            or (
                "initial" in policies
                and policies["initial"].snapshot() != policy["initial_weights"]
            )
        ):
            raise RuntimeError("Frozen head changed during evaluation")
        stats = {
            k: dict(summarize(pairs, k), **fleet_stats([p[k] for p in pairs]))
            for k in [*policies, *(("traditional", "planner") if with_solver else ())]
        }
        if with_solver:
            stats["optimization"] = summarize_benchmark(pairs)
            if with_delivery:
                stats["delivery"] = aggregate(pairs)
            volume = [{"plan": p[p["benchmark"]["quantity_plan"]]} for p in pairs]
            stats["quantity"] = dict(
                summarize(volume, "plan"), **fleet_stats([p["plan"] for p in volume])
            )
        gains = [p["learned"]["score"] - p["baseline"]["score"] for p in pairs]
        stats.update(
            count=len(pairs),
            wins=sum(g > 1e-9 for g in gains),
            ties=sum(abs(g) <= 1e-9 for g in gains),
            losses=sum(g < -1e-9 for g in gains),
            mean_gain=mean(gains),
        )
        first = pairs[0]["case"]
        return dict(
            task="distributed",
            comparison="centralized",
            fleet_size=fleet_size,
            pressure=pressure,
            version=version("bsk-rl"),
            steps=steps,
            training=[] if frozen else [r["score"] for r in policy["curriculum"]],
            policy=policy,
            mission=dict(
                epoch=sim.EPOCH,
                targets=first["targets"],
                stations=first["stations"],
                phase_deg=phases,
                min_elevation_deg=10,
                satellite=sim.target_args(first["targets"]),
                receivers=1,
                framework=dict(
                    environment="ConstellationTasking",
                    agents=list(phases),
                    communication="NoCommunication",
                    baseline_communication="FreeCommunication",
                    image_reward="UniqueImageReward",
                    decision_s=60,
                ),
                algorithm="shared local PPO / centralized value baseline",
                messages=dict(
                    status_bytes=STATUS.size,
                    intent_bytes=INTENT.size,
                    reliable=True,
                    latency_s=0,
                    energy_modeled=False,
                ),
            ),
            evaluation=stats,
            holdouts=pairs[1:],
            **pairs[0],
        )
    finally:
        env.close()

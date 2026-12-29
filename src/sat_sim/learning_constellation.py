"""P5 cooperative imaging. One BSK-RL world and one ledger per spacecraft."""

from dataclasses import asdict, replace
from types import SimpleNamespace

import numpy as np
from bsk_rl import ConstellationTasking, comm

if __package__:
    from . import learning_v5 as sim
    from .learning_opportunities import (
        EventSatellite,
        OpportunityEnv,
        curriculum,
        orbit_elements,
        scenario,
        summarize,
    )
    from .learning_reserve import PassBudget
    from . import learning_pressure as pressure_rules
    from .learning_delivery import select_partition
    from .learning_feedback import ServiceTracker, assign_team_credit, training_summary
else:
    import learning_v5 as sim
    from learning_opportunities import (
        EventSatellite,
        OpportunityEnv,
        curriculum,
        orbit_elements,
        scenario,
        summarize,
    )
    from learning_reserve import PassBudget
    import learning_pressure as pressure_rules
    from learning_delivery import select_partition
    from learning_feedback import ServiceTracker, assign_team_credit, training_summary


PHASES = {"A": 0.0, "B": -4.0}


def budget_record(budget):
    """Use the same eclipse interval representation before and after JSON replay."""
    return dict(asdict(budget), shadow=list(budget.shadow))


class FleetSatellite(EventSatellite):
    def _disable_image_event(self):
        # ConstellationTasking deletes any named terminal events again at
        # the horizon. Clear the stale handle as soon as we cancel the event.
        super()._disable_image_event()
        self._image_event_name = None


class ReservedView(OpportunityEnv):
    """Keep geometric visibility in raw observations. Gate transmitter use separately."""

    def action_masks(self):
        mask = super().action_masks()
        if not self.run.frames[-1]["receiver_open"]:
            mask[1] = False
        return mask

    def common_features(self):
        features = super().common_features()
        f = self.run.frames[-1]
        now = f["seconds"]
        f["receiver_open"] = pressure_rules.receiver_open(self.slots_s, now)
        if not f["receiver_open"]:
            features[5:8] = [0, 0, 0]
        # Project the local policy's contact inputs onto its booked access.
        upcoming = [
            (max(now, a), min(b, now + 1200))
            for a, b in self.passes
            if b > now and a < now + 1200
        ]
        features[3] = (upcoming[0][0] - now) / 1200 if upcoming else 1
        features[4] = sum(b - a for a, b in upcoming) / 1200
        return features


class Fleet:
    def __init__(self, steps, seed, level, *, pressure=None, phases=None, local=False):
        self.steps = steps
        self.case = case = scenario(seed, steps, level, pressure=pressure)
        self.slots_s = pressure["slots_s"] if pressure else None
        self.orbits = {}
        spacecraft = []
        self.local = local
        for index, (name, offset) in enumerate((phases or PHASES).items()):
            orbit = dict(case["orbit"])
            orbit["phase_deg"] += offset
            self.orbits[name] = orbit
            sat = FleetSatellite(
                name,
                obs_type=dict,
                max_generation_duration_beyond_initial=0,
                sat_args=dict(
                    sim.target_args(case["targets"]),
                    oe=orbit_elements(orbit),
                    storedCharge_Init=case["initial_soc"]
                    * sim.SURVEY_ARGS["batteryStorageCapacity"],
                ),
            )
            # GroundStationDynModel appends an access message per spacecraft.
            sat.station_index = index
            spacecraft.append(sat)
        self.native = ConstellationTasking(
            satellites=spacecraft,
            scenario=sim.MissionTargets(case["targets"]),
            # No implicit merging of native UniqueImageStore contents for the
            # local actors. The explicit reservation packets are their only link.
            communicator=comm.NoCommunication() if local else comm.FreeCommunication(),
            rewarder=sim.MissionImageReward(),
            failure_penalty=0.0,
            time_limit=steps * 60,
            max_step_duration=60,
            world_args=dict(
                utc_init=sim.EPOCH,
                groundStationsData=case["stations"],
                gsMinimumElevation=np.radians(10.0),
            ),
        )
        self.locals = {}
        self.states = {}
        self.budgets = {}
        try:
            observations, _ = self.native.reset(seed=seed)
            for sat in self.native.satellites:
                name = sat.name
                targets = [dict(job) for job in case["targets"]]
                cls = ReservedView if pressure else OpportunityEnv
                view = self.locals[name] = cls(steps, targets=targets)
                view.native = SimpleNamespace(
                    satellite=sat, scenario=self.native.scenario
                )
                view.stations = case["stations"]
                if pressure:
                    natural = pressure_rules.narrow_windows(
                        sat.opportunities, pressure["window_fraction"]
                    )
                    for job in targets:
                        job["physical_access_s"] = natural.get(job["id"])
                    view.slots_s = self.slots_s
                    budget = PassBudget.from_env(view)
                    view.passes = pressure_rules.booked_passes(
                        budget.windows, self.slots_s
                    )
                    self.budgets[name] = replace(budget, windows=view.passes)
                else:
                    self.budgets[name] = PassBudget.from_env(view)
                self.states[name] = view.bind(observations[name], allow_missing=True)
        except BaseException:
            self.native.close()
            raise

    def close(self):
        self.native.close()

    def advance(self, choices, trace):
        commands, planned = {}, {}
        interval = 60
        for name, view in self.locals.items():
            op, job, limit = view.prepare(choices[name])
            planned[name] = op, job
            commands[name] = view.run.sites[job["id"]] if job else op
            interval = min(interval, limit)
            if key := trace[name].get("partition"):
                duration = select_partition(
                    view.native.satellite,
                    self.selectors[name],
                    view.run.frames[-1],
                    key,
                    self.budgets[name].rate_mbit_s,
                )
                interval = min(interval, duration)
        if self.slots_s:
            # End both native actions at booking edges, including an in-flight
            # downlink. Never prorate or discard data after the simulator steps.
            now = next(iter(self.locals.values())).run.frames[-1]["seconds"]
            interval = pressure_rules.next_boundary(self.slots_s, now, interval)
        self.native.simulator.max_step_duration = interval
        observations, rewards, terminated, truncated, infos = self.native.step(commands)
        for name, view in self.locals.items():
            result = (
                observations[name],
                rewards[name],
                terminated[name],
                truncated[name],
                infos[name],
            )
            view.run.record(result, *planned[name])
            if key := trace[name].get("partition"):
                prev, current = view.run.frames[-2:]
                if (
                    prev["buffers"][key] - current["buffers"][key]
                    != current["downlinked_mbit"]
                ):
                    raise RuntimeError("Unexpected native transmitter partition")
            if self.slots_s:
                prev, current = view.run.frames[-2:]
                if current["seconds"] > now + interval or (
                    current["downlinked_mbit"] and not prev["receiver_open"]
                ):
                    raise RuntimeError("Native step crossed a receiver booking")
            self.states[name] = view.finish(choices[name])[0]
        return any(terminated.values()) or any(truncated.values())

    def rollout(self, controller, training=False, update=False):
        if __package__:
            from .learning_team import team_frame
        else:
            from learning_team import team_frame

        jobs = self.case["targets"]
        if self.local != getattr(controller, "distributed", False):
            raise ValueError("Policy and native communication mode disagree")
        if self.local:
            controller.reset(self.budgets, jobs)
        feedback = getattr(controller, "feedback", False)
        if feedback:
            self.tracker = ServiceTracker(self.budgets)
        if getattr(controller, "shared", False):
            from Basilisk.architecture import messaging

            self.selectors = {}
            for n, view in self.locals.items():
                tx = view.native.satellite.dynamics.transmitter
                msg = self.selectors[n] = messaging.DataStorageStatusMsg()
                tx.storageUnitInMsgs[0].subscribeTo(msg)
        deadlines = {
            job["id"]: max(view.targets[i]["end_s"] for view in self.locals.values())
            for i, job in enumerate(jobs)
        }

        def latest():
            return {n: v.run.frames[-1] for n, v in self.locals.items()}

        frames = [team_frame(latest(), jobs, deadlines)]
        trajectory = []
        while True:
            choices, trace, decision, transition = controller.choose(self, training)
            done = self.advance(choices, trace)
            local = latest()
            for name, frame in local.items():
                frame["decision"] = trace[name]
                # Expiry, pending and delivery are settled only in the global ledger.
                for key in ("expired", "pending", "delivery"):
                    del frame["reward_terms"][key]
                frame["reward"] = sum(frame["reward_terms"].values())
            f = team_frame(local, jobs, deadlines, frames[-1])
            f["decision"] = decision
            if f["duration_s"] <= 0:
                raise RuntimeError("Non-advancing constellation clock")
            if feedback:
                closed = self.tracker.after(frames[-1]["seconds"], local)
                if closed:
                    f["contacts_closed"] = closed
                if self.local:
                    controller.record(frames[-1]["seconds"], local)
            if training:
                trajectory.append(
                    (
                        transition,
                        f["reward"],
                        f["duration_s"],
                        frames[-1]["seconds"] / (60 * self.steps),
                    )
                )
            frames.append(f)
            if done:
                break
        members = {
            n: dict(
                frames=view.run.frames,
                targets=view.targets,
                orbit=self.orbits[n],
                pass_budget=budget_record(self.budgets[n]),
            )
            for n, view in self.locals.items()
        }
        extra = {}
        if feedback:
            extra["credit"] = assign_team_credit(frames, members, jobs)
            if training:
                trajectory = [
                    (transition, f["training_credit"], duration, fraction)
                    for (transition, _, duration, fraction), f in zip(
                        trajectory, frames[1:], strict=True
                    )
                ]
        if training:
            controller.train_episode(trajectory, update)
        return dict(
            frames=frames,
            members=members,
            deadlines=deadlines,
            terminated=any(v.run.terminated for v in self.locals.values()),
            truncated=all(v.run.truncated for v in self.locals.values()),
            score=sum(f["reward"] for f in frames),
            image_score=sum(f["image_reward"] for f in frames),
            **extra,
            **sim.task_metrics(jobs, frames),
        )


def cooperative_experiment(
    seed,
    episodes,
    steps,
    *,
    frozen=None,
    reference=None,
    samples=None,
    comparison="p4",
    pressure="normal",
    resource_course=False,
    feedback_course=False,
    benchmarks=None,
):
    from importlib.metadata import version

    if __package__:
        from .learning_dispatch import DispatchPolicy
        from .learning_joint_policy import JointPolicy
        from .learning_ppo import PPOController, progress
        from .learning_team import imaging_stats, fleet_stats
    else:
        from learning_dispatch import DispatchPolicy
        from learning_joint_policy import JointPolicy
        from learning_ppo import PPOController, progress
        from learning_team import imaging_stats, fleet_stats

    if bool(episodes) == bool(frozen):
        raise ValueError("Choose training or frozen evaluation")
    if comparison not in ("p4", "v4_dispatch") or (episodes and comparison != "p4"):
        raise ValueError("P5.1 requires a frozen dual-satellite policy")
    resource_course = resource_course or feedback_course
    if resource_course and episodes:
        comparison = "v4_dispatch"
    if pressure != "normal" and comparison != "v4_dispatch":
        raise ValueError("Resource constraints require paired fleet evaluation")
    limits = (
        pressure_rules.constraints(pressure, steps * 60)
        if pressure != "normal"
        else None
    )
    if frozen:
        if (
            frozen["format"]
            not in ("v5-cooperative-1", "v5-cooperative-2", "v5-cooperative-3")
            or frozen["phase_deg"] != PHASES
        ):
            raise ValueError("Incompatible constellation policy")
        feedback_course = frozen["format"] == "v5-cooperative-3"
        resource_course = feedback_course or frozen["format"] == "v5-cooperative-2"
        reference = frozen["p4"]
    if benchmarks and not (frozen and resource_course and comparison == "v4_dispatch"):
        raise ValueError("Benchmarks are for independent paired evaluation only")
    env = OpportunityEnv(steps)
    try:
        if not reference:
            prior = sim.experiment(seed, episodes, steps, "ppo")["policy"]
            actor = PPOController(env, seed, None)
            actor.train_dynamic(seed, episodes, prior["direct"])
            reference = dict(
                id=None, seed=seed, episodes=episodes, ppo=actor.snapshot()
            )
        else:
            actor = PPOController(env, seed, reference["ppo"])
        controller = JointPolicy(
            actor.model.policy,
            seed,
            frozen and frozen["weights"],
            shared=resource_course,
            feedback=feedback_course,
        )
        initial_weights = (
            frozen.get("initial_weights") if frozen else controller.snapshot()
        )
        if feedback_course and not initial_weights:
            raise ValueError("Missing pre-training weights")
        scores = []
        history = []
        for i in range(episodes):
            level = curriculum(i, episodes)
            load = pressure_rules.course(i, episodes) if resource_course else "normal"
            conditions = (
                pressure_rules.constraints(load, steps * 60)
                if load != "normal"
                else None
            )
            fleet = Fleet(steps, seed + i + 1, level, pressure=conditions)
            try:
                record = fleet.rollout(
                    controller,
                    training=True,
                    update=(i + 1) % (6 if feedback_course else 4) == 0
                    or i + 1 == episodes,
                )
                scores.append(record["score"])
                if resource_course:
                    history.append(
                        dict(
                            seed=seed + i + 1,
                            level=level,
                            profile=load,
                            targets=len(fleet.case["targets"]),
                            completion=record["completion"],
                            high_completion=record["high_completion"],
                            score=record["score"],
                            **(training_summary(record) if feedback_course else {}),
                        )
                    )
                progress(i + 1)
            finally:
                fleet.close()
        policy = dict(
            format="v5-cooperative-2" if resource_course else "v5-cooperative-1",
            p4=reference,
            weights=controller.snapshot(),
            phase_deg=PHASES,
        )
        if resource_course:
            policy["curriculum"] = frozen["curriculum"] if frozen else history
        initial = None
        if feedback_course:
            policy.update(format="v5-cooperative-3", initial_weights=initial_weights)
            if frozen and comparison == "v4_dispatch":
                initial = JointPolicy(
                    actor.model.policy, seed, initial_weights, feedback=True
                )
        pairs = []
        env.set_task(3)
        offset = 1001 if episodes else 31
        for i, number in enumerate(
            samples or [seed, *range(seed + offset, seed + offset + 9)]
        ):
            if benchmarks:
                archived = benchmarks[i]
                if number != archived["seed"]:
                    raise ValueError("Different benchmark seed")
                case, baseline = archived["case"], archived["baseline"]
            elif comparison == "v4_dispatch":
                traditional = Fleet(steps, number, 3, pressure=limits)
                try:
                    baseline = traditional.rollout(DispatchPolicy())
                    case = dict(
                        traditional.case, targets=traditional.locals["A"].targets
                    )
                finally:
                    traditional.close()
            else:
                baseline = actor.evaluate(number, supervisor=PassBudget.from_env)
                case = env.case
                env.close()
            fleet = Fleet(steps, number, 3, pressure=limits)
            try:
                if dict(fleet.case, targets=fleet.locals["A"].targets) != case:
                    raise RuntimeError("Different missions in paired evaluation")
                if comparison == "v4_dispatch":
                    for n, view in fleet.locals.items():
                        same = baseline["members"][n]
                        if (
                            view.targets != same["targets"]
                            or fleet.orbits[n] != same["orbit"]
                            or view.run.frames[0] != same["frames"][0]
                            or budget_record(fleet.budgets[n]) != same["pass_budget"]
                        ):
                            raise RuntimeError(f"Different spacecraft {n} at reset")
                elif fleet.locals["A"].run.frames[0] != baseline["frames"][0]:
                    raise RuntimeError("P5 spacecraft A must match P4 exactly at reset")
                learned = fleet.rollout(controller)
            finally:
                fleet.close()
            for record in [baseline, learned]:
                imaging_stats(record)
            controls = {}
            if initial is not None:
                # Compare the trained head with its exact starting point on a
                # fresh simulator. No contact history crosses a case boundary.
                untrained = Fleet(steps, number, 3, pressure=limits)
                try:
                    if (
                        dict(untrained.case, targets=untrained.locals["A"].targets)
                        != case
                    ):
                        raise RuntimeError("Pre-training control case mismatch")
                    for n, view in untrained.locals.items():
                        member = learned["members"][n]
                        if (
                            view.run.frames[0] != member["frames"][0]
                            or untrained.orbits[n] != member["orbit"]
                            or budget_record(untrained.budgets[n])
                            != member["pass_budget"]
                        ):
                            raise RuntimeError("Pre-training spacecraft mismatch")
                    controls["initial"] = untrained.rollout(initial)
                    imaging_stats(controls["initial"])
                finally:
                    untrained.close()
            pairs.append(
                dict(
                    seed=number,
                    case=case,
                    baseline=baseline,
                    learned=learned,
                    **controls,
                    **(dict(previous=archived["learned"]) if benchmarks else {}),
                )
            )
        gains = np.array(
            [r["learned"]["score"] - r["baseline"]["score"] for r in pairs]
        )
        stats = {
            k: dict(summarize(pairs, k), **fleet_stats([r[k] for r in pairs]))
            for k in ("baseline", "previous", "initial", "learned")
            if k in pairs[0]
        }
        stats.update(
            count=len(pairs),
            wins=int((gains > 1e-9).sum()),
            losses=int((gains < -1e-9).sum()),
            ties=int((abs(gains) <= 1e-9).sum()),
            mean_gain=float(gains.mean()),
        )
        first = pairs[0]["case"]
        return dict(
            task="cooperative",
            comparison=comparison,
            **(dict(pressure=pressure) if limits else {}),
            version=version("bsk-rl"),
            steps=steps,
            training=scores,
            policy=policy,
            mission=dict(
                epoch=sim.EPOCH,
                targets=first["targets"],
                stations=first["stations"],
                phase_deg=PHASES,
                min_elevation_deg=10,
                satellite=sim.target_args(first["targets"]),
                framework=dict(
                    environment="ConstellationTasking",
                    communication="FreeCommunication",
                    image_reward="UniqueImageReward",
                    decision_s=60,
                ),
                algorithm="joint PPO-Clip / contact feedback and delayed credit"
                if feedback_course
                else "joint PPO-Clip / shared receiver"
                if resource_course
                else "joint PPO-Clip",
                receivers=1,
            ),
            evaluation=stats,
            holdouts=pairs[1:],
            **pairs[0],
        )
    finally:
        env.close()

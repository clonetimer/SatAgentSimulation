"""Isolated BSK-RL single-satellite experiments. Run as a script."""

import json
import sys
from importlib.metadata import version

import numpy as np
from bsk_rl import SatelliteTasking, act, obs, sats, scene
from bsk_rl.data.unique_image_data import UniqueImageReward, UniqueImageStore
from bsk_rl.scene.targets import Target
from bsk_rl.sim import dyn, fsw


class EnergySatellite(sats.Satellite):
    dyn_type = dyn.BasicDynamicsModel
    fsw_type = fsw.BasicFSWModel
    observation_spec = [obs.Time()]
    action_spec = [act.Charge(duration=60), act.NadirPoint(duration=60)]


class SurveySatellite(sats.Satellite):
    dyn_type = (dyn.ContinuousImagingDynModel, dyn.GroundStationDynModel)
    fsw_type = fsw.ContinuousImagingFSWModel
    observation_spec = [obs.Time()]
    action_spec = [
        act.Charge(duration=60),
        act.Scan(duration=60),
        act.Downlink(duration=60),
    ]


# A repeatable training corridor. Access comes from Basilisk ground locations,
# not scheduled contact times. Randomize orbital phase at each seeded reset.
STATIONS = [
    dict(name="GS1", lat=26.29, long=22.57, elev=0),
    dict(name="GS2", lat=50.64, long=99.78, elev=0),
    dict(name="GS3", lat=0.0, long=170.0, elev=0),
]
EPOCH = "2024 MAR 20 12:00:00.000 (UTC)"
STORAGE_MBIT = 2400
SURVEY_ARGS = dict(
    panelArea=0.23,
    basePowerDraw=-22.0,
    batteryStorageCapacity=80 * 3600,
    dataStorageCapacity=STORAGE_MBIT * 10**6,
    instrumentBaudRate=4e6,
    transmitterBaudRate=-16e6,
    transmitterPacketSize=-4e6,
)


# Latitude, longitude, opening and closing minute, priority (1/2/3).
CATALOG = [
    (10, 10, 0, 3, 1),
    (15, 13, 0, 4, 3),
    (21, 17, 3, 6, 2),
    (25, 21, 3, 7, 3),
    (48, 54, 17, 19, 1),
    (50, 65, 17, 20, 3),
    (51, 78, 20, 23, 2),
    (51, 89, 20, 24, 3),
    (18, 155, 38, 41, 1),
    (13, 161, 38, 42, 3),
    (7, 166, 39, 46, 2),
    (2, 169, 41, 48, 3),
]
IMAGE_MBIT = 160


def target_list(steps):
    return [
        dict(
            id=f"T{i}",
            lat=lat,
            lon=lon,
            start_s=start * 60,
            end_s=end * 60,
            priority=priority,
            value=(1, 3, 6)[priority - 1],
        )
        for i, (lat, lon, start, end, priority) in enumerate(CATALOG, 1)
        if end <= steps
    ]


class MissionTargets(scene.UniformTargets):
    """Let BSK-RL register the fixed benchmark instead of sampling new sites."""

    def __init__(self, jobs):
        super().__init__(n_targets=len(jobs))
        self.jobs = jobs

    def regenerate_targets(self):
        if __package__:
            from .learning_target import surface
        else:
            from learning_target import surface
        self.targets = [
            Target(job["id"], surface(job["lat"], job["lon"]), job["value"])
            for job in self.jobs
        ]


class MissionImageStore(UniqueImageStore):
    def get_log_state(self):
        # One exclusive action per step. A positive total delta detects an
        # image in any partition, including after a partial downlink.
        return float(self.satellite.dynamics.storage_level)


class MissionImageReward(UniqueImageReward):
    data_store_type = MissionImageStore


def mission_frame(observation):
    state = observation["state"]
    r = state["r_BN_N"]
    cosine = np.dot(-state["axis_N"], r) / np.linalg.norm(r)
    return dict(
        observation={k: np.asarray(v).tolist() for k, v in state.items()},
        position=r.tolist(),
        angle=float(np.degrees(np.arccos(np.clip(cosine, -1, 1)))),
        storage_mbit=float(state["storage_level"]) / 1e6,
        visible=[i for i, access in enumerate(state["access"], 1) if access],
        soc=float(state["battery_charge_fraction"]),
    )


class TargetSatellite(sats.ImagingSatellite):
    dyn_type = (dyn.ImagingDynModel, dyn.GroundStationDynModel)
    observation_spec = [
        obs.SatProperties(
            *(
                dict(prop=k)
                for k in (
                    "r_BN_N",
                    "r_BN_P",
                    "v_BN_P",
                    "battery_charge_fraction",
                    "storage_level",
                    "c_hat_H",
                )
            ),
            dict(prop="omega_BH_H", norm=0.03),
            dict(prop="axis_N", fn=lambda s: s.dynamics.BN[2]),
            dict(prop="axis_P", fn=lambda s: s.dynamics.BP[2]),
            dict(
                prop="access",
                fn=lambda s: np.array(
                    [
                        g.accessOutMsgs[getattr(s, "station_index", 0)].read().hasAccess
                        for g in s.dynamics.world.groundStations
                    ]
                ),
            ),
            name="state",
        )
    ]
    action_spec = [
        act.Charge(duration=60),
        act.Image(n_ahead_image=1, max_duration=60),
        act.Downlink(duration=60),
    ]

    def reset_pre_sim_init(self):
        # ImagingSatellite prepends its primary partition on each reset.
        self.buffer_name = self.sat_args["bufferNames"][0]
        super().reset_pre_sim_init()

    def task_target_for_imaging(self, target, **kwargs):
        self.buffer_name = target.name
        super().task_target_for_imaging(target, **kwargs)

    def enable_target_window(self, target, max_duration=None):
        # Retain fixed decision epochs. Native FSW checks visibility, while
        # the mission ledger detects acquisitions in all target partitions.
        self.update_timed_terminal_event(
            self.simulator.sim_time + max_duration, info=target.name
        )


def target_args(targets):
    return dict(
        SURVEY_ARGS,
        bufferNames=[t["id"] for t in targets],
        transmitterNumBuffers=len(targets),
        instrumentBaudRate=IMAGE_MBIT * 1e6,
        imageTargetMinimumElevation=np.radians(10.0),
    )


def task_metrics(targets, frames):
    done = frames[-1]["completed"]
    high = [t["id"] for t in targets if t["priority"] == 3]
    return dict(
        completion=len(done) / len(targets),
        high_completion=sum(i in done for i in high) / len(high),
    )


class MissionRun:
    """One BSK-RL episode with a common telemetry ledger for all target policies."""

    def __init__(self, env, observation, targets, steps, track_slew):
        self.env = env
        self.targets = targets
        self.steps = steps
        self.terminated = self.truncated = False
        self.logger = None
        self.observation = observation
        current = mission_frame(observation)
        current["image_reward"] = 0.0
        sites = {target.name: target for target in env.scenario.targets}
        ids = list(sites)
        current.update(
            seconds=0,
            action=None,
            reward=0.0,
            reward_terms={},
            target=None,
            collected_mbit=0.0,
            downlinked_mbit=0.0,
            total_downlinked_mbit=0.0,
            buffers=dict.fromkeys(ids, 0.0),
            completed=[],
            captured=[],
            plan=None,
        )
        self.frames = [current]
        self.sites = sites
        if track_slew:
            if __package__:
                from .learning_target import SlewLog
            else:
                from learning_target import SlewLog
            self.logger = SlewLog(env.satellite)

    @property
    def ready(self):
        current = self.frames[-1]
        now = current["seconds"]
        return [
            t
            for t in self.targets
            if t["start_s"] <= now < t["end_s"] and t["id"] not in current["captured"]
        ]

    def advance(self, action, active=None, plan=None, candidates=None, group=0):
        result = self.env.step(self.sites[active["id"]] if active else action)
        return self.record(result, action, active, plan, candidates, group)

    def record(self, result, action, active=None, plan=None, candidates=None, group=0):
        """Record one spacecraft after a single native step, including joint steps."""
        env, targets, steps = self.env, self.targets, self.steps
        sites = self.sites
        ids = list(sites)
        current = self.frames[-1]
        now = current["seconds"]
        ready = self.ready
        observation, image_reward, terminated, truncated, info = result
        after = mission_frame(observation)
        after["image_reward"] = float(image_reward)
        seconds = round(now + info["d_ts"], 6)
        raw = env.satellite.dynamics.storageUnit.storageUnitDataOutMsg.read()
        capture_s = seconds
        if hasattr(self, "storage_log"):
            log = self.storage_log
            samples = log.storageLevel / 1e6
            if len(samples) != seconds - now:
                raise RuntimeError("Storage samples do not span the decision interval")
            if after["storage_mbit"] > current["storage_mbit"]:
                capture_s = round(
                    float(log.times()[np.argmax(samples > current["storage_mbit"])])
                    * 1e-9,
                    6,
                )
                after["capture_s"] = capture_s
            after["storage_samples_mbit"] = samples.tolist()
            after["storage_start_s"] = round(float(log.times()[0]) * 1e-9, 6)
            log.clear()
        buffers = dict(zip(ids, [v / 1e6 for v in raw.storedData], strict=True))
        captured = list(current["captured"])
        completed = list(current["completed"])
        terms = survey_transition(current, after, action)
        terms.pop("delivery")
        terms.update(
            delivery=0.0, expired=0.0, pending=0.0, failure=-10 * int(terminated)
        )
        credits = [(group, sum(terms.values()))]
        for i, t in enumerate(targets):
            key = t["id"]
            delta = buffers[key] - current["buffers"][key]
            component = None
            if delta > 0:
                if (
                    t != active
                    or t not in ready
                    or capture_s > t["end_s"]
                    or key in captured
                    or delta != IMAGE_MBIT
                ):
                    raise RuntimeError(
                        f"Unexpected target capture {key}, {delta} Mbit, {now}..{capture_s}..{seconds}, {active}"
                    )
                captured.append(key)
            if delta < 0 and buffers[key] == 0:
                completed.append(key)
                component = "delivery"
                value = t["value"]
            elif now < t["end_s"] <= seconds and key not in captured:
                component = "expired"
                value = -0.25 * t["value"]
            elif (terminated or truncated or seconds >= steps * 60) and buffers[
                key
            ] > 0:
                component = "pending"
                value = -0.1 * t["value"]
            if component:
                terms[component] += value
                credits.append((i // 4, value))
        after.update(
            seconds=seconds,
            action=action,
            target=active["id"] if active else None,
            plan=plan,
            buffers=buffers,
            captured=captured,
            completed=completed,
            reward_terms=terms,
            reward=sum(terms.values()),
        )
        if self.logger is not None:
            self.logger.sample(after, action == 1, seconds - now)
            after["candidates"] = candidates or []
        self.observation = observation
        self.frames.append(after)
        self.terminated = bool(terminated)
        self.truncated = bool(truncated or (seconds >= steps * 60 and not terminated))
        return credits

    def result(self):
        frames = self.frames
        return dict(
            frames=frames,
            score=sum(f["reward"] for f in frames),
            terminated=self.terminated,
            truncated=self.truncated,
            image_score=sum(f["image_reward"] for f in frames),
            **task_metrics(self.targets, frames),
        )


def schedule(env, observation, targets, steps, learner, policy, joint=None):
    # Contextual bandit. Each pass selects a queue order and a transmission
    # rule. Credit follows the originating task, even across later contacts.
    run = MissionRun(env, observation, targets, steps, joint is not None)
    direct = joint is not None and policy in ("train", "learned")
    choices = {}
    returns = {}
    active = None
    for step in range(steps):
        current = run.frames[-1]
        now = current["seconds"]
        group = sum(now >= t["start_s"] for t in targets[4::4])
        if direct:
            choices[group] = (None, None)
            returns.setdefault(group, 0.0)
        if group not in choices:
            state = (group, int(current["soc"] >= 0.5))
            if policy == "baseline":
                plan = 0
            else:
                values = learner.table.get(state, np.zeros(4))
                if policy == "train":
                    # Balance exploration over the four schedules in each context.
                    counts = learner.visits.setdefault(state, np.zeros(4))
                    plan = int(
                        learner.rng.choice(np.flatnonzero(counts == counts.min()))
                    )
                    counts[plan] += 1
                else:
                    plan = int(np.argmax(values))
            choices[group] = (state, plan)
            returns[group] = 0.0
        plan = choices[group][1]
        ready = run.ready
        can_send = current["visible"] and current["storage_mbit"] > 0
        batch = (
            not direct
            and plan >= 2
            and ready
            and now + 120 < steps * 60
            and current["storage_mbit"] < 3 * IMAGE_MBIT
        )
        if direct:
            action, active, candidates = joint.decide(
                run.observation["state"],
                ready,
                current,
                steps * 60 - now,
                STATIONS,
                policy == "train",
            )
        elif current["soc"] < 0.35:
            action = 0
        elif can_send and not batch:
            action = 2
        elif ready:
            action = 1
            if active not in ready:
                active = min(
                    ready,
                    key=lambda t: (
                        -t["value"] if plan % 2 else 0,
                        t["end_s"],
                        -t["value"],
                    ),
                )
        else:
            action = 0
        if action != 1:
            active = None
        credits = run.advance(
            action, active, plan, candidates if direct else None, group
        )
        for index, value in credits:
            returns[index] += value
        if direct and policy == "train" and active:
            joint.update(run.frames[-1])
        if run.terminated or run.truncated:
            break
    if policy == "train" and not direct:
        for group, (state, plan) in choices.items():
            q = learner.table.setdefault(state, np.zeros(4))
            q[plan] += (returns[group] - q[plan]) / learner.visits[state][plan]
    return run.result()


def survey_environment(steps, targets=None):
    from bsk_rl.utils.orbital import random_orbit

    satellite_type = TargetSatellite if targets else SurveySatellite
    sat = satellite_type(
        "Survey",
        **({"obs_type": dict} if targets else {}),
        sat_args=dict(
            oe=lambda: random_orbit(
                i=51.6, a=6878.137, Omega=0, omega=0, f=np.random.uniform(-3, 3)
            ),
            **(target_args(targets) if targets else SURVEY_ARGS),
        ),
    )
    return SatelliteTasking(
        satellite=sat,
        **(
            {
                "scenario": MissionTargets(targets),
                "rewarder": MissionImageReward(),
                "failure_penalty": 0.0,
            }
            if targets
            else {}
        ),
        time_limit=steps * 60,
        max_step_duration=60,
        world_args=dict(
            utc_init=EPOCH,
            groundStationsData=STATIONS,
            gsMinimumElevation=np.radians(10.0),
        ),
    )


def survey_state(frame):
    stored = frame["storage_mbit"]
    return (
        int(frame["soc"] >= 0.35) + int(frame["soc"] >= 0.4),
        frame["angle"] <= 5,
        0 if not stored else 1 if stored < 960 else 2 if stored < STORAGE_MBIT else 3,
        bool(frame["visible"]),
    )


def survey_rule(frame):
    if frame["soc"] < 0.4:
        return 0
    if frame["visible"] and frame["storage_mbit"] > 0:
        return 2
    return int(frame["storage_mbit"] < STORAGE_MBIT)


def survey_actions(frame):
    # Keep a low-energy guard. Do not interrupt an ongoing scan to charge
    # above the reserve, or command a transmission with no data/contact.
    stored = frame["storage_mbit"]
    if frame["soc"] < 0.35:
        return [0]
    options = []
    if frame["soc"] < 0.4 or stored >= STORAGE_MBIT:
        options.append(0)
    if stored < STORAGE_MBIT:
        options.append(1)
    if stored > 0 and frame["visible"]:
        options.append(2)
    return options


def survey_transition(before, after, action):
    # Scan and transmit are mutually exclusive in this FSW model. Count only
    # actual changes, including partial passes and partial fills.
    delta = after["storage_mbit"] - before["storage_mbit"]
    received = max(0.0, -delta)
    after.update(
        collected_mbit=max(0.0, delta),
        downlinked_mbit=received,
        total_downlinked_mbit=before["total_downlinked_mbit"] + received,
    )
    return dict(
        delivery=received / 240,
        low_soc=-10 * max(0.0, 0.35 - after["soc"]),
        full=-0.1 * int(after["storage_mbit"] >= STORAGE_MBIT),
        idle_transmission=-0.25 * int(action == 2 and received == 0),
    )


def measure(env, survey):
    d = env.satellite.dynamics
    r = np.asarray(d.r_BN_N)
    # Scan uses +Z toward Earth. The original Hill task uses -X.
    axis = -d.BN[2] if survey else d.BN[0]
    cosine = np.dot(axis, r) / np.linalg.norm(r)
    frame = dict(
        soc=float(d.battery_charge_fraction),
        angle=float(np.degrees(np.arccos(np.clip(cosine, -1, 1)))),
        position=r.tolist(),
    )

    if survey:
        frame.update(
            storage_mbit=float(d.storage_level) / 1e6,
            visible=[
                i
                for i, g in enumerate(d.world.groundStations, 1)
                if g.accessOutMsgs[0].read().hasAccess
            ],
        )
    return frame


def pointing_state(frame):
    return int(frame["soc"] * 10), frame["angle"] <= 5


def experiment(
    seed, episodes, steps, task="pointing", frozen=None, *, checkpoint_eval=False
):
    extended = task == "ppo" and (
        episodes >= 300 or bool(frozen and "expert_samples" in frozen)
    )
    checkpoint = None
    # The isolated worker runs with -I, outside the server package.
    if __package__:
        from .tabular_q import TabularQ
    else:
        from pathlib import Path

        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from tabular_q import TabularQ
    joint = None
    ppo = None
    if task in ("joint", "ppo"):
        if __package__:
            from .learning_target import TargetPolicy
        else:
            from learning_target import TargetPolicy
        joint = TargetPolicy(seed, frozen["direct"] if frozen else None)
        if task == "joint":
            frozen = frozen["p1"] if frozen else None
        elif frozen is not None and episodes:
            raise ValueError("Cannot train during frozen evaluation")
    targets = target_list(steps) if task in ("targets", "joint", "ppo") else None
    survey = task == "survey" or bool(targets)
    state = survey_state if survey else pointing_state
    learner = TabularQ(seed, 4 if targets else 3 if survey else 2)
    learner.visits = {}
    q = learner.table
    if frozen is not None and task != "ppo":
        if episodes or not frozen:
            raise ValueError("Re-evaluation requires a saved policy and no training")
        for key, values in frozen.items():
            state_key = tuple(int(v) for v in key.split(":"))
            if (
                len(state_key) != (4 if survey and not targets else 2)
                or len(values) != learner.actions
            ):
                raise ValueError("Policy and task do not match")
            q[state_key] = np.asarray(values, dtype=float)
    env = (
        survey_environment(steps, targets)
        if survey
        else SatelliteTasking(
            satellite=EnergySatellite("Learner"),
            time_limit=steps * 60,
            max_step_duration=60,
        )
    )

    def episode(number, policy):
        observation, _ = env.reset(seed=number)
        if targets:
            return schedule(
                env,
                observation,
                targets,
                steps,
                learner,
                "train" if policy == "train_p1" else policy,
                None if policy == "train_p1" else joint,
            )
        current = measure(env, survey)
        if survey:
            current.update(
                collected_mbit=0.0,
                downlinked_mbit=0.0,
                total_downlinked_mbit=0.0,
                reward_terms={},
            )
        frames = [dict(current, seconds=0, action=None, reward=0)]
        elapsed = 0
        for _ in range(steps):
            fallback = survey_rule(current) if survey else int(current["soc"] >= 0.4)
            action = (
                fallback
                if policy == "baseline"
                else learner.choose(state(current), fallback, policy == "train")
            )
            if survey and action not in survey_actions(current):
                action = fallback
            _, _, terminated, truncated, info = env.step(action)
            elapsed += info["d_ts"]
            after = measure(env, survey)
            if survey:
                terms = survey_transition(current, after, action)
                terms["failure"] = -10 * int(terminated)
                after["reward_terms"] = terms
                reward = sum(terms.values())
            else:
                reward = float(action == 1 and after["angle"] <= 5)
                reward -= 10 * max(0, 0.35 - after["soc"])
                if terminated:
                    reward -= 10
            if policy == "train":
                learner.update(
                    state(current),
                    action,
                    reward,
                    state(after),
                    terminated or truncated,
                )
            frames.append(
                dict(after, seconds=round(elapsed, 6), action=action, reward=reward)
            )
            current = after
            if terminated or truncated:
                break
        return dict(
            frames=frames,
            score=sum(f["reward"] for f in frames),
            terminated=bool(terminated),
            truncated=bool(truncated),
        )

    try:
        if task == "ppo":
            if __package__:
                from .learning_mission import MissionEnv
                from .learning_target import assign_credit
                from .learning_ppo import PPOController
            else:
                from learning_mission import MissionEnv
                from learning_target import assign_credit
                from learning_ppo import PPOController

            def start_run(number):
                observation, _ = env.reset(seed=number)
                return MissionRun(env, observation, targets, steps, True)

            adapter = MissionEnv(
                start_run, targets, steps, STATIONS, STORAGE_MBIT, IMAGE_MBIT
            )
            ppo = PPOController(adapter, seed, frozen["ppo"] if frozen else None)
            # Keep the P2 reference identical to the 30-episode control.
            for i in range(min(30, episodes)):
                episode(seed + i + 1, "train")
            if extended and episodes:
                scores, checkpoint, expert_samples = ppo.train_extended(
                    seed, episodes, joint.model
                )
            else:
                scores = ppo.train(seed, episodes) if episodes else []
                if extended:
                    expert_samples = frozen["expert_samples"]
        else:
            if joint:
                for i in range(episodes):
                    episode(seed + i + 1, "train_p1")
            scores = [episode(seed + i + 1, "train")["score"] for i in range(episodes)]
        # Never use the longer training set for the initial holdout.
        offset = 1001 if extended and (episodes or checkpoint_eval) else 31
        # Keep the original evaluation as the first pair for archive compatibility.
        pairs = []
        for number in [seed, *range(seed + offset, seed + offset + 9)]:
            baseline = episode(number, "baseline")
            learned = ppo.evaluate(number) if ppo else episode(number, "learned")
            if baseline["frames"][0] != learned["frames"][0]:
                raise RuntimeError("Evaluation state mismatch")
            if extended:
                assign_credit(learned["frames"], targets)
            pair = dict(seed=number, baseline=baseline, learned=learned)
            if joint:
                reference = "p2" if ppo else "p1"
                pair[reference] = episode(number, "learned" if ppo else "p1")
                if pair[reference]["frames"][0] != baseline["frames"][0]:
                    raise RuntimeError("Reference initial state mismatch")
            pairs.append(pair)
        gains = np.array(
            [p["learned"]["score"] - p["baseline"]["score"] for p in pairs]
        )
        result = dict(
            task=task,
            holdouts=pairs[1:],
            evaluation=dict(
                count=len(pairs),
                mean_gain=float(gains.mean()),
                wins=int((gains > 1e-9).sum()),
                losses=int((gains < -1e-9).sum()),
                ties=int((abs(gains) <= 1e-9).sum()),
            ),
            version=version("bsk-rl"),
            seed=seed,
            training=scores,
            steps=steps,
            baseline=pairs[0]["baseline"],
            learned=pairs[0]["learned"],
            policy={
                ":".join(str(int(part)) for part in s): v.tolist() for s, v in q.items()
            },
        )
        branches = (
            ("baseline", reference, "learned") if joint else ("baseline", "learned")
        )
        if survey:
            result["mission"] = dict(
                epoch=EPOCH,
                stations=STATIONS,
                min_elevation_deg=10,
                satellite=SURVEY_ARGS,
                step_s=60,
                actions=["charge", "scan", "downlink"],
            )
            for key in branches:
                histories = [pair[key]["frames"] for pair in pairs]
                result["evaluation"][key] = dict(
                    mean_downlinked_mbit=float(
                        np.mean([h[-1]["total_downlinked_mbit"] for h in histories])
                    ),
                    mean_collected_mbit=float(
                        np.mean(
                            [sum(f["collected_mbit"] for f in h) for h in histories]
                        )
                    ),
                    minimum_soc=min(f["soc"] for h in histories for f in h),
                    failures=sum(pair[key]["terminated"] for pair in pairs),
                )
        if targets:
            result["mission"].update(
                targets=targets,
                framework=dict(
                    scenario="UniformTargets",
                    environment="SatelliteTasking",
                    observation="SatProperties",
                    image_reward="UniqueImageReward",
                    satellite="ImagingSatellite",
                    action="Image",
                    decision_s=60,
                ),
                satellite=target_args(targets),
                actions=["charge", "image", "downlink"],
                algorithm="contextual_bandit",
                plans=["deadline", "priority", "deadline_batch", "priority_batch"],
            )
            for key in branches:
                for name in ("completion", "high_completion", "score"):
                    result["evaluation"][key][name] = float(
                        np.mean([p[key][name] for p in pairs])
                    )
        if joint:
            result[reference] = pairs[0][reference]
            if ppo:
                result["policy"] = dict(ppo=ppo.snapshot(), direct=joint.model)
                if extended:
                    result["policy"]["expert_samples"] = expert_samples
                    result["mission"]["pretraining"] = dict(
                        expert="P2",
                        episodes=30,
                        examples=expert_samples,
                        epochs=80,
                        capture_fraction=0.5,
                        batch_episodes=10,
                    )
                    if checkpoint:
                        result["checkpoint_policy"] = dict(
                            result["policy"], ppo=checkpoint
                        )
                result["mission"].pop("plans")
                result["mission"].update(
                    algorithm="MaskablePPO",
                    ppo_actions=adapter.actions,
                    input_size=adapter.observation_space.shape[0],
                    sb3_contrib=version("sb3-contrib"),
                )
            else:
                result["policy"] = dict(p1=result["policy"], direct=joint.model)
                result["mission"]["algorithm"] = "target_context"
            for key in branches:
                for field in ("slew_s", "slew_wh"):
                    result["evaluation"][key][field] = float(
                        np.mean(
                            [
                                sum(f.get(field, 0) for f in pair[key]["frames"])
                                for pair in pairs
                            ]
                        )
                    )
        return result
    finally:
        env.close()


if __name__ == "__main__":
    seed, episodes, steps = map(int, sys.argv[1:4])
    task = sys.argv[4] if len(sys.argv) > 4 else "pointing"
    policy = json.load(sys.stdin.buffer) if episodes == 0 else None
    if task == "robust_attitude":
        from pathlib import Path

        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from learning_attitude_robust import robust_experiment

        params = json.load(sys.stdin.buffer) if episodes else policy
        if episodes:
            params["target"] = list(map(float, sys.argv[5:]))
        else:
            params["samples"] = list(map(int, sys.argv[5:])) or None
        result = robust_experiment(seed, episodes, steps, **params)
    elif task == "attitude":
        from pathlib import Path

        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from learning_attitude import attitude_experiment

        extra = {}
        if policy is not None:
            extra["samples"] = list(map(int, sys.argv[5:])) or None
        elif len(sys.argv) > 5:
            extra["target"] = list(map(float, sys.argv[5:]))
        result = attitude_experiment(seed, episodes, steps, frozen=policy, **extra)
    elif task in ("dynamic", "cooperative", "distributed"):
        from pathlib import Path

        sys.path.insert(0, str(Path(__file__).resolve().parent))
        extra = {}
        if task == "distributed":
            from learning_multisat import distributed_experiment as run_experiment

            if sys.argv[5:6] == ["--fleet-size"]:
                extra["fleet_size"] = int(sys.argv[6])
                del sys.argv[5:7]
            if sys.argv[5:6] == ["--pressure"]:
                extra["pressure"] = sys.argv[6]
                del sys.argv[5:7]
            if sys.argv[5:6] == ["--solver"]:
                extra["with_solver"] = True
                extra["solver_references"] = policy["references"]
                policy = policy["policy"]
                del sys.argv[5]
                if sys.argv[5:6] == ["--delivery"]:
                    extra["with_delivery"] = True
                    del sys.argv[5]
        elif task == "cooperative":
            from learning_constellation import cooperative_experiment as run_experiment

            if sys.argv[5:6] == ["--resource-course"]:
                extra["resource_course"] = True
                del sys.argv[5]
            if sys.argv[5:6] == ["--feedback-course"]:
                extra["feedback_course"] = True
                del sys.argv[5]
            if sys.argv[5:6] == ["--benchmarks"]:
                extra["benchmarks"] = policy["benchmarks"]
                policy = policy["policy"]
                del sys.argv[5]
            if sys.argv[5:6] == ["--v4-dispatch"]:
                extra["comparison"] = "v4_dispatch"
                del sys.argv[5]
                if sys.argv[5:6] == ["--pressure"]:
                    extra["pressure"] = sys.argv[6]
                    del sys.argv[5:7]
        else:
            from learning_opportunities import dynamic_experiment as run_experiment

        reference = (
            json.load(sys.stdin.buffer) if episodes and len(sys.argv) > 5 else None
        )
        result = run_experiment(
            seed,
            episodes,
            steps,
            frozen=policy,
            reference=reference,
            samples=list(map(int, sys.argv[5:]))
            if policy and len(sys.argv) > 5
            else None,
            **extra,
        )
    else:
        result = experiment(seed, episodes, steps, task, policy)
    if early := result.pop("checkpoint_policy", None):
        partial = experiment(seed, 0, steps, task, early, checkpoint_eval=True)
        partial["training"] = result["training"][:300]
        result["checkpoint"] = partial
    print(json.dumps(result, allow_nan=False))

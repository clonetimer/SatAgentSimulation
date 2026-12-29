"""P4 agile imaging with finite, seeded BSK-RL access opportunities."""

from functools import lru_cache

import numpy as np
from Basilisk.utilities import orbitalMotion
from bsk_rl import SatelliteTasking, act, obs, sats, scene
from bsk_rl.utils.orbital import TrajectorySimulator, random_orbit

if __package__:
    from . import learning_v5 as sim
    from .learning_mission import MissionEnv
else:
    import learning_v5 as sim
    from learning_mission import MissionEnv


def curriculum(index, episodes):
    """Expand the training domain at 20% and 60% of the rollout budget."""
    return int(5 * index >= episodes) + int(5 * index >= 3 * episodes)


def coordinates(vector):
    x, y, z = vector
    return float(np.degrees(np.arctan2(z, np.hypot(x, y)))), float(
        np.degrees(np.arctan2(y, x))
    )


def sample_sites(scenario, seed):
    # BSK-RL scenes use the legacy global RNG. Isolate catalog draws from
    # PPO sampling and the native attitude, wheel and environment reset.
    previous = np.random.get_state()
    try:
        np.random.seed(seed)
        scenario.n_targets = scenario._n_targets
        scenario.regenerate_targets()
        return scenario.targets
    finally:
        np.random.set_state(previous)


@lru_cache(maxsize=2)
def cities(held_out):
    # Catalog is immutable, split by city (not by an offset around the same city).
    sites = sample_sites(scene.CityTargets(4000, n_select_from=6000), 781234)
    return [site for site in sites if (sum(map(ord, site.name)) % 3 == 0) == held_out]


def orbit_elements(orbit):
    return random_orbit(
        i=orbit["inclination_deg"],
        a=6378.137 + orbit["altitude_km"],
        Omega=orbit["raan_deg"],
        omega=0,
        f=orbit["phase_deg"],
    )


def scenario(seed, steps, level, *, pressure=None):
    """Draw only targets reachable during this pass, before choosing any actions."""
    rng = np.random.default_rng(seed)
    test = level == 3
    alt, inc, node, phase, energy, jitter = [
        ((495, 505), (51, 52), (-2, 2), (-2, 2), (0.65, 0.85), 1),
        ((480, 530), (48, 55), (-5, 5), (-4, 4), (0.48, 0.85), 4),
        ((460, 560), (44, 57), (-9, 9), (-6, 6), (0.38, 0.88), 8),
        ((605, 680), (61, 69), (11, 21), (-7, 7), (0.38, 0.88), 8),
    ][level]
    orbit = dict(
        altitude_km=rng.uniform(*alt),
        inclination_deg=rng.uniform(*inc),
        raan_deg=rng.uniform(*node),
        phase_deg=rng.uniform(*phase),
    )
    seconds = steps * 60
    trajectory = TrajectorySimulator(
        sim.EPOCH, oe=orbit_elements(orbit), mu=orbitalMotion.MU_EARTH * 1e9
    )
    trajectory.extend_to(seconds)
    path = trajectory.r_BP_P
    stations = []
    for i, fraction in enumerate((0.23, 0.57, 0.93), 1):
        lat, lon = coordinates(path(seconds * (fraction + rng.uniform(-0.045, 0.045))))
        lat += rng.uniform(-jitter, jitter)
        lon = (lon + rng.uniform(-jitter, jitter) + 180) % 360 - 180
        stations.append(dict(name=f"GS{i}", lat=lat, long=lon, elev=0))
    # Uniform and city targets use the same eligibility cone. The exact
    # 10 degree elevation windows are later computed by AccessSatellite.
    count = len(sim.target_list(steps))
    city_count = (0, count // 2, count if seed % 2 else 0, count if seed % 2 else 0)[
        level
    ]
    # Concentrate unseen uniform targets in two short, competing bursts.
    times = np.arange(30, seconds - 60, 30)
    if test and not city_count:
        times = times[
            (np.abs(times / seconds - 0.22) < 0.065)
            | (np.abs(times / seconds - 0.70) < 0.065)
        ]
    track = path(times)
    track /= np.linalg.norm(track, axis=1, keepdims=True)
    chosen = []
    for kind, n in (("city", city_count), ("uniform", count - city_count)):
        if not n:
            continue
        eligible = []
        for attempt in range(8):
            catalog = (
                cities(test)
                if kind == "city"
                else sample_sites(scene.UniformTargets(420), int(rng.integers(2**31)))
            )
            positions = np.stack([s.r_LP_P for s in catalog])
            similarity = (
                positions / np.linalg.norm(positions, axis=1, keepdims=True)
            ) @ track.T
            cone = (9 if test else 8) + (2 if kind == "city" and attempt else 0)
            valid = np.flatnonzero(similarity.max(axis=1) > np.cos(np.radians(cone)))
            if kind == "city":
                eligible.clear()
            for i in valid:
                eligible.append((times[similarity[i].argmax()], catalog[i], kind))
            if len(eligible) >= n:
                break
        if len(eligible) < n:
            raise RuntimeError(
                f"Insufficient accessible {kind} targets for seed {seed}"
            )
        chosen.extend(eligible[i] for i in rng.choice(len(eligible), n, replace=False))
    priorities = rng.permutation([1, 2, 3, 3] * (count // 4))
    jobs = []
    for i, (_, site, kind) in enumerate(sorted(chosen, key=lambda item: item[0])):
        lat, lon = coordinates(site.r_LP_P)
        # Match P3's low / medium / high mix (1,2,3,3) per four jobs.
        priority = int(priorities[i])
        jobs.append(
            dict(
                id=f"T{i + 1}",
                lat=lat,
                lon=lon,
                source=kind,
                city=site.name if kind == "city" else None,
                priority=priority,
                value=(1, 3, 6)[priority - 1],
            )
        )
    case = dict(
        seed=seed,
        orbit=orbit,
        stations=stations,
        targets=jobs,
        level=level,
        initial_soc=rng.uniform(*energy),
        distribution="mixed"
        if 0 < city_count < count
        else "city"
        if city_count
        else "clustered"
        if test
        else "uniform",
    )
    if pressure:
        case["pressure"] = pressure
        extend_sites(case, track, pressure["additional_targets"], held_out=test)
    return case


def extend_sites(case, track, extra, *, held_out):
    """Append nested blocks without advancing the original mission's RNG."""
    jobs = case["targets"]
    rng = np.random.default_rng([case["seed"], 510])
    is_city = case["distribution"] == "city"
    used = {(t["lat"], t["lon"]) for t in jobs}
    pool = []
    # Draw a single ordered supplement for all three loads. Remain within
    # the held-out catalog, preferring cities closest to the ground track.
    for attempt in range(12):
        catalog = (
            cities(held_out)
            if is_city
            else sample_sites(scene.UniformTargets(420), int(rng.integers(2**31)))
        )
        xyz = np.stack([site.r_LP_P for site in catalog])
        best = ((xyz / np.linalg.norm(xyz, axis=1, keepdims=True)) @ track.T).max(
            axis=1
        )
        cone = min(15, 9 + attempt) if is_city else 9
        for i in rng.permutation(np.flatnonzero(best > np.cos(np.radians(cone)))):
            position = coordinates(xyz[i])
            if position not in used:
                pool.append((*position, catalog[i].name if is_city else None))
                used.add(position)
        if len(pool) >= 12:
            break
    if len(pool) < extra:
        raise RuntimeError("Insufficient distinct supplementary targets")
    for start in range(0, extra, 4):
        for i, rank in enumerate(rng.permutation([1, 2, 3, 3])):
            lat, lon, city = pool[start + i]
            jobs.append(
                dict(
                    id=f"T{len(jobs) + 1}",
                    lat=lat,
                    lon=lon,
                    city=city,
                    source="city" if is_city else "uniform",
                    priority=int(rank),
                    value=(1, 3, 6)[rank - 1],
                )
            )


class EventSatellite(sim.TargetSatellite):
    action_spec = [
        act.Charge(duration=60),
        act.Image(n_ahead_image=1, max_duration=60),
        act.Downlink(duration=60, variable_duration_downlink=True),
    ]

    def enable_target_window(self, target, max_duration=None):
        sats.ImagingSatellite.enable_target_window(self, target, max_duration)

    def _update_image_event(self, target):
        # The stock ImagingSatellite event watches partition zero. An image
        # of Tn must instead interrupt the action when Tn's own partition grows.
        self._disable_image_event()
        idx = self.sat_args["bufferNames"].index(target.name)
        msg = self.dynamics.storageUnit.storageUnitDataOutMsg
        before = msg.read().storedData[idx]
        self._image_event_name = "image_" + self.name + "_" + target.name

        def captured(simulator):
            self.imaged += 1
            self.requires_retasking = True
            self.remove_imaging_line()

        self.simulator.createNewEvent(
            self._image_event_name,
            int(self.fsw.fsw_rate * 1e9),
            True,
            conditionFunction=lambda simulator: msg.read().storedData[idx] > before,
            actionFunction=captured,
            terminal=True,
        )


class OpportunityEnv(MissionEnv):
    """A fixed number of jobs per horizon, with new sites and windows per reset."""

    def __init__(self, steps, mode="learned", *, targets=None):
        super().__init__(
            None,
            targets if targets is not None else sim.target_list(steps),
            steps,
            sim.STATIONS,
            sim.STORAGE_MBIT,
            sim.IMAGE_MBIT,
        )
        self.mode = mode
        self.native = None
        self.set_task(0)
        if mode == "learned":
            self.actions = [
                "charge",
                "downlink",
                *[f"opportunity_{i + 1}" for i in range(len(self.targets))],
            ]

    def set_task(self, level):
        if level not in range(4):
            raise ValueError("Unknown curriculum stage")
        self.level = level

    def get_task(self):
        return self.level

    def close(self):
        if self.native:
            self.native.close()
            self.native = None

    def reset(self, *, seed=None, options=None):
        self.close()
        case = self.case = scenario(seed, self.steps, self.get_task())
        jobs = self.targets = case["targets"]
        self.stations = case["stations"]
        cls = sim.TargetSatellite if self.mode == "baseline" else EventSatellite
        sat = cls(
            "Survey",
            obs_type=dict,
            max_generation_duration_beyond_initial=0,
            sat_args=dict(
                sim.target_args(jobs),
                oe=orbit_elements(case["orbit"]),
                storedCharge_Init=case["initial_soc"]
                * sim.SURVEY_ARGS["batteryStorageCapacity"],
            ),
        )
        self.native = SatelliteTasking(
            satellite=sat,
            scenario=sim.MissionTargets(jobs),
            rewarder=sim.MissionImageReward(),
            failure_penalty=0.0,
            time_limit=self.steps * 60,
            max_step_duration=60,
            world_args=dict(
                utc_init=sim.EPOCH,
                groundStationsData=self.stations,
                gsMinimumElevation=np.radians(10.0),
            ),
        )
        state, _ = self.native.reset(seed=seed)
        return self.bind(state), {}

    def bind(self, state, *, allow_missing=False):
        """Link a freshly reset native spacecraft to its local observations and ledger."""
        jobs = self.targets
        sat = self.native.satellite
        windows = {
            o["object"].name: o["window"]
            for o in sat.opportunities
            if o["type"] == "target"
        }
        for job in jobs:
            if allow_missing and job["id"] not in windows:
                job.update(start_s=0, end_s=0, access_s=None)
                continue
            start, end = windows[job["id"]]
            job.update(
                start_s=int(np.ceil(start)),
                end_s=int(np.ceil(end)),
                access_s=[float(start), float(end)],
            )
        self.sites = np.stack(
            [target.r_LP_P for target in self.native.scenario.targets]
        )
        self.props = obs.OpportunityProperties(
            dict(prop="slot", fn=lambda s, o: int(o["object"].name[1:])),
            dict(prop="priority"),
            dict(prop="opportunity_open"),
            dict(prop="opportunity_close"),
            dict(prop="target_angle"),
            n_ahead_observe=len(jobs),
        )
        self.props.link_satellite(sat)
        self.run = sim.MissionRun(self.native, state, jobs, self.steps, True)
        self.run.storage_log = sat.dynamics.storageUnit.storageUnitDataOutMsg.recorder()
        sat.dynamics.simulator.AddModelToTask(
            sat.dynamics.task_name, self.run.storage_log, ModelPriority=-1
        )
        return self.features()

    def features(self):
        # Avoid requesting out-of-horizon windows or padding with a duplicate
        # when the native UniqueImageReward filter exhausts the finite catalog.
        sat = self.native.satellite
        self.props.n_ahead_observe = sum(
            o["type"] == "target" and sat.default_access_filter(o)
            for o in sat.upcoming_opportunities
        )
        upcoming = []
        for item in self.props.get_obs().values():
            job = self.targets[int(item["slot"]) - 1]
            upcoming.append(
                dict(
                    id=job["id"],
                    value=float(item["priority"]),
                    opens_in_s=float(item["opportunity_open"]),
                    closes_in_s=float(item["opportunity_close"]),
                    angle_rad=float(item["target_angle"]),
                )
            )
        f = self.run.frames[-1]
        f["opportunities"] = upcoming
        if self.mode != "learned":
            return super().features()
        vector = self.common_features()
        for item in upcoming:
            vector.extend(
                (
                    item["value"] / 6,
                    item["opens_in_s"] / 300,
                    item["closes_in_s"] / 300,
                    np.cos(item["angle_rad"]),
                    item["id"] == f["target"],
                    item["opens_in_s"] <= 0,
                    1,
                )
            )
        vector.extend([0.0] * (7 * (len(self.targets) - len(upcoming))))
        return np.clip(np.asarray(vector, dtype=np.float32), -1, 1)

    def slots(self):
        if self.mode != "learned":
            return self.targets
        return [
            self.targets[int(o["id"][1:]) - 1]
            for o in self.run.frames[-1]["opportunities"]
        ]

    def action_masks(self):
        mask = super().action_masks()
        if self.mode == "learned":
            ordered = [mask[int(job["id"][1:]) + 1] for job in self.slots()]
            mask[2:] = False
            mask[2 : 2 + len(ordered)] = ordered
        return mask

    def prepare(self, action):
        i = int(action)
        if not self.action_space.contains(i) or not self.action_masks()[i]:
            raise ValueError("Unavailable opportunity")
        now = self.run.frames[-1]["seconds"]
        interval = 60
        if not i and self.mode != "baseline":
            openings = [
                job["start_s"] - now for job in self.targets if job["start_s"] > now
            ]
            interval = min([60, *openings])
        sat = self.native.satellite
        sat._disable_image_event()
        job = self.slots()[i - 2] if i >= 2 else None
        if job:
            # Gate the instrument itself even for a fixed P3 decision that
            # straddles closing time. Storage is updated one tick after FSW.
            sat.fsw.insControl.imagingTime = 0
            sat.fsw.insControl.timeToleranceUpper = (job["end_s"] - 1) * 10**9
        return (0, 2)[i] if i < 2 else 1, job, interval

    def step(self, action):
        operation, job, interval = self.prepare(action)
        self.native.simulator.max_step_duration = interval
        self.run.advance(operation, job)
        return self.finish(int(action))

    def finish(self, i):
        now = self.run.frames[-2]["seconds"]
        f = self.run.frames[-1]
        done = self.run.terminated or self.run.truncated
        f["duration_s"] = f["seconds"] - now
        f["event"] = (
            "end"
            if done
            else "interval"
            if self.mode == "baseline"
            else "capture"
            if f["collected_mbit"]
            else "empty"
            if i == 1 and not f["storage_mbit"]
            else "close"
            if i >= 2
            and f["seconds"] >= self.targets[int(f["target"][1:]) - 1]["end_s"]
            else "open"
            if not i and f["duration_s"] < 60
            else "interval"
        )
        return self.features(), f["reward"], done, False, {}


def summarize(pairs, key):
    records = [pair[key] for pair in pairs]
    histories = [record["frames"] for record in records]
    stats = {
        name: float(np.mean([r[name] for r in records]))
        for name in ("completion", "high_completion", "score")
    }
    for name in ("slew_s", "slew_wh", "downlinked_mbit", "collected_mbit"):
        stats[("mean_" if name.endswith("mbit") else "") + name] = float(
            np.mean([sum(f.get(name, 0) for f in frames) for frames in histories])
        )
    stats.update(
        mean_pending_mbit=float(
            np.mean([frames[-1]["storage_mbit"] for frames in histories])
        ),
        minimum_soc=min(f["soc"] for frames in histories for f in frames),
        end_soc=float(np.mean([frames[-1]["soc"] for frames in histories])),
        failures=sum(r["terminated"] for r in records),
    )
    return stats


def dynamic_experiment(
    seed, episodes, steps, *, frozen=None, reference=None, samples=None
):
    from importlib.metadata import version

    if __package__:
        from .learning_reserve import PassBudget
        from .learning_ppo import PPOController
        from .learning_target import assign_credit
    else:
        from learning_reserve import PassBudget
        from learning_ppo import PPOController
        from learning_target import assign_credit

    if bool(episodes) == bool(frozen):
        raise ValueError("Select either training or a frozen P4 policy")
    if frozen:
        reference = frozen["reference"]
    elif not reference:
        # A clean installation may not yet have a matching archived P3.
        p3 = sim.experiment(seed, episodes, steps, "ppo")
        reference = dict(id=None, seed=seed, episodes=episodes, policy=p3["policy"])
    prior = reference["policy"]
    if not frozen and (reference["seed"] != seed or reference["episodes"] != episodes):
        raise ValueError("P3 control must have the same training budget")
    environments = {
        mode: OpportunityEnv(steps, mode) for mode in ("baseline", "p3", "learned")
    }
    try:
        agent = PPOController(
            environments["learned"], seed, frozen["ppo"] if frozen else None
        )
        if episodes:
            scores, examples, levels = agent.train_dynamic(
                seed, episodes, prior["direct"]
            )
            curriculum_record = dict(
                levels=levels, examples=examples, demonstrations=min(episodes, 30)
            )
        else:
            scores = []
            curriculum_record = frozen["curriculum"]
        policy = dict(
            ppo=agent.snapshot(), reference=reference, curriculum=curriculum_record
        )
        controllers = {
            k: PPOController(environments[k], seed, prior["ppo"])
            for k in ("baseline", "p3")
        }
        controllers["learned"] = agent
        # Reuse the exact same network and reset the environment for both arms.
        controllers["reserved"] = agent
        for env in environments.values():
            env.set_task(3)
        pairs = []
        offset = 1001 if episodes else 31
        for number in samples or [seed, *range(seed + offset, seed + offset + 9)]:
            pair = dict(seed=number)
            for mode, ctrl in controllers.items():
                record = ctrl.evaluate(
                    number,
                    supervisor=PassBudget.from_env if mode == "reserved" else None,
                )
                if mode == "reserved":
                    pair["pass_budget"] = record.pop("pass_budget")
                case = ctrl.env.case
                if mode == "baseline":
                    pair["case"] = case
                elif (
                    case != pair["case"]
                    or pair["baseline"]["frames"][0] != record["frames"][0]
                ):
                    raise RuntimeError(
                        "P4 comparison requires identical missions and initial states"
                    )
                if mode in ("learned", "reserved"):
                    assign_credit(record["frames"], case["targets"])
                pair[mode] = record
                ctrl.env.close()
            pairs.append(pair)
        gains = np.asarray(
            [p["learned"]["score"] - p["baseline"]["score"] for p in pairs]
        )
        stats = {key: summarize(pairs, key) for key in controllers}
        stats.update(
            count=len(pairs),
            wins=int((gains > 1e-9).sum()),
            losses=int((gains < -1e-9).sum()),
            ties=int((abs(gains) <= 1e-9).sum()),
            mean_gain=float(gains.mean()),
        )
        case = pairs[0]["case"]
        return dict(
            task="dynamic",
            steps=steps,
            training=scores,
            policy=policy,
            version=version("bsk-rl"),
            mission=dict(
                epoch=sim.EPOCH,
                stations=case["stations"],
                targets=case["targets"],
                min_elevation_deg=10,
                satellite=sim.target_args(case["targets"]),
                framework=dict(
                    scenario=["UniformTargets", "CityTargets"],
                    environment="SatelliteTasking",
                    observation=["SatProperties", "OpportunityProperties"],
                    image_reward="UniqueImageReward",
                    satellite="ImagingSatellite",
                    decision_s=60,
                    variable_interval=True,
                ),
                algorithm="MaskablePPO",
                ppo_actions=agent.env.actions,
                input_size=agent.env.observation_space.shape[0],
                sb3_contrib=version("sb3-contrib"),
                actions=["charge", "image", "downlink"],
                pretraining=dict(
                    expert="P2",
                    episodes=curriculum_record["demonstrations"],
                    capture_fraction=0.5,
                ),
                control_clock_s={
                    "baseline": 60,
                    "p3": "event",
                    "learned": "event",
                    "reserved": "event",
                },
            ),
            evaluation=stats,
            holdouts=pairs[1:],
            **pairs[0],
        )
    finally:
        for env in environments.values():
            env.close()

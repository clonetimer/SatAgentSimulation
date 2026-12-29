"""RL-E and RL-F in BSK-RL. Native orbit, wheels, eclipse and battery.

The pulse model represents a tangential thruster through the centre of mass
with independent steering. It updates the applied force *before* integration.
Payload service uses attitude/geometry at the beginning of the same interval.
There is no access to truth from the future, orbit replacement or free data.
"""

from __future__ import annotations
from math import asin, cos, sin, pi, radians, sqrt, hypot, log, atan2
import gymnasium as gym
import numpy as np
from Basilisk.architecture import messaging, sysModel
from Basilisk.simulation import gravityEffector

if __package__:
    from . import (
        learning_autonomy as task,
        learning_attitude as base,
        learning_autonomy_guidance as g,
    )
else:
    import learning_autonomy as task
    import learning_attitude as base
    import learning_autonomy_guidance as g

MU = base.orbitalMotion.MU_EARTH * 1e9
EARTH = base.orbitalMotion.REQ_EARTH * 1000
R0 = EARTH + 550000.0
N = sqrt(MU / R0**3)
WET = base.NATIVE_ARGS["mass"]
VE = g.G * g.ISP


def unit(x):
    return x / np.linalg.norm(x)


def target_mrp(axis, normal):
    """Body +Z boresight, -Z array. Keep the same roll reference on successive passes."""
    z = unit(axis)
    x = unit(np.cross(normal, z))
    y = np.cross(z, x)
    return base.rbk.C2MRP(np.stack((x, y, z)))


def turn_z(v, a):
    x, y, z = v
    return np.array([x * cos(a) - y * sin(a), x * sin(a) + y * cos(a), z])


def geometry(t, r, aim, site):
    center, point = site
    p = turn_z(point, (t - center) * g.EARTH_RATE)
    los = unit(p - r)
    return float(los @ aim), float(-los @ p) / EARTH


def scenario(r, v, targets=g.T_OBS, stations=g.T_DOWN):
    """Define rotating surface sites under the *initial* unpropelled nominal track."""
    a = unit(r)
    b = unit(v)
    return [(t, EARTH * (a * cos(t * N) + b * sin(t * N))) for t in targets + stations]


def active_site(sites, now, half):
    return next((s for s in sites if abs(s[0] - now) <= half), None)


class SpaceOperations(sysModel.SysModel):
    """One causal one-second sample of propulsion, storage and power buses."""

    def __init__(self, dyn, sites, record, target_count):
        super().__init__()
        self.ModelTag = "V5ManeuverAndService"
        self.record = record
        self.vehicle = dyn.scObject.scStateOutMsg
        self.inner = None
        self.battery = dyn.powerMonitor.batPowerOutMsg
        self.engine = dyn.extForceTorqueObject
        self.power = messaging.PowerNodeUsageMsg()
        self.power.write(messaging.PowerNodeUsageMsgPayload())
        self.sites = sites
        self.targets = tuple(site[0] for site in sites[:target_count])
        self.history = []
        self.collected = np.zeros(target_count)
        self.received = np.zeros(target_count)
        self.used = 0.0
        self.end = 0
        self.direction = 0
        self.label = "coast"
        self.running = False
        self.node = messaging.PowerNodeUsageMsgPayload()
        self.force = [0.0, 0.0, 0.0]
        self.running_draw = 0.0
        self.inhibited = False

    def schedule(self, name, now):
        self.label = name
        self.direction, span = g.BURNS.get(name, (0, 0))
        self.end = now + span
        self.inhibited = False
        self.running_draw = 0.0

    def service(self, activity, t, body):
        # Amount admitted at the start of [t,t+1), through the physical line of sight.
        image = activity == "observe"
        sites = (
            self.sites[: len(self.targets)]
            if image
            else self.sites[len(self.targets) :]
        )
        site = active_site(sites, t + 0.5, g.WINDOW if image else g.PASS)
        if not site:
            return 0.0, None, None, None
        aim = base.rbk.MRP2C(np.array(body.sigma_BN))[2]
        sight, elevation = geometry(t, body.r_BN_N, aim, site)
        line = sight >= cos(radians(25 if image else 70)) and elevation >= sin(
            radians(10)
        )
        rate = float(np.linalg.norm(body.omega_BN_B))
        off = (0.0, site[0], sight, elevation)
        if not (line and rate <= radians(g.RATE_LIMIT)):
            return off
        if image:
            idx = self.targets.index(site[0])
            volume = min(
                g.CAPTURE_MB_S,
                g.IMAGE_MB - self.collected[idx],
                g.STORAGE_MB - float((self.collected - self.received).sum()),
            )
            if volume > 1e-8:
                self.collected[idx] += volume
                return g.PAYLOAD_W, site[0], sight, elevation
        else:
            # Never start downlink of a partial image. Resume the same complete product.
            for idx, count in enumerate(self.collected):
                if count < g.IMAGE_MB or self.received[idx] >= count:
                    continue
                total = min(count, self.received[idx] + g.DOWN_MB_S)
                self.received[idx] = count if count - total < 1e-8 else total
                return g.TX_W, site[0], sight, elevation
        return off

    def UpdateState(self, CurrentSimNanos):
        tick = CurrentSimNanos // 1_000_000_000
        t = tick - 1
        if self.inner is not None and tick:
            self.inner.update(t)
        cmd = self.label if tick else "coast"
        load = 0.0
        thrust = 0.0
        target = sight = elev = None
        if t >= 0 and cmd != "coast" and cmd != "charge":
            if float(self.battery.read().storageLevel) < base.CAPACITY * g.RESERVE:
                self.inhibited = True
                cmd = "coast"
            elif cmd in ("observe", "downlink"):
                load, target, sight, elev = self.service(cmd, t, self.vehicle.read())
            elif tick <= self.end:
                dm = g.THRUST / VE
                if self.used + dm > g.PROPELLANT:
                    self.inhibited = True
                    cmd = "coast"
                else:
                    body = self.vehicle.read()
                    r = np.asarray(body.r_BN_N)
                    v = np.asarray(body.v_BN_N)
                    tangent = unit(v - r * (r @ v) / (r @ r))
                    thrust = self.direction * g.THRUST
                    # Basilisk hub and its inertia remain fixed. Scale only the
                    # COM external force so linear acceleration uses wet mass.
                    self.force = (
                        tangent * thrust * WET / (WET - self.used - dm / 2)
                    ).tolist()
                    self.engine.extForce_N = self.force
                    self.running = True
                    self.used += dm
                    load = g.BURN_W
            else:
                cmd = "coast"
        if not thrust and self.running:
            self.force = [0.0, 0.0, 0.0]
            self.engine.extForce_N = self.force
            self.running = False
        self.node.netPower = -load
        self.power.write(self.node, CurrentSimNanos, self.moduleID)
        self.running_draw += load
        if self.record:
            self.history.append(
                dict(
                    executed=cmd,
                    thrust_n=thrust,
                    force_n=self.force,
                    fuel_used_g=self.used * 1000,
                    fuel_left_g=(g.PROPELLANT - self.used) * 1000,
                    dv_mps=VE * log(WET / (WET - self.used)),
                    activity_w=load,
                    service_w=load if not thrust else 0.0,
                    site_epoch_s=target,
                    sight_cos=sight,
                    elevation_sin=elev,
                    image_mb=self.collected.tolist(),
                    received_mb=self.received.tolist(),
                    full_deliveries=int(np.sum(self.received >= g.IMAGE_MB)),
                    generated_mb=float(self.collected.sum()),
                    delivered_mb=float(self.received.sum()),
                    backlog_mb=float((self.collected - self.received).sum()),
                )
            )

            if self.inner is not None and tick:
                # FSW publishes after dynamics. The torque latched in frame t
                # was requested at t-1 and changes wheel speed over [t,t+1].
                self.history[-1].update(self.inner.requested)


class WheelGuidance:
    """Sample completed buses before the next integration, without advancing time."""

    def __init__(self, sat, pilot):
        d = sat.dynamics
        self.pilot = pilot
        self.control = sat.fsw.mrpFeedbackControl
        self.request = messaging.ArrayMotorTorqueMsgReader()
        self.request.subscribeTo(sat.fsw.rwMotorTorque.rwMotorTorqueOutMsg)
        self.body = d.scObject.scStateOutMsg
        self.battery = d.powerMonitor.batPowerOutMsg
        self.solar = d.solarPanel.nodePowerOutMsg
        self.speeds = d.rwStateEffector.rwSpeedOutMsg
        self.meters = [m.nodePowerOutMsg for m in d.rwPowerList]
        self.draw = 0.0

    def update(self, t):
        ready = self.request.isWritten()
        self.requested = dict(
            requested_nm=list(self.request().motorTorque[:3])
            if ready
            else [0.0, 0.0, 0.0],
            request_s=self.request.timeWritten() / 1e9 if ready else None,
            applied_k=self.control.K if ready else None,
        )
        if t:
            self.draw -= sum(m.read().netPower for m in self.meters)
        if t % base.core.PERIOD:
            return
        state = self.body.read()
        error = base.rbk.C2MRP(base.rbk.MRP2C(np.array(state.sigma_BN)) @ self.target.T)
        gain = self.pilot.steer(
            error,
            np.array(state.omega_BN_B),
            np.array(self.speeds.read().wheelSpeeds[:3]),
            t,
            self.draw / base.core.PERIOD,
            self.battery.read().storageLevel / base.CAPACITY,
            self.solar.read().netPower,
        )
        self.draw = 0.0
        self.control.K = base.NATIVE_ARGS["K"] * gain


class OrbitSatellite(base.PointingSatellite):
    action_spec = [base.act.AttitudeSetpoint(control_period=g.PERIOD)]

    def reset_during_sim_init(self):
        super().reset_during_sim_init()
        d = self.dynamics
        planet = d.world.planet
        planet.usePointMassGravityModel()
        d.scObject.gravField.gravBodies = gravityEffector.GravBodyVector([planet])
        self.ops = SpaceOperations(d, self.sites, self.record, self.target_count)
        if self.pilot is not None:
            self.ops.inner = WheelGuidance(self, self.pilot)

        d.powerMonitor.addPowerNodeToModel(self.ops.power)
        self.simulator.AddModelToTask(d.task_name, self.ops, ModelPriority=2100)
        self.light = d.world.eclipseObject.eclipseOutMsgs[d.eclipse_index]
        self.sun = d.world.gravFactory.spiceObject.planetStateOutMsgs[d.world.sun_index]
        if self.record:
            self.logs["sun"] = self.sun.recorder()
            self.simulator.AddModelToTask(
                d.task_name, self.logs["sun"], ModelPriority=1
            )
        self.logs["illumination"] = self.light.recorder()
        self.simulator.AddModelToTask(
            d.task_name, self.logs["illumination"], ModelPriority=1
        )


class OrbitTask(gym.Env):
    """PPO chooses finite pulses, or a mutually exclusive spacecraft activity."""

    def __init__(self, settings, seed, curriculum=None):
        self.mode = settings["stage"]
        self.pilot = None
        task.require(
            curriculum in (None, task.ORBIT_CURRICULUM), "Unknown orbit curriculum"
        )
        self.curriculum = curriculum
        self.training_deltas = []
        self.completed_deltas = []
        self.blocks = settings.get("energy", {}).get("blocks", 1)
        self.duration = g.DURATION * self.blocks
        self.n_steps = self.duration // g.PERIOD
        self.action_space = gym.spaces.MultiDiscrete([len(task.HEADS[self.mode][0])])
        self.observation_space = gym.spaces.Box(
            -np.inf,
            np.inf,
            shape=(len(task.schema(self.mode)["features"]),),
            dtype=np.float32,
        )
        self.episode = seed
        self.training = []
        self.target = R0 + settings["delta_km"] * 1000.0
        args = dict(base.NATIVE_ARGS, dragCoeff=0.0)
        self.sim = base.SatelliteTasking(
            satellite=OrbitSatellite("Maneuver", sat_args=args),
            time_limit=self.duration,
            max_step_duration=g.PERIOD,
            sim_rate=1.0,
            world_args=dict(utc_init=base.EPOCH),
            sat_arg_randomizer=lambda satellites: {satellites[0]: self.initial},
        )
        self.contract = dict(
            stage=self.mode,
            epoch=base.EPOCH,
            spacecraft=args,
            interval_s=g.PERIOD,
            duration_s=self.duration,
            sample_s=1.0,
            mu=MU,
            inclination_deg=51.6,
            earth_radius_m=EARTH,
            initial_axis_m=R0,
            target_axis_m=self.target,
            orbit_model="earth-point-mass",
            steering="tangential-COM-1s-wet-mass",
            thrust_n=g.THRUST,
            isp_s=g.ISP,
            g0=g.G,
            propellant_kg=g.PROPELLANT,
            engine_w=g.BURN_W,
            capacity_wh=base.CAPACITY / 3600,
            minimum_soc=g.RESERVE,
            tolerance_m=g.TOLERANCE,
            dwell_s=g.DWELL,
            solar_normal_b=[0, 0, -1],
            panel_area_m2=1.0,
            panel_efficiency=0.2,
        )
        if curriculum:
            self.contract["curriculum"] = curriculum
        if self.mode == "F":
            self.contract.update(
                site_model="nominal-subtrack-rotating",
                earth_rate_rad_s=g.EARTH_RATE,
                target_epochs_s=list(g.T_OBS),
                station_epochs_s=list(g.T_DOWN),
                observation_half_s=g.WINDOW,
                pass_half_s=g.PASS,
                image_mb=g.IMAGE_MB,
                capture_mb_s=g.CAPTURE_MB_S,
                down_mb_s=g.DOWN_MB_S,
                storage_mb=g.STORAGE_MB,
                payload_w=g.PAYLOAD_W,
                tx_w=g.TX_W,
                min_elevation_deg=10.0,
                max_camera_angle_deg=25.0,
                max_antenna_angle_deg=70.0,
                max_rate_dps=g.RATE_LIMIT,
            )

        self.set_energy(settings.get("energy"))

    def set_energy(self, profile):
        """Configure only the initial charge, orbital phase and site epochs.

        A requested lead sets a nominal cylindrical-shadow crossing with
        equinox Sun along +X. BSK's SPICE/eclipsing-body geometry alone
        determines the actual shadow, including penumbra, at each tick.
        """
        self.energy = profile
        self.targets, self.stations = g.T_OBS, g.T_DOWN
        if profile is None:
            return
        task.require(self.mode == "F", "Energy profiles require RL-F")
        task.require(
            profile.get("blocks", 1) == self.blocks, "Mission duration changed"
        )
        self.targets, self.stations = g.mission_windows(profile)
        self.contract = dict(
            self.contract,
            energy=profile,
            target_epochs_s=list(self.targets),
            station_epochs_s=list(self.stations),
            spacecraft=dict(
                self.contract["spacecraft"],
                storedCharge_Init=profile["initial_soc"] * base.CAPACITY,
            ),
        )

    def close(self):
        self.sim.close()

    def reset(self, *, seed=None, options=None):
        super().reset(seed=seed)
        self.record = bool(options and options.get("record"))
        if self.record:
            key = options["case_seed"]
        else:
            self.episode += 1
            key = self.episode
        # SB3 also starts a fresh episode after the final rollout. An
        # evaluation always uses the selected altitude, even after training.
        index = len(self.training)
        self.target = self.contract["target_axis_m"]
        if not self.record and index < len(self.training_deltas):
            self.target = R0 + 1000.0 * self.training_deltas[index]
        self.initial = base.initial_conditions(key)
        if self.energy:
            self.initial["storedCharge_Init"] = self.contract["spacecraft"][
                "storedCharge_Init"
            ]
            lead = self.energy.get("eclipse_lead_s")
            if lead is not None:
                phase = pi - asin(EARTH / R0) - N * lead
                tilt = radians(self.contract["inclination_deg"])
                u, v = cos(phase), sin(phase)
                self.initial["rN"] = (
                    R0 * np.array([u, v * cos(tilt), v * sin(tilt)])
                ).tolist()
                self.initial["vN"] = (
                    (N * R0) * np.array([-v, u * cos(tilt), u * sin(tilt)])
                ).tolist()
        sat = self.sim.satellite
        sat.record = self.record
        sat.pilot = self.pilot
        sat.target_count = len(self.targets)
        sat.sites = (
            scenario(
                self.initial["rN"], self.initial["vN"], self.targets, self.stations
            )
            if self.mode == "F"
            else []
        )
        self.sim.reset(seed=key)
        self.sat = self.sim.satellite
        self.ops = self.sat.ops
        self.step_id = 0
        self.seconds = 0
        self.goal = np.array(self.initial["sigma_init"])
        self.score = 0.0
        self.inside_since = None
        self.frames = []
        self.actions = []
        self.reason = None
        self.readback()
        return self.observe(), {}

    def observe(self):
        sun = unit(np.asarray(self.sat.sun.read().PositionVector) - self.r)
        self.sun = sun
        self.normal = unit(np.cross(self.r, self.v))
        angle = atan2(
            float(unit(self.r) @ unit(np.cross(self.normal, [1.0, 0.0, 0.0]))),
            self.r[0] / np.linalg.norm(self.r),
        )
        obs = g.orbit_obs(
            self.gap,
            self.u,
            self.w,
            self.duration - self.seconds,
            g.PROPELLANT - self.ops.used,
            self.soc,
            self.sunlight,
            angle,
            self.duration,
        )
        if self.mode == "F":
            t = self.seconds
            obs_t = next(
                (
                    s
                    for i, s in enumerate(self.targets)
                    if s + g.WINDOW > t and self.ops.collected[i] < g.IMAGE_MB
                ),
                None,
            )
            tx_t = next((s for s in self.stations if s + g.PASS > t), None)
            # Only complete images may be transferred. Keep partial captures on board.
            ready = np.where(self.ops.collected >= g.IMAGE_MB, g.IMAGE_MB, 0.0).sum()
            sent = float(self.ops.received.sum())
            aim = base.rbk.MRP2C(self.sigma)[2]

            def alignment(epoch):
                if epoch is None:
                    return 0.0
                site = next(site for site in self.ops.sites if site[0] == epoch)
                return 0.5 + 0.5 * geometry(t, self.r, aim, site)[0]

            def rel(s, w):
                return 0.0 if s is None else max(0.0, min(1.0, (s + w - t) / 600.0))

            def ahead(s, w):
                return 1.0 if s is None else min(1.0, max(0.0, (s - w - t) / 600.0))

            obs.extend(
                [
                    float(bool(obs_t and abs(obs_t - t) <= g.WINDOW)),
                    float(bool(tx_t and abs(tx_t - t) <= g.PASS)),
                    (ready - sent) / g.STORAGE_MB,
                    # Normalize cumulative progress by the task volume.
                    # Queued data stays relative to the unchanged physical store.
                    self.ops.collected.sum() / (len(self.targets) * g.IMAGE_MB),
                    sent / (len(self.targets) * g.IMAGE_MB),
                    ahead(obs_t, g.WINDOW),
                    ahead(tx_t, g.PASS),
                    alignment(obs_t),
                    alignment(tx_t),
                    0.5 - 0.5 * float(aim @ sun),
                    min(1.0, self.rate / 3.0),
                    rel(obs_t, g.WINDOW),
                    rel(tx_t, g.PASS),
                ]
            )
        return np.asarray(obs, dtype=np.float32)

    def nominal(self, obs):
        return [g.reference(obs)]

    def readback(self, span=None):
        logs = self.sat.logs
        body = logs["body"]
        times = body.times() // 1_000_000_000
        count = (span or g.PERIOD) if self.step_id else 1
        task.require(
            len(times) == count and int(times[-1]) == self.seconds,
            "Missing native samples",
        )
        r = body.r_BN_N
        v = body.v_BN_N
        sigma = body.sigma_BN
        omega = body.omega_BN_B
        axis, u, w, amp = g.elements(r, v, MU)
        gap = self.target - axis
        theta, rate = base.core.errors(sigma, omega, self.goal)
        soc = logs["battery"].storageLevel / base.CAPACITY
        sunlight = logs["illumination"].shadowFactor
        good = (np.abs(gap) <= g.TOLERANCE) & (amp <= g.TOLERANCE)
        if not good[-1]:
            self.inside_since = None
        elif not good.all():
            self.inside_since = int(times[np.flatnonzero(~good)[-1] + 1])
        elif self.inside_since is None:
            self.inside_since = int(times[0])
        self.r = r[-1].copy()
        self.v = v[-1].copy()
        self.sigma = sigma[-1].copy()
        self.rate = float(rate[-1])
        self.gap, self.u, self.w = map(float, (gap[-1], u[-1], w[-1]))
        self.soc = float(soc[-1])
        self.sunlight = float(sunlight[-1])
        if self.record:
            task.require(
                len(self.ops.history) == len(times)
                and all(
                    np.array_equal(rec.times(), body.times()) for rec in logs.values()
                ),
                "Asynchronous spacecraft buses",
            )
            sun_vectors = logs["sun"].PositionVector - r
            sun_distance = np.linalg.norm(sun_vectors, axis=1, keepdims=True)
            sun_vectors /= sun_distance
            solar = logs["solar"].netPower
            net = logs["battery"].currentNetPower
            draw = -np.column_stack([logs[f"bus{i}"].netPower for i in range(3)])
            speeds = np.column_stack([logs[f"rw{i}"].Omega for i in range(3)])
            motors = np.column_stack([logs[f"rw{i}"].u_current for i in range(3)])
            for j, t in enumerate(times):
                f = self.ops.history[j]
                f.update(
                    seconds=int(t),
                    decision=self.step_id - 1 if self.step_id else None,
                    position_m=r[j].tolist(),
                    velocity_mps=v[j].tolist(),
                    axis_m=axis[j],
                    axis_error_m=-gap[j],
                    ecc_amplitude_m=amp[j],
                    radial_error_m=-gap[j] - u[j],
                    sigma_bn=sigma[j].tolist(),
                    omega_rad_s=omega[j].tolist(),
                    goal_mrp=self.goal.tolist(),
                    error_deg=theta[j],
                    rate_dps=rate[j],
                    wheel_w=draw[j].tolist(),
                    motor_nm=motors[j].tolist(),
                    wheel_rad_s=speeds[j].tolist(),
                    soc=soc[j],
                    sunlight=sunlight[j],
                    sun_n=sun_vectors[j].tolist(),
                    solar_w=solar[j],
                    net_w=net[j],
                    inside=bool(good[j]),
                )
                if self.energy:
                    f["sun_distance_m"] = float(sun_distance[j, 0])
                self.frames.append(f)
            self.ops.history.clear()
        for rec in logs.values():
            rec.clear()
        return (
            float(np.mean(good)),
            float(np.mean((theta > g.AIM_LIMIT) | (rate > g.RATE_LIMIT))),
            float(np.min(soc)),
        )

    def step(self, action):
        name = task.decision(self.mode, [int(i) for i in action])[0]
        t = self.seconds
        before = hypot(self.gap, hypot(self.u, self.w))
        old_fuel = self.ops.used
        old_mb = float(self.ops.collected.sum())
        old_tx = float(self.ops.received.sum())
        old_full = int(np.sum(self.ops.received >= g.IMAGE_MB))
        if name in ("observe", "downlink"):
            # Track the centre of the next pointing interval. Service still
            # requires measured attitude, actual visibility and an open window.
            self.goal = target_mrp(-(self.r + g.PERIOD * 0.5 * self.v), self.normal)
        elif name == "charge" or self.mode == "E":
            self.goal = target_mrp(-self.sun, self.normal)
        if self.pilot is not None:
            self.ops.inner.target = base.rbk.MRP2C(self.goal)
        self.ops.schedule(name, t)
        _, _, done, truncated, _ = self.sim.step(self.goal.copy())
        self.step_id += 1
        self.seconds += g.PERIOD
        last = self.step_id == self.n_steps
        if self.energy and done and self.sat.logs["battery"].storageLevel[-1] <= 0:
            # Native BSK-RL stops on the actual depletion tick. Keep the
            # shorter terminal step. Never pad a depleted flight or accept
            # an unrelated exception as a physical completion.
            self.seconds = int(round(self.sim.simulator.sim_time))
            task.require(t < self.seconds <= t + g.PERIOD, "Invalid battery stop time")
            self.reason = "battery"
            last = True
        elif (done or truncated) and not last:
            raise RuntimeError("BSK-RL stopped before the requested horizon")
        fraction, slew, soc = self.readback(self.seconds - t)
        captured = (
            not self.reason
            and self.inside_since is not None
            and self.seconds - self.inside_since >= g.DWELL
        )
        terms = g.score_terms(
            self.mode,
            before,
            self.gap,
            hypot(self.u, self.w),
            (self.ops.used - old_fuel) * 1000,
            fraction,
            last,
            captured,
            float(self.ops.collected.sum()) - old_mb,
            float(self.ops.received.sum()) - old_tx,
            int(np.sum(self.ops.received >= g.IMAGE_MB)) - old_full,
            soc,
            slew,
            self.ops.running_draw,
            self.ops.inhibited,
        )
        score = float(sum(terms.values()))
        self.score += score
        if self.record:
            self.actions.append(
                dict(
                    seconds=t,
                    reward=score,
                    cumulative=self.score,
                    terms=terms,
                    target_mrp=self.goal.tolist(),
                    inhibited=self.ops.inhibited,
                )
            )
            if self.pilot is not None:
                self.actions[-1]["arbitration"] = self.pilot.current
        elif last:
            self.completed_deltas.append((self.target - R0) / 1000.0)
            self.training.append(self.score)
        return self.observe(), score, last, False, {}

    def metrics(self):
        return g.summarize(self.contract, self.frames, self.actions, self.reason)

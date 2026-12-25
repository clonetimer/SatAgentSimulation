"""用途：用独立 V5 解释器复现两个 BSK-RL 敏捷对地观测示例。
参数：无需额外参数，使用固定种子及五步随机动作。
输出：包含环境版本、状态、动作和奖励的 JSON。

Reference https://avslab.github.io/bsk_rl/examples/aeos.html
"""

import json
from importlib.metadata import version

import numpy as np
from Basilisk.architecture import bskLogging
from Basilisk.utilities import orbitalMotion
from bsk_rl import SatelliteTasking, act, data, obs, sats, scene
from bsk_rl.sim import fsw
from bsk_rl.utils.orbital import orbital_period, random_orbit, rv2HN


class OpportunityDensity(obs.Observation):
    def get_obs(self):
        sat = self.satellite
        now = self.simulator.sim_time
        sat.calculate_additional_windows(now + 21 * 180 - sat.window_calculation_time)
        bins = np.zeros(20)
        for target, windows in sat.upcoming_opportunities_dict(types="target").items():
            index = int((windows[0][1] - now) // 180)
            if 0 <= index < len(bins):
                bins[index] += target.priority / 5
        return bins


def sunlight(sat):
    world = sat.simulator.world
    sun = world.gravFactory.spiceObject.planetStateOutMsgs[world.sun_index].read()
    d = sat.dynamics
    direction = rv2HN(d.r_BN_N, d.v_BN_N) @ (np.array(sun.PositionVector) - d.r_BN_N)
    return direction / np.linalg.norm(direction)


def make_env(power):
    props = [
        dict(prop=k, norm=n)
        for k, n in (
            ("omega_BH_H", 0.03),
            ("c_hat_H", 1),
            ("r_BN_P", orbitalMotion.REQ_EARTH * 1000),
            ("v_BN_P", 7616.5),
        )
    ]
    capacity = (120 if power else 8000) * 3600.0
    args = dict(
        batteryStorageCapacity=capacity,
        storedCharge_Init=capacity,
        dataStorageCapacity=160e9,
        imageTargetMinimumElevation=np.arctan(1.6),
        imageRateErrorRequirement=0.01,
        imageAttErrorRequirement=0.01,
        K3=3.0,
        K1=0.25,
        servo_P=30.0,
        servo_Ki=5.0,
        omega_max=np.deg2rad(5),
        u_max=0.4,
        oe=lambda: random_orbit(alt=800),
    )
    if power:
        props.extend(
            [
                dict(prop="battery_charge_fraction"),
                dict(
                    prop="wheel_speed_3",
                    fn=lambda s: np.asarray(s.dynamics.wheel_speeds[:3]) / 630,
                ),
                dict(prop="s_hat_H", fn=sunlight),
            ]
        )
        args.update(
            storedCharge_Init=lambda: capacity * np.random.uniform(0.4, 1.0),
            wheelSpeeds=lambda: np.random.uniform(-2000, 2000, 3),
            rwBasePower=20.4,
            thrusterPowerDraw=-30,
            instrumentPowerDraw=-10,
            desatAttitude="nadir",
            nHat_B=np.array([0, 0, -1]),
        )

    class Agile(sats.ImagingSatellite):
        fsw_type = fsw.SteeringImagerFSWModel
        action_spec = [act.Image(n_ahead_image=32)] + ([act.Charge()] if power else [])
        observation_spec = [
            obs.SatProperties(*props),
            obs.OpportunityProperties(
                *(
                    dict(prop=k, norm=n)
                    for k, n in (
                        ("priority", 1),
                        ("r_LB_H", 800000),
                        ("target_angle", np.pi / 2),
                        ("target_angle_rate", 0.03),
                        ("opportunity_open", 300),
                        ("opportunity_close", 300),
                    )
                ),
                type="target",
                n_ahead_observe=32,
            ),
        ] + ([obs.Eclipse(norm=None), OpportunityDensity()] if power else [])

    return SatelliteTasking(
        satellite=Agile("EO1_power" if power else "EO1", sat_args=args),
        scenario=scene.UniformTargets(3000),
        rewarder=data.UniqueImageReward(),
        time_limit=5 * orbital_period(7171000, orbitalMotion.MU_EARTH * 1e9),
        max_step_duration=300.0,
        sim_rate=0.5,
        terminate_on_time_limit=True,
        failure_penalty=0.0,
    )


def run(power, seed=42):
    env = make_env(power)
    try:
        state, _ = env.reset(seed=seed)
        env.action_space.seed(seed)
        frames = [dict(state=state.tolist())]
        for _ in range(5):
            a = env.action_space.sample()
            state, reward, done, truncated, info = env.step(a)
            frames.append(
                dict(
                    state=state.tolist(),
                    action=int(a),
                    reward=float(reward),
                    duration=info["d_ts"],
                )
            )
            if done or truncated:
                raise RuntimeError("Unexpected early termination")
        if not all(
            env.observation_space.contains(np.asarray(f["state"]))
            and np.isfinite(f["state"]).all()
            for f in frames
        ):
            raise ValueError("Invalid observation")
        return dict(
            power=power,
            seed=seed,
            dimension=state.size,
            actions=int(env.action_space.n),
            frames=frames,
        )
    finally:
        env.close()


if __name__ == "__main__":
    bskLogging.setDefaultLogLevel(bskLogging.BSK_WARNING)
    print(
        json.dumps(
            dict(version=version("bsk-rl"), runs=[run(False), run(True)]),
            allow_nan=False,
        )
    )

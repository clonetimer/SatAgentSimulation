# 用途为复算控制力矩陀螺机动的数值误差。
# 参数包括归档、积分子步和电机做功检查选项。
# 输出为动量与能量一致性统计。
"""Check the numerical resolution of archived V5 momentum maneuvers.

Each interval starts at its original state. Hold the original commands, field
and disturbance, then re-integrate using inertial angular momentum, quaternion,
wheel momenta and generalized CMG momenta instead of native angular rates.
This is a local truncation study, not a new closed-loop trajectory.
"""

import argparse
import json
import zipfile
from pathlib import Path
from functools import lru_cache
import numpy as np

if __package__:
    from . import validate_v5_momentum_dynamics as dyn
    from .validate_v5_attitude import check, near, quat
    from .compare_v5_cmg import archive, write_rows
else:
    import validate_v5_momentum_dynamics as dyn
    from validate_v5_attitude import check, near, quat
    from compare_v5_cmg import archive, write_rows

DT, G, JW, JS, JT, JG = dyn.DT, dyn.G, dyn.JW, dyn.JS, dyn.JT, dyn.JG
HUB = np.diag(dyn.LOCKED_INERTIA - JW)
HYBRID_HUB = HUB - dyn.CENTRE
# Eliminate the angular rates stored in the rotor and gimbal momenta.
REST = HYBRID_HUB + len(G) * JG * np.eye(3) - JG * G.T @ G


def unit(q):
    return q / np.linalg.norm(q, axis=1, keepdims=True)


def quaternion_rate(q, w):
    return 0.5 * np.column_stack(
        [-np.sum(q[:, 1:] * w, axis=-1), q[:, :1] * w + np.cross(q[:, 1:], w)]
    )


def project(axes, v):
    return np.einsum("ijk,ik->ij", axes, v)


def canonical(field, hybrid):
    """Columns q, H_N, wheel momenta, followed on CMG by p_s, p_g, gamma."""
    q = quat(field("sigma_bn"))
    w = field("omega_rad_s")
    hw = JW * (field("wheel_rad_s") + w)
    if hybrid:
        theta = field("cmg_angle_rad")
        s, _ = dyn.components(theta)
        ps = JS * (field("cmg_spin_rad_s") + project(s, w))
        pg = JG * (field("cmg_rate_rad_s") + w @ G.T)
        total = w @ HYBRID_HUB + hw + field("cmg_total_h_nms")
        return np.column_stack([q, dyn.rotate(q, total, True), hw, ps, pg, theta])
    return np.column_stack([q, dyn.rotate(q, w @ HUB + hw, True), hw])


def rates(state, hybrid):
    q = unit(state[:, :4])
    h = dyn.rotate(q, state[:, 4:7]) - state[:, 7:10]
    if not hybrid:
        return q, h / np.diag(HUB), None, None
    ps, pg, theta = state[:, 10:14], state[:, 14:18], state[:, 18:]
    s, t = dyn.components(theta)
    mat = REST - JT * np.einsum("ijk,ijl->ikl", s, s)
    residual = h - np.einsum("ijk,ij->ik", s, ps) - pg @ G
    w = np.linalg.solve(mat, residual[..., None])[..., 0]
    return q, w, s, t


def commands(field, hybrid):
    # Commands are sampled at the left boundary. The disturbance port logs
    # the completed interval, so its first meaningful sample is at dt.
    u = [
        field("motor_nm")[:-1],
        field("disturbance_nm")[1:],
        field("dipole_am2")[:-1],
        field("field_n_t")[:-1],
    ]
    if hybrid:
        u += [field("cmg_us_nm")[:-1], field("cmg_ug_nm")[:-1]]
    return np.column_stack(u)


def shaft_rates(state, hybrid, w, s):
    """Relative motor angular rates from generalized momenta."""
    rw = state[:, 7:10] / JW - w
    if not hybrid:
        return rw, None, None
    spin = state[:, 10:14] / JS - project(s, w)
    gimbal = state[:, 14:18] / JG - w @ G.T
    return rw, spin, gimbal


def kinetic_energy(state, hybrid):
    """Rotational kinetic energy, one half the momentum/velocity pairing."""
    q, w, s, _ = rates(state, hybrid)
    rw, spin, gimbal = shaft_rates(state, hybrid, w, s)
    twice = np.sum(dyn.rotate(q, state[:, 4:7]) * w + state[:, 7:10] * rw, axis=1)
    if hybrid:
        twice += np.sum(state[:, 10:14] * spin + state[:, 14:18] * gimbal, axis=1)
    return 0.5 * twice


class SpeedPeaks:
    """Resolve speed limits between raw frames, using accepted RK knots only."""

    def __init__(self, samples, times):
        samples = np.asarray(samples, dtype=float)
        times = np.asarray(times, dtype=float)
        self.endpoints = np.maximum(abs(samples[:-1]), abs(samples[1:]))
        self.peak = self.endpoints.copy()
        self.at = np.where(
            abs(samples[:-1]) >= abs(samples[1:]), times[:-1, None], times[1:, None]
        )
        self.start = times[:-1, None]

    def observe(self, offset, rates):
        values = np.abs(rates)
        np.copyto(self.at, self.start + offset, where=values > self.peak)
        np.maximum(values, self.peak, out=self.peak)

    def report(self, name, limit, scale, coarse):
        check(np.isfinite(self.peak).all(), "nonfinite speed")
        i, j = np.unravel_index(self.peak.argmax(), self.peak.shape)
        over = self.peak >= limit
        hidden = over & (self.endpoints < limit)
        return {
            name + "_frame_peak": float(self.endpoints.max() * scale),
            name + "_peak": float(self.peak[i, j] * scale),
            name + "_unit": int(j + 1),
            name + "_at_s": float(self.at[i, j]),
            name + "_margin": float((limit - self.peak[i, j]) * scale),
            name + "_limit_intervals": int(np.any(over, axis=1).sum()),
            name + "_hidden_intervals": int(np.any(hidden, axis=1).sum()),
            name + "_refinement": float(abs(self.peak - coarse.peak).max() * scale),
        }


def propagate(y, u, hybrid, substeps, work=None, peaks=None):
    """Propagate all requested intervals in parallel, independently."""
    dt = DT / substeps

    def rhs(state, weight, offset=None):
        q, w, s, t = rates(state, hybrid)
        # Wheels and CMG exchange momentum internally. Only the disturbance
        # and the rod dipole crossed with B can change H in inertial space.
        external = dyn.rotate(q, u[:, 3:6], True) + np.cross(
            dyn.rotate(q, u[:, 6:9], True), u[:, 9:12]
        )
        # Optional quadrature uses every fine integration stage and is
        # independent of the application's sampled motor power formula.
        observe = peaks is not None and offset is not None
        if work is not None or observe:
            rw, spin, gimbal = shaft_rates(state, hybrid, w, s)
        if observe:
            peaks["wheel_rpm"].observe(offset, rw)
            if hybrid:
                peaks["gimbal_rad_s"].observe(offset, gimbal)
        if work is not None:
            wheel_w = rw * u[:, :3]
            power = np.sum(w * dyn.rotate(q, external) + wheel_w, axis=1)
            work[:, 1] += weight * np.maximum(wheel_w, 0).sum(axis=1)
            if hybrid:
                spin_w, frame_w = spin * u[:, 12:16], gimbal * u[:, 16:20]
                power += np.sum(spin_w + frame_w, axis=1)
                work[:, 2] += weight * np.sum(
                    np.maximum(spin_w, 0) + np.maximum(frame_w, 0), axis=1
                )
            work[:, 0] += weight * power
        derivatives = [quaternion_rate(q, w), external, u[:, :3]]
        if hybrid:
            ps, pg = state[:, 10:14], state[:, 14:18]
            pg_dot = u[:, 16:20] + (ps - JT * project(s, w)) * project(t, w)
            derivatives.extend([u[:, 12:16], pg_dot, pg / JG - w @ G.T])
        return np.column_stack(derivatives)

    for step in range(substeps):
        # The endpoint samples are already included. RK stage predictors
        # (b, c, d) are not samples of the accepted trajectory.
        a = rhs(y, dt / 6, step * dt if step else None)
        b = rhs(y + a * (dt / 2), dt / 3)
        c = rhs(y + b * (dt / 2), dt / 3)
        d = rhs(y + c * dt, dt / 6)
        y = y + (dt / 6) * (a + 2 * b + 2 * c + d)
        y[:, :4] = unit(y[:, :4])
    return y


def differences(left, right, hybrid):
    q, w, _, _ = rates(left, hybrid)
    r, v, _, _ = rates(right, hybrid)
    # Chord distance avoids the loss of precision of acos near zero and
    # ensures that an MRP shadow switch does not appear as a physical slew.
    chord = np.minimum(dyn.norm(q - r), dyn.norm(q + r))
    angle = np.rad2deg(4 * np.arcsin(np.minimum(1, chord / 2)))
    out = {
        "angle_deg": angle,
        "rate_dps": np.rad2deg(dyn.norm(w - v)),
        "h_nms": dyn.norm(left[:, 4:7] - right[:, 4:7]),
    }
    if hybrid:
        out["gimbal_rad"] = np.max(abs(left[:, 18:] - right[:, 18:]), axis=1)
        out["gimbal_rad_s"] = np.max(
            abs((left[:, 14:18] - right[:, 14:18]) / JG - (w - v) @ G.T), axis=1
        )
    return out


def diagnose(frames, hybrid, substeps=16, *, motor_work=False, speed_peaks=False):
    check(
        len(frames) > 1 and substeps >= 2 and substeps % 2 == 0,
        "need intervals and an even refinement",
    )

    @lru_cache(None)
    def field(name):
        return np.asarray([row[name] for row in frames], dtype=float)

    times = field("seconds")
    near("interval times", np.diff(times), np.full(len(frames) - 1, DT))
    y = canonical(field, hybrid)
    near(
        "total momentum reconstruction",
        rates(y, hybrid)[1],
        field("omega_rad_s"),
        1e-10,
    )
    u = commands(field, hybrid)
    jf = np.zeros((len(u), 3)) if motor_work else None
    jc = np.zeros_like(jf) if motor_work else None
    meters = {}
    if speed_peaks:
        meters["wheel_rpm"] = (field("wheel_rad_s"), 200 * np.pi, 30 / np.pi)
        if hybrid:
            meters["gimbal_rad_s"] = (field("cmg_rate_rad_s"), 1.0, 1.0)

    def monitors():
        return {k: SpeedPeaks(v[0], times) for k, v in meters.items()} or None

    pf, pc = monitors(), monitors()
    fine = propagate(y[:-1], u, hybrid, substeps, jf, pf)
    coarse = propagate(y[:-1], u, hybrid, substeps // 2, jc, pc)
    local = differences(y[1:], fine, hybrid)
    refine = differences(coarse, fine, hybrid)
    balance = y[1:, 4:7] - fine[:, 4:7]
    accumulated = dyn.norm(np.cumsum(balance, axis=0))
    result = dict(
        intervals=len(frames) - 1,
        reference_dt_s=DT / substeps,
        balance_peak_nms=accumulated.max(),
        balance_end_nms=accumulated[-1],
    )
    for name, (_, limit, scale) in meters.items():
        result.update(pf[name].report(name, limit, scale, pc[name]))
    if motor_work:
        # Each interval starts at the archived state, avoiding extrapolation
        # of a perturbed open-loop trajectory. Add the nominal 0.4 W per
        # motor to the positive mechanical work at 50% efficiency.
        seconds = DT * len(u)
        wheel_wh = (1.2 * seconds + 2 * jf[:, 1].sum()) / 3600
        cmg_wh = (1.6 * seconds + 2 * jf[:, 2].sum()) / 3600 if hybrid else 0.0
        measured = field("energy_wh")[-1] + (field("cmg_wh")[-1] if hybrid else 0.0)
        kinetic = kinetic_energy(y, hybrid)
        result.update(
            wheel_reference_wh=wheel_wh,
            cmg_reference_wh=cmg_wh,
            motor_bias_mwh=1000 * (measured - wheel_wh - cmg_wh),
            motor_refinement_mwh=2 * np.abs((jf - jc)[:, 1:]).sum() / 3.6,
            work_balance_j=abs(np.diff(kinetic) - jf[:, 0]).max(),
            reference_balance_j=abs(
                kinetic_energy(fine, hybrid) - kinetic[:-1] - jf[:, 0]
            ).max(),
        )
    for field_name, errors in local.items():
        check(
            np.isfinite(errors).all() and np.isfinite(refine[field_name]).all(),
            "nonfinite reference",
        )
        idx = int(np.argmax(errors))
        result[field_name] = errors[idx]
        result["at_" + field_name + "_s"] = times[idx + 1]
        result["refinement_" + field_name] = refine[field_name].max()
    return result


def study(
    path, training_dir, substeps, all_branches, *, motor_work=False, speed_peaks=False
):
    data, _, digest, records, _ = archive(path, training_dir)
    default = (
        {"cmg_cadence", "cmg_rla", "cmg_cost", "cmg_dynamic"}
        if data["settings"].get("dynamic_cost")
        else {"cmg_cadence", "cmg_rla", "cmg_cost"}
        if data["mission"].get("handover_cost")
        else {"cmg_projected", "cmg_rla"}
        if data["mission"].get("switching")
        else {"learned", "cmg_learned"}
    )
    with zipfile.ZipFile(path) as z:
        for r in records:
            seed, branch = r["seed"], r["branch"]
            if not all_branches and branch not in default:
                continue
            trace = json.loads(z.read(f"{seed}/{branch}.json"))
            metrics = diagnose(
                trace["frames"],
                branch.startswith("cmg_"),
                substeps,
                motor_work=motor_work,
                speed_peaks=speed_peaks,
            )
            yield dict(
                archive=data["id"],
                sha256=digest,
                seed=seed,
                branch=branch,
                integrator=data["mission"].get("integrator", "bsk-rk4"),
                power_model=data["mission"].get("motor_work", "legacy"),
                **metrics,
            )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archives", type=Path, nargs="+")
    parser.add_argument("--training-dir", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--substeps", type=int, choices=(4, 8, 16, 32, 64), default=16)
    parser.add_argument(
        "--motor-work",
        action="store_true",
        help="integrate positive motor work and verify rotational energy balance",
    )
    parser.add_argument(
        "--speed-peaks",
        action="store_true",
        help="scan accepted substeps for wheel and gimbal rate peaks between samples",
    )
    parser.add_argument(
        "--all-branches",
        action="store_true",
        help="default: matched wheel/CMG pair, or fixed/learned handover for RL-A",
    )
    args = parser.parse_args()
    check(args.output.suffix.lower() == ".csv", "output must be a CSV")
    rows = []
    seen = set()
    for path in args.archives:
        group = list(
            study(
                path,
                args.training_dir,
                args.substeps,
                args.all_branches,
                motor_work=args.motor_work,
                speed_peaks=args.speed_peaks,
            )
        )
        check(group and group[0]["archive"] not in seen, "missing or duplicate archive")
        seen.add(group[0]["archive"])
        rows.extend(group)
        print(
            f"{path.stem}: {sum(r['intervals'] for r in group)} intervals, "
            f"peak local attitude {max(r['angle_deg'] for r in group):.4g} deg, "
            f"rate {max(r['rate_dps'] for r in group):.4g} deg/s",
            flush=True,
        )
    write_rows(args.output, rows)


if __name__ == "__main__":
    main()

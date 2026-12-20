"""V3-only native parameter identification and independent forward validation."""
import logging
import math

import numpy as np

SOC = "eps.battery_soc"
ENERGY = "eps.battery_energy_wh"
SUN = "eps.solar_array_power_w"
TEMP = "thermal.payload_temp_c"
FLOW = "thermal.node_conduction_net_solar_panel_w"
ANGLE = "adcs.pointing_error_deg"
SPEED = "adcs.rw.actual_speed_rad_s_0"
DRAG = "adcs.rw.actual_friction_torque_nm_0"
EXTRA = (ENERGY, TEMP, FLOW, SPEED, DRAG, "thermal.solar_panel_temp_k", "thermal.structure_temp_k")
# Parameter, driving observation, engineering scale for dimensionless validation.
PARAMS = {
    "capacity": ("battery_capacity_wh", SOC, .001),
    "solar": ("solar_efficiency", SUN, 100.),
    "heat": ("payload_specific_heat_j_kg_k", TEMP, .01),
    "path": ("solar_panel_structure_conductance_w_k", FLOW, 15.),
    "wheel": ("rw_viscous_friction_nms", DRAG, .001),
    "control": ("controller_k", ANGLE, .01),
}
GROUPS = {"capacity": ("capacity",), "solar": ("solar",), "thermal": ("heat", "path"),
          "attitude": ("wheel", "control"), "joint": tuple(PARAMS)}


def slope(x, y):
    den = np.dot(x, x)
    if den < 1e-16:
        raise ValueError("insufficient excitation")
    return float(np.dot(x, y) / den)


def estimate(group, domain, observed, nominal, replay):
    """No physical configuration is passed. Replay uses only the simulation initial state."""
    keys = GROUPS[group]
    args = {}
    if "capacity" in keys:
        args["battery_capacity_wh"] = slope(
            [r[SOC]-observed[0][SOC] for r in observed],
            [r[ENERGY]-observed[0][ENERGY] for r in observed])
    if "solar" in keys:
        args["solar_efficiency"] = domain.solar_efficiency * slope(
            [r[SUN] for r in nominal], [r[SUN] for r in observed])
    if "wheel" in keys:
        args["rw_viscous_friction_nms"] = max(0., slope(
            [r[SPEED] for r in observed], [-r[DRAG] for r in observed]))
    if "path" in keys:
        args["solar_panel_structure_conductance_w_k"] = max(0., slope(
            [r["thermal.structure_temp_k"]-r["thermal.solar_panel_temp_k"] for r in observed],
            [r[FLOW] for r in observed]))
        args["payload_specific_heat_j_kg_k"] = domain.payload_specific_heat_j_kg_k
    if "control" in keys:
        args["controller_k"] = domain.controller_k

    def config():
        return type(domain)(**{**domain.model_dump(), **args})

    # Finite difference Jacobian of the same native integrator, fitted to past frames only.
    dynamic = [k for k in keys if k in ("heat", "path", "control", "solar")]
    def vector(rows):
        return np.array([row[field]/scale for k in dynamic for _, field, scale in [PARAMS[k]]
                         for row in rows[1:]])
    if dynamic:
        target = vector(observed)
        for _ in range(5):
            base = vector(replay(config()))
            residual = target - base
            if np.linalg.norm(residual) < 1e-8:
                break
            jac = []
            for k in dynamic:
                field = PARAMS[k][0]
                value = args[field]
                step = max(.00001, value*.0001) * (-1 if value > 0 else 1)
                args[field] += step
                jac.append((vector(replay(config()))-base)/step)
                args[field] = value
            delta, _, rank, _ = np.linalg.lstsq(np.array(jac).T, residual, rcond=1e-9)
            if rank < len(dynamic):
                raise ValueError("unobservable parameter")
            for k, change in zip(dynamic, delta, strict=True):
                field = PARAMS[k][0]
                args[field] = max(0., float(args[field]+max(change, -.75*args[field])))
    return config()


class OnlineFit:
    def __init__(self, cfg, factory):
        self.cfg = cfg
        self.factory = factory
        self.group = cfg.fit_group
        self.params = [PARAMS[k] for k in GROUPS[self.group]]
        self.physical, self.nominal = [], []
        self.trial = None
        self.phase = "sampling"
        self.proposed = {}
        self.original = {k: getattr(cfg.simulation, k) for k, _, _ in self.params}
        self.confidence = self.switched = self.rolled_back = None
        self.scores = []
        self.bad = 0

    def close(self):
        if self.trial is not None:
            self.trial.abort()
            self.trial = None

    def replay(self, config):
        runtime = self.factory(config)
        try:
            return list(runtime.advance_to(2.))
        finally:
            runtime.abort()

    def score(self, row, obs):
        return sum(((row[k]-obs[k])/scale)**2 for _, k, scale in self.params)

    def update(self, pair, rollback=False):
        t, obs, base = pair["t"], pair["physical"], pair["baseline"]
        if rollback and self.phase in ("validating", "accepted", "active"):
            self.phase = "manual"
            self.rolled_back = t
            self.close()
        try:
            if self.phase == "sampling":
                self.physical.append(obs)
                self.nominal.append(base)
                if t == 2:
                    fitted = estimate(self.group, self.cfg.simulation, self.physical, self.nominal, self.replay)
                    self.proposed = {k: getattr(fitted, k) for k in self.original}
                    self.trial = self.factory(fitted)
                    list(self.trial.advance_to(t))
                    self.phase = "validating"
            elif self.trial is not None:
                rows = list(self.trial.advance_to(t))
                if len(rows) != 1 or abs(rows[0]["time_s"]-t) > 1e-8:
                    raise ValueError("skewed candidate")
                from .twin import project
                trial = project(rows[0])
                before, after = self.score(base, obs), self.score(trial, obs)
                if not math.isfinite(before + after):
                    raise ValueError("invalid prediction")
                if self.phase == "validating":
                    self.scores.append((before, after))
                    if len(self.scores) == 3:
                        b, a = map(sum, zip(*self.scores))
                        self.confidence = max(0., 1.-math.sqrt(a/b)) if b > 1e-14 else 0.
                        self.phase = "accepted" if self.confidence >= .5 else "rejected"
                        if self.phase == "rejected":
                            self.close()
                else:
                    self.bad = self.bad+1 if after > 1.21*before + 1e-12 else 0
                    if self.bad >= 3:
                        self.phase = "automatic"
                        self.rolled_back = t
                        self.close()
                    else:
                        self.phase = "active"
                        if self.switched is None:
                            self.switched = t
                        pair["simulation"] = trial
        except Exception:
            logging.exception("V3 fit unavailable, keeping nominal trajectory")
            self.phase = "unavailable"
            if self.switched is not None:
                self.rolled_back = t
            self.close()
        pair["calibration"] = dict(group=self.group, phase=self.phase, confidence=self.confidence,
            estimate=self.proposed, applied=self.proposed if self.phase=="active" else self.original,
            confirmed_s=self.switched, rollback_s=self.rolled_back, validation_frames=len(self.scores))

"""Supervised retries for the V3 fixed-axis two-pulse experiment."""
import math
import numpy as np
from components.thruster.model import G0
from sat_sim.bsk_engine.transfer_guidance import TransferGuidance
from sat_sim.orbit.transfer import _propagate
from .twin_propulsion import ARRIVAL, RATING, ISP, OPEN, CLOSE, FALL, RISE


def replan(plan, state, epoch, start, fuel):
    """Minimize along-track terminal miss with positive 100 ms pulse widths."""
    free, _ = _propagate(np.asarray([*state.r_BN_N, *state.v_BN_N]), np.linspace(epoch, ARRIVAL, 32))
    target = np.asarray(plan["recovery_target"])
    axis = np.asarray(plan["recovery_axis"])
    dr, dv = (target - free[-1]).reshape(2, 3) @ axis
    mass = plan["engine"]["spacecraft_mass_kg"] + fuel
    # Effective pulse area includes valve delays and linear rise/fall.
    best = dr**2 + (30*dv)**2
    result = []
    for first in range(0, 101):
        if 0 < first < 16:
            continue
        for second in range(0, 101):
            if 0 < second < 16 or not (first or second):
                continue
            burns = []
            left, pos, vel = fuel, 0., 0.
            for stamp, ticks in ((start, first), (40., second)):
                if not ticks:
                    continue
                width = ticks / 10
                end = round(stamp + width + CLOSE + FALL, 1)
                if stamp < start or end > ARRIVAL or (burns and stamp < burns[-1]["end_s"] + 1):
                    break
                effective = width + CLOSE - OPEN + (FALL - RISE)/2
                used = 2*RATING*effective/(ISP*G0)
                if left < used + .001:
                    break
                speed = ISP*G0*math.log1p(used/(mass-fuel+left-used))
                pos += speed * (ARRIVAL-stamp-OPEN-RISE/2-effective/2)
                vel += speed
                left -= used
                burns.append(dict(time_s=stamp, duration_s=width, end_s=end,
                                  reference_mrp=[0.,0.,0.], magnitude_m_s=speed, propellant_kg=used))
            else:
                score = (pos-dr)**2 + (30*(vel-dv))**2
                if score < best:
                    best, result = score, burns
    return result


class RecoveryGuidance(TransferGuidance):
    def bind(self, profile):
        self.profile = profile
        self.retry = dict(count=0, ready=-1., start=-1., status=0)
        profile.retry_samples = {}
        self.transitions = []
        if profile.repeated:
            self.retry.update(attempt=0, interrupted=-1., reason=0)

    def overlay(self, rows, plan, j2):
        # Batch predictions may straddle the instant the replacement was armed.
        from sat_sim.orbit.whole_transfer import overlay_live_transfer
        for armed_at, original in self.transitions:
            cut = next((i for i, row in enumerate(rows) if row["time_s"] >= armed_at), len(rows))
            overlay_live_transfer(rows[:cut], original, j2)
            rows = rows[cut:]
        self.transitions.clear()
        overlay_live_transfer(rows, plan, j2)

    def check(self, now):
        r, c = self.retry, self.controller
        if self.phase not in (6, 10) or self.profile.policy == "stop":
            return
        if r["start"] >= 0 or now >= ARRIVAL-3:
            r["status"] = 5
            return
        s = self.state()
        fault = getattr(self.profile, "prop_events", None)
        blocked = fault and fault.state(now).get("propulsion.event.valve_closed_active")
        allowed = (all(c.thruster_authorized) and c.feed_open and not c.mission_inhibit
                   and not c.safeModeInMsg().deviceStatus and c.permissionStatusOutMsg.read().deviceStatus)
        aligned = (self.state.isWritten() and
                   math.degrees(4*math.atan(math.hypot(*s.sigma_BN))) <= self.plan["tolerance_deg"] and
                   math.degrees(math.hypot(*s.omega_BN_B)) <= self.plan["rate_deg_s"])
        if blocked or not allowed or not aligned:
            r.update(count=0, ready=-1., status=1 if not aligned else 2)
            return
        r["count"] += 1
        if r["count"]*self.step < self.plan["settle_s"] + getattr(self.profile, "extra_settle_s", 0.):
            r["status"] = 1
            return
        if r["ready"] < 0:
            r["ready"] = now
        if self.profile.policy == "delay" and now < r["ready"]+5-1e-8:
            r["status"] = 3
            return
        start = round(now + self.plan["settle_s"], 1)
        fuel = float(self.tank_message.read().fuelMass)
        burns = replan(self.plan, s, self.state.timeWritten()*1e-9, start, max(0., fuel + getattr(self.profile, "fuel_bias", 0.)))
        if not burns:
            r["status"] = 5
            return
        r.update(start=burns[0]["time_s"], status=4)
        self.transitions.append((now, self.plan))
        self.arm(dict(self.plan, burns=burns))

    def UpdateState(self, nanos):
        now = round(nanos*1e-9, 9)
        if self.retry["status"] != 5:
            self.check(now)
        previous = self.phase
        fault = getattr(self.profile, "prop_events", None)
        blocked = (self.profile.repeated and previous in (2, 4) and fault
                   and now < self.plan["burns"][self.index]["end_s"]
                   and fault.state(now).get("propulsion.event.valve_closed_active"))
        if blocked:
            self.controller.cancel_burn()
            self.phase = 6
        super().UpdateState(nanos)
        # Count transitions, never the number of ticks spent waiting for clearance.
        if self.profile.repeated and previous in (1, 2, 3, 4) and self.phase in (6, 10):
            self.retry.update(count=0, ready=-1., start=-1., status=0,
                              attempt=self.retry["attempt"]+1, interrupted=now,
                              reason=3 if blocked else (1 if self.phase == 10 else 2))
        if nanos % 500_000_000 == 0:
            self.profile.retry_samples[nanos] = dict(self.retry)

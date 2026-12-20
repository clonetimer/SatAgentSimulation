"""Causal state analysis for V3. Never replace source samples or native rows."""
import math

from .twin_recording import ATTITUDE, POSITION

VELOCITY = tuple("orbit.velocity_m_s_"+a for a in "xyz")
OMEGA = tuple("attitude.truth.omega_BN_B_"+a for a in "xyz")
WHEELS = tuple("adcs.rw.speed_rad_s_"+str(i) for i in range(3))
SOC = "eps.battery_soc"
BATTERY = "thermal.battery_temp_c"
FUEL = "propulsion.fuel_mass_kg"
STORAGE = "data.storage_bits"
CAPACITY = "data.storage_capacity_bits"
TEMP = (BATTERY,"thermal.payload_temp_c","thermal.comm_temp_c","thermal.propulsion_temp_c")
CONTINUOUS = (*POSITION,*VELOCITY,*OMEGA,*WHEELS,SOC,*TEMP,FUEL,STORAGE)
DISCRETE = ("mission.mode_code","payload.active","comm.active","thermal.heater.heater_on",
            "propulsion.enabled","label.power_safe_mode_engaged")
FIELDS = (*CONTINUOUS,*DISCRETE,CAPACITY,"comm.downlink_rate_bps","comm.cumulative_delivered_bits",
          "payload.generated_bps","propulsion.fuel_mass_dot_kg_s","eps.battery_energy_wh",
          "comm.geometric_access","attitude.truth.pointing_error_deg")


def unit(q):
    n = math.hypot(*q)
    if not n:
        raise ValueError("Invalid attitude")
    return [v/n for v in q]


def product(p,q):
    w,x,y,z = p
    a,b,c,d = q
    return [w*a-x*b-y*c-z*d, w*b+x*a+y*d-z*c, w*c-x*d+y*a+z*b, w*d+x*c-y*b+z*a]


def vector(row, keys):
    return [row[k] for k in keys]


def observations(pair):
    if "sample" not in pair:
        return pair["physical"]
    # Delayed wheel observations are transported using only predicted speed changes.
    obs = dict(pair["physical"])
    packet = pair.get("received") or {}
    for i,key in enumerate(WHEELS):
        obs.pop(key,None)
        actual = f"adcs.rw.actual_speed_rad_s_{i}"
        if actual in packet.get("corrected",{}) and actual in (packet.get("candidate") or {}) and actual in pair["simulation"]:
            obs[key] = packet["corrected"][actual]+pair["simulation"][actual]-packet["candidate"][actual]
    obs.pop("adcs.pointing_error_deg",None)
    return obs


def analyze(pair,previous,gain):
    sim,obs = pair["simulation"],observations(pair)
    last = previous["simulation"] if previous else {}
    prior = previous["analysis"]["state"] if previous else {}
    state, innovations, observed = {},{},[]
    for key in CONTINUOUS:
        if key not in sim and key not in obs:
            continue
        if key not in sim:
            state[key] = obs[key]
            observed.append(key)
            continue
        pred = sim[key]+prior.get(key,0)-last.get(key,0) if key in prior and key in last else sim[key]
        if key in obs:
            observed.append(key)
            innovations[key] = obs[key]-pred
            pred += gain*innovations[key]
        state[key] = pred
    for k in (*DISCRETE,CAPACITY):
        if k in obs:
            observed.append(k)
            state[k] = obs[k]
        elif k in sim:
            state[k] = sim[k]
    for k,limit in ((SOC,1.),(STORAGE,state.get(CAPACITY,math.inf)),(FUEL,math.inf)):
        if k in state:
            state[k] = max(0.,min(limit,state[k]))
    if all(k in sim for k in ATTITUDE):
        q = unit(vector(sim,ATTITUDE))
        if all(k in prior and k in last for k in ATTITUDE):
            w,x,y,z = vector(last,ATTITUDE)
            q = unit(product(product(q,[w,-x,-y,-z]),vector(prior,ATTITUDE)))
        if all(k in obs for k in ATTITUDE) and obs.get("attitude.truth.valid",1):
            m = unit(vector(obs,ATTITUDE))
            dot = sum(a*b for a,b in zip(q,m))
            innovations["angle_deg"] = math.degrees(2*math.acos(min(1.,abs(dot))))
            q = unit([(1-gain)*a+math.copysign(gain,dot)*b for a,b in zip(q,m)])
            observed.extend(ATTITUDE)
        state.update(zip(ATTITUDE,q))
    return dict(state=state,observed=observed,innovation=innovations,gain=gain)

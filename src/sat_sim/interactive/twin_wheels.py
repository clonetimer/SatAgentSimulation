"""Independent wheel friction and PD feedback identification on the virtual V3 bench."""
from collections import deque
import math

from .twin_attitude import AttitudeProfile, AttitudeFit, ANGLE, SPEED, DRAG, MOTOR, ZERO, REQUEST, SIGMA, K
from .twin_power import TrackingFit, predict

KEYS = tuple(f"rw_{kind}_{i}" for i in range(3) for kind in ("viscous_friction_nms", "coulomb_friction_nm")) + ("controller_k", "controller_p")
CHANNELS = tuple("adcs.rw."+k[3:] for k in KEYS[:-2]) + (K, "adcs.controller_p")
RATE = tuple("adcs.omega_br_"+axis for axis in "xyz")
EARLY = tuple("adcs.rw.early_"+kind+"_"+str(i) for i in range(3) for kind in ("speed_rad_s","drag_nm"))
TICK = (*SPEED,*DRAG,*MOTOR,*SIGMA,*REQUEST,*ZERO,*RATE,ANGLE)
FIELDS = CHANNELS + RATE + EARLY + tuple(f"tick{lag}.{k}" for lag in (1,2) for k in TICK)


class WheelProfile(AttitudeProfile):
    compact_traces = True
    independent = True

    def __init__(self, domain, ramp=None):
        super().__init__(domain, ramp)
        self.values = tuple(getattr(domain,k) for k in KEYS)
        self.early = {}
        self.ticks = {}

    def capture(self, nanos, rw, guide, controller, ref):
        lag = 5 - (nanos // 100_000_000) % 5
        states = [msg.read() for msg in rw.rwOutMsgs]
        sigma = list(guide.sigma_BR)
        angle = math.degrees(4*math.atan(math.hypot(*sigma)))
        values = [*(s.Omega for s in states), *(s.frictionTorque for s in states),
                  *(s.u_current for s in states), *sigma,
                  *controller.cmdTorqueOutMsg.read().torqueRequestBody,
                  *ref.cmdTorqueOutMsg.read().torqueRequestBody, *guide.omega_BR_B, angle]
        self.ticks.update({f"tick{lag}.{k}":v for k,v in zip(TICK,values,strict=True)})

    def recorded(self, t):
        row = super().recorded(t)
        if hasattr(self, "retry_samples"):
            info = self.retry_samples.pop(round(t*1e9), None)
            if info and (self.policy != "stop" or self.repeated):
                row.update({"transfer.retry_"+k:v for k,v in info.items() if k != "count"})
        if hasattr(self,"payload_events"):
            self.payload_events.annotate(row,t)
        if hasattr(self,"prop_events"):
            self.prop_events.annotate(row,t)
        if hasattr(self,"comm_events"):
            self.comm_events.annotate(row,t)
        if hasattr(self,"thermal_events"):
            self.thermal_events.annotate(row,t)
        if hasattr(self,"eps_events"):
            self.eps_events.annotate(row,t)
        if hasattr(self, "injection"):
            self.injection.annotate(row, t)
        return row

    def apply(self, nanos, wheels, controller):
        if hasattr(self, "injection"):
            self.injection.apply(nanos)
        if hasattr(self,"eps_events"):
            self.eps_events.apply(nanos)
        # Hold both coefficients over each native measurement pair (t-0.3, t].
        values = self.values
        if self.ramp:
            t = ((nanos+499_999_999)//500_000_000)*.5
            r = self.ramp
            w = min(1.,max(0.,(t-r.start_s)/(r.end_s-r.start_s)))
            values = tuple(x+(getattr(r,k)-x)*w for x,k in zip(values,KEYS))
        for i, wheel in enumerate(wheels):
            wheel.cViscous, wheel.fCoulomb = values[2*i:2*i+2]
        controller.K, controller.P = values[-2:]

    def snapshot(self, rw):
        states = [msg.read() for msg in rw.rwOutMsgs]
        self.early = dict(zip(EARLY, (v for s in states for v in (s.Omega,s.frictionTorque))))

    def parameters(self, wheels, controller, guide):
        values = [v for wheel in wheels for v in (wheel.cViscous, wheel.fCoulomb)]
        return {**self.ticks, **self.early, **dict(zip(RATE,guide.omega_BR_B)),
                **dict(zip(CHANNELS,values+[controller.K,controller.P]))}


def measured(row):
    result = []
    for i in range(3):
        a,b = EARLY[2*i:2*i+2]
        x,y = row.get(a,0.), row[SPEED[i]]
        if min(abs(x),abs(y)) < .5 or x*y <= 0 or abs(x-y)<1e-4:
            result.extend((None,None))
            continue
        c = (row[b]-row[DRAG[i]])/(y-x)
        result.extend((c,(-row[DRAG[i]]-c*y)*math.copysign(1.,y)))
    # Regress the unsaturated torque residual on sigma_BR and omega_BR_B.
    u,v = [row[k] for k in SIGMA], [row[k] for k in RATE]
    r = [row[a]-row[b] for a,b in zip(ZERO,REQUEST)]
    def dot(x,y):
        return sum(a*b for a,b in zip(x,y))
    uu,vv,uv = dot(u,u),dot(v,v),dot(u,v)
    det = uu*vv-uv**2
    if min(uu,vv)<1e-12 or det<=1e-6*uu*vv:
        return result+[None,None]
    ur,vr = dot(u,r),dot(v,r)
    return result+[(ur*vv-vr*uv)/det,(vr*uu-ur*uv)/det]


class WheelFit(AttitudeFit):
    group = "wheel"
    keys = KEYS
    channels = CHANNELS
    profile_type = WheelProfile
    set_next = TrackingFit.set_next

    def __init__(self, config, factory):
        super().__init__(config,factory)
        self.windows = [deque(maxlen=4) for _ in KEYS]

    def observe(self, t, obs, base):
        for i,value in enumerate(measured(obs)):
            window = self.windows[i]
            lo,hi = (0.,.01) if i<6 else (.001,100.)
            if value is None or not lo-1e-8 <= value <= hi+1e-8:
                window.clear()
                if self.phase=="sampling":
                    self.proposal.pop(KEYS[i],None)
                continue
            window.append((t,value))
            if len(window)>=3:
                self.proposal[KEYS[i]] = min(hi,max(lo,predict(window,t+.5)))

    def errors(self,sim,obs):
        return dict(parameter_errors={k:sim[c]-obs[c] for k,c in zip(KEYS,CHANNELS)},
                    error_deg=sim[ANGLE]-obs[ANGLE],
                    held=[k for k,w in zip(KEYS,self.windows) if len(w)<3] if self.mode=="continuous" else [])

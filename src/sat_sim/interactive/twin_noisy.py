"""V3 synthetic instrument packets. Only delivered data enter prediction and scoring."""
from collections import deque
import math
from random import Random
from statistics import mean

from pydantic import BaseModel, ConfigDict, Field

from .twin_attitude import SPEED, DRAG, MOTOR, SIGMA, ZERO, REQUEST, ANGLE
from .twin_wheels import WheelFit, RATE, EARLY, KEYS, TICK, CHANNELS, measured
from .twin_power import predict


class Measurement(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    seed: int = Field(42, ge=0, le=2147483647)
    drop_pct: float = Field(0, ge=0, le=100)
    jitter_s: float = Field(0, ge=0, le=.2, multiple_of=.1)
    drift_pct: float = Field(0, ge=-200, le=200)
    delay_s: float = Field(.5, ge=0, le=5, multiple_of=.5)
    speed_std: float = Field(.00001, ge=0, le=1)
    drag_std_unm: float = Field(.005, ge=0, le=1000)
    angle_std_deg: float = Field(.002, ge=0, le=1)
    speed_bias: float = Field(.002, ge=-1, le=1)
    drag_bias_unm: float = Field(2, ge=-1000, le=1000)
    angle_bias_deg: float = Field(.02, ge=-2, le=2)


class Instruments:
    def __init__(self, cfg):
        self.rng = Random(cfg.seed)
        self.channels = {}
        self.offsets = {}
        for i in range(3):
            for key, early, bias, std in (
                (SPEED[i], EARLY[2*i], cfg.speed_bias, cfg.speed_std),
                (DRAG[i], EARLY[2*i+1], cfg.drag_bias_unm*1e-6, cfg.drag_std_unm*1e-6),
                (MOTOR[i], None, 0., cfg.drag_std_unm*1e-6),
                (REQUEST[i], None, 0., cfg.drag_std_unm*1e-6),
                (SIGMA[i], None, 0., math.radians(cfg.angle_std_deg)/4),
                (RATE[i], None, 0., cfg.speed_std),
            ):
                self.add(key, bias, std)
                if early:
                    self.channels[early] = self.channels[key]
                    self.offsets[early] = self.offsets[key]
        self.add(ANGLE, cfg.angle_bias_deg, cfg.angle_std_deg)

    def add(self, key, bias, std):
        self.channels[key] = bias, std
        # Independent pre-run zero-input calibration, not a subtraction of known truth.
        self.offsets[key] = mean(self.rng.gauss(bias,std) for _ in range(64))

    def sample(self, truth, drift=0.):
        raw = {k:truth[k]+self.rng.gauss(*args)+drift*args[0] for k,args in self.channels.items() if k in truth}
        corrected = {k:v-self.offsets[k] for k,v in raw.items()}
        # Counterfactual reference output is a calculated bench channel.
        corrected.update({k:truth[k] for k in ZERO})
        return raw, corrected


# Per sqrt(second), in native units. These priors do not read the sample ramp.
PROCESS = (4e-6, 50e-6)*3 + (.1, .5)


def calibrated_factors(runs):
    """Equal mass per independent calibration seed, then per eligible frame."""
    scores = {k: [] for k in KEYS}
    for run in runs:
        frames = [c for c in run if c["ci_scale"]]
        if not frames:
            continue
        for k in KEYS:
            scores[k].extend((abs(c["parameter_errors"][k])/c["ci_scale"][k],1/len(frames))
                             for c in frames)
    result = {}
    for k,values in scores.items():
        mass = math.fsum(w for _,w in values)
        if mass < 20:
            raise ValueError("至少需要 20 个有生效帧的独立校准种子")
        total = 0.
        for score,weight in sorted(values):
            total += weight
            if total >= mass*.95-1e-12:
                result[k] = max(score,1e-9)
                break
    return result


class WheelTrend:
    """Detect changes in speed-compensated drag. Fit only the current segment."""

    def __init__(self):
        self.points = deque(maxlen=8)
        self.moving = False
        self.level = None
        self.rate = (0., 0.)
        self.variance = [0., 0.]

    def step(self, t, speed, drag, dx, values, noise, target):
        # A native tick pair shares one parameter value at the nominal epoch.
        # Separation squared is inverse variance for the viscous estimate.
        weight = dx * dx
        event = None
        if self.level is not None and self.points:
            when, _, _, old_speed, old_drag = self.points[-1]
            elapsed = t - when
            residual = drag - old_drag - self.level[0] * (speed - old_speed)
            threshold = 6 * noise + .02 * elapsed * (speed * PROCESS[0] + PROCESS[1])
            changing = abs(residual) > threshold * (0.5 if self.moving else 1.)
            if changing != self.moving:
                event = 'start' if changing else 'stop'
                self.moving = changing
                # Keep the boundary sample. Don't carry a stale trend into a plateau.
                last = self.points[-1]
                self.points.clear()
                self.points.append((when, self.level, last[2], old_speed, old_drag))
        self.points.append((t, values, weight, speed, drag))
        rows = self.points
        mass = sum(r[2] for r in rows)
        center = sum(r[0]*r[2] for r in rows)/mass
        spread = sum((r[0]-center)**2*r[2] for r in rows)
        slopes, levels, estimates, scales, process = [], [], [], [], []
        for j,q in enumerate(PROCESS[:2]):
            avg = sum(r[1][j]*r[2] for r in rows)/mass
            slope = 0.
            leverage = 1/mass
            if self.moving and spread > 0:
                slope = sum((r[0]-center)*r[1][j]*r[2] for r in rows)/spread
                leverage += (target-center)**2/spread
            level = avg + (t-center)*slope
            if self.level is not None:
                innovation = level-self.level[j]-elapsed*self.rate[j]
                # Robust diffusion estimate in parameter units squared per second.
                self.variance[j] = .65*self.variance[j]+.35*min(innovation**2/elapsed,(6*q)**2)
            process.append(math.sqrt(q*q+self.variance[j]+(.75*slope)**2))
            slopes.append(slope)
            levels.append(level)
            estimates.append(level+(target-t)*slope)
            scales.append(min(4*q, math.sqrt(2*leverage)*noise*(speed if j else 1)))
        self.level, self.rate = levels, slopes
        return estimates, scales, process, event


class NoisyWheelFit(WheelFit):
    def __init__(self, config, factory):
        super().__init__(config, factory)
        self.cfg = config.measurement
        self.instruments = Instruments(self.cfg)
        self.gains = None
        self.pending = deque()
        self.delay = round(2*self.cfg.delay_s)


        self.clock = Random(self.cfg.seed ^ 0x92ad)
        self.loss_rng = Random(self.cfg.seed ^ 0xde71)
        self.duration = config.duration
        self.intervals = {}
        self.local = {}
        self.factors = dict.fromkeys(KEYS,1.96)
        self.hits = dict.fromkeys(KEYS,0)
        self.counts = dict.fromkeys(KEYS,0)
        self.drops = 0
        self.adaptive = config.adaptive_wheels and self.mode == "continuous"
        self.trends = [WheelTrend() for _ in range(3)]
        self.diffusion = {}
        self.events = []

    def received(self, pair, trial):
        t = pair["t"]
        lag = self.clock.randint(0,round(10*self.cfg.jitter_s)) if t else 0
        stamp = round(t-lag/10, 1)

        def tick(row):
            if not lag or row is None:
                return row
            return {**{k:row[f"tick{lag}.{k}"] for k in TICK}, **{k:row[k] for k in EARLY}}

        truth = tick(pair["physical"])
        drift = self.cfg.drift_pct*.01*stamp/self.duration
        raw, corrected = self.instruments.sample(truth, drift)
        dropped = self.loss_rng.random()*100 < self.cfg.drop_pct
        self.drops += int(dropped)
        pair["sample"] = dict(t=stamp, nominal_s=t, lag_ticks=lag, drift_fraction=drift,
                              dropped=dropped, arrival_s=None if dropped else stamp+self.cfg.delay_s, raw=raw)
        if not t:
            pair["zero_offsets"] = self.instruments.offsets
        self.pending.append(None if dropped else (stamp,t,corrected,tick(pair["baseline"]),tick(trial)))
        pair["received"] = None
        if len(self.pending)<=self.delay:
            return None,None,None
        packet = self.pending.popleft()
        if packet is None:
            pair["missing_sample_s"] = t-self.cfg.delay_s
            return None,None,None
        self.stamp, nominal, obs, base, candidate = packet
        pair["received"] = dict(t=self.stamp, nominal_s=nominal, corrected=obs, candidate=candidate)
        return obs,base,candidate

    def update(self, pair, rollback=False):
        # Score the interval fixed before this frame was generated, never a refit.
        prior = self.intervals.copy()
        diffusion = self.diffusion.copy()
        stop_levels = {}
        self.events = []
        scales, stale, proposed = {}, {}, {}
        for i,key in enumerate(KEYS):
            if key not in prior or key not in self.proposal:
                continue
            stamp, sigma, slope, weakness = self.local[key]
            age = max(0.,pair["t"]-stamp)
            gap = max(0.,age-self.cfg.delay_s-.5-self.cfg.jitter_s)
            # Process variance accumulates during prediction and unobserved coasting.
            # A stale local trend also contributes a growing displacement uncertainty.
            q = diffusion.get(key, PROCESS[i])
            process = q*q*age*(1+weakness+gap)
            scales[key] = math.sqrt(sigma*sigma+process+(gap*slope)**2)
            stale[key] = age
            half = self.factors[key]*scales[key]
            center = self.proposal[key]
            proposed[key] = [max(0. if i<6 else .001,center-half),
                             min(.01 if i<6 else 100.,center+half)]
            # An unobserved stop could have occurred immediately after the
            # last packet. Include both the moving and held level hypotheses.
            if self.adaptive and i < 6 and self.trends[i//2].moving:
                level = self.trends[i//2].level[i%2]
                stop_levels[key] = level
                margin = self.factors[key]*PROCESS[i]*math.sqrt(age)
                proposed[key] = [max(0.,min(center-half,level-margin)),
                                 min(.01,max(center+half,level+margin))]
        super().update(pair,rollback)
        log = pair["calibration"]
        if self.adaptive:
            log.update(process_noise=diffusion, wheel_changes=self.events, stop_levels=stop_levels)
        bounds = proposed if log["phase"]=="active" else {}
        log.update(previous_ci95=prior if bounds else {}, ci_scale=scales if bounds else {},
                   ci_age_s=stale if bounds else {}, ci_factor=self.factors.copy())
        for key,ch in zip(KEYS,CHANNELS):
            if key in bounds:
                lo,hi = bounds[key]
                self.counts[key] += 1
                self.hits[key] += int(lo<=pair["physical"][ch]<=hi)
        log.update(ci95=bounds, coverage={k:[self.hits[k],self.counts[k]] for k in KEYS},
                   dropped=self.drops)

    def interval(self, i, points, target, forecast, obs):
        # Local-linear mean CI, 3 or 4 valid points. Use a propagated noise floor.
        n = len(points)
        center = mean(x for x,y in points)
        spread = sum((x-center)**2 for x,y in points)
        residual = sum((y-predict(points,x))**2 for x,y in points)
        se = math.sqrt(residual/(n-2))
        if i<6:
            j = i//2
            speed = obs[SPEED[j]]
            dx = abs(speed-obs[EARLY[2*j]])
            slope = self.proposal[KEYS[2*j]]
            noise = math.hypot(self.cfg.drag_std_unm*1e-6,slope*self.cfg.speed_std)
            floor = noise*math.sqrt(2)/dx if i%2==0 else noise*math.hypot(speed,obs[EARLY[2*j]])/dx
        else:
            u,v = [obs[k] for k in SIGMA],[obs[k] for k in RATE]
            uu,vv = sum(x*x for x in u),sum(x*x for x in v)
            uv = sum(x*y for x,y in zip(u,v))
            k,p = self.gains
            noise = math.hypot(p*self.cfg.speed_std,k*math.radians(self.cfg.angle_std_deg)/4,self.cfg.drag_std_unm*1e-6)
            floor = noise*math.sqrt((vv if i==6 else uu)/max(uu*vv-uv*uv,1e-30))
        scale = math.sqrt(1/n+(target-center)**2/spread)
        # Keep the old Student interval for matched comparisons. Robustly limit
        # the contribution of a single ill-conditioned short window to the new one.
        q = PROCESS[i]
        slope_est = predict(points,target)-predict(points,target-1)
        weakness = min(4.,(floor/q)**2)
        sigma = min(4*q,max(se,floor)*scale)
        self.local[KEYS[i]] = (self.stamp,sigma,min(abs(slope_est),4*q),weakness)
        half = (12.706 if n==3 else 4.303)*max(se,floor)*scale
        return [max(0. if i<6 else .001,forecast-half),min(.01 if i<6 else 100.,forecast+half)]

    def filter_gains(self, obs, values):
        # Regularize weak directions with the last accepted local estimate.
        if values[-1] is None:
            return
        u,v = [obs[k] for k in SIGMA], [obs[k] for k in RATE]
        def dot(x,y):
            return sum(a*b for a,b in zip(x,y))
        uu,vv,uv = dot(u,u),dot(v,v),dot(u,v)
        if self.gains is None:
            if uu*vv-uv*uv < .01*uu*vv:
                values[-2:] = [None,None]
                return
            if not all(.001<=x<=100 for x in values[-2:]):
                values[-2:] = [None,None]
                return
            self.gains = values[-2:]
        k,p = self.gains
        residual = [obs[z]-obs[q]-k*x-p*y for z,q,x,y in zip(ZERO,REQUEST,u,v)]
        variance = ((p*self.cfg.speed_std)**2+(k*math.radians(self.cfg.angle_std_deg)/4)**2
                    +(self.cfg.drag_std_unm*1e-6)**2)
        uu += variance/.08**2
        vv += variance/.25**2
        det = uu*vv-uv*uv
        a,b = dot(u,residual),dot(v,residual)
        result = [k+(a*vv-b*uv)/det,p+(b*uu-a*uv)/det]
        if all(.001<=x<=100 for x in result):
            self.gains = result
        values[-2:] = result

    def observe(self, t, obs, base):
        # Startup has no paired native tick. Noise alone must not seed the PD fit.
        if self.stamp == 0:
            return
        values = measured(obs)
        self.filter_gains(obs,values)
        for i in range(3):
            # Avoid unstable division when speed separation is buried in noise.
            dx = abs(obs[SPEED[i]]-obs.get(EARLY[2*i],obs[SPEED[i]]))
            floor = max(8*self.cfg.speed_std, math.sqrt(2)*math.hypot(self.cfg.drag_std_unm,100*self.cfg.speed_std)/1.5)
            if dx <= floor:
                values[2*i:2*i+2] = [None,None]
        if self.adaptive:
            self.track_wheels(t, obs, values)
        for i,(value,window,key) in enumerate(zip(values,self.windows,KEYS)):
            if self.adaptive and i < 6:
                continue
            lo,hi = (0.,.01) if i<6 else (.001,100.)
            if value is None or not lo-.00005<=value<=hi+.00005:
                window.clear()
                if self.phase=="sampling":
                    self.proposal.pop(key,None)
                continue
            window.append((self.stamp,value))
            if len(window)>=3:
                forecast = predict(window,t+.5)
                self.proposal[key] = min(hi,max(lo,forecast))
                self.intervals[key] = self.interval(i,window,t+.5,self.proposal[key],obs)

    def track_wheels(self, t, obs, values):
        nominal = t-self.cfg.delay_s
        for index, trend in enumerate(self.trends):
            i = 2*index
            speed = abs(obs[SPEED[index]])
            dx = abs(obs[SPEED[index]]-obs[EARLY[i]])
            if values[i] is None or not all(-.00005 <= x <= .01005 for x in values[i:i+2]):
                # A single drag reading still constrains c*|omega|+f. Project
                # the previous estimate along the prior process scales; never
                # start a fit from this underdetermined observation.
                if (len(self.windows[i]) < 3 or speed < .5 or dx <= 8*self.cfg.speed_std
                        or obs[SPEED[index]]*obs[EARLY[i]] <= 0):
                    continue
                c, f = trend.level
                change = (abs(obs[DRAG[index]])-c*speed-f)/(speed*PROCESS[0]+PROCESS[1])
                values[i:i+2] = [c+change*PROCESS[0],f+change*PROCESS[1]]
                dx = min(dx,.001)
            viscosity = trend.level[0] if trend.level else values[i]
            noise = math.hypot(self.cfg.drag_std_unm*1e-6, viscosity*self.cfg.speed_std)
            estimate, se, q, event = trend.step(nominal, speed, abs(obs[DRAG[index]]),
                                               dx, values[i:i+2], noise, t+.5)
            if event:
                self.events.append(dict(wheel=index+1, change=event, sample_s=self.stamp,
                                        detected_s=t, target_s=t+.5))
            for j in range(2):
                key = KEYS[i+j]
                window = self.windows[i+j]
                window.append((nominal,values[i+j]))
                if len(window)<3:
                    continue
                self.proposal[key] = min(.01,max(0.,estimate[j]))
                self.intervals[key] = self.interval(i+j,window,t+.5,self.proposal[key],obs)
                self.diffusion[key] = q[j]
                self.local[key] = (self.stamp,se[j],abs(trend.rate[j]),self.local[key][-1])

"""V3 native three-wheel virtual bench, with unsaturated MRP feedback telemetry."""
from .twin_power import TrackingFit, predict
from .twin_fit import ANGLE

KEYS = ("rw_viscous_friction_nms", "controller_k")
C = "adcs.rw.viscous_friction_nms"
K = "adcs.controller_k"
SPEED, DRAG, MOTOR = [[f"adcs.rw.actual_{name}_{i}" for i in range(3)]
                      for name in ("speed_rad_s", "friction_torque_nm", "applied_torque_nm")]
SIGMA, REQUEST, ZERO = [[f"adcs.{name}_{axis}" for axis in "xyz"]
                        for name in ("sigma_br", "request_nm", "zero_k_nm")]
FIELDS = (C, K, *SPEED, *DRAG, *MOTOR, *SIGMA, *REQUEST, *ZERO)


class AttitudeProfile:
    def __init__(self, domain, ramp=None):
        self.values = (domain.rw_viscous_friction_nms, domain.controller_k)
        self.ramp = ramp
        self.samples = {}
        self.segment = None

    def at(self, t):
        if self.ramp:
            a, b = self.ramp.start_s, self.ramp.end_s
            start, end = self.values, (self.ramp.rw_viscous_friction_nms, self.ramp.controller_k)
        elif self.segment:
            a, start = self.segment
            b, end = a+.5, self.values
        else:
            return self.values
        w = min(1., max(0., (t-a)/(b-a)))
        return tuple(x+w*(y-x) for x, y in zip(start, end))

    independent = False

    def apply(self, nanos, wheels, controller):
        c, controller.K = self.at(nanos*1e-9)
        for wheel in wheels:
            wheel.cViscous = c

    def parameters(self, wheels, controller, guide):
        return {C: wheels[0].cViscous, K: controller.K}

    def attach(self, sim, task, rw, controller, guidance, vehicle, params, speeds):
        from Basilisk.architecture import sysModel
        from Basilisk.fswAlgorithms import mrpFeedback

        # Same damping and feedforward as the flight controller, no plant connection.
        ref = self.reference = mrpFeedback.mrpFeedback()
        ref.ModelTag = "twinZeroGain"
        ref.K, ref.P, ref.Ki, ref.integralLimit = 0., (0. if self.independent else controller.P), controller.Ki, controller.integralLimit
        ref.guidInMsg.subscribeTo(guidance)
        ref.vehConfigInMsg.subscribeTo(vehicle)
        ref.rwParamsInMsg.subscribeTo(params)
        ref.rwSpeedsInMsg.subscribeTo(speeds)
        profile = self
        wheels = list(rw.ReactionWheelData)

        class Apply(sysModel.SysModel):
            def UpdateState(self, nanos):
                profile.apply(nanos, wheels, controller)

        class Record(sysModel.SysModel):
            def UpdateState(self, nanos):
                if profile.independent and nanos % 500_000_000 == 200_000_000:
                    profile.snapshot(rw)
                if getattr(profile,"jitter",False) and nanos % 500_000_000 in (300_000_000,400_000_000):
                    profile.capture(nanos, rw, guidance.read(), controller, ref)
                if nanos % 500_000_000 == 0:
                    profile.samples[nanos] = {
                        **profile.parameters(wheels, controller, guidance.read()),
                        **dict(zip(SIGMA, guidance.read().sigma_BR)),
                        **dict(zip(REQUEST, controller.cmdTorqueOutMsg.read().torqueRequestBody)),
                        **dict(zip(ZERO, ref.cmdTorqueOutMsg.read().torqueRequestBody)),
                    }

        self.driver, self.recorder = Apply(), Record()
        self.driver.ModelTag = "twinAttitudeParameters"
        self.recorder.ModelTag = "twinAttitudeSample"
        sim.AddModelToTask(task, self.driver, None, 110)
        sim.AddModelToTask(task, ref, None, 64)
        sim.AddModelToTask(task, self.recorder, None, 63)

    def recorded(self, t):
        return self.samples.pop(round(t*1e9))


def measured(row):
    speed2 = sum(row[x]**2 for x in SPEED)
    sigma2 = sum(row[x]**2 for x in SIGMA)
    drag = -sum(row[x]*row[y] for x,y in zip(SPEED,DRAG))
    torque = sum(row[x]*(row[z]-row[y]) for x,y,z in zip(SIGMA,REQUEST,ZERO))
    return (drag/speed2 if speed2 > .01 else None, torque/sigma2 if sigma2 > 1e-10 else None)


class AttitudeFit(TrackingFit):
    group = "attitude"
    keys = KEYS
    profile_type = AttitudeProfile
    channels = (C, K)

    def errors(self, sim, obs):
        return dict(error_nms=sim[C]-obs[C], error_k=sim[K]-obs[K], error_deg=sim[ANGLE]-obs[ANGLE])

    def set_next(self, t):
        self.profile.segment = (t, self.profile.values)
        super().set_next(t)

    def observe(self, t, obs, base):
        for key, window, value, low, high in zip(KEYS, self.windows, measured(obs), (0.,1e-10), (.01,100.)):
            if value is None or not low-1e-12 <= value <= high+1e-12:
                window.clear()
                continue
            window.append((t,value))
            if len(window)>=3:
                self.proposal[key] = min(high,max(low,predict(window,t+.5)))

    @staticmethod
    def loss(row, obs):
        loss = ((row[ANGLE]-obs[ANGLE])/.1)**2
        for channels, scale in ((SPEED, 1.), (DRAG, .001), (MOTOR, .01), (REQUEST, .01)):
            loss += sum(((row[k]-obs[k])/scale)**2 for k in channels)
        return loss

"""V3 thermal tracking. The observer only receives temperatures, time intervals and heat rates."""
from dataclasses import replace

from .twin_power import TrackingFit, predict

CAPACITY = "thermal.payload_capacity_j_k"
LINK = "thermal.solar_structure_conductance_w_k"
NET = "thermal.payload_net_heat_w"
FLOW = "thermal.solar_to_structure_w"
TEMP = "thermal.payload_temp_c"
PANEL = "thermal.solar_panel_temp_k"
STRUCTURE = "thermal.structure_temp_k"
DELTA = "thermal.payload_step_delta_k"
DT = "thermal.payload_step_s"
FIELDS = (CAPACITY, LINK, NET, FLOW, DELTA, DT)
MASS = 3.0  # fixed payload node mass in V3
KEYS = ("capacity_j_k", "conductance_w_k")


class ThermalProfile:
    def __init__(self, domain, ramp=None):
        self.values = (domain.payload_specific_heat_j_kg_k*MASS, domain.solar_panel_structure_conductance_w_k)
        self.ramp = ramp
        self.samples = {}
        self.segment = None

    def at(self, t):
        if self.ramp:
            a, b = self.ramp.start_s, self.ramp.end_s
            start, end = self.values, (self.ramp.capacity_j_k, self.ramp.conductance_w_k)
        elif self.segment:
            a, start = self.segment
            b, end = a+.5, self.values
        else:
            return self.values
        w = min(1., max(0., (t-a)/(b-a)))
        return tuple(x+w*(y-x) for x, y in zip(start, end))

    def attach(self, sim, task, network):
        from Basilisk.architecture import sysModel

        profile = self
        node = network.nodes["payload"]
        panel = network.nodes["solar_panel"]
        paths = network._conduction_paths
        [index] = [i for i, (a, b, _) in enumerate(paths) if {a,b} == {"solar_panel","structure"}]
        a, b, _ = paths[index]
        if node.params.mass_kg != MASS or sum("solar_panel" in path[:2] for path in paths) != 1:
            raise ValueError("unsupported thermal topology")

        class Apply(sysModel.SysModel):
            def UpdateState(self, nanos):
                capacity, link = profile.at(nanos*1e-9)
                node.params = replace(node.params, specific_heat_j_per_kg_k=capacity/MASS)
                paths[index] = (a, b, link)
                profile.before = node.temp_k
                profile.dt = (nanos-node._last_ns)*1e-9 if node._last_ns is not None else 0.

        class Record(sysModel.SysModel):
            def UpdateState(self, nanos):
                if nanos % 500_000_000 == 0:
                    # The network just computed the signed flow for the next integration tick.
                    profile.samples[nanos] = {
                        CAPACITY: node.params.thermal_capacity_j_per_k, LINK: paths[index][2],
                        NET: node.last_net_heat_w, FLOW: panel._conduction_out_w-panel._conduction_in_w,
                        DELTA: node.temp_k-profile.before, DT: profile.dt,
                    }

        self.driver, self.recorder = Apply(), Record()
        self.driver.ModelTag = "twinThermalParameters"
        self.recorder.ModelTag = "twinThermalSample"
        sim.AddModelToTask(task, self.driver, None, 2)
        sim.AddModelToTask(task, self.recorder)

    def recorded(self, t):
        return self.samples.pop(round(t*1e9))


class ThermalFit(TrackingFit):
    group = "thermal"
    keys = KEYS
    profile_type = ThermalProfile
    channels = (CAPACITY, LINK)

    def initial_domain(self):
        return type(self.domain)(**{**self.domain.model_dump(),
            "payload_specific_heat_j_kg_k": self.proposal[KEYS[0]]/MASS,
            "solar_panel_structure_conductance_w_k": self.proposal[KEYS[1]]})

    def errors(self, sim, obs):
        return dict(error_j_k=sim[CAPACITY]-obs[CAPACITY], error_w_k=sim[LINK]-obs[LINK],
                    error_temp_c=sim[TEMP]-obs[TEMP], error_flow_w=sim[FLOW]-obs[FLOW])

    def set_next(self, t):
        self.profile.segment = (t, self.profile.values)
        super().set_next(t)

    def observe(self, t, obs, base):
        delta = obs[DELTA]
        gradient = obs[PANEL]-obs[STRUCTURE]
        capacity = obs[NET]*obs[DT]/delta if abs(delta)>1e-8 and obs[DT]>0 else None
        link = obs[FLOW]/gradient if abs(gradient)>.001 else None
        for key, window, value, minimum, maximum in zip(KEYS, self.windows, (capacity,link), (3.,0.), (9000.,20.)):
            if value is None or not minimum-1e-5 <= value <= maximum+1e-5:
                window.clear()
                continue
            window.append((t,value))
            if len(window)>=3:
                self.proposal[key] = min(maximum,max(minimum,predict(window,t+.5)))

    @staticmethod
    def loss(row, obs):
        return ((row[TEMP]-obs[TEMP])/.01)**2 + ((row[FLOW]-obs[FLOW])/15.)**2

"""V3 causal monitors. Trend times refer to user limits, not certified lifetimes."""
import math
from collections import deque
from statistics import mean,median

from pydantic import BaseModel,ConfigDict,Field
from .twin_state import observations,SOC,STORAGE,CAPACITY,FUEL,BATTERY


class Limits(BaseModel):
    model_config=ConfigDict(extra="forbid", allow_inf_nan=False)
    soc: float = Field(30,ge=0,le=100)
    hot: float = Field(45,ge=-50,le=150)
    cold: float = Field(0,ge=-100,le=100)
    storage: float = Field(90,ge=0,le=100)
    fuel: float = Field(.1,ge=0,le=100)
    capacity: float = Field(100,ge=0,le=100000)
    efficiency: float = Field(20,ge=0,le=100)
    viscous: float = Field(150,gt=0,le=10000)
    coulomb: float = Field(2000,gt=0,le=10000)


def trend(points,limit,direction):
    x,y=points[-1]
    result=dict(value=y,limit=limit,status="learning",rate=None,remaining_s=None)
    crossed=(y-limit)*direction>=0
    if crossed:
        result.update(status="limit",remaining_s=0.)
    if len(points)<6:
        return result
    # Median pair slope reduces sensitivity to one bad observation.
    slope=median((b-a)/(v-u) for u,a in points for v,b in points if v>u)
    offset=median(a-slope*u for u,a in points)
    noise=median(abs(a-slope*u-offset) for u,a in points)
    result["rate"]=slope
    if not crossed:
        recent = list(points)[-4:]
        moving = (recent[-1][1]-recent[0][1])*direction > max(noise,1e-8)
        if moving and slope*direction>0 and abs(slope)*(x-points[0][0])>max(4*noise,1e-8):
            result.update(status="approaching",remaining_s=(limit-y)/slope)
        else:
            result["status"]="stable"
    return result


class Health:
    def __init__(self,limits):
        self.limits=limits
        self.history={}
        self.streak={}

    def update(self,pair):
        l=self.limits
        p,s=observations(pair),pair["simulation"]
        t=pair["t"]
        trends={}
        def add(name,val,limit,direction):
            pts=self.history.setdefault(name,deque(maxlen=21))
            if val is None:
                pts.clear()
                return
            pts.append((t,val))
            trends[name]=trend(pts,limit,direction)
        add("soc",p[SOC]*100 if SOC in p else None,l.soc,-1)
        add("storage",p[STORAGE]/p[CAPACITY]*100 if p.get(CAPACITY,0)>0 and STORAGE in p else None,l.storage,1)
        add("fuel",p.get(FUEL) if p.get("propulsion.enabled",1) else None,l.fuel,-1)
        add("cold",p.get(BATTERY),l.cold,-1)
        add("hot",p.get(BATTERY),l.hot,1)
        cal=pair.get("calibration",{})
        active = cal.get("phase")=="active" and cal.get("mode")=="continuous"
        if active and cal.get("group")=="power":
            add("capacity",cal["applied"]["battery_capacity_wh"],l.capacity,-1)
            add("efficiency",cal["applied"]["solar_efficiency"]*100,l.efficiency,-1)
        else:
            self.history.pop("capacity",None)
            self.history.pop("efficiency",None)
        if active and cal.get("group")=="wheel":
            for k,v in cal["applied"].items():
                if k.startswith("rw_"):
                    add(k,v*1e6,l.viscous if "viscous" in k else l.coulomb,1)
        else:
            for k,history in self.history.items():
                if k.startswith("rw_"):
                    history.clear()
        residuals=[]
        for key,tolerance in [(SOC,.05),(BATTERY,3.),("adcs.pointing_error_deg",2.),
                              ("eps.solar_array_power_w",20.),("comm.downlink_rate_bps",1e5),
                              ("payload.generated_bps",1e5),("propulsion.fuel_mass_kg",.05),
                              *((f"adcs.rw.speed_rad_s_{i}",2.) for i in range(3))]:
            diff=p[key]-s[key] if key in p and key in s else None
            self.streak[key]=self.streak.get(key,0)+1 if diff is not None and abs(diff)>tolerance else 0
            if self.streak[key]>=3:
                residuals.append(dict(channel=key,difference=diff,threshold=tolerance,frames=self.streak[key]))
        return dict(trends=trends,residuals=residuals)

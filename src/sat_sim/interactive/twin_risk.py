"""Paired native recovery trials, isolated from the parent timeline."""
from collections import Counter
from itertools import combinations
import math
import random

from pydantic import BaseModel, ConfigDict, Field

from .twin_advice import assess


class Risk(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    samples: int = Field(30, ge=5, le=200)
    seed: int = Field(42, ge=0, le=2147483647)
    duration_pct: float = Field(30, ge=0, le=100)
    loss_pct: float = Field(10, ge=0, le=100)
    bias_g: float = Field(5, ge=0, le=1000)
    settling_s: float = Field(2, ge=0, le=60)
    tolerance_m: float = Field(5, gt=0, le=1e6)
    minimum_pct: float = Field(80, gt=0, le=100)


def perturb(profile, epoch, draw):
    events = profile.prop_events
    plan = []
    for event in events.plan:
        if event.duration and event.start + event.duration > epoch:
            elapsed = max(0., epoch-event.start)
            duration = elapsed + (event.duration-elapsed)*draw["duration_factor"]
            event = event.model_copy(update={"duration": duration})
        plan.append(event)
    events.plan = plan
    events.rating_scale = 1-draw["loss_fraction"]
    profile.extra_settle_s = draw["settling_s"]
    profile.fuel_bias = draw["bias_kg"]


def interval(values):
    ordered = sorted(values)
    def quantile(p):
        x = (len(values)-1)*p
        i = int(x)
        return ordered[i]+(ordered[math.ceil(x)]-ordered[i])*(x-i)
    return [quantile(.025), quantile(.975)]


def summarize(rows, rng):
    n = len(rows)
    p = sum(r["passed"] for r in rows)/n
    z = 1.95996398454
    center = (p+z*z/(2*n))/(1+z*z/n)
    half = z*math.sqrt(p*(1-p)/n+z*z/(4*n*n))/(1+z*z/n)
    errors = [r["error_m"] for r in rows]
    return dict(probability=p, probability_ci=[max(0.,center-half), min(1.,center+half)],
                fuel_g=interval([r["used_g"] for r in rows]),
                error_m=interval(errors), mean_m=sum(errors)/n,
                mean_ci_m=interval([sum(rng.choices(errors,k=n))/n for _ in range(2000)]),
                repeat=sum(bool(r["events"]) for r in rows)/n,
                failures=dict(Counter(reason for r in rows for reason in r["reasons"])))


def judge(options, advice, limits, cases, draw):
    plans = assess(cases, limits, advice["earliest"], advice["deadline"])["plans"]
    for i, (plan, case) in enumerate(zip(plans,cases,strict=True)):
        end = next(row for row in case["rows"] if row["native_time_s"] == 60)
        error = end["transfer.position_error_m"]
        if i and error > options.tolerance_m:
            plan["reasons"].append("到达位置超差")
        if plan["fuel"] + draw["bias_kg"] <= limits.fuel:
            plan["reasons"].append("测得余量不足")
        plan.update(error_m=error, velocity_m_s=end["transfer.velocity_error_m_s"],
                    used_g=plan["used"]*1000, passed=not plan["reasons"])
    return plans


FACTORS = ("duration_factor", "loss_fraction", "bias_kg", "settling_s")


def substitutions(options, advice, limits, strategy, success, failure, simulate, *, singles=None, order=None):
    baseline = failure["plans"][strategy]["error_m"]
    results = []
    order = order or (2 if singles is not None else 1)
    effects = {tuple(s.get("factors", [s["factor"]])): s.get("interaction_m", s["improvement_m"])
               for s in singles or []}
    for keys in combinations(FACTORS, order):
        draw = {**failure["draw"], **{k: success["draw"][k] for k in keys}}
        cases = simulate(draw)
        plan = judge(options, advice, limits, cases, draw)[strategy]
        delta = baseline-plan["error_m"]
        item = dict(factor="__".join(keys), draw=draw, plan=plan, improvement_m=delta,
                    rows=cases[strategy]["rows"], stop_rows=cases[0]["rows"])
        if order > 1:
            # Each lower-order interaction is counted exactly once, including all
            # four third-order terms when decomposing the complete substitution.
            terms = [math.fsum(effects[subset] for subset in combinations(keys, n))
                     for n in range(1, order)]
            residual = delta - math.fsum(terms)
            item.update(factors=keys, single_sum_m=terms[0], interaction_m=residual)
            if order >= 3:
                item.update(pair_sum_m=terms[1], triple_sum_m=terms[2] if order == 4 else residual,
                            fourth_m=residual if order == 4 else 0.)
        results.append(item)
    return sorted(results, key=lambda item: -abs(item["improvement_m"]))


def evaluate(options, advice, limits, simulate, *, prefix=(), prefetch=None, width=2):
    rng = random.Random(options.seed)
    draws = []
    for _ in range(options.samples):
        draw = dict(duration_factor=1+rng.uniform(-1,1)*options.duration_pct/100,
                    loss_fraction=rng.random()*options.loss_pct/100,
                    bias_kg=rng.uniform(-1,1)*options.bias_g/1000,
                    settling_s=rng.random()*options.settling_s)
        draws.append(draw)
    trials = []
    for index, draw in enumerate(draws):
        if len(trials) < len(prefix):
            saved = prefix[len(trials)]
            if saved["draw"] != draw:
                raise ValueError("复用样本与随机序列不一致")
            trials.append(saved)
            continue
        if prefetch and (index-len(prefix)) % width == 0:
            for upcoming in draws[index+1:index+width]:
                prefetch(upcoming)
        cases = simulate(draw)
        plans = judge(options, advice, limits, cases, draw)
        trials.append(dict(draw=draw, plans=plans))
    stats = [summarize([t["plans"][i] for t in trials], rng) for i in range(3)]
    eligible = [i for i in (1,2) if not advice["plans"][i]["reasons"]
                and stats[i]["probability"]*100 >= options.minimum_pct]
    chosen = min(eligible, key=lambda i: (-stats[i]["probability"], stats[i]["repeat"],
                                        stats[i]["mean_m"], advice["plans"][i]["used"]), default=0)
    advice.update(nominal=advice["chosen"], chosen=chosen,
                  risk=dict(options=options.model_dump(), stats=stats, trials=trials))


def sensitivity(options, observations, *, max_order=4):
    """Variance decomposition of a multilinear surrogate under the sampling law."""
    import numpy as np

    n = len(observations)
    y = np.array([r["error_m"] for r in observations], dtype=float)
    widths = np.array([options.duration_pct/100, options.loss_pct/200,
                       options.bias_g/1000, options.settling_s/2])
    active = np.flatnonzero(widths > 0).tolist()
    size = int(.8*n)
    if not active or np.ptp(y) < 1e-12:
        return dict(message="扰动或到达误差无变化，无法区分贡献")
    terms = [keys for order in range(1,min(len(active),max_order)+1) for keys in combinations(active,order)]
    if size <= 1+len(terms):
        return dict(message="样本不足以同时估计全部交互并检验排序，请增加抽样次数（建议至少 30 轮）")
    draws = np.array([[r["draw"][k] for k in FACTORS] for r in observations])
    center = [1., widths[1], 0., widths[3]]
    z = (draws-center)*np.sqrt(3)/np.where(widths > 0, widths, 1.)
    x = np.column_stack([np.ones(n)] + [z[:,keys].prod(axis=1) for keys in terms])
    membership = np.array([[i in keys for i in range(4)] for keys in terms])

    def fit(a, b):
        coef, _, rank, _ = np.linalg.lstsq(a,b,rcond=1e-9)
        weights = coef[1:]**2
        if rank != a.shape[1] or weights.sum() < 1e-24:
            raise ValueError("样本无法独立识别各项贡献，请增加抽样次数")
        weights /= weights.sum()
        return weights, weights @ membership

    def quality(a):
        inv = np.linalg.pinv(a)
        denom = 1-np.sum(a*inv.T,axis=1)
        if denom.min() < 1e-9:
            raise ValueError("留一验证不稳定，请增加抽样次数")
        residual = (y-a@(inv@y))/denom
        mse = float(np.mean(residual**2))
        return float(1-mse/np.var(y)), math.sqrt(mse)

    weights, total = fit(x,y)
    rng = random.Random(options.seed)
    samples = []
    shares = []
    masks = np.array([[len(keys)==order for order in range(1,5)] for keys in terms])
    for _ in range(500):
        subset = rng.sample(range(n),size)
        try:
            sub_weights, sub_total = fit(x[subset], y[subset])
            samples.append(sub_total)
            shares.append(sub_weights @ masks)
        except ValueError:
            continue
    if len(samples) < 450:
        raise ValueError("有效子样本不足，无法可靠评估排序")
    samples = np.array(samples)
    factors = []
    for i,key in enumerate(FACTORS):
        rank = 1+int(np.sum(total > total[i]+1e-10))
        ranks = 1+(samples > samples[:,[i]]+1e-10).sum(axis=1)
        factors.append(dict(key=key, active=i in active, rank=rank,
                            main=float(weights[terms.index((i,))]) if i in active else 0.,
                            total=float(total[i]), stability=float(np.mean(ranks==rank)),
                            first=float(np.mean(ranks==1)), span=np.quantile(samples[:,i],[.05,.95]).tolist()))
    contributions = [dict(keys=[FACTORS[i] for i in keys],share=float(w))
                     for keys,w in zip(terms,weights,strict=True)]
    q2, rmse = quality(x)
    main_q2, main_rmse = quality(x[:,:1+len(active)])
    return dict(factors=sorted(factors,key=lambda f:-f["total"]),
                terms=sorted(contributions,key=lambda t:-t["share"]),
                orders=[sum(t["share"] for t in contributions if len(t["keys"])==j) for j in range(1,5)],
                q2=q2, main_q2=main_q2, rmse_m=rmse, main_rmse_m=main_rmse,
                order_ranges=np.quantile(shares,[.05,.95],axis=0).T.tolist(),
                repeats=len(samples), size=size)


def sensitivity_report(options, observations):
    # Fit the primary model independently so unstable higher-order terms do
    # not leak into the displayed main and pairwise effects or their ranks.
    primary = sensitivity(options, observations, max_order=2)
    if "message" in primary:
        return primary
    try:
        full = sensitivity(options, observations)
    except ValueError as exc:
        full = dict(message=str(exc))
    # Retain existing fields for clients expecting the four-order analysis.
    return dict(full, primary=primary)

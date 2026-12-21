"""Read-only V3 audit. First forecast is the common test set, others are training batches."""
import argparse
from contextlib import closing
from itertools import combinations
import json
import math
from pathlib import Path
import random
import sqlite3
from types import SimpleNamespace
import zlib

import numpy as np

from sat_sim.interactive.twin_risk import FACTORS, Risk, judge, sensitivity


def check(condition, context):
    if not condition:
        raise ValueError(context)


def load(db, ident):
    row = db.execute("SELECT task,request,result FROM forecasts WHERE id=? AND state='done'", (ident,)).fetchone()
    check(row, f"Not a completed forecast: {ident}")
    key, request, result = row[0], json.loads(row[1]), json.loads(row[2])
    advice = result["advice"]
    risk = advice["risk"]
    request.pop("compute", None)  # Scheduling does not change the physical scenario.
    o = Risk(**request.pop("risk"))
    check(o.model_dump() == risk["options"], "sampling configuration mismatch")
    rng = random.Random(o.seed)
    limits = SimpleNamespace(**result["limits"])
    initial = result["cases"][0]["rows"][0]
    times = [initial["native_time_s"] + i*.5 for i in range(round((60-initial["native_time_s"])*2)+1)]
    check(len(risk["trials"]) == o.samples, "trial count mismatch")
    count = db.execute("SELECT count(*) FROM forecast_samples WHERE forecast=?", (ident,)).fetchone()[0]
    check(count == 3*o.samples, "strategy count mismatch")
    records = []
    for j, trial in enumerate(risk["trials"], 1):
        draw = dict(duration_factor=1+rng.uniform(-1,1)*o.duration_pct/100,
                    loss_fraction=rng.random()*o.loss_pct/100, bias_kg=rng.uniform(-1,1)*o.bias_g/1000,
                    settling_s=rng.random()*o.settling_s)
        cases = []
        for i, raw in db.execute("SELECT strategy,payload FROM forecast_samples "
                                 "WHERE forecast=? AND trial=? ORDER BY strategy", (ident,j)):
            sample = json.loads(zlib.decompress(raw))
            where = f"{ident} trial {j} strategy {i}"
            check(i == len(cases) == sample["strategy"] and sample["trial"] == j, where)
            check(draw == sample["draw"] == trial["draw"], where)
            rows = sample["rows"]
            check([r["native_time_s"] for r in rows] == times and rows[0] == initial, where)
            check(all(r["time_s"] == k*.5 and math.isfinite(r["transfer.position_error_m"])
                      and math.isfinite(r["propulsion.total_thrust_n"]) for k,r in enumerate(rows)), where)
            cases.append(dict(rows=rows,receipts=[]))
        check(len(cases) == 3, where)
        plans = judge(o,advice,limits,cases,draw)
        check(plans == trial["plans"], where+" decision or metrics mismatch")
        errors = [c["rows"][-1]["transfer.position_error_m"] for c in cases]
        records.append((draw,errors))
    signature = (key,request,result["limits"],initial,o.model_dump(exclude={"samples","seed"}))
    return signature,o,records,count*len(times)


def design(records, options, strategy):
    u = np.array([[d[k] for k in FACTORS] for d,_ in records])
    half = np.array([options.duration_pct/100,options.loss_pct/200,options.bias_g/1000,options.settling_s/2])
    check(np.all(half>0), "Four variable inputs required")
    u = (u-[1,half[1],0,half[3]])*math.sqrt(3)/half
    cols = [u[:,inds].prod(axis=1) for n in range(5) for inds in combinations(range(4),n)]
    return np.column_stack(cols),np.array([e[strategy] for _,e in records])


def validate(train, test, options, strategy):
    x,y = design(train,options,strategy)
    v,t = design(test,options,strategy)
    obs = [dict(draw=d,error_m=e[strategy]) for d,e in train]
    result = sensitivity(options,obs)
    errors = {}
    for model,indices in dict(main=range(5),pair=range(11),third=range(15),
                              no_third=[*range(11),15],full=range(16)).items():
        coef = np.linalg.pinv(x[:,indices])@y
        residual = v[:,indices]@coef-t
        errors[model] = dict(rmse=float(np.sqrt(np.mean(residual**2))),mae=float(np.mean(abs(residual))))
    weights = coef[1:]**2
    weights /= weights.sum()
    check(np.allclose(result["orders"],[sum(weights[i:j]) for i,j in [(0,4),(4,10),(10,14),(14,15)]]),
          "order totals mismatch")
    thirds = []
    rng = random.Random(options.seed)
    for _ in range(500):
        subset = rng.sample(range(len(y)),int(.8*len(y)))
        b = np.linalg.pinv(x[subset])@y[subset]
        thirds.append(float(sum(b[11:15]**2)/sum(b[1:]**2)))
    result.update(n=len(train),test_n=len(test),held_out=errors,
                  third_span=np.quantile(thirds,[.05,.5,.95]).tolist(),third_coef=coef[11:15].tolist())
    return result


def convergence(train, test, options, strategy, sizes):
    """Repeated subsets of the new seeds only. The original test set stays fixed."""
    x,y = design(train,options,strategy)
    v,t = design(test,options,strategy)
    rng = random.Random(options.seed)
    terms = [keys for n in range(1,5) for keys in combinations(range(4),n)]
    membership = np.array([[j in keys for j in range(4)] for keys in terms])
    reduced = [*range(11),15]

    def fit(a,b):
        coef = np.linalg.pinv(a)@b
        w = coef[1:]**2
        w /= w.sum()
        rank = np.argsort(-(w@membership))
        reduced_coef = np.linalg.pinv(a[:,reduced])@b
        full = float(np.sqrt(np.mean((v@coef-t)**2)))
        without = float(np.sqrt(np.mean((v[:,reduced]@reduced_coef-t)**2)))
        return w[10:14].sum(), full, without, rank

    reference = fit(x,y)[3]
    results = []
    for n in sizes:
        metrics, ranks = [], []
        repeats = 1 if n==len(train) else 500
        for _ in range(repeats):
            subset = rng.sample(range(len(train)),n)
            third, full, without, rank = fit(x[subset],y[subset])
            metrics.append([third,full,without,full-without])
            ranks.append(rank)
        values = np.array(metrics)
        q = np.quantile(values,[.05,.5,.95],axis=0).T.tolist()
        results.append(dict(n=n,repeats=repeats,third=q[0],rmse=q[1],no_third=q[2],difference=q[3],
                            improved=int(np.sum(values[:,3]<0)),
                            top_match=float(np.mean(np.array(ranks)[:,0]==reference[0])),
                            full_match=float(np.mean(np.all(np.array(ranks)==reference,axis=1)))))
    return results


def audit(path, ids):
    with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True)) as db:
        batches = [load(db,ident) for ident in ids]
    check(all(b[0]==batches[0][0] for b in batches), "different scenarios")
    seeds = [o.seed for _,o,_,_ in batches]
    check(len(seeds)==len(set(seeds)), "repeated seed")
    pool = [r for _,_,rows,_ in batches[1:] for r in rows]
    original = batches[0][2]
    check(len({tuple(d[k] for k in FACTORS) for d,_ in pool+original})==len(pool)+len(original),
          "overlapping draws")
    report = dict(runs=[dict(id=ident,seed=o.seed,n=o.samples,frames=count)
                        for ident,(_,o,_,count) in zip(ids,batches,strict=True)])
    for i,name in enumerate(["stop","continue","delay"]):
        out = report[name] = {}
        for j,(_,opt,rows,_) in enumerate(batches):
            for n in sorted({len(original),len(rows)}):
                check(n<=len(rows),"training batch too short")
                out[f"{opt.seed}/{n}"] = validate(rows[:n],original if j else pool,opt,i)
        if len(batches)>2:
            out["pooled"] = validate(pool,original,batches[0][1],i)
            if i:
                step = len(original)
                sizes = sorted({*range(step,len(pool),step),len(pool)})
                report.setdefault("convergence", {})[name] = convergence(pool,original,batches[0][1],i,sizes)
            # Keep the final new seed entirely outside the training subsets.
            held_out = batches[-1][2]
            blind = report.setdefault("blind", {})[name] = {}
            for _,opt,rows,_ in batches[:-1]:
                for n in sorted({len(original),len(rows)}):
                    blind[f"{opt.seed}/{n}"] = validate(rows[:n],held_out,opt,i)
            joined = [r for _,_,rows,_ in batches[:-1] for r in rows]
            blind["pooled"] = validate(joined,held_out,batches[0][1],i)
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("db",type=Path)
    parser.add_argument("test")
    parser.add_argument("training",nargs="+")
    parser.add_argument("--output",type=Path,required=True)
    args = parser.parse_args()
    data = audit(args.db,[args.test,*args.training])
    args.output.write_text(json.dumps(data,indent=2,allow_nan=False),encoding="utf-8")

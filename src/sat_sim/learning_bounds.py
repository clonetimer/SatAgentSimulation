"""Release and receiver capacity bounds for the V5 native benchmark.

The simulator is the feasible oracle. This module never awards points to a
linear-program solution. It computes necessary conditions for ANY successful
native schedule, then brackets both optima with measured, executable policies.
"""

from math import fsum, isclose

import numpy as np
from scipy.optimize import Bounds, LinearConstraint, milp
from scipy.sparse import coo_matrix

FORMAT = "v5-schedule-1"
BRANCHES = ("traditional", "baseline", "learned", "planner")
VOLUME = 160
RATE = 16
STORAGE = 2400
TICKS = VOLUME // RATE


def compress(mask):
    """Half-open runs of true ticks. This representation is lossless."""
    edges = np.flatnonzero(np.diff(np.r_[False, np.asarray(mask, bool), False]))
    return edges.reshape(-1, 2).tolist()


def expand(intervals, length):
    mask = np.zeros(length, dtype=bool)
    for a, b in intervals:
        if not 0 <= a < b <= length or mask[a:b].any():
            raise ValueError("Invalid or overlapping access intervals")
        mask[a:b] = True
    return mask


def describe(case, members, access, horizon):
    """Same roster, contracted opportunity windows and exclusive bookings."""
    jobs = {j["id"]: j["value"] for j in case["targets"]}
    if not jobs or len(jobs) != len(case["targets"]) or set(members) != set(access):
        raise ValueError("Missing or duplicate task/spacecraft")
    booked = expand(
        (case.get("pressure") or {}).get("slots_s", [[0, horizon]]), horizon
    )
    windows, service = {}, {}
    deadlines = dict.fromkeys(jobs, 0)
    for n, member in members.items():
        budget = member["pass_budget"]
        if (
            budget["rate_mbit_s"] != RATE
            or budget["image_mbit"] != VOLUME
            or budget["packet_mbit"] != 4
            or budget["battery_wh"] != 80
            or budget["floor_soc"] != 0.35
        ):
            raise ValueError("Unsupported V5 hardware for optimization")
        visibility = expand(access[n], horizon + 1)
        # An interval may be started only in visibility. The transmitter reads
        # an access message on the integration grid. Include both tick edges
        # in this relaxation so a one-tick latch cannot invalidate the bound.
        service[n] = compress(booked & (visibility[:-1] | visibility[1:]))
        if {j["id"]: j["value"] for j in member["targets"]} != jobs:
            raise ValueError("Different target catalogs")
        for j in member["targets"]:
            key = j["id"]
            a, b = max(0, j["start_s"]), min(horizon, j["end_s"])
            deadlines[key] = max(deadlines[key], j["end_s"])
            if a < b:
                windows[n, key] = a, b
    return jobs, windows, service, deadlines


class Model:
    """Small sparse MILP. Only spacecraft/target assignments need be binary."""

    def __init__(self):
        self.upper = []
        self.integer = []
        self.coeff = []
        self.lb = []
        self.ub = []

    def variable(self, upper=1, binary=False):
        self.upper.append(upper)
        self.integer.append(int(binary))
        return len(self.upper) - 1

    def row(self, terms, upper, lower=-np.inf):
        i = len(self.ub)
        self.coeff.extend((i, j, w) for j, w in terms if w)
        self.ub.append(upper)
        self.lb.append(lower)

    def maximum(self, objective):
        if not self.upper:
            return np.empty(0), 0
        c = np.zeros(len(self.upper))
        for j, w in objective.items():
            c[j] = -w
        i, j, v = zip(*self.coeff)
        A = coo_matrix((v, (i, j)), shape=(len(self.ub), len(c))).tocsc()
        result = milp(
            c,
            integrality=self.integer,
            bounds=Bounds(0, self.upper),
            constraints=LinearConstraint(A, self.lb, self.ub),
            options={"mip_rel_gap": 0.0, "time_limit": 20.0},
        )
        if (
            not result.success
            or result.mip_gap > 1e-8
            or abs(result.fun - result.mip_dual_bound) > 1e-5
            or np.max(A @ result.x - self.ub) > 1e-6
            or np.max(self.lb - A @ result.x) > 1e-6
        ):
            raise RuntimeError(f"Uncertified V5 relaxation: {result.message}")
        return result.x, round(-result.fun, 8)


def solve_bound(jobs, windows, service, deadlines, horizon):
    """Solve two separate outer problems: max deliveries and max net reward.

    Map any realized, complete task to its actual spacecraft and one capture
    tick. Discard *all* work on incomplete tasks. In each segment a fraction
    of a unit of capture occupies the same fraction of one second. Readout
    work is measured in 16-Mbit seconds. Prefix buffers on each spacecraft
    prevent data migration, negative backlog and storage overflow. Relative
    order within a segment, slew, SOC, and partial packets are relaxed here.
    """
    model = Model()
    cuts = {0, horizon}
    for a, b in windows.values():
        cuts.update((a, a + 1, b))
    for intervals in service.values():
        for a, b in intervals:
            cuts.update((a, b))
    edges = sorted(cuts)
    bins = list(zip(edges, edges[1:]))
    observed = sorted({key for _, key in windows})
    ownership, captures, radios = {}, {}, {}
    for (n, key), (a, _) in windows.items():
        if sum(max(0, v - max(u, a + 1)) for u, v in service[n]) >= TICKS:
            ownership[n, key] = model.variable(binary=True)
    for key in jobs:
        model.row([(col, 1) for (_, t), col in ownership.items() if key == t], 1)
    by_slot = [[] for _ in bins]
    for n, intervals in service.items():
        own = {t: i for (s, t), i in ownership.items() if s == n}
        if not own:
            continue
        timeline = []
        # Cumulative acquisition and readout avoid a job x second array.
        # Only the owner bits are integral. Boundary constraints below are
        # necessary for every timeline, even with interrupted transmissions.
        for k, (a, b) in enumerate(bins):
            acquired = captures[n, k] = model.variable(len(own))
            read = radios[n, k] = model.variable(TICKS * len(own))
            imaging = [(acquired, 1)]
            tx = [(read, 1)]
            if timeline:
                imaging.append((timeline[-1][0], -1))
                tx.append((timeline[-1][1], -1))
            timeline.append((acquired, read))
            earliest = [(i, -1) for t, i in own.items() if windows[n, t][0] < b]
            due = [(i, -1) for t, i in own.items() if windows[n, t][1] <= b]
            model.row([(acquired, 1), *earliest], 0)
            model.row([(acquired, -1), *((i, 1) for i, _ in due)], 0)
            visible = any(x <= a and b <= y for x, y in intervals)
            model.row(imaging, b - a, 0)
            model.row(tx, b - a if visible else 0, 0)
            model.row([(acquired, TICKS), (read, -1)], STORAGE // RATE, 0)
            if visible:
                model.row(imaging + tx, b - a)
                by_slot[k].extend(tx)
                released = [(i, -TICKS) for t, i in own.items() if windows[n, t][0] < a]
                model.row([(read, 1), *released], 0)
        model.row([(timeline[-1][1], 1), *((i, -TICKS) for i in own.values())], 0, 0)
    for (a, b), row in zip(bins, by_slot, strict=True):
        if row:
            model.row(row, b - a)
    # Whole completed images whose first possible deposit is t or later
    # cannot borrow earlier receiver time. Round down ONCE after merging.
    for group in [*({s} for s in service), set(service)]:
        avail = [
            (a, b)
            for a, b in bins
            if any(x <= a and b <= y for n in group for x, y in service[n])
        ]
        after = {
            i: windows[n, t][0] + 1 for (n, t), i in ownership.items() if n in group
        }
        for release in set(after.values()):
            seconds = sum(b - a for a, b in avail if a >= release)
            model.row(
                [(i, 1) for i, r in after.items() if r >= release], seconds // TICKS
            )
    # Scores are in twentieths. When a task expires by the horizon, even
    # the best non-delivery costs 10% (captured but pending) or 25% (expired).
    # If the deadline is outside this run, not imaging is allowed at no cost.
    unpaid = {
        t: (0 if not 0 < deadlines[t] <= horizon else (2 if t in observed else 5) * v)
        for t, v in jobs.items()
    }
    gains = {i: 20 * jobs[t] + unpaid[t] for (_, t), i in ownership.items()}
    weight = 1 + sum(20 * v + unpaid[t] for t, v in jobs.items())

    def optimize(primary):
        # Deterministic lexicographic secondary objective. Both objectives are
        # integer-valued, so the secondary cannot change the primary optimum.
        objective = {
            i: (weight + w if primary == "count" else w * (len(jobs) + 1) + 1)
            for i, w in gains.items()
        }
        x, optimum = model.maximum(objective)
        selected = {t: n for (n, t), i in ownership.items() if x[i] > 0.5}
        if not isclose(
            sum(objective[i] for i in gains if x[i] > 0.5), optimum, abs_tol=1e-5
        ):
            raise RuntimeError("Invalid integer certificate")
        return dict(
            count=len(selected),
            net=(sum(gains[i] for i in gains if x[i] > 0.5) - sum(unpaid.values()))
            / 20,
            assigned=selected,
            objective=optimum,
            stock=[
                [n, *bins[k], round(float(x[i]), 8), round(float(x[radios[n, k]]), 8)]
                for (n, k), i in captures.items()
            ],
        )

    count = optimize("count")
    score = optimize("score")
    return dict(
        observable=observed,
        links=service,
        unpaid_twentieths=unpaid,
        count=count,
        score=score,
        variables=len(model.upper),
        constraints=len(model.ub),
    )


def ratio(value, low, high):
    """Endpoints for a per-case fraction. Never clip a negative net score."""
    if low <= 1e-8 or high <= 1e-8:
        return None
    return sorted([value / low, value / high])


def metrics(pair, bound, branches=BRANCHES):
    """Proof intervals with witnesses from the same instance only."""
    obs = set(bound["observable"])
    tasks = len(pair["case"]["targets"])
    count = bound["count"]["count"]
    net = bound["score"]["net"]
    realized = {}
    for key in branches:
        run = pair[key]
        end = run["frames"][-1]
        done, images = len(end["completed"]), len(end["captured"])
        score = fsum(f["reward"] for f in run["frames"])
        if (
            not set(end["completed"]) <= set(end["captured"]) <= obs
            or not isclose(score, run["score"], abs_tol=1e-7)
            or run["terminated"]
            or done > count
            or score > net + 1e-7
        ):
            raise ValueError("Native ledger violates optimization certificate")
        realized[key] = dict(done=done, captured=images, score=score)

    def bracket(field, upper):
        best = max(branches, key=lambda k: realized[k][field])
        lower = realized[best][field]
        return dict(
            lower=lower, upper=upper, witness=best, exact=abs(upper - lower) < 1e-7
        )

    quantity = bracket("done", count)
    reward = bracket("score", net)
    for data in realized.values():
        done, score = data["done"], data["score"]
        data.update(
            observation=data["captured"] / len(obs) if obs else None,
            observed_delivery=done / len(obs) if obs else None,
            delivery=ratio(done, quantity["lower"], count),
            attainment=ratio(score, reward["lower"], net),
            recoverable=quantity["lower"] - done,
            regret=reward["lower"] - score,
        )
    return dict(
        targets=tasks,
        observable=len(obs),
        count=quantity,
        net=reward,
        inaccessible=tasks - len(obs),
        capacity_loss=len(obs) - count,
        physical_min=tasks - count,
        unresolved=count - quantity["lower"],
        scores=realized,
    )

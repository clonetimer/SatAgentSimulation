"""V5 only. Native primal plans and a separately labelled optimization bound."""

from math import ceil, degrees
from statistics import mean

import numpy as np

if __package__:
    from .learning_bounds import (
        BRANCHES,
        FORMAT,
        compress,
        describe,
        expand,
        metrics,
        solve_bound,
    )
    from .learning_delivery import shared_choices
    from .learning_dispatch import DispatchPolicy
    from .learning_team import joint_choices, imaging_stats
else:
    from learning_bounds import (
        BRANCHES,
        FORMAT,
        compress,
        describe,
        expand,
        metrics,
        solve_bound,
    )
    from learning_delivery import shared_choices
    from learning_dispatch import DispatchPolicy
    from learning_team import joint_choices, imaging_stats


def schedule_options(frame, trace, values, service, name, master, objective):
    """Marginal value per occupied second for the current finite assignment.

    Use measured progress (angle), not total time since first dispatch. The
    time model only orders proposals. No modeled acquisition earns a reward.
    """
    candidate = {item["index"]: item for item in trace["forecast"]["candidates"]}
    offers = {}
    for i, c in candidate.items():
        obs = frame["opportunities"][i - 2]
        key = obs["id"]
        remaining = ceil(obs["closes_in_s"])
        estimate = ceil(20 + degrees(obs["angle_rad"]))
        # When partway through a slew, the settle allowance may already
        # have elapsed. Avoid switching away for a one-tick improvement.
        same = key == frame["target"]
        spent = trace["tracking_s"] if same else 0
        delay = max(1, estimate - min(spent, 20))
        slack = remaining - delay
        benefit = values[key] if objective == "score" else 1
        # Late bids may still succeed. Devalue rather than reject them.
        coverage = min(1.0, remaining / delay)
        rate = benefit * coverage / max(1, delay)
        offers[i] = dict(
            id=key,
            delay_s=delay,
            slack_s=slack,
            rate=rate,
            recommended=master.get(key) == name,
            planned=key in master,
            retained=same,
        )
    key = service["next_partition"][name]
    send = None
    if key:
        cost = ceil(frame["buffers"][key] / 16)
        send = dict(
            id=key,
            delay_s=cost,
            rate=(values[key] if objective == "score" else 1) / cost,
        )
    return offers, send


class NativePlanner:
    """Round a horizon MILP, then reassign at each real BSK-RL terminal event.

    For the current event, exhaust the joint discrete choices under the
    actual guard, one radio, ownership, storage and local action masks. The
    horizon solution is guidance, never an alternative simulator.
    """

    shared = True

    def __init__(self, bound, objective):
        self.objective = objective
        self.master = bound[objective]["assigned"]

    def choose(self, fleet, training=False):
        if training:
            raise ValueError("The offline solver cannot train a policy")
        views = fleet.locals
        masks = {n: v.action_masks() for n, v in views.items()}
        feasible, trace, must = joint_choices(fleet, masks, shared=True)
        feasible, must, service = shared_choices(fleet, feasible, trace, must)
        jobs = {j["id"]: j["value"] for j in fleet.case["targets"]}
        prices = []
        for n, v in views.items():
            history = v.run.frames
            f = history[-1]
            track = 0
            if f["target"]:
                for event in reversed(history):
                    if event["target"] != f["target"]:
                        break
                    track += event["duration_s"]
            t = trace[n]
            t["tracking_s"] = track
            offers, send = schedule_options(
                f, t, jobs, service, n, self.master, self.objective
            )
            # First minimize idle receiver time. Then maximize the sum of
            # feasible marginal rates, preserving the master's target set
            # when choices contend, with ownership as a final tie-break.
            bid = {0: (0, 0.0, 0.0, 0, 0)}
            for i, item in offers.items():
                bid[i] = (
                    0,
                    item["rate"] if item["planned"] else 0.0,
                    item["rate"],
                    int(item["retained"]),
                    int(item["recommended"]),
                )
            if send:
                bid[1] = (1, 0.0, send["rate"], 0, 0)
            prices.append(bid)
            t["bids"] = list(offers.values())

        def utility(choice):
            return tuple(
                map(
                    sum,
                    zip(
                        *(p[i] for p, i in zip(prices, choice, strict=True)),
                        strict=True,
                    ),
                )
            )

        joint = max(feasible, key=utility)
        selected = dict(zip(views, joint, strict=True))
        for n, i in selected.items():
            trace[n]["index"] = i
            if i == 1:
                target = service["next_partition"][n]
                trace[n]["partition"] = target
                service.update(sender=n, target=target)
        return (
            selected,
            trace,
            dict(
                pair=list(joint),
                alternatives=len(feasible),
                objective=self.objective,
                utility=list(utility(joint)),
                protected_link=must,
                service=service,
            ),
            None,
        )


def install_recorders(fleet):
    logs = {}
    for n, view in fleet.locals.items():
        sat = view.native.satellite
        logs[n] = []
        for station in sat.dynamics.world.groundStations:
            recorder = station.accessOutMsgs[sat.station_index].recorder()
            fleet.native.simulator.AddModelToTask(
                sat.dynamics.task_name, recorder, ModelPriority=-2
            )
            logs[n].append(recorder)
    return logs


def read_access(logs, record, horizon):
    """One access bit per spacecraft, station and second, including the reset."""
    data = {}
    for n, member in record["members"].items():
        previous = member["frames"][0]["observation"]["access"]
        matrix = []
        for start, rec in zip(previous, logs[n], strict=True):
            if not np.array_equal(rec.times(), np.arange(1, horizon + 1) * 10**9):
                raise RuntimeError("Incomplete native contact telemetry")
            matrix.append(np.r_[bool(start), rec.hasAccess.astype(bool)])
        data[n] = [compress(a) for a in matrix]
    return data


def union_access(stations, horizon):
    return {
        n: compress(np.any([expand(row, horizon + 1) for row in rows], axis=0))
        for n, rows in stations.items()
    }


def verify_access(pair, branches, stations, links, horizon):
    for n, rows in stations.items():
        available = expand(links[n], horizon)
        matrix = np.asarray([expand(row, horizon + 1) for row in rows])
        for key in branches:
            member = pair[key]["members"][n]
            for f in member["frames"]:
                if not np.array_equal(
                    matrix[:, int(f["seconds"])], f["observation"]["access"]
                ):
                    raise RuntimeError("Same-seed access history differs")
            for a, b in zip(member["frames"], member["frames"][1:]):
                if b["downlinked_mbit"]:
                    change = np.diff([a["storage_mbit"], *b["storage_samples_mbit"]])
                    mask = available[int(a["seconds"]) : int(b["seconds"])]
                    if np.any((change < 0) & ~mask):
                        raise RuntimeError("Transmitter tick outside receiver bound")


def solve_pair(pair, steps, phases, saved=None):
    """Solve once for a physical instance, never condition on a PPO action."""
    if __package__:
        from .learning_constellation import Fleet
        from .learning_multisat import check_reset
    else:
        from learning_constellation import Fleet
        from learning_multisat import check_reset

    horizon = steps * 60

    def run(controller, monitor=False):
        f = Fleet(
            steps, pair["seed"], 3, phases=phases, pressure=pair["case"].get("pressure")
        )
        try:
            if dict(f.case, targets=f.locals["A"].targets) != pair["case"]:
                raise RuntimeError("Different benchmark instance")
            logs = install_recorders(f) if monitor else None
            record = f.rollout(controller)
            imaging_stats(record)
            check_reset(pair["baseline"], record)
            return record, read_access(logs, record, horizon) if monitor else None
        finally:
            f.close()

    if saved is not None:
        if saved["case"] != pair["case"] or saved["format"] != FORMAT:
            raise ValueError("Reference case differs")
        for key in ("traditional", "planner", "volume"):
            if key in saved:
                pair[key] = saved[key]
                check_reset(pair["baseline"], pair[key])
        stations = saved["access"]
        bound = saved["bound"]
    else:
        pair["traditional"], stations = run(DispatchPolicy(), True)
        access = union_access(stations, horizon)
        inputs = describe(pair["case"], pair["traditional"]["members"], access, horizon)
        bound = solve_bound(*inputs, horizon)
        pair["planner"], _ = run(NativePlanner(bound, "score"))
        # No need to repeat a quantity optimization once a feasible schedule
        # reaches its certificate. This test is independent of either PPO.
        if (
            max(
                len(pair[k]["frames"][-1]["completed"])
                for k in ("traditional", "planner")
            )
            < bound["count"]["count"]
        ):
            pair["volume"], _ = run(NativePlanner(bound, "count"))
    branches = BRANCHES + tuple(k for k in ("original", "volume") if k in pair)
    verify_access(pair, branches, stations, bound["links"], horizon)
    quantity = (
        "volume"
        if "volume" in pair
        else max(
            ("planner", "traditional"),
            key=lambda k: len(pair[k]["frames"][-1]["completed"]),
        )
    )
    pair["benchmark"] = dict(
        format=FORMAT,
        access=stations,
        bound=bound,
        quantity_plan=quantity,
        result=metrics(pair, bound, branches),
    )


def summarize_benchmark(pairs):
    reports = [p["benchmark"]["result"] for p in pairs]
    scores = {}
    for branch in BRANCHES + (("original",) if "original" in pairs[0] else ()):
        rows = [r["scores"][branch] for r in reports]

        def collect(field):
            values = [s[field] for s in rows if s[field] is not None]
            if not values:
                return None
            if isinstance(values[0], list):
                return [mean(v) for v in zip(*values, strict=True)]
            return mean(values)

        scores[branch] = {key: collect(key) for key in rows[0]}
        scores[branch]["valid"] = {
            k: sum(item[k] is not None for item in rows)
            for k in ("observation", "observed_delivery", "delivery", "attainment")
        }
    return dict(
        format=FORMAT,
        count=len(pairs),
        scores=scores,
        totals={
            k: sum(r[k] for r in reports)
            for k in (
                "targets",
                "observable",
                "inaccessible",
                "capacity_loss",
                "physical_min",
                "unresolved",
            )
        },
        exact={k: sum(r[k]["exact"] for r in reports) for k in ("count", "net")},
    )

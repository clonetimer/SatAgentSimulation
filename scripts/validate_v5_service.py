# 用途为独立核验下传授权和完整交付顺序。
# 参数包括调用方提供的任务、过站与分包记录。
# 输出为交付选择和首次过站检查结果。
"""Independent packet, grant and delivery checks for the V5 frozen comparison."""

from itertools import permutations
from math import ceil, degrees


def best_partition(frame, values, plan, current):
    """Enumerate all subsets rather than repeating the flight knapsack."""
    backlog = frame["buffers"]
    queue = sorted(
        (k for k in backlog if backlog[k]), key=lambda k: (-values[k], backlog[k], k)
    )
    if not queue:
        return None
    remaining = sum(
        max(0, end - max(start, frame["seconds"])) for start, end in plan["windows"]
    )
    sizes = [ceil(backlog[k] / plan["rate_mbit_s"]) for k in queue]
    chosen = tuple(range(len(queue)))
    if sum(sizes) > remaining:
        offers = []
        for bits in range(1, 1 << len(queue)):
            indices = tuple(i for i in range(len(queue)) if bits >> i & 1)
            duration = sum(sizes[i] for i in indices)
            if duration <= remaining:
                vals = [values[queue[i]] for i in indices]
                offers.append(
                    ((sum(vals), vals.count(6), len(vals), -duration, -bits), indices)
                )
        if not offers:
            return queue[0]
        chosen = max(offers)[1]
    return queue[
        min(chosen, key=lambda i: (sizes[i] > current, -values[queue[i]], sizes[i]))
    ]


def status_bid(m, i, trace):
    f = m["frames"][i - 1]
    spent = 0
    if f["target"]:
        for j in range(i - 1, 0, -1):
            if m["frames"][j]["target"] != f["target"]:
                break
            spent += m["frames"][j]["duration_s"]
    assert spent == trace["tracked_s"]
    merit = wire_merit = 0
    for job in trace["forecast"]["candidates"]:
        if job["capacity_mbit"] < f["storage_mbit"] + 160:
            continue
        op = f["opportunities"][job["index"] - 2]
        same = op["id"] == f["target"]
        angle = degrees(op["angle_rad"])
        dt = max(
            1, ceil(angle + 20) - (min(spent, max(0, 20 - int(angle))) if same else 0)
        )
        margin = ceil(op["closes_in_s"]) - dt
        rate = max(0, min(60, 30 + margin)) / (dt + 10)
        merit = max(merit, op["value"] * rate * (1.25 if same else 1))
        # Exact half-bins can move by one ULP when the flight expression is
        # simplified to (30 + margin) / (dt + 10). Demand the actual wire
        # rounding at those ties, in addition to checking the independent rate.
        weight = max(0.0, min(1.0, 0.5 + margin / 60))
        wire_rate = weight * 60 / (dt + 10) * (1.25 if same else 1)
        wire_merit = max(wire_merit, op["value"] * wire_rate)
    quantized = round(31 * wire_merit / (wire_merit + 3))
    assert abs(quantized - 31 * merit / (merit + 3)) <= 0.5 + 1e-12
    return quantized


def check_deferred_choices(members, reports, values, now, name, trace):
    """Check future shared time second by second, including ownership of the data."""
    assert trace["options"][0] == 1 and 0 not in trace["options"]
    names = list(members)
    for action in trace["options"][1:]:
        (job,) = [c for c in trace["forecast"]["candidates"] if c["index"] == action]
        key = job["target"]
        assert values[key] == 6
        assert reports[name][1] & (1 << (int(key[1:]) - 1))
        contact = {}
        needed = {}
        for n in names:
            first = now + reports[n][5]
            if n == name:
                first = max(first, job["ready_s"])
            contact[n] = {
                second
                for a, b in members[n]["pass_budget"]["windows"]
                for second in range(a, b)
                if second >= first
            }
            needed[n] = 4 * reports[n][2] + (160 if n == name else 0)
        # Each group of owners must have enough distinct receiver seconds.
        for mask in range(1, 1 << len(names)):
            group = [n for j, n in enumerate(names) if mask & (1 << j)]
            slots = set.union(*(contact[n] for n in group))
            assert 16 * len(slots) >= sum(needed[n] for n in group)


def radio_order(requests, reports, values, members, now, rotation):
    """Evaluate all feasible complete-service prefixes for each first grant."""
    if not requests:
        return None
    duration = {n: ceil(reports[n][4] / 4) for n in requests}
    value = {n: values["T" + str(reports[n][3])] for n in requests}
    left = {n: reports[n][5] for n in requests}
    later = {
        n: sum(
            max(0, b - max(a, now + left[n]))
            for a, b in members[n]["pass_budget"]["windows"]
        )
        for n in requests
    }
    options = []
    for order in permutations(requests):
        used, delivered = 0, []
        for n in order:
            used += duration[n]
            if used > left[n]:
                break
            delivered.append(n)
        k = order[0]
        rank = (
            sum(value[n] for n in delivered),
            sum(value[n] for n in delivered if later[n] < duration[n]),
            sum(value[n] == 6 for n in delivered),
            len(delivered),
            left[k] + later[k] >= duration[k],
            value[k],
            -duration[k],
            -left[k],
            -rotation[k],
        )
        options.append((rank, k))
    return max(options)[1]


def first_contact(pair, branch):
    """Separate event/partition reconstruction, including shots made during a pass."""
    info = pair["delivery"]
    intervals = pair["benchmark"]["bound"]["links"]
    masks = {
        n: {s for a, b in rows for s in range(a, b)} for n, rows in intervals.items()
    }
    link = set.union(*masks.values())
    begin = min(link, default=0)
    end = begin
    while end in link:
        end += 1
    assert info["window"] == ([begin, end] if link else None)
    values = {t["id"]: t["value"] for t in pair["case"]["targets"]}
    ready, sent = [], []
    total = 0
    run = pair[branch]
    for n, m in run["members"].items():
        if not any(begin <= s < end for s in masks[n]):
            continue
        for a, b in zip(m["frames"], m["frames"][1:]):
            if a["seconds"] >= end:
                break
            if b["collected_mbit"] and b["capture_s"] <= begin:
                ready.append(b["target"])
            if b["downlinked_mbit"]:
                i = min(int(end - a["seconds"]), len(b["storage_samples_mbit"]))
                bits = a["storage_mbit"] - b["storage_samples_mbit"][i - 1]
                key = b["decision"]["partition"]
                if bits == a["buffers"][key]:
                    sent.append(key)
                total += bits
    assert info[branch] == dict(
        ready=ready,
        sent=sent,
        ready_count=len(ready),
        sent_count=len(sent),
        sent_value=sum(values[k] for k in sent),
        sent_mbit=total,
        high_count=sum(values[k] == 6 for k in run["frames"][-1]["completed"]),
        high_total=sum(v == 6 for v in values.values()),
        backlog_mbit=run["frames"][-1]["storage_mbit"],
    )
    return {k: v for k, v in info[branch].items() if isinstance(v, (int, float))}

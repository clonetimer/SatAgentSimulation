"""Team credit at unique, complete delivery. No native simulator dependencies."""

from itertools import product
from math import fsum
from statistics import mean


def joint_choices(fleet, masks, proposals=None, *, shared=False):
    """Give both dispatchers the same feasible pairs, in the original PPO order."""
    captured = {
        target
        for view in fleet.locals.values()
        for target in view.run.frames[-1]["captured"]
    }
    local, trace, mandatory = {}, {}, {}
    for name, view in fleet.locals.items():
        mask = masks[name]
        proposal = int(proposals[name].argmax()) if proposals is not None else None
        advice, forecast = fleet.budgets[name].decide(
            view.run.frames, view.targets, mask, proposal
        )
        if forecast["reason"] == "last_pass":
            mandatory[name] = (forecast["pass_s"], -forecast["queued_value"])
        options = {i: None for i in (0, 1) if mask[i]}
        for cost in forecast["candidates"]:
            if (
                cost["target"] not in captured
                and cost["capacity_mbit"] >= forecast["queued_mbit"] + view.image_size
            ):
                options[cost["index"]] = cost["target"]
        local[name] = options
        trace[name] = dict(valid=mask.tolist(), forecast=forecast)
        if proposals is not None:
            trace[name].update(
                proposal=proposal, advice=advice, probabilities=proposals[name].tolist()
            )
    # Reserve the last viable pass, then enforce one receiver and one imager per target.
    must = min(mandatory, key=mandatory.get) if mandatory else None
    names = list(fleet.locals)
    if len(names) > 2:
        # Only the centralized comparator searches tuples of spacecraft actions.
        # Reject conflicting partial tuples before expanding later spacecraft.
        def expand(k, prefix, sending, imaging):
            if k == len(names):
                yield prefix
                return
            n = names[k]
            for index, job in local[n].items():
                if (index == 1 and sending) or job in imaging:
                    continue
                if not shared and n == must and index != 1:
                    continue
                yield from expand(
                    k + 1,
                    prefix + (index,),
                    sending or index == 1,
                    imaging | {job} if job else imaging,
                )

        return list(expand(0, (), False, set())), trace, must
    a, b = names
    pairs = [
        (i, j)
        for i, j in product(local[a], local[b])
        if not (i == j == 1 or (i >= 2 and local[a][i] == local[b][j]))
        and (shared or must != a or i == 1)
        and (shared or must != b or j == 1)
    ]
    return pairs, trace, must


def team_frame(local, jobs, deadlines, before=None):
    """Aggregate synchronized native ledgers without adding single-satellite rewards."""
    (seconds,) = {f["seconds"] for f in local.values()}
    captured = [t for f in local.values() for t in f["captured"]]
    delivered = sorted({t for f in local.values() for t in f["completed"]})
    owners = {t: n for n, f in local.items() for t in f["captured"]}
    duplicates = len(captured) - len(owners)
    terms = {}
    if before is not None:
        terms = {
            k: fsum(f["reward_terms"][k] for f in local.values())
            for k in ("low_soc", "idle_transmission", "full", "failure")
        }
        terms.update(delivery=0.0, expired=0.0, pending=0.0)
        for job in jobs:
            key, value = job["id"], job["value"]
            if key in delivered and key not in before["completed"]:
                terms["delivery"] += value
            elif key not in owners and before["seconds"] < deadlines[key] <= seconds:
                terms["expired"] -= 0.25 * value
            elif (
                key in owners
                and key not in delivered
                and any(f["event"] == "end" for f in local.values())
            ):
                terms["pending"] -= 0.1 * value
    return dict(
        seconds=seconds,
        duration_s=seconds - before["seconds"] if before else 0,
        action=None,
        target=None,
        event="joint",
        owners=owners,
        captured=sorted(owners),
        completed=delivered,
        duplicates=duplicates,
        visible=sorted({i for f in local.values() for i in f["visible"]}),
        soc=min(f["soc"] for f in local.values()),
        reward_terms=terms,
        reward=fsum(terms.values()),
        **{
            key: fsum(f.get(key, 0) for f in local.values())
            for key in (
                "collected_mbit",
                "downlinked_mbit",
                "total_downlinked_mbit",
                "storage_mbit",
                "slew_s",
                "slew_wh",
                "image_reward",
            )
        },
    )


def imaging_stats(record):
    members = record.get("members") or {"A": record}
    counts = [
        job for member in members.values() for job in member["frames"][-1]["captured"]
    ]
    record.update(images=len(counts), duplicate_images=len(counts) - len(set(counts)))
    record["duplicate_rate"] = record["duplicate_images"] / max(1, len(counts))


def fleet_stats(records):
    """Pool actual acquisitions. Sample averages would overweight short missions."""
    per_sat = {}
    for name in records[0].get("members") or ["A"]:
        histories = [
            (r["members"][name] if "members" in r else r)["frames"] for r in records
        ]
        per_sat[name] = dict(
            end_soc=mean(fs[-1]["soc"] for fs in histories),
            minimum_soc=min(f["soc"] for fs in histories for f in fs),
            mean_downlinked_mbit=mean(
                fs[-1]["total_downlinked_mbit"] for fs in histories
            ),
        )
    duplicates = sum(r["duplicate_images"] for r in records)
    images = sum(r["images"] for r in records)
    return dict(
        duplicate_rate=duplicates / max(1, images),
        images=images,
        duplicate_images=duplicates,
        satellites=per_sat,
    )

"""Context features and time-aware PPO advantages for joint fleet dispatch."""

from math import degrees

import numpy as np

if __package__:
    from .learning_feedback import clip
else:
    from learning_feedback import clip


# Preserve the existing trained feature layout and base preferences. Only the
# newly admitted actions get an initial cost for borrowing a speculative slot.
FEEDBACK_PRIOR = dict(
    slew_risk=0.0,
    slack=0.0,
    before_contact=0.0,
    shortfall=0.0,
    recovery=0.0,
    missed_contact=0.0,
    contact_pressure=0.0,
    energy_risk=0.0,
    charge_margin=0.0,
    busy_future=0.0,
    competing=0.0,
    borrow=-3.5,
)


def service_features(f, forecast, service, index, candidate):
    """Only use what the controller could have known at the decision time."""
    out = dict.fromkeys(FEEDBACK_PRIOR, 0.0)
    now = f["seconds"]
    outlook = service["outlook"]
    contact = outlook["next"]
    margin = forecast["available_wh"] - forecast["reserve_wh"]
    pressure = clip((4 - margin) / 4)
    if index == 0:
        out["charge_margin"] = pressure
    elif index == 1:
        out["contact_pressure"] = clip(
            service["queued_mbit"] / max(1, service["remaining_mbit"])
        )
    else:
        op = f["opportunities"][index - 2]
        turn = 20 + degrees(op["angle_rad"])
        slack = op["closes_in_s"] - turn
        out.update(
            slew_risk=clip((10 - slack) / 40),
            slack=clip(slack / 90, -1, 1),
            energy_risk=clip(
                (
                    candidate["observe_wh"]
                    + candidate["reserve_wh"]
                    - forecast["available_wh"]
                )
                / 2
            ),
            busy_future=clip(candidate["opportunity_cost"] / 12),
            competing=clip(
                sum(
                    v["value"] > op["value"] and 0 < v["opens_in_s"] < turn
                    for v in f["opportunities"]
                )
                / 2
            ),
        )
        if contact:
            image = service["image_mbit"]
            limit = contact["ceiling_mbit"]
            gap = clip((limit - contact["predicted_mbit"]) / image)
            lead = clip((contact["end_s"] - now - turn) / 30)
            empty = clip((limit - contact["ready_mbit"]) / image)
            out.update(
                before_contact=lead * empty,
                shortfall=lead * gap,
                recovery=-outlook["bias"] * lead * empty,
                missed_contact=clip((turn + now - contact["end_s"]) / 60) * empty,
            )
    return out


def state_features(frames, service, horizon):
    """Shared critic inputs, independent of the sampled pair."""
    queued = service["queued_mbit"] / service["image_mbit"]
    windows = service["outlook"]["next"]
    remaining = service["remaining_mbit"] / service["image_mbit"]
    opportunities = {}
    for frame in frames:
        for op in frame["opportunities"]:
            opportunities[op["id"]] = op["value"]
    charges = [f["soc"] for f in frames]
    return np.asarray(
        [
            1,
            frames[0]["seconds"] / horizon,
            min(charges),
            max(charges),
            queued / 8,
            clip(remaining / 12),
            float(service["limited"]),
            service["outlook"]["bias"],
            len(opportunities) / 16,
            sum(opportunities.values()) / 60,
            min(remaining, len(opportunities)) / 12,
            service["high_reserve_mbit"] / 1280,
            clip((windows["begin_s"] - frames[0]["seconds"]) / 600) if windows else 0,
        ],
        dtype=np.float64,
    )


def time_advantages(batch):
    """Fit a linear value baseline, withholding the current episode from its fit.

    All decision intervals, including forced ones, advance the discount clock.
    Only choices with alternatives enter the policy gradient.
    """
    samples = []
    for path in batch:
        states = np.stack([item[0][3] for item in path])
        returns = np.zeros(len(path))
        future = 0.0
        for i in reversed(range(len(path))):
            _, reward, duration, _ = path[i]
            future = reward + 0.99 ** (duration / 60) * future
            returns[i] = future
        samples.append((states, states.T @ states, states.T @ returns))
    gram = sum(item[1] for item in samples)
    rhs = sum(item[2] for item in samples)
    regularized = gram + np.eye(len(rhs)) * 0.5
    for path, (states, xx, xy) in zip(batch, samples, strict=True):
        v = states @ np.linalg.solve(regularized - xx, rhs - xy)
        following = advantage = 0.0
        for i in reversed(range(len(path))):
            (matrix, index, old, _), reward, duration, _ = path[i]
            discount = 0.99 ** (duration / 60)
            delta = reward + discount * following - v[i]
            advantage = delta + discount * 0.72 ** (duration / 60) * advantage
            following = v[i]
            if len(matrix) > 1:
                yield matrix, index, old, float(advantage)

"""Adapt the V4 rolling job queue to V5 imaging windows and one receiver."""

if __package__:
    from .formation import dispatch_rules
    from .learning_team import joint_choices
else:
    from formation import dispatch_rules
    from learning_team import joint_choices


def imaging_queue(view, forecast, indices):
    """A partly executed job here is a continuous slew to the same target."""
    now = forecast["at_s"]
    priorities = {t["id"]: t["priority"] for t in view.targets}
    frames = view.run.frames
    pending = []
    for cost in forecast["candidates"]:
        i = cost["index"]
        if i not in indices:
            continue
        target = cost["target"]
        elapsed = 0
        for frame in reversed(frames):
            if frame["target"] != target:
                break
            elapsed += frame["duration_s"]
        left = cost["duration_s"]
        pending.append(
            dict(
                id=target,
                index=i,
                priority=priorities[target],
                deadline_s=now + frames[-1]["opportunities"][i - 2]["closes_in_s"],
                duration_s=elapsed + left,
                left_s=left,
            )
        )
    pending.sort(key=lambda j: (-j["priority"], j["deadline_s"], j["left_s"], j["id"]))
    dispatch_rules.prioritize(pending, now)
    dispatch_rules.roll(pending, now)
    return pending


class DispatchPolicy:
    """Deterministic, no policy network, training state or access to future frames."""

    def choose(self, fleet, training=False):
        if training:
            raise ValueError("V4 dispatch is an evaluation baseline only")
        masks = {n: view.action_masks() for n, view in fleet.locals.items()}
        pairs, trace, must = joint_choices(fleet, masks)
        # Resolve competing offers for the same target using V4 rolling utility.
        # If a star has no assigned image, serve its backlog before idling.
        offers = []
        for k, (name, view) in enumerate(fleet.locals.items()):
            entry = trace[name]
            queue = imaging_queue(view, entry["forecast"], {p[k] for p in pairs})
            entry["queue"] = queue
            offers.append({j["index"]: j for j in queue})

        def rank(pair):
            active = [offers[k][i] for k, i in enumerate(pair) if i >= 2]
            return (
                sum(j["utility"] for j in active),
                sum(j["score"] for j in active),
                sum(
                    trace[n]["forecast"]["queued_value"]
                    for n, i in zip(fleet.locals, pair)
                    if i == 1
                ),
                -sum(j["left_s"] for j in active),
                sum(
                    fleet.locals[n].run.frames[-1]["soc"]
                    for n, i in zip(fleet.locals, pair)
                    if i >= 2
                ),
            )

        pair = max(pairs, key=rank)
        selected = dict(zip(fleet.locals, pair, strict=True))
        for n, i in selected.items():
            trace[n]["index"] = i
        decision = dict(
            pair=list(pair),
            alternatives=len(pairs),
            protected_link=must,
            utility=rank(pair)[0],
        )
        return selected, trace, decision, None

"""V4 task ordering shared with the isolated BSK-RL worker (no dynamics imports)."""


def prioritize(ordered, t, job_s=None):
    """Rank by priority, time left before the deadline and useful progress."""
    for j in ordered:
        duration = job_s if job_s is not None else j["duration_s"]
        left = j["left_s"]
        slack = max(0, j["deadline_s"] - t - left)
        progress = 1 - left / duration
        urgency = duration / (duration + slack)
        j["score"] = (1, 1.4, 4)[j["priority"] - 1] + urgency + 4 * progress
    ordered.sort(key=lambda j: -j["score"])


def roll(ordered, t, job_s=None):
    """Rebuild the rolling queue, preserving the value order for ties."""
    for j in ordered:
        j.pop("slot", None)
        j.pop("conflict", None)
        duration = job_s if job_s is not None else j["duration_s"]
        weight = (1, 2, 4)[j["priority"] - 1]
        j["weight"] = weight
        progress = 1 - j["left_s"] / duration
        slack = max(0, j["deadline_s"] - t - j["left_s"])
        j["utility"] = weight + 7 * progress + duration / (slack + duration)
    ordered.sort(key=lambda j: -j["utility"])

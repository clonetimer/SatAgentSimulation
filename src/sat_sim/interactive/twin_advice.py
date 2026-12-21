"""Read-only comparison of V3 transfer forecasts. Does not issue commands."""
import math


def assess(cases, limits, earliest, deadline):
    plans = []
    for i, case in enumerate(cases):
        rows = [r for r in case["rows"] if r["native_time_s"] <= 60]
        first, last = rows[0], rows[-1]
        reasons = []
        starts = [r["transfer.retry_start"] for r in rows if r.get("transfer.retry_start", -1) >= 0]
        start = min(starts, default=None)
        finish = next((r["native_time_s"] for r in rows if r["transfer.phase"] == 5), None)
        fuel = min(r["propulsion.fuel_mass_kg"] for r in rows)
        if fuel <= limits.fuel:
            reasons.append("推进剂余量不足")
        if any(r["label.power_safe_mode_engaged"] or r["eps.battery_soc"]*100 <= limits.soc for r in rows):
            reasons.append("低电保护或电量不足")
        if any(not limits.cold < r["thermal.battery_temp_c"] < limits.hot for r in rows):
            reasons.append("温度越限")
        if any(r["data.storage_bits"]*100 >= limits.storage*r["data.storage_capacity_bits"] for r in rows):
            reasons.append("存储占用过高")
        if case["receipts"] and any(r["rejection"] for r in case["receipts"]):
            reasons.append("指令被拒")
        if last["native_time_s"] != 60:
            reasons.append("未覆盖到达时刻")
        if i:
            if start is None or finish is None or last["transfer.phase"] != 5:
                reasons.append("未完成变轨")
            if start is not None and start < earliest:
                reasons.append("重新点火过早")
            if finish is not None and finish > deadline:
                reasons.append("超出完成时限")
        # Count transitions after the shared origin, not consecutive inhibited samples.
        events = []
        for prev, cur in zip(rows, rows[1:]):
            if cur.get("transfer.retry_attempt", 0) > prev.get("transfer.retry_attempt", 0) or (
                    cur["transfer.phase"] in (6, 10) and prev["transfer.phase"] not in (6, 10)):
                events.append(dict(time=cur.get("transfer.retry_interrupted", cur["native_time_s"]),
                                   reason=cur.get("transfer.retry_reason", 1 if cur["transfer.phase"] == 10 else 2)))
        score = math.hypot(last["transfer.position_error_m"], 30*last["transfer.velocity_error_m_s"])
        if i and score >= plans[0]["score"]:
            reasons.append("到达误差未改善")
        plans.append(dict(start=start, finish=finish, fuel=fuel, reasons=reasons, events=events,
                          score=score, used=first["propulsion.fuel_mass_kg"]-last["propulsion.fuel_mass_kg"]))
    feasible = [i for i in (1, 2) if not plans[i]["reasons"]]
    chosen = min(feasible, key=lambda i: (len(plans[i]["events"]), plans[i]["score"], plans[i]["used"]),
                 default=0)
    return dict(chosen=chosen, earliest=earliest, deadline=deadline, reserve=limits.fuel,
                available=cases[0]["rows"][0]["propulsion.fuel_mass_kg"], plans=plans)

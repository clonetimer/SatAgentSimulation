"""V3 energy checkpoint for the fixed virtual bench, on the native thread."""

from __future__ import annotations

NODES = (
    "battery",
    "electronics",
    "payload",
    "adcs",
    "structure",
    "solar_panel",
    "comm",
    "propulsion",
)
FIELDS = (
    "eps.battery_energy_j",
    "eps.battery_soc",
    "eps.net_power_w",
    "eps.solar_array_power_w",
    "eps.branch.total_power_w",
    "orbit.eclipse_factor",
    "eps.pdu.heater_enabled",
    "thermal.heater.heater_on",
    "thermal.battery_temp_c",
    *(f"thermal.{n}_temp_k" for n in NODES),
    *(
        f"thermal.battery.{k}_w"
        for k in (
            "heater_heat",
            "conduction_net",
            "radiation_net",
            "other_heat",
            "net_heat",
        )
    ),
    *(
        f"thermal.node_{k}_{n}_w"
        for n in NODES
        for k in ("heat_input", "conduction_net")
    ),
)

NODE = """temp_k _heat_input_w _conduction_in_w _conduction_out_w _solar_heat_w
_radiation_heat_w _last_ns last_heat_input_w last_conduction_net_w last_radiation_net_w
last_net_heat_w cumulative_external_heat_energy_j""".split()
HEATER = """_heater_on control_mode power_scale last_electrical_power_w last_heat_power_w
_power_last_ns cumulative_heater_electrical_energy_j cumulative_heater_heat_energy_j""".split()
BRIDGE = """_last_ns last_electrical_input_w last_heat_output_w last_heater_heat_w
cumulative_electrical_energy_j cumulative_heat_energy_j last_source_power_w
last_source_average_power_w cumulative_source_electrical_energy_j cumulative_source_heat_energy_j
_sampled_consumed_energy_j""".split()
SAMPLER = "held_power_w energy_j sample_count last_ns".split()
BATTERY = ("storageLevel", "storageCapacity", "currentNetPower")


def parts(graph):
    yield "network", graph.network, ("_last_ns",)
    for group, fields in (
        ("nodes", NODE),
        ("heaters", HEATER),
        ("radiators", ("_radiator_on", "_rejected_heat_w")),
        ("power_bridges", BRIDGE),
    ):
        for name, item in getattr(graph, group).items():
            yield group + "." + name, item, fields
            if group == "power_bridges" and item.power_sampler is not None:
                yield "sampler." + name, item.power_sampler, SAMPLER


def capture(battery, graph, panel, branches, storage, downlink, instrument, selector, gate):
    from . import twin_comm
    msg = battery.batPowerOutMsg.read()
    return dict(
        **twin_comm.capture(storage, downlink),
        **twin_comm.capture_radio(selector, gate),
        version=1,
        bits=storage.storageUnitDataOutMsg.read().storageLevel,
        power=[m.read().netPower for m in sources(panel, branches)],
        battery={k: getattr(msg, k) for k in BATTERY},
        safe=graph.network.thermalStatusOutMsg.read().deviceStatus,
        parts={
            name: {k: getattr(item, k) for k in fields}
            for name, item, fields in parts(graph)
        },
    )


def restore(
    clock, state, battery, graph, panel, branches, storage, downlink, instrument, selector, gate
):
    if (
        not state
        or state.get("version") != 1
        or state["parts"]["network"]["_last_ns"] != clock
    ):
        raise ValueError("缺少匹配的电源热控快照")
    for name, item, fields in parts(graph):
        for k in fields:
            setattr(item, k, state["parts"][name][k])
    for heater in graph.heaters.values():
        heater.apply_power_allocation(clock, heater.last_electrical_power_w)
    status = graph.network.thermalStatusOutMsg.read()
    status.deviceStatus = state["safe"]
    graph.network.thermalStatusOutMsg.write(status, clock)
    data = state["battery"]
    if data["storageCapacity"] != battery.storageCapacity:
        raise ValueError("蓄电池容量与快照不符")
    battery.storedCharge_Init = data["storageLevel"]
    battery.Reset(clock)
    # Prime SimpleBattery's private integration clock at zero input. Only
    # this new branch owns the messages. Restore the actual held values
    # before the next scheduled tick, including delayed bridge inputs.
    nodes = sources(panel, branches)
    for node in nodes:
        publish(node, 0.0, clock)
    battery.UpdateState(clock)
    for node, power in zip(nodes, state["power"], strict=True):
        publish(node, power, clock)
    for bridge in graph.power_bridges.values():
        publish(bridge.heatOutMsg, -abs(bridge.last_heat_output_w), clock)
    msg = battery.batPowerOutMsg.read()
    for k in BATTERY:
        setattr(msg, k, data[k])
    battery.batPowerOutMsg.write(msg, clock)
    for node in (instrument.nodeDataOutMsg, downlink.nodeDataOutMsg):
        payload = node.read()
        payload.baudRate = 0.0
        node.write(payload, clock)
    if selector is not None and selector.station_count > 1:
        from . import twin_comm
        twin_comm.restore_radio(state["radio"], selector, gate)
    if "queues" in state:
        from . import twin_comm
        twin_comm.restore(clock, state["queues"], storage, downlink)
    else:
        storage.setDataBuffer(
            state["bits"] - storage.storageUnitDataOutMsg.read().storageLevel
        )
        storage.UpdateState(clock)
        downlink.UpdateState(clock)
    if capture(battery, graph, panel, branches, storage, downlink, instrument, selector, gate) != state:
        raise ValueError("电源热控快照回读不一致")


def sources(panel, branches):
    return [
        panel.nodePowerOutMsg,
        *(node for group in branches.values() for node in group),
    ]


def publish(node, power, clock):
    msg = node.read()
    msg.netPower = power
    node.write(msg, clock)

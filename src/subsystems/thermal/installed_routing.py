"""Validate heat source destinations and node-pair conductance overrides."""
import math

from subsystems.thermal.network_config import ThermalConductionPath

FOCUSED_NODES = ("bus", "battery")
WHOLE_NODES = ("battery", "electronics", "payload", "adcs", "structure", "solar_panel", "comm", "propulsion")
FOCUSED_ROUTES = {"internal": "bus", "battery": "battery"}
WHOLE_ROUTES = {"bus": "distributed", "payload": "payload", "comm": "comm",
                "adcs": "adcs", "propulsion": "propulsion"}
CONDUCTION_KEY = "thermal_conduction_overrides_w_k"


def heat_destinations(values, *, whole):
    nodes, defaults = (WHOLE_NODES, WHOLE_ROUTES) if whole else (FOCUSED_NODES, FOCUSED_ROUTES)
    routes = {source: values.get(f"thermal_{source}_heat_node", default) for source, default in defaults.items()}
    for source, destination in routes.items():
        if destination not in nodes and not (whole and source == "bus" and destination == "distributed"):
            raise ValueError(f"热源 {source} 的目标节点不在当前热网络中")
    return routes


def conduction_overrides(values, nodes=WHOLE_NODES):
    configured = values.get(CONDUCTION_KEY, {})
    if not isinstance(configured, dict):
        raise ValueError("节点间热导须为节点对与热导的映射")
    paths = {}
    for pair, conductance in configured.items():
        ends = pair.split(":") if isinstance(pair, str) else []
        if len(ends) != 2 or ends[0] == ends[1] or any(node not in nodes for node in ends):
            raise ValueError("导热连接须使用当前热网络的两个不同节点")
        key = frozenset(ends)
        if key in paths:
            raise ValueError("同一对热节点只能设置一条双向导热连接")
        if type(conductance) not in (int, float) or not math.isfinite(conductance) or conductance < 0.:
            raise ValueError("热导须为有限非负数")
        paths[key] = ThermalConductionPath(*ends, conductance)
    return paths


def apply_conduction_overrides(paths, overrides):
    by_pair = {frozenset((path.from_node, path.to_node)): path for path in paths}
    by_pair.update(overrides)
    return list(by_pair.values())

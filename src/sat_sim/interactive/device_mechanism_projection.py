"""Evidence-preserving projection of native EPS telemetry into device/link views.

This module is a presentation adapter, not a physical simulator. It never
calculates or fills missing measurements; every emitted value is copied from
a GOOD native telemetry frame at the same session and simulation time.
"""
from __future__ import annotations

import math
from collections.abc import Mapping
from typing import Any


SCHEMA_VERSION = "sat-sim.device-mechanism-frame.v1"
_EPS_DEVICES = (
    ("battery", "蓄电池", "eps.battery_soc", "ratio"),
    ("solar_array", "太阳电池阵", "eps.solar_array_power_w", "W"),
    ("power_bus", "供电母线", "eps.net_power_w", "W"),
)
_EPS_LINKS = (
    ("solar_to_bus", "太阳电池阵→供电母线", "eps.solar_array_power_w", "W"),
    ("bus_net_balance", "供电母线净功率平衡", "eps.net_power_w", "W"),
    ("bus_to_adcs", "供电母线→姿控", "eps.pdu.adcs_delivered_power_w", "W"),
    ("bus_to_payload", "供电母线→载荷", "eps.pdu.payload_delivered_power_w", "W"),
    ("bus_to_comm", "供电母线→测控通信", "eps.pdu.comm_delivered_power_w", "W"),
    ("bus_to_heater", "供电母线→热控加热器", "eps.pdu.heater_delivered_power_w", "W"),
    ("bus_delivered", "供电母线总交付功率", "eps.pdu.bus_delivered_power_w", "W"),
)


def _finite_number(value: Any) -> bool:
    return type(value) in (int, float) and math.isfinite(value)


def _valid_frame(frame: Mapping[str, Any], *, session_id: str, sim_time_s: float) -> bool:
    return (
        frame.get("session_id") == session_id
        and frame.get("quality") == "GOOD"
        and type(frame.get("sim_time_s")) in (int, float)
        and math.isfinite(frame["sim_time_s"])
        and frame["sim_time_s"] == sim_time_s
        and isinstance(frame.get("values"), Mapping)
    )


def project_eps_device_mechanism_frame(
    frame: Mapping[str, Any], *, session_id: str, sim_time_s: float,
) -> dict[str, Any]:
    """Project a single GOOD EPS frame; unavailable fields remain unavailable."""
    if not isinstance(frame, Mapping) or not _valid_frame(
        frame, session_id=session_id, sim_time_s=sim_time_s,
    ):
        raise ValueError("DEVICE_PROJECTION_REQUIRES_EXACT_GOOD_SESSION_FRAME")
    values = frame["values"]
    devices: list[dict[str, Any]] = []
    for device_id, label, signal, unit in _EPS_DEVICES:
        value = values.get(signal)
        if unit == "bool":
            valid = isinstance(value, bool)
        else:
            valid = _finite_number(value)
        devices.append({
            "device_id": device_id, "label": label,
            "status": "observed" if valid else "unavailable",
            "signal": signal, "value": value if valid else None,
            "unit": unit,
            "source": {"stream": frame.get("stream"), "sequence": frame.get("sequence"),
                       "sim_time_s": sim_time_s, "quality": "GOOD"},
        })
    links: list[dict[str, Any]] = []
    for link_id, label, signal, unit in _EPS_LINKS:
        value = values.get(signal)
        valid = _finite_number(value)
        links.append({
            "link_id": link_id, "label": label,
            "status": "observed" if valid else "unavailable",
            "signal": signal, "value": value if valid else None, "unit": unit,
            "source": {"stream": frame.get("stream"), "sequence": frame.get("sequence"),
                       "sim_time_s": sim_time_s, "quality": "GOOD"},
        })
    return {
        "schema_version": SCHEMA_VERSION,
        "session_id": session_id, "sim_time_s": sim_time_s,
        "source": "native_eps_telemetry",
        "devices": devices, "links": links,
        "limitations": [
            "仅投影原生 EPS 遥测；不执行物理计算。",
            "设备状态 observed 表示该信号存在且质量为 GOOD，不等同于设备健康判定。",
            "未提供的遥测字段保持 unavailable，不以配置值或零值代替。",
        ],
    }


__all__ = ["SCHEMA_VERSION", "project_eps_device_mechanism_frame"]

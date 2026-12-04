"""Source-native adapters for C2/C3 component coverage expansion.

These adapters expose lightweight pure-Python component builder/model APIs from
``src/components``.  They intentionally avoid demo ``runner.py`` files and do
not increase simulation fidelity beyond the existing source functions.
"""
from __future__ import annotations

import math
from random import Random
from dataclasses import asdict, is_dataclass, replace
from typing import Any, Callable, Mapping, Sequence

from sat_sim.adapter_effects import sampled_fault_view
from sat_sim.adapter_base import SimulationResult
from sat_sim.task_validator import ValidationIssue


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _float(value: Any, default: float) -> float:
    if isinstance(value, bool):
        return default
    try:
        return float(value)
    except Exception:
        return default


def _bool(value: Any, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, str):
        return value.strip().lower() not in {"0", "false", "no", "off", "disabled"}
    return bool(value)


def _vec3(value: Any, default: tuple[float, float, float]) -> tuple[float, float, float]:
    if not isinstance(value, (list, tuple)) or len(value) != 3:
        return default
    return tuple(_float(item, default[index]) for index, item in enumerate(value))


def _list_profile(params: Mapping[str, Any], profile_key: str, scalar_key: str, default: Any, n_steps: int) -> list[Any]:
    raw = params.get(profile_key)
    if isinstance(raw, list) and raw:
        values = list(raw)
    else:
        values = [params.get(scalar_key, default)]
    if len(values) < n_steps:
        values += [values[-1]] * (n_steps - len(values))
    return values[:n_steps]


def _numeric_profile(params: Mapping[str, Any], profile_key: str, scalar_key: str, default: float, n_steps: int) -> list[float]:
    return [_float(v, default) for v in _list_profile(params, profile_key, scalar_key, default, n_steps)]


def _bool_profile(params: Mapping[str, Any], profile_key: str, scalar_key: str, default: bool, n_steps: int) -> list[bool]:
    return [_bool(v, default) for v in _list_profile(params, profile_key, scalar_key, default, n_steps)]


def _time_grid(spec: Mapping[str, Any]) -> tuple[float, float, int, list[float]]:
    sim = _mapping(spec.get("simulation"))
    duration_s = _float(sim.get("duration_s"), 300.0)
    sample_s = _float(sim.get("sample_s"), 10.0)
    n_steps = max(1, int(math.ceil(duration_s / sample_s)))
    return duration_s, sample_s, n_steps, [round(i * sample_s, 12) for i in range(n_steps + 1)]


def _row_base(spec: Mapping[str, Any], target_name: str, idx: int, time_s: float, mode: str) -> dict[str, Any]:
    metadata = _mapping(spec.get("metadata"))
    return {
        "task_id": str(spec.get("task_id", f"component_{target_name}_task")),
        "case_id": str(metadata.get("case_id", "case_000")),
        "time_s": time_s,
        "sample_index": idx,
        "target_level": "component",
        "target_name": target_name,
        "mode": mode,
    }


def _dataclass_dict(value: Any) -> dict[str, Any]:
    if is_dataclass(value):
        return asdict(value)
    if isinstance(value, Mapping):
        return dict(value)
    return {name: getattr(value, name) for name in dir(value) if not name.startswith("_") and not callable(getattr(value, name))}


def _normalized_events(spec: Mapping[str, Any], key: str, type_key: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    top = spec.get(key)
    if isinstance(top, list):
        out.extend(dict(item) for item in top if isinstance(item, Mapping))
    modifiers = _mapping(spec.get("modifiers"))
    for item in modifiers.get(key, []) or []:
        if not isinstance(item, Mapping):
            continue
        payload = dict(item)
        payload.setdefault(type_key, payload.get("modifier_type") or payload.get("type") or payload.get("effect"))
        payload.setdefault("start_s", payload.get("onset_time_s", 0.0))
        if "end_s" not in payload and payload.get("duration_s") is not None:
            duration = _float(payload.get("duration_s"), -1.0)
            if duration >= 0:
                payload["end_s"] = _float(payload.get("start_s"), 0.0) + duration
        out.append(payload)
    return out


def _event_window(event: Mapping[str, Any]) -> tuple[float, float | None]:
    start_s = _float(event.get("start_s", event.get("onset_time_s", 0.0)), 0.0)
    end_raw = event.get("end_s")
    if end_raw is None and event.get("duration_s") is not None:
        duration = _float(event.get("duration_s"), -1.0)
        end_raw = None if duration < 0 else start_s + duration
    return start_s, None if end_raw is None else _float(end_raw, start_s)


def _event_active(event: Mapping[str, Any], time_s: float, interval_start_s: float | None = None, *, include_end: bool = True) -> bool:
    start_s, end_s = _event_window(event)
    start_of_check = time_s if interval_start_s is None else interval_start_s
    if time_s < start_s:
        return False
    if end_s is None:
        return True
    return start_of_check <= end_s if include_end else start_of_check < end_s


def _event_boundaries(events: Sequence[Mapping[str, Any]]) -> tuple[float, ...]:
    return tuple(sorted({time_s for event in events for time_s in _event_window(event) if time_s is not None}))


def _event_params(event: Mapping[str, Any]) -> Mapping[str, Any]:
    return _mapping(event.get("parameters"))


def _sensor_fault_axis(parameters: Mapping[str, Any]) -> int:
    return max(0, min(2, int(_float(parameters.get("axis_index"), 0))))


def _event_name(event: Mapping[str, Any], kind: str) -> str:
    return str(event.get(f"{kind}_type") or event.get("effect") or event.get("modifier_type") or event.get("type") or "")


def _event_severity(event: Mapping[str, Any], default: float = 0.5) -> float:
    params = _event_params(event)
    return min(1.0, max(0.0, _float(params.get("severity", event.get("severity", event.get("magnitude"))), default)))


def _degradation_fraction(event: Mapping[str, Any], time_s: float) -> float:
    if not _event_active(event, time_s):
        return 0.0
    params = _event_params(event)
    start_s = _float(event.get("start_s", event.get("onset_time_s", 0.0)), 0.0)
    explicit = params.get("loss_fraction", params.get("degradation_fraction"))
    if explicit is not None:
        return min(1.0, max(0.0, _float(explicit, 0.0)))
    rate = max(0.0, _float(params.get("rate_per_s"), 0.01))
    maximum = min(1.0, max(0.0, _float(params.get("max_fraction"), _event_severity(event, 0.5))))
    return min(maximum, rate * max(0.0, time_s - start_s))


class _BaseComponentAdapter:
    capability_id: str = ""
    target_name: str = ""
    supported_mode: str = "nominal"
    supported_modes: tuple[str, ...] = ("nominal",)
    fault_effects: tuple[str, ...] = ()
    degradation_effects: tuple[str, ...] = ()
    modifiers_applied_by_adapter = False

    def validate(self, spec: Mapping[str, Any], capability: Mapping[str, Any] | None = None) -> Sequence[ValidationIssue]:
        issues: list[ValidationIssue] = []
        if spec.get("capability_id") != self.capability_id:
            issues.append(ValidationIssue("error", "$.capability_id", f"must be {self.capability_id!r}", "capability"))
        if spec.get("task_type") != "component":
            issues.append(ValidationIssue("error", "$.task_type", "component capability requires task_type='component'", "capability"))
        target = _mapping(spec.get("target"))
        if target.get("level") != "component" or target.get("name") != self.target_name:
            issues.append(ValidationIssue("error", "$.target", f"requires target.level='component' and target.name='{self.target_name}'", "capability"))
        mode = str(target.get("mode") or self.supported_mode)
        if mode not in self.supported_modes:
            issues.append(ValidationIssue("error", "$.target.mode", f"{self.capability_id} supports {self.supported_modes!r}", "capability"))
        for index, event in enumerate(_normalized_events(spec, "faults", "fault_type")):
            effect = _event_name(event, "fault")
            if effect not in self.fault_effects:
                issues.append(ValidationIssue("error", f"$.faults[{index}]", f"unsupported fault effect {effect!r}", "capability_fault"))
        for index, event in enumerate(_normalized_events(spec, "degradations", "degradation_type")):
            effect = _event_name(event, "degradation")
            if effect not in self.degradation_effects:
                issues.append(ValidationIssue("error", f"$.degradations[{index}]", f"unsupported degradation effect {effect!r}", "capability_degradation"))
        sim = _mapping(spec.get("simulation"))
        for key in ("duration_s", "sample_s"):
            if key in sim and (isinstance(sim[key], bool) or not isinstance(sim[key], (int, float)) or float(sim[key]) <= 0):
                issues.append(ValidationIssue("error", f"$.simulation.{key}", "must be a positive number", "range"))
        for issue in self._validate_parameters(_mapping(spec.get("parameters"))):
            issues.append(issue)
        return tuple(issues)

    def _validate_parameters(self, params: Mapping[str, Any]) -> Sequence[ValidationIssue]:
        return ()

    def _summary(self, spec: Mapping[str, Any], rows: list[dict[str, Any]], qoi: dict[str, Any], events: dict[str, Any] | None = None) -> dict[str, Any]:
        duration_s, sample_s, _, _ = _time_grid(spec)
        return {
            "task_id": str(spec.get("task_id", f"component_{self.target_name}_task")),
            "case_id": str(_mapping(spec.get("metadata")).get("case_id", "case_000")),
            "status": "complete",
            "duration_s": duration_s,
            "sample_s": sample_s,
            "target_level": "component",
            "target_name": self.target_name,
            "capability_id": self.capability_id,
            "mode": str(_mapping(spec.get("target")).get("mode") or "nominal"),
            "qoi": qoi,
            "events": events or {},
            "trace_rows": len(rows),
        }

    def _result(self, spec: Mapping[str, Any], rows: list[dict[str, Any]], qoi: dict[str, Any], events: dict[str, Any] | None = None) -> SimulationResult:
        summary = self._summary(spec, rows, qoi, events)
        labels = {"run_labels": [{"task_id": summary["task_id"], "mode": summary["mode"], "capability_id": self.capability_id}]}
        metadata = {"capability_id": self.capability_id}
        if self.modifiers_applied_by_adapter:
            metadata["modifiers_applied_by_adapter"] = True
        return SimulationResult(summary=summary, trace_rows=tuple(rows), labels=labels, metadata=metadata)

    def generate_python(self, spec: Mapping[str, Any], capability: Mapping[str, Any] | None = None) -> str:
        raise NotImplementedError("S6 central script exporter should be used for capability-python generation")

    def output_schema(self, capability: Mapping[str, Any] | None = None) -> dict[str, Any]:
        return {"capability_id": self.capability_id, "target": self.target_name}


class GroundStationAdapter(_BaseComponentAdapter):
    capability_id = "component.ground_station.v1"
    target_name = "ground_station"
    modifiers_applied_by_adapter = True
    supported_modes = ("nominal", "fault", "degradation")
    fault_effects = ("tracking_loss", "weather_fade", "receiver_outage")
    degradation_effects = ("gover_tdrift", "pointing_accuracy_drift")

    def _validate_parameters(self, params):
        from components.ground_station.availability import WINDOWS_KEY, station_windows
        from components.ground_station.receiver import RECEIVER_KEY, receiver_overrides

        stations = params.get("station_network")
        path = "$.parameters.station_network"
        if stations is not None and (not isinstance(stations, list) or not 2 <= len(stations) <= 4):
            return (ValidationIssue("error", path, "请配置 2 至 4 个地面站", "range"),)
        issues = [
            ValidationIssue("error", f"{path}[{index}]", "请检查经纬度、非负海拔、仰角和最大斜距", "range")
            for index, station in enumerate(stations or ())
            if not isinstance(station, list) or len(station) != 5
            or not all(type(value) in (int, float) and math.isfinite(value) for value in station)
            or not (-90 <= station[0] <= 90 and -180 <= station[1] <= 180 and station[2] >= 0
                    and 0 <= station[3] <= 90 and station[4] >= 0)
        ]
        for key, validate in ((WINDOWS_KEY, station_windows), (RECEIVER_KEY, receiver_overrides)):
            try:
                validate(params, len(stations) if stations else 1)
            except ValueError as exc:
                issues.append(ValidationIssue("error", f"$.parameters.{key}", str(exc), "range"))
        return tuple(issues)

    def run(self, spec: Mapping[str, Any], capability: Mapping[str, Any] | None = None) -> SimulationResult:
        _, _, n_steps, times = _time_grid(spec)
        rows = list(self.iter_samples(spec, n_steps, times))
        qoi = {
            "ground_station.access_count": sum(1 for r in rows if r["ground_station.has_access"]),
            "ground_station.max_elevation_deg": max(float(r["ground_station.elevation_deg"]) for r in rows),
            "ground_station.min_slant_range_m": min(float(r["ground_station.slant_range_m"]) for r in rows),
        }
        return self._result(spec, rows, qoi, {"access_sample_count": qoi["ground_station.access_count"]})

    def iter_samples(self, spec, n_steps, times):
        from components.ground_station.availability import station_availability, station_windows
        from components.ground_station.builder import build_nominal_ground_station_config, compute_ground_access
        from components.ground_station.receiver import passband_fraction, receiver_overrides
        from components.link_budget.builder import compute_link_budget
        from components.link_budget.schemas import LinkBudgetConfig

        params = _mapping(spec.get("parameters"))
        network = params.get("station_network")
        definitions = network or [[_float(params.get(key), default) for key, default in (
            ("ground_lat_deg", 0), ("ground_lon_deg", 0), ("ground_alt_m", 0),
            ("min_elevation_deg", 5), ("max_range_m", 2_000_000),
        )]]
        windows = station_windows(params, len(definitions))
        receivers = receiver_overrides(params, len(definitions))
        reference = LinkBudgetConfig(freq_hz=2.2e9, raw_rate_bps=200_000.0, tx_power_w=1.0,
                                     tx_gain_dbi=8.0, rx_gain_dbi=20.0, noise_temp_k=500.0)
        reference_bandwidth_hz = 1_000_000.0
        required_ebn0_db = 5.0
        receive_bands = tuple(passband_fraction(
            reference.freq_hz, reference_bandwidth_hz, settings.get("frequency_hz", reference.freq_hz),
            settings.get("bandwidth_hz", reference_bandwidth_hz),
        ) for settings in receivers)
        link_configs = tuple(replace(
            reference, tx_power_w=reference.tx_power_w * fraction,
            rx_gain_dbi=settings.get("gain_dbi", reference.rx_gain_dbi),
            noise_temp_k=settings.get("noise_temp_k", reference.noise_temp_k),
        ) for fraction, settings in zip(receive_bands, receivers, strict=True))
        planet_radius = _float(params.get("planet_radius_m"), 6_371_000.0)
        stations = []
        for latitude, longitude, altitude, elevation, max_range in definitions:
            lat, lon = math.radians(latitude), math.radians(longitude)
            radius = planet_radius + altitude
            position = (radius * math.cos(lat) * math.cos(lon), radius * math.cos(lat) * math.sin(lon), radius * math.sin(lat))
            stations.append((position, build_nominal_ground_station_config(
                min_elevation_deg=elevation, max_range_m=max_range,
            )))
        sc_radius = _float(params.get("spacecraft_radius_m"), _float(params.get("orbit_radius_m"), 6_871_000.0))
        phase0 = math.radians(_float(params.get("phase0_deg"), 0.0))
        omega = _float(params.get("angular_rate_rad_s"), math.sqrt(3.986004418e14 / max(sc_radius, 1.0) ** 3))
        faults = sampled_fault_view(spec, _normalized_events(spec, "faults", "fault_type"))
        degradations = _normalized_events(spec, "degradations", "degradation_type")
        mode = str(_mapping(spec.get("target")).get("mode") or "nominal")
        for i, t in enumerate(times):
            theta = phase0 + omega * t
            sc = (sc_radius * math.cos(theta), sc_radius * math.sin(theta), 0.0)
            elevation_offset = 0.0
            range_ratio = 1.0
            forced_outage = False
            fault_active = False
            degradation_active = False
            for event in faults:
                if not _event_active(event, t, include_end=False):
                    continue
                fault_active = True
                name = _event_name(event, "fault")
                severity = _event_severity(event)
                if name in {"tracking_loss", "receiver_outage"}:
                    forced_outage = True
                elif name == "weather_fade":
                    range_ratio *= max(0.05, 1.0 - 0.9 * severity)
            for event in degradations:
                fraction = _degradation_fraction(event, t)
                if fraction <= 0.0:
                    continue
                degradation_active = True
                if _event_name(event, "degradation") == "gover_tdrift":
                    range_ratio *= max(0.1, 1.0 - 0.8 * fraction)
                else:
                    elevation_offset += 30.0 * fraction
            observations = []
            visible = []
            for index, (position, config) in enumerate(stations):
                adjusted = replace(
                    config, min_elevation_deg=config.min_elevation_deg + elevation_offset,
                    max_range_m=config.max_range_m * range_ratio,
                )
                observation = compute_ground_access(position, sc, adjusted)
                if observation.has_access and not forced_outage:
                    visible.append(index)
                observations.append((observation, adjusted))
            available = station_availability(windows, t)
            eligible = [index for index in visible if available[index]]
            selected = max(eligible, key=lambda index: observations[index][0].elevation_deg) if eligible else None
            result, effective_cfg = observations[0 if selected is None else selected]
            has_access = selected is not None
            row = _row_base(spec, self.target_name, i, t, mode)
            row.update({
                "ground_station.has_access": has_access,
                "ground_station.elevation_deg": float(result.elevation_deg),
                "ground_station.slant_range_m": float(result.slant_range_m),
                "ground_station.min_elevation_deg": float(effective_cfg.min_elevation_deg),
                "ground_station.max_range_m": float(effective_cfg.max_range_m),
                "label.access_state": "in_view" if has_access else "out_of_view",
                "label.fault_active": fault_active,
                "label.degradation_active": degradation_active,
                "label.health_state": "fault" if fault_active else ("degraded" if degradation_active else "nominal"),
            })
            row["ground_station.selected_station"] = 0 if selected is None else selected + 1
            row["ground_station.visible_station_count"] = len(visible)
            row["ground_station.eligible_station_count"] = len(eligible)
            for index, (observation, _) in enumerate(observations):
                prefix = f"ground_station.station_{index + 1}"
                row[f"{prefix}.has_access"] = index in visible
                row[f"{prefix}.available"] = available[index]
                row[f"{prefix}.elevation_deg"] = float(observation.elevation_deg)
                row[f"{prefix}.slant_range_m"] = float(observation.slant_range_m)
                fraction = receive_bands[index]
                link = (compute_link_budget(link_configs[index], observation.slant_range_m)
                        if index in visible and fraction > 0 else None)
                margin = (link.ebn0_db - required_ebn0_db) if link else None
                admitted = index in eligible and margin is not None and margin >= 0
                row[f"{prefix}.captured_power_fraction"] = fraction
                row[f"{prefix}.link_margin_db"] = margin
                row[f"{prefix}.link_active"] = admitted
                row[f"{prefix}.estimated_rate_bps"] = link.effective_rate_bps if admitted else 0.0
            yield row


class AntennaAdapter(_BaseComponentAdapter):
    capability_id = "component.antenna.v1"
    target_name = "antenna"
    modifiers_applied_by_adapter = True
    supported_modes = ("nominal", "fault", "degradation")
    fault_effects = ("pointing_loss", "feed_open", "gain_drop")
    degradation_effects = ("surface_contamination", "pointing_bias_drift")

    def _validate_parameters(self, params):
        from components.antenna.rf_response import antenna_response

        try:
            response = antenna_response(params, receive=params.get("operating_direction") == "receive")
        except ValueError as error:
            return (ValidationIssue("error", "$.parameters", str(error), "antenna"),)
        if response.band_hz is not None and params.get("operating_frequency_hz") is None:
            return (ValidationIssue("error", "$.parameters.operating_frequency_hz", "频段校验需要工作频率", "required"),)
        return ()

    def run(self, spec: Mapping[str, Any], capability: Mapping[str, Any] | None = None) -> SimulationResult:
        _, _, n_steps, times = _time_grid(spec)
        rows = list(self.iter_samples(spec, n_steps, times))
        qoi = {"comm.antenna.min_gain_dbi": min(float(r["comm.antenna.gain_dbi"]) for r in rows), "comm.antenna.max_pointing_loss_db": max(float(r["comm.antenna.pointing_loss_db"]) for r in rows)}
        return self._result(spec, rows, qoi)

    def iter_samples(self, spec, n_steps, times):
        from components.antenna.builder import build_nominal_antenna_config, compute_antenna_gain
        from components.antenna.rf_response import antenna_response

        params = _mapping(spec.get("parameters"))
        cfg = build_nominal_antenna_config(
            peak_gain_dbi=_float(params.get("peak_gain_dbi"), 8.0),
            half_power_beamwidth_deg=_float(params.get("half_power_beamwidth_deg"), 30.0),
            max_pointing_loss_db=_float(params.get("max_pointing_loss_db"), 18.0),
        )
        off = _numeric_profile(params, "off_boresight_profile_deg", "off_boresight_deg", 0.0, n_steps)
        response = antenna_response(params, receive=params.get("operating_direction") == "receive")
        measured_peak = max((point[1] for point in response.pattern), default=None)
        in_band = response.in_band(params.get("operating_frequency_hz"))
        pol_loss = response.polarization_loss_db
        faults = sampled_fault_view(spec, _normalized_events(spec, "faults", "fault_type"))
        degradations = _normalized_events(spec, "degradations", "degradation_type")
        mode = str(_mapping(spec.get("target")).get("mode") or "nominal")
        for i, t in enumerate(times):
            idx = min(max(i - 1, 0), n_steps - 1)
            effective_off = off[idx]
            peak_gain = cfg.peak_gain_dbi
            fault_active = False
            degradation_active = False
            for event in faults:
                if not _event_active(event, t, include_end=False):
                    continue
                fault_active = True
                name = _event_name(event, "fault")
                severity = _event_severity(event)
                if name == "pointing_loss":
                    effective_off += cfg.half_power_beamwidth_deg * (1.0 + severity)
                elif name == "feed_open":
                    peak_gain -= 80.0
                else:
                    peak_gain -= 20.0 * severity
            for event in degradations:
                fraction = _degradation_fraction(event, t)
                if fraction <= 0.0:
                    continue
                degradation_active = True
                if _event_name(event, "degradation") == "surface_contamination":
                    peak_gain -= 12.0 * fraction
                else:
                    effective_off += cfg.half_power_beamwidth_deg * fraction
            effective_cfg = replace(cfg, peak_gain_dbi=peak_gain)
            result = compute_antenna_gain(effective_off, effective_cfg)
            measured_gain, covered = response.measured_gain(effective_off)
            if measured_gain is not None:
                gain = measured_gain + peak_gain - cfg.peak_gain_dbi
                peak_gain += measured_peak - cfg.peak_gain_dbi
                loss = peak_gain - gain
                result = replace(result, antenna_gain_dbi=gain, pointing_loss_db=loss,
                                 boresight_ok=loss <= 3.0, limit_violation=loss > 3.0)
            usable = covered and in_band and pol_loss is not None
            row = _row_base(spec, self.target_name, i, t, mode)
            row.update({
                "comm.antenna.off_boresight_deg": float(effective_off),
                "comm.antenna.effective_peak_gain_dbi": float(peak_gain),
                "comm.antenna.gain_dbi": float(result.antenna_gain_dbi),
                "comm.antenna.pointing_loss_db": float(result.pointing_loss_db),
                "comm.antenna.boresight_ok": bool(result.boresight_ok),
                "comm.antenna.in_band": bool(in_band),
                "comm.antenna.pattern_covered": bool(covered),
                "comm.antenna.rf_usable": bool(usable),
                "label.antenna_state": "boresight_ok" if result.boresight_ok else "pointing_loss_high",
                "label.fault_active": fault_active,
                "label.degradation_active": degradation_active,
                "label.health_state": "fault" if fault_active else ("degraded" if degradation_active or result.limit_violation else "nominal"),
            })
            if pol_loss is not None:
                row["comm.antenna.polarization_loss_db"] = pol_loss
            if usable:
                row["comm.antenna.matched_gain_dbi"] = result.antenna_gain_dbi - pol_loss
            yield row


class TransmitterAdapter(_BaseComponentAdapter):
    capability_id = "component.transmitter.v1"
    target_name = "transmitter"
    modifiers_applied_by_adapter = True
    supported_modes = ("nominal", "fault", "degradation")
    fault_effects = ("power_amplifier_fault", "frequency_drift_fault", "signal_loss")
    degradation_effects = ("output_power_decay", "frequency_stability_drift")

    def _validate_parameters(self, params):
        from components.transmitter.modcod import modcod_settings
        from components.transmitter.startup import STARTUP_KEY, transmitter_startup_delay

        issues = []
        for key, validate in ((STARTUP_KEY, transmitter_startup_delay), ("rf_modcod_mode", modcod_settings)):
            try:
                validate(params)
            except ValueError as exc:
                issues.append(ValidationIssue("error", f"$.parameters.{key}", str(exc), "range"))
        profile = params.get("receiver_cn0_profile_db_hz") or [params.get("receiver_cn0_db_hz", 60.0)]
        if not isinstance(profile, (list, tuple)) or any(
            type(value) not in (int, float) or not math.isfinite(value) or not -100 <= value <= 200
            for value in profile
        ):
            issues.append(ValidationIssue("error", "$.parameters.receiver_cn0_profile_db_hz",
                                          "接收载噪密度比须在 −100 至 200 dB-Hz 之间", "range"))
        return tuple(issues)

    def run(self, spec: Mapping[str, Any], capability: Mapping[str, Any] | None = None) -> SimulationResult:
        _, _, n_steps, times = _time_grid(spec)
        rows = list(self.iter_samples(spec, n_steps, times))
        qoi = {"comm.transmitter.max_effective_rate_bps": max(float(r["comm.transmitter.effective_rate_bps"]) for r in rows), "comm.transmitter.max_power_draw_w": max(float(r["comm.transmitter.power_draw_w"]) for r in rows)}
        return self._result(spec, rows, qoi)

    def iter_samples(self, spec, n_steps, times):
        from components.link_budget.margin import LinkMargin
        from components.transmitter.builder import TransmitterConfig, compute_transmitter
        from components.transmitter.modcod import ModcodController, modcod_settings
        from components.transmitter.startup import STARTUP_QUANTITIES, TransmitterStartup, transmitter_startup_delay

        params = _mapping(spec.get("parameters"))
        startup = TransmitterStartup(transmitter_startup_delay(params) or 0.0)
        modcod = modcod_settings(params)
        controller = ModcodController(modcod, LinkMargin(None, 0.0)) if modcod else None
        cn0 = _numeric_profile(params, "receiver_cn0_profile_db_hz", "receiver_cn0_db_hz", 60.0, n_steps)
        cfg = TransmitterConfig(
            max_tx_power_w=_float(params.get("max_tx_power_w"), 12.0),
            standby_power_w=_float(params.get("standby_power_w"), 1.5),
            efficiency=_float(params.get("efficiency"), 0.55),
            max_rate_bps=_float(params.get("max_rate_bps"), 1_000_000.0),
            amp_type=str(params.get("amp_type", "sspa")),
            gain_dB=_float(params.get("gain_db", params.get("gain_dB", 30.0)), 30.0),
            input_power_w=_float(params.get("input_power_w"), 0.001),
            min_input_power_w=_float(params.get("min_input_power_w"), 1e-6),
            max_input_power_w=_float(params.get("max_input_power_w"), 0.1),
        )
        commanded = _bool_profile(params, "commanded_on_profile", "commanded_on", True, n_steps)
        requested = _numeric_profile(params, "requested_rate_profile_bps", "requested_rate_bps", 500_000.0, n_steps)
        available = _numeric_profile(params, "available_power_profile_w", "available_power_w", 20.0, n_steps)
        faults = sampled_fault_view(spec, _normalized_events(spec, "faults", "fault_type"))
        degradations = _normalized_events(spec, "degradations", "degradation_type")
        mode = str(_mapping(spec.get("target")).get("mode") or "nominal")
        for i, t in enumerate(times):
            idx = min(max(i - 1, 0), n_steps - 1)
            effective_command = commanded[idx]
            power_factor = 1.0
            rate_factor = 1.0
            fault_active = False
            degradation_active = False
            for event in faults:
                if not _event_active(event, t, include_end=False):
                    continue
                fault_active = True
                name = _event_name(event, "fault")
                severity = _event_severity(event)
                if name == "signal_loss":
                    effective_command = False
                elif name == "power_amplifier_fault":
                    power_factor *= max(0.0, 1.0 - severity)
                else:
                    rate_factor *= max(0.0, 1.0 - 0.9 * severity)
            for event in degradations:
                fraction = _degradation_fraction(event, t)
                if fraction <= 0.0:
                    continue
                degradation_active = True
                if _event_name(event, "degradation") == "output_power_decay":
                    power_factor *= max(0.05, 1.0 - fraction)
                else:
                    rate_factor *= max(0.05, 1.0 - fraction)
            effective_cfg = replace(
                cfg,
                max_tx_power_w=cfg.max_tx_power_w * power_factor,
                max_rate_bps=cfg.max_rate_bps * rate_factor,
                input_power_w=cfg.input_power_w * power_factor,
            )
            result = compute_transmitter(effective_command, requested[idx], available[idx], effective_cfg)
            startup_state = startup.update(round(t * 1e9), effective_command, result.transmitter_enabled)
            _, powered, ready, _ = startup_state
            rate = result.effective_rate_bps if ready else 0.0
            row = _row_base(spec, self.target_name, i, t, mode)
            row.update({f"comm.transmitter.{key}": value for key, value in zip(STARTUP_QUANTITIES, startup_state, strict=True)})
            if controller:
                decision = controller.evaluate(rate, lambda candidate: cn0[idx] - 10.0 * math.log10(candidate))
                rate = decision.rate_bps
                row.update({
                    "comm.transmitter.receiver_cn0_db_hz": cn0[idx],
                    "comm.transmitter.modcod_profile": decision.profile,
                    "comm.transmitter.modcod_rate_bps": decision.rate_bps,
                    "comm.transmitter.modcod_ebn0_db": decision.ebn0_db,
                    "comm.transmitter.modcod_margin_db": decision.margin_db,
                })
            row.update({
                "comm.transmitter.commanded_on": effective_command,
                "comm.transmitter.enabled": ready,
                "comm.transmitter.tx_power_w": float(result.tx_power_w) if ready else 0.0,
                "comm.transmitter.power_draw_w": float(result.power_draw_w) if ready else effective_cfg.standby_power_w if powered else 0.0,
                "comm.transmitter.effective_rate_bps": rate,
                "comm.transmitter.requested_rate_bps": float(requested[idx]),
                "comm.transmitter.available_power_w": float(available[idx]),
                "comm.transmitter.effective_max_tx_power_w": float(effective_cfg.max_tx_power_w),
                "comm.transmitter.effective_max_rate_bps": float(effective_cfg.max_rate_bps),
                "comm.transmitter.efficiency": float(result.efficiency) if ready else 0.0,
                "label.transmitter_state": "enabled" if ready else "starting" if powered else "off_or_power_limited",
                "label.fault_active": fault_active,
                "label.degradation_active": degradation_active,
                "label.health_state": "fault" if fault_active else ("degraded" if degradation_active or result.limit_violation else "nominal"),
            })
            yield row


class LinkBudgetAdapter(_BaseComponentAdapter):
    capability_id = "component.link_budget.v1"
    target_name = "link_budget"
    modifiers_applied_by_adapter = True
    supported_modes = ("nominal", "fault", "degradation")
    fault_effects = ("jamming", "fade", "antenna_mispointing")
    degradation_effects = ("margin_erosion", "noise_figure_growth")

    def _validate_parameters(self, params):
        from components.link_budget.margin import link_margin_settings
        try:
            link_margin_settings(params)
        except ValueError as exc:
            return (ValidationIssue("error", "$.parameters.required_ebn0_db", str(exc), "range"),)
        return ()

    def run(self, spec: Mapping[str, Any], capability: Mapping[str, Any] | None = None) -> SimulationResult:
        _, _, n_steps, times = _time_grid(spec)
        rows = list(self.iter_samples(spec, n_steps, times))
        qoi = {
            "comm.link_budget.min_effective_rate_bps": min(float(r["comm.link_budget.effective_rate_bps"]) for r in rows),
            "comm.link_budget.max_ebn0_db": max(float(r["comm.link_budget.ebn0_db"]) for r in rows),
            "comm.link_budget.max_effective_misc_loss_db": max(float(r["comm.link_budget.effective_misc_loss_db"]) for r in rows),
        }
        return self._result(spec, rows, qoi)

    def iter_samples(self, spec, n_steps, times):
        from components.link_budget.builder import build_nominal_link_budget_config, compute_link_budget
        from components.link_budget.margin import link_margin_settings

        params = _mapping(spec.get("parameters"))
        base_cfg = build_nominal_link_budget_config(
            raw_rate_bps=_float(params.get("raw_rate_bps"), 1000.0),
            tx_power_w=_float(params.get("tx_power_w"), 1.0),
            tx_gain_dbi=_float(params.get("tx_gain_dbi"), 0.0),
            rx_gain_dbi=_float(params.get("rx_gain_dbi"), 0.0),
            misc_loss_db=_float(params.get("misc_loss_db"), 0.0),
            freq_hz=_float(params.get("freq_hz"), 2.2e9),
            noise_temp_k=_float(params.get("noise_temp_k"), 500.0),
            downlink_eff=_float(params.get("downlink_eff"), 1.0),
        )
        ranges = _numeric_profile(params, "slant_range_profile_m", "slant_range_m", 1_000_000.0, n_steps)
        threshold = link_margin_settings(params)
        faults = sampled_fault_view(spec, _normalized_events(spec, "faults", "fault_type"))
        degradations = _normalized_events(spec, "degradations", "degradation_type")
        for i, t in enumerate(times):
            idx = min(max(i - 1, 0), n_steps - 1)
            loss_db = float(base_cfg.misc_loss_db)
            noise_temp_k = float(base_cfg.noise_temp_k)
            fault_active = False
            degradation_active = False
            for event in faults:
                if not _event_active(event, t, include_end=False):
                    continue
                fault_active = True
                severity = _event_severity(event)
                effect = _event_name(event, "fault")
                loss_db += {"jamming": 30.0, "fade": 18.0, "antenna_mispointing": 12.0}[effect] * severity
            for event in degradations:
                fraction = _degradation_fraction(event, t)
                if fraction <= 0.0:
                    continue
                degradation_active = True
                effect = _event_name(event, "degradation")
                if effect == "margin_erosion":
                    loss_db += 20.0 * fraction
                else:
                    noise_temp_k *= 1.0 + 3.0 * fraction
            cfg = replace(base_cfg, misc_loss_db=loss_db, noise_temp_k=noise_temp_k)
            result = compute_link_budget(cfg, ranges[idx])
            margin, margin_ok = threshold.evaluate(result.ebn0_db)
            rate = float(result.effective_rate_bps) if margin_ok else 0.0
            mode = str(_mapping(spec.get("target")).get("mode") or "nominal")
            row = _row_base(spec, self.target_name, i, t, mode)
            row.update({
                "comm.link_budget.slant_range_m": float(ranges[idx]),
                "comm.link_budget.effective_rate_bps": rate,
                "comm.link_budget.margin_ok": margin_ok,
                "comm.link_budget.link_active": rate > 0,
                "comm.link_budget.ebn0_db": float(result.ebn0_db),
                "comm.link_budget.fspl_db": float(result.fspl_db),
                "comm.link_budget.ber": float(result.ber),
                "comm.link_budget.effective_misc_loss_db": loss_db,
                "comm.link_budget.effective_noise_temp_k": noise_temp_k,
                "label.link_state": "usable" if rate > 0 else "closed",
                "label.fault_active": fault_active,
                "label.degradation_active": degradation_active,
                "label.health_state": "fault" if fault_active else ("degraded" if degradation_active or result.ber > 0.1 else "nominal"),
            })
            if margin is not None:
                row["comm.link_budget.margin_db"] = margin
            yield row


class PowerSinkAdapter(_BaseComponentAdapter):
    capability_id = "component.power_sink.v1"
    modifiers_applied_by_adapter = True
    target_name = "power_sink"
    supported_modes = ("nominal", "fault", "degradation")
    fault_effects = ("overload", "intermittent_load", "open_load")
    degradation_effects = ("load_drift", "efficiency_decay")

    def _validate_parameters(self, params):
        for name, value in _mapping(params.get("mode_power_w")).items():
            if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
                return (ValidationIssue("error", "$.parameters.mode_power_w",
                                        f"模式 {name} 的功率须为不小于 0 的有限数值", "range"),)
        duration = params.get("startup_duration_s")
        if isinstance(duration, (int, float)) and duration > 0 and params.get("startup_power_w") is None:
            return (ValidationIssue("error", "$.parameters.startup_power_w",
                                    "设置启动持续时间时须同时设置启动功率", "required"),)
        return ()

    def run(self, spec: Mapping[str, Any], capability: Mapping[str, Any] | None = None) -> SimulationResult:
        _, _, n_steps, times = _time_grid(spec)
        rows = list(self.iter_samples(spec, n_steps, times))
        qoi = {"eps.power_sink.max_demand_w": max(float(r["eps.power_sink.demand_w"]) for r in rows), "eps.power_sink.mean_demand_w": sum(float(r["eps.power_sink.demand_w"]) for r in rows) / len(rows)}
        return self._result(spec, rows, qoi)

    def iter_samples(self, spec, n_steps, times):
        from components.power_sink.builder import PowerSinkState, build_nominal_power_sink_config, demand_w
        from components.power_sink.installed import startup_demand

        params = _mapping(spec.get("parameters"))
        sample_s = _float(_mapping(spec.get("simulation")).get("sample_s"), 10.0)
        base_power = _float(params.get("base_w", params.get("nominal_power_w")), 10.0)
        startup_w = float(params.get("startup_power_w", 0.0))
        startup_s = float(params.get("startup_duration_s", 0.0))
        mode_power = {"safe": 2.0, "nominal": _float(params.get("nominal_power_w"), base_power)}
        overrides = _mapping(params.get("mode_power_w"))
        for name, value in overrides.items():
            if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
                raise ValueError(f"模式 {name} 的功率须为不小于 0 的有限数值")
            mode_power[name] = value
        cfg = build_nominal_power_sink_config(
            name=str(params.get("name", "load")), base_w=base_power,
            mode_power_w=mode_power,
        )
        enabled = _bool_profile(params, "enabled_profile", "enabled", True, n_steps)
        modes = _list_profile(params, "mode_profile", "mode", "", n_steps)
        faults = sampled_fault_view(spec, _normalized_events(spec, "faults", "fault_type"))
        degradations = _normalized_events(spec, "degradations", "degradation_type")
        enabled_since = None
        previous_time = None
        for i, t in enumerate(times):
            interval_start = t if previous_time is None else previous_time
            previous_time = t
            idx = min(max(i - 1, 0), n_steps - 1)
            state = PowerSinkState(power_w=float(cfg.base_w), mode=str(modes[idx]))
            nominal_power = float(demand_w(cfg, mode=state.mode, enabled=enabled[idx]))
            if not enabled[idx]:
                enabled_since = None
            elif enabled_since is None:
                enabled_since = interval_start
            power = nominal_power
            if enabled_since is not None and startup_s > 0 and "startup_power_w" in params:
                power = startup_demand(nominal_power, startup_w, startup_s,
                                       interval_start - enabled_since, t - interval_start)
            fault_active = False
            degradation_active = False
            for event in faults:
                if not _event_active(event, t, include_end=False):
                    continue
                fault_active = True
                effect = _event_name(event, "fault")
                severity = _event_severity(event)
                if effect == "overload":
                    power *= 1.0 + 2.0 * severity
                elif effect == "open_load":
                    power = 0.0
                elif effect == "intermittent_load":
                    start_s, _ = _event_window(event)
                    if math.floor((t - start_s) / sample_s + 1e-9) % 2 == 0:
                        power = 0.0
            for event in degradations:
                fraction = _degradation_fraction(event, t)
                if fraction <= 0.0:
                    continue
                degradation_active = True
                power *= 1.0 + (1.0 if _event_name(event, "degradation") == "load_drift" else 0.6) * fraction
            mode = str(_mapping(spec.get("target")).get("mode") or "nominal")
            row = _row_base(spec, self.target_name, i, t, mode)
            row.update({
                "eps.power_sink.enabled": enabled[idx],
                "eps.power_sink.nominal_demand_w": nominal_power,
                "eps.power_sink.demand_w": power,
                "label.power_sink_state": "enabled" if enabled[idx] else "disabled",
                "label.fault_active": fault_active,
                "label.degradation_active": degradation_active,
                "label.health_state": "fault" if fault_active else ("degraded" if degradation_active else "nominal"),
            })
            yield row


class HeaterAdapter(_BaseComponentAdapter):
    capability_id = "component.heater.v1"
    modifiers_applied_by_adapter = True
    target_name = "heater"
    supported_modes = ("nominal", "fault", "degradation")
    fault_effects = ("stuck_off", "stuck_on", "relay_chatter")
    degradation_effects = ("heating_efficiency_decay", "resistance_drift")

    def run(self, spec: Mapping[str, Any], capability: Mapping[str, Any] | None = None) -> SimulationResult:
        _, _, n_steps, times = _time_grid(spec)
        rows = list(self.iter_samples(spec, n_steps, times))
        qoi = {"thermal.heater.on_sample_count": sum(1 for r in rows if r["thermal.heater.heater_on"]), "thermal.heater.max_power_w": max(float(r["thermal.heater.power_w"]) for r in rows)}
        return self._result(spec, rows, qoi)

    def iter_samples(self, spec, n_steps, times):
        from components.heater.builder import build_nominal_heater_config, step_heater

        params = _mapping(spec.get("parameters"))
        base_cfg = build_nominal_heater_config(max_power_w=_float(params.get("max_power_w"), 25.0), setpoint_k=_float(params.get("setpoint_k"), 285.0), hysteresis_k=_float(params.get("hysteresis_k"), 2.0))
        temps = _numeric_profile(params, "node_temp_profile_k", "node_temp_k", 280.0, n_steps)
        faults = sampled_fault_view(spec, _normalized_events(spec, "faults", "fault_type"))
        degradations = _normalized_events(spec, "degradations", "degradation_type")
        previous_on = params.get("initial_heater_on")
        efficiency = float(params.get("thermal_efficiency", 1.0))
        for i, t in enumerate(times):
            idx = min(max(i - 1, 0), n_steps - 1)
            effective_power = float(base_cfg.max_power_w)
            forced_state: bool | None = None
            fault_active = False
            degradation_active = False
            for event in faults:
                if not _event_active(event, t, include_end=False):
                    continue
                fault_active = True
                effect = _event_name(event, "fault")
                if effect == "stuck_off":
                    forced_state = False
                    effective_power = 0.0
                elif effect == "stuck_on":
                    forced_state = True
                else:
                    effective_power *= 0.55
            for event in degradations:
                fraction = _degradation_fraction(event, t)
                if fraction <= 0.0:
                    continue
                degradation_active = True
                effective_power *= 1.0 - (0.7 if _event_name(event, "degradation") == "heating_efficiency_decay" else 0.4) * fraction
            cfg = replace(base_cfg, max_power_w=max(0.0, effective_power))
            result = step_heater(temps[idx], cfg)
            requested_on = result.heater_on
            if i == 0 and previous_on is not None:
                requested_on = previous_on
            elif previous_on is True and result.temperature_error_k >= -cfg.hysteresis_k:
                requested_on = True
            heater_on = bool(requested_on if forced_state is None else forced_state)
            if previous_on is not None:
                previous_on = heater_on
            power_w = cfg.max_power_w if heater_on else 0.0
            mode = str(_mapping(spec.get("target")).get("mode") or "nominal")
            row = _row_base(spec, self.target_name, i, t, mode)
            row.update({
                "thermal.heater.node_temp_k": temps[idx],
                "thermal.heater.heater_on": heater_on,
                "thermal.heater.power_w": float(power_w),
                "thermal.heater.delivered_heat_w": float(power_w * efficiency),
                "thermal.heater.effective_max_power_w": float(cfg.max_power_w),
                "thermal.heater.temperature_error_k": float(result.temperature_error_k),
                "label.heater_state": "on" if heater_on else "off",
                "label.fault_active": fault_active,
                "label.degradation_active": degradation_active,
                "label.health_state": "fault" if fault_active else ("degraded" if degradation_active else "nominal"),
            })
            yield row


class RadiatorAdapter(_BaseComponentAdapter):
    capability_id = "component.radiator.v1"
    target_name = "radiator"
    supported_modes = ("nominal", "fault", "degradation")
    fault_effects = ("radiator_rejection_loss", "radiator_surface_contamination")
    degradation_effects = ("radiator_emissivity_decay", "radiator_area_degradation")

    def validate(self, spec: Mapping[str, Any], capability: Mapping[str, Any] | None = None) -> Sequence[ValidationIssue]:
        issues = list(super().validate({**dict(spec), "target": {**dict(_mapping(spec.get("target"))), "mode": "nominal"}}, capability))
        mode = str(_mapping(spec.get("target")).get("mode") or "nominal")
        if mode not in {"nominal", "fault", "degradation"}:
            issues.append(ValidationIssue("error", "$.target.mode", "radiator supports nominal, fault or degradation mode", "capability"))
        from components.radiator.surface import installed_surface

        try:
            installed_surface(_mapping(spec.get("parameters")), prefix="")
        except ValueError as exc:
            issues.append(ValidationIssue("error", "$.parameters.normal_b", str(exc), "geometry"))
        return tuple(issues)

    def run(self, spec: Mapping[str, Any], capability: Mapping[str, Any] | None = None) -> SimulationResult:
        duration_s, sample_s, n_steps, times = _time_grid(spec)
        rows = list(self.iter_samples(spec, n_steps, times))
        faults = _normalized_events(spec, "faults", "fault_type")
        degradations = _normalized_events(spec, "degradations", "degradation_type")
        any_fault = any(r["label.fault_active"] for r in rows)
        any_degradation = any(r["label.degradation_active"] for r in rows)
        qoi = {
            "thermal.radiator.max_rejected_heat_w": max(float(r["thermal.radiator.rejected_heat_w"]) for r in rows),
            "thermal.radiator.min_margin_w": min(float(r["thermal.radiator.margin_w"]) for r in rows),
            "thermal.radiator.min_effective_emissivity": min(float(r["thermal.radiator.effective_emissivity"]) for r in rows),
            "thermal.radiator.min_effective_area_m2": min(float(r["thermal.radiator.effective_area_m2"]) for r in rows),
        }
        mode = str(_mapping(spec.get("target")).get("mode") or "nominal")
        summary = {
            "task_id": str(spec.get("task_id", "component_radiator_task")),
            "case_id": str(_mapping(spec.get("metadata")).get("case_id", "case_000")),
            "status": "complete", "duration_s": duration_s, "sample_s": sample_s,
            "target_level": "component", "target_name": "radiator", "capability_id": self.capability_id, "mode": mode,
            "qoi": qoi, "trace_rows": len(rows),
            "events": {
                "fault_registered": bool(faults), "degradation_registered": bool(degradations),
                "fault_effect_observed": any_fault, "degradation_effect_observed": any_degradation,
            },
        }
        labels = {"run_labels": [{"task_id": summary["task_id"], "mode": mode, "capability_id": self.capability_id}]}
        return SimulationResult(summary=summary, trace_rows=tuple(rows), labels=labels,
                                metadata={"capability_id": self.capability_id, "modifiers_applied_by_adapter": True})

    def iter_samples(self, spec, n_steps, times):
        from components.radiator.builder import build_nominal_radiator_config, compute_radiator_rejection
        from components.radiator.surface import installed_surface, radiator_surface_row, surface_exchange

        params = _mapping(spec.get("parameters"))
        surface = installed_surface(params, prefix="")
        base_cfg = build_nominal_radiator_config(
            area_m2=_float(params.get("area_m2"), 0.35),
            emissivity=_float(params.get("emissivity"), 0.82),
            effective_sink_temp_k=_float(params.get("effective_sink_temp_k"), 250.0),
            max_rejection_w=_float(params.get("max_rejection_w"), 180.0),
        )
        temps = _numeric_profile(params, "node_temp_profile_k", "node_temp_k", 300.0, n_steps)
        heat = _numeric_profile(params, "heat_load_profile_w", "heat_load_w", 25.0, n_steps)
        faults = sampled_fault_view(spec, _normalized_events(spec, "faults", "fault_type"))
        degradations = _normalized_events(spec, "degradations", "degradation_type")
        for i, t in enumerate(times):
            idx = min(max(i - 1, 0), n_steps - 1)
            area = float(base_cfg.area_m2)
            emissivity = float(base_cfg.emissivity)
            max_rejection = float(base_cfg.max_rejection_w)
            fault_active = False
            degradation_active = False
            for event in faults:
                if not _event_active(event, t, include_end=False):
                    continue
                fault_active = True
                effect = str(event.get("fault_type") or event.get("effect") or "")
                ep = _event_params(event)
                if effect == "radiator_rejection_loss":
                    max_rejection *= min(max(_float(ep.get("remaining_capacity_ratio"), 0.5), 0.0), 1.0)
                elif effect == "radiator_surface_contamination":
                    emissivity *= 1.0 - min(max(_float(ep.get("emissivity_loss_ratio"), 0.2), 0.0), 1.0)
            for event in degradations:
                if not _event_active(event, t):
                    continue
                degradation_active = True
                effect = str(event.get("degradation_type") or event.get("effect") or "")
                ep = _event_params(event)
                if effect == "radiator_emissivity_decay":
                    emissivity *= 1.0 - min(max(_float(ep.get("emissivity_loss_ratio"), 0.1), 0.0), 1.0)
                elif effect == "radiator_area_degradation":
                    area *= 1.0 - min(max(_float(ep.get("area_loss_ratio"), 0.2), 0.0), 1.0)
            cfg = replace(base_cfg, area_m2=max(area, 0.0), emissivity=max(emissivity, 0.0), max_rejection_w=max(max_rejection, 0.0))
            result = compute_radiator_rejection(temps[idx], heat[idx], cfg)
            surface_row = {}
            if surface is not None:
                face, net, earth, space = surface_exchange(
                    surface, temps[idx], cfg.area_m2, cfg.emissivity, cfg.effective_sink_temp_k,
                    max(0., surface.normal_b[2]), maximum_rejection_w=cfg.max_rejection_w,
                )
                rejection = max(0., net)
                result = replace(result, rejected_heat_w=rejection, radiator_margin_w=rejection - heat[idx],
                                 limit_violation=rejection < heat[idx])
                surface_row = radiator_surface_row(face, net, earth, space)
            row = _row_base(spec, self.target_name, i, t, str(_mapping(spec.get("target")).get("mode") or "nominal"))
            row.update({
                "thermal.radiator.node_temp_k": temps[idx],
                "thermal.radiator.heat_load_w": heat[idx],
                "thermal.radiator.rejected_heat_w": float(result.rejected_heat_w),
                "thermal.radiator.margin_w": float(result.radiator_margin_w),
                "thermal.radiator.effective_emissivity": float(cfg.emissivity),
                "thermal.radiator.effective_area_m2": float(cfg.area_m2),
                "thermal.radiator.effective_max_rejection_w": float(cfg.max_rejection_w),
                **surface_row,
                "label.radiator_state": "under_capacity" if result.limit_violation else "nominal",
                "label.fault_active": fault_active,
                "label.degradation_active": degradation_active,
                "label.health_state": "fault" if fault_active else ("degraded" if degradation_active or result.limit_violation else "nominal"),
            })
            yield row


class ThermalNodeAdapter(_BaseComponentAdapter):
    capability_id = "component.thermal_node.v1"
    modifiers_applied_by_adapter = True
    target_name = "thermal_node"
    supported_modes = ("nominal", "fault", "degradation")
    fault_effects = ("thermal_runaway", "sensor_bias", "blocked_heat_path")
    degradation_effects = ("thermal_resistance_growth", "heat_capacity_drift")

    def validate(self, spec: Mapping[str, Any], capability: Mapping[str, Any] | None = None) -> Sequence[ValidationIssue]:
        backend = _mapping(spec.get("parameters")).get("physics_backend", "project_reference")
        if backend == "basilisk_native":
            from .component_thermal_node_native import validate_native_thermal_node

            return validate_native_thermal_node(spec)
        if backend != "project_reference":
            return (ValidationIssue("error", "$.parameters.physics_backend", "unknown thermal-node backend", "enum"),)
        params = _mapping(spec.get("parameters"))
        issues = list(super().validate(spec, capability))
        if _float(params.get("min_temp_k"), 0.) > _float(params.get("max_temp_k"), 1000.):
            issues.append(ValidationIssue("error", "$.parameters.max_temp_k", "最高温度须大于或等于最低温度", "range"))
        return tuple(issues)

    def run(self, spec: Mapping[str, Any], capability: Mapping[str, Any] | None = None) -> SimulationResult:
        params = _mapping(spec.get("parameters"))
        backend = params.get("physics_backend", "project_reference")
        if backend == "basilisk_native":
            from .component_thermal_node_native import run_native_thermal_node

            return run_native_thermal_node(spec)
        if backend != "project_reference":
            raise ValueError("unknown thermal-node backend")

        duration_s, sample_s, n_steps, times = _time_grid(spec)
        rows = list(self.iter_samples(spec, n_steps, times))
        qoi = {"thermal.node.initial_temp_k": float(rows[0]["thermal.node.temp_k"]), "thermal.node.final_temp_k": float(rows[-1]["thermal.node.temp_k"]), "thermal.node.max_temp_k": max(float(row["thermal.node.temp_k"]) for row in rows)}
        result = self._result(spec, rows, qoi)
        result.summary["physics_backend"] = backend
        result.labels["run_labels"][0]["physics_backend"] = backend
        result.metadata["physics_backend"] = backend
        return result

    def iter_samples(self, spec, n_steps, times):
        params = _mapping(spec.get("parameters"))
        from components.thermal_node.builder import ThermalNodeState, build_nominal_thermal_node_config, step_thermal_node

        base_cfg = build_nominal_thermal_node_config(ambient_k=_float(params.get("ambient_k"), 300.0), tau_s=_float(params.get("tau_s"), 10.0), heat_gain_k_per_w=_float(params.get("heat_gain_k_per_w"), 1.0), min_temp_k=_float(params.get("min_temp_k"), 0.0), max_temp_k=_float(params.get("max_temp_k"), 1000.0))
        state = ThermalNodeState(temp_k=_float(params.get("initial_temp_k"), base_cfg.ambient_k))
        power = _numeric_profile(params, "power_profile_w", "power_w", 10.0, n_steps)
        faults = sampled_fault_view(spec, _normalized_events(spec, "faults", "fault_type"))
        degradations = _normalized_events(spec, "degradations", "degradation_type")

        def conditions(power_w, fault_time, degradation_time):
            effective_power = power_w
            tau_s = float(base_cfg.tau_s)
            heat_gain = float(base_cfg.heat_gain_k_per_w)
            sensor_bias_k = 0.0
            fault_active = False
            degradation_active = False
            for event in faults:
                if not _event_active(event, fault_time, include_end=False):
                    continue
                fault_active = True
                effect = _event_name(event, "fault")
                severity = _event_severity(event)
                if effect == "thermal_runaway":
                    effective_power *= 1.0 + 4.0 * severity
                elif effect == "sensor_bias":
                    sensor_bias_k += 20.0 * severity
                else:
                    tau_s *= 1.0 + 8.0 * severity
                    heat_gain *= 1.0 + 2.0 * severity
            for event in degradations:
                fraction = _degradation_fraction(event, degradation_time)
                if fraction <= 0.0:
                    continue
                degradation_active = True
                if _event_name(event, "degradation") == "thermal_resistance_growth":
                    heat_gain *= 1.0 + 2.0 * fraction
                    tau_s *= 1.0 + fraction
                else:
                    tau_s *= 1.0 + 3.0 * fraction
            cfg = replace(base_cfg, tau_s=tau_s, heat_gain_k_per_w=heat_gain)
            return cfg, effective_power, sensor_bias_k, fault_active, degradation_active

        previous_time = None
        for i, t in enumerate(times):
            idx = min(max(i - 1, 0), n_steps - 1)
            cfg, effective_power, sensor_bias_k, fault_active, degradation_active = conditions(power[idx], t, t)
            if previous_time is not None:
                boundaries = _event_boundaries([event for event in faults if _event_name(event, "fault") != "sensor_bias"])
                cuts = [previous_time, *(b for b in boundaries if previous_time < b < t), t]
                for left, right in zip(cuts, cuts[1:]):
                    interval_cfg, interval_power, *_ = conditions(power[idx], left, t)
                    state = step_thermal_node(state, interval_cfg, interval_power, right - left)
            previous_time = t
            measured_temp = state.temp_k + sensor_bias_k
            mode = str(_mapping(spec.get("target")).get("mode") or "nominal")
            row = _row_base(spec, self.target_name, i, float(t), mode)
            row.update({
                "thermal.node.power_w": effective_power,
                "thermal.node.temp_k": float(state.temp_k),
                "thermal.node.measured_temp_k": float(measured_temp),
                "thermal.node.temp_c": float(state.temp_k) - 273.15,
                "thermal.node.effective_tau_s": cfg.tau_s,
                "thermal.node.effective_heat_gain_k_per_w": cfg.heat_gain_k_per_w,
                "label.thermal_node_state": "hot" if state.temp_k >= cfg.max_temp_k else "nominal",
                "label.fault_active": fault_active,
                "label.degradation_active": degradation_active,
                "label.health_state": "fault" if fault_active else ("degraded" if degradation_active or state.temp_k >= cfg.max_temp_k else "nominal"),
            })
            yield row


class PayloadAdapter(_BaseComponentAdapter):
    capability_id = "component.payload.v1"
    target_name = "payload"
    modifiers_applied_by_adapter = True
    supported_modes = ("nominal", "fault", "degradation")
    fault_effects = ("instrument_off", "saturation", "pointing_limit")
    degradation_effects = ("sensitivity_decay", "dark_current_growth")

    def run(self, spec: Mapping[str, Any], capability: Mapping[str, Any] | None = None) -> SimulationResult:
        _, _, n_steps, times = _time_grid(spec)
        rows = list(self.iter_samples(spec, n_steps, times))
        qoi = {"payload.instrument.final_cumulative_data_bits": float(rows[-1]["payload.instrument.cumulative_data_bits"]), "payload.instrument.max_power_w": max(float(r["payload.instrument.power_w"]) for r in rows)}
        return self._result(spec, rows, qoi)

    def iter_samples(self, spec, n_steps, times):
        from components.payload.builder import PayloadInstrumentState, PayloadInstrumentStepInput, build_nominal_payload_config, step_payload_instrument

        params = _mapping(spec.get("parameters"))
        cfg = build_nominal_payload_config(name=str(params.get("name", "nadir_imager")), observation_power_w=_float(params.get("observation_power_w"), 18.0), standby_power_w=_float(params.get("standby_power_w"), 3.0), data_rate_bps=_float(params.get("data_rate_bps"), 250_000.0), heat_fraction=_float(params.get("heat_fraction"), 0.85), max_pointing_error_deg=_float(params.get("max_pointing_error_deg"), 0.25))
        requested = _bool_profile(params, "requested_profile", "requested", True, n_steps)
        pointing = _numeric_profile(params, "pointing_error_profile_deg", "pointing_error_deg", 0.05, n_steps)
        mode_values = _list_profile(params, "mode_profile", "mode", "observation", n_steps)
        warmup_s = float(params.get("warmup_s", 0.0))
        mode_transition_s = float(params.get("mode_transition_s", 0.0))
        observation_limit_s = float(params.get("observation_limit_s", math.inf))
        previous_mode = None
        mode_ready_at = 0.0
        request_since = None
        observation_time = 0.0
        faults = sampled_fault_view(spec, _normalized_events(spec, "faults", "fault_type"))
        degradations = _normalized_events(spec, "degradations", "degradation_type")
        state = PayloadInstrumentState()
        previous_time = None
        for i, t in enumerate(times):
            interval_start = previous_time
            previous_time = t
            idx = min(max(i - 1, 0), n_steps - 1)
            effective_requested = requested[idx]
            effective_pointing = pointing[idx]
            rate_factor = 1.0
            fault_active = False
            degradation_active = False
            for event in faults:
                if not _event_active(event, t, include_end=False):
                    continue
                fault_active = True
                effect = _event_name(event, "fault")
                severity = _event_severity(event)
                if effect == "instrument_off":
                    effective_requested = False
                elif effect == "saturation":
                    rate_factor *= 1.0 - 0.9 * severity
                else:
                    effective_pointing += cfg.max_pointing_error_deg * (1.0 + severity)
            for event in degradations:
                fraction = _degradation_fraction(event, t)
                if fraction <= 0.0:
                    continue
                degradation_active = True
                rate_factor *= 1.0 - (0.8 if _event_name(event, "degradation") == "sensitivity_decay" else 0.5) * fraction
            if interval_start is not None:
                interval_duration = t - interval_start
                instrument_mode = str(mode_values[idx])
                if previous_mode is not None and instrument_mode != previous_mode:
                    mode_ready_at = interval_start + mode_transition_s
                previous_mode = instrument_mode
                if not effective_requested or instrument_mode not in cfg.allowed_modes:
                    request_since = None
                    observation_time = 0.0
                elif request_since is None:
                    request_since = interval_start
                ready_at = max(interval_start, mode_ready_at)
                if request_since is not None:
                    ready_at = max(ready_at, request_since + warmup_s)
                active_time = max(0.0, min(t - ready_at, observation_limit_s - observation_time))
                timing_block = request_since is not None and active_time <= 0.0
                run_duration = active_time if request_since is not None and not timing_block else interval_duration
                step = PayloadInstrumentStepInput(
                    dt_s=run_duration,
                    mode=instrument_mode,
                    requested=effective_requested and not timing_block,
                    pointing_error_deg=effective_pointing,
                    data_rate_bps_override=cfg.data_rate_bps * max(0.0, rate_factor),
                )
                idle_time = interval_duration - run_duration
                if idle_time > 1e-12:
                    state, _ = step_payload_instrument(state, cfg, replace(step, dt_s=idle_time, requested=False))
                state, result = step_payload_instrument(state, cfg, step)
                enabled = result.enabled
                observation_time += run_duration if enabled else 0.0
                duty = run_duration / interval_duration if enabled else 0.0
                power_w = cfg.standby_power_w + (result.power_w - cfg.standby_power_w) * duty
                heat_w = power_w * cfg.heat_fraction
                generated_bps = result.generated_bits / interval_duration
                generated_bits = result.generated_bits
                block_reasons = (("observation_time_limit",) if observation_time >= observation_limit_s
                                 else ("instrument_preparing",)) if timing_block else result.block_reasons
            else:
                enabled = False
                power_w = cfg.standby_power_w
                heat_w = cfg.standby_power_w * cfg.heat_fraction
                generated_bps = 0.0
                generated_bits = 0.0
                block_reasons = ("initial_state",)
            mode = str(_mapping(spec.get("target")).get("mode") or "nominal")
            row = _row_base(spec, self.target_name, i, t, mode)
            row.update({
                "payload.instrument.enabled": bool(enabled),
                "payload.instrument.name": cfg.name,
                "payload.instrument.power_w": float(power_w),
                "payload.instrument.heat_w": float(heat_w),
                "payload.instrument.generated_bps": float(generated_bps),
                "payload.instrument.generated_bits": float(generated_bits),
                "payload.instrument.cumulative_data_bits": float(state.cumulative_data_bits),
                "payload.instrument.effective_rate_factor": rate_factor,
                "payload.instrument.block_reasons": ";".join(block_reasons),
                "label.payload_state": "enabled" if enabled else "blocked",
                "label.fault_active": fault_active,
                "label.degradation_active": degradation_active,
                "label.health_state": "fault" if fault_active else ("degraded" if degradation_active or not enabled else "nominal"),
            })
            yield row


class PayloadSensorAdapter(_BaseComponentAdapter):
    capability_id = "component.payload_sensor.v1"
    target_name = "payload_sensor"
    modifiers_applied_by_adapter = True
    supported_modes = ("nominal", "fault", "degradation")
    fault_effects = ("pixel_dropout", "blur", "radiation_hit")
    degradation_effects = ("responsivity_decay", "noise_growth")

    def _validate_parameters(self, params):
        from components.payload_sensor.acquisition import sensor_acquisition

        try:
            sensor_acquisition(params)
        except ValueError as error:
            return (ValidationIssue("error", "$.parameters", str(error), "payload_sensor"),)
        return ()

    def run(self, spec: Mapping[str, Any], capability: Mapping[str, Any] | None = None) -> SimulationResult:
        duration_s, sample_s, n_steps, times = _time_grid(spec)
        rows = list(self.iter_samples(spec, n_steps, times))
        qoi = {"payload.sensor.final_cumulative_generated_bits": rows[-1]["payload.sensor.cumulative_generated_bits"], "payload.sensor.min_quality_score": min(float(r["payload.sensor.quality_score"]) for r in rows)}
        return self._result(spec, rows, qoi)

    def iter_samples(self, spec, n_steps, times):
        from components.payload_sensor.builder import build_nominal_payload_sensor_config, compute_payload_sensor
        from components.payload_sensor.acquisition import ExposureClock, sensor_acquisition

        params = _mapping(spec.get("parameters"))
        sample_s = _float(_mapping(spec.get("simulation")).get("sample_s"), 10.0)
        base_cfg = build_nominal_payload_sensor_config(nominal_data_rate_bps=_float(params.get("nominal_data_rate_bps"), 250_000.0), max_pointing_error_deg=_float(params.get("max_pointing_error_deg"), 0.25), min_quality_score=_float(params.get("min_quality_score"), 0.5))
        sensor = sensor_acquisition(params)
        exposures = ExposureClock(sensor) if sensor and sensor.frame_rate_hz is not None else None
        cumulative_frames = 0
        if exposures is not None:
            base_cfg = replace(base_cfg, nominal_data_rate_bps=sensor.frame_rate_hz * sensor.bits_per_frame)
        pointing = _numeric_profile(params, "pointing_error_profile_deg", "pointing_error_deg", 0.05, n_steps)
        cloud = _numeric_profile(params, "cloud_fraction_profile", "cloud_fraction", 0.0, n_steps)
        faults = sampled_fault_view(spec, _normalized_events(spec, "faults", "fault_type"))
        degradations = _normalized_events(spec, "degradations", "degradation_type")
        cumulative = 0.0
        for i, t in enumerate(times):
            idx = min(max(i - 1, 0), n_steps - 1)
            off_axis = sensor.off_axis_deg(pointing[idx]) if sensor else pointing[idx]
            effective_pointing = off_axis
            effective_cloud = cloud[idx]
            rate_factor = 1.0
            fault_active = False
            degradation_active = False
            for event in faults:
                if not _event_active(event, t, include_end=False):
                    continue
                fault_active = True
                effect = _event_name(event, "fault")
                severity = _event_severity(event)
                if effect == "pixel_dropout":
                    rate_factor *= 1.0 - 0.9 * severity
                elif effect == "blur":
                    effective_pointing += base_cfg.max_pointing_error_deg * severity
                else:
                    effective_cloud = min(1.0, effective_cloud + severity)
            for event in degradations:
                fraction = _degradation_fraction(event, t)
                if fraction <= 0.0:
                    continue
                degradation_active = True
                if _event_name(event, "degradation") == "responsivity_decay":
                    rate_factor *= 1.0 - 0.8 * fraction
                else:
                    effective_pointing += base_cfg.max_pointing_error_deg * fraction
            cfg = replace(base_cfg, nominal_data_rate_bps=base_cfg.nominal_data_rate_bps * max(0.0, rate_factor))
            result = compute_payload_sensor(sample_s, effective_pointing, effective_cloud, cfg)
            in_view = sensor.in_view(pointing[idx]) if sensor else off_axis <= 180.
            valid = in_view and result.valid_observation
            generated_bits = float(result.generated_bits) if valid else 0.0
            if exposures is not None:
                new_frames = exposures.advance(sample_s if valid and i else 0.)
                cumulative_frames += new_frames
                generated_bits = new_frames * sensor.bits_per_frame * max(0.0, rate_factor)
            if i > 0:
                cumulative += generated_bits
            mode = str(_mapping(spec.get("target")).get("mode") or "nominal")
            row = _row_base(spec, self.target_name, i, t, mode)
            row.update({
                "payload.sensor.pointing_error_deg": effective_pointing,
                "payload.sensor.off_axis_deg": off_axis,
                "payload.sensor.cumulative_frames": cumulative_frames,
                "payload.sensor.cloud_fraction": effective_cloud,
                "payload.sensor.target_in_fov": bool(in_view),
                "payload.sensor.valid_observation": bool(valid),
                "payload.sensor.generated_bits": generated_bits,
                "payload.sensor.quality_score": float(result.quality_score),
                "payload.sensor.effective_data_rate_bps": float(cfg.nominal_data_rate_bps),
                "payload.sensor.cumulative_generated_bits": cumulative,
                "label.payload_sensor_state": "valid" if valid else "invalid",
                "label.fault_active": fault_active,
                "label.degradation_active": degradation_active,
                "label.health_state": "fault" if fault_active else ("degraded" if degradation_active or not valid else "nominal"),
            })
            yield row


class CmgAdapter(_BaseComponentAdapter):
    capability_id = "component.cmg.v1"
    target_name = "cmg"
    supported_modes = ("nominal", "fault", "degradation")
    fault_effects = ("gimbal_stuck", "wheel_drive_fault", "rate_limit_fault")
    degradation_effects = ("gimbal_friction_growth", "momentum_loss")
    modifiers_applied_by_adapter = True

    def run(self, spec: Mapping[str, Any], capability: Mapping[str, Any] | None = None) -> SimulationResult:
        _, _, n_steps, times = _time_grid(spec)
        rows = list(self.iter_samples(spec, n_steps, times))
        qoi = {
            "adcs.cmg.final_wheel_speed_rad_s": rows[-1]["adcs.cmg.wheel_speed_rad_s"],
            "adcs.cmg.final_gimbal_angle_rad": rows[-1]["adcs.cmg.gimbal_angle_rad"],
            "adcs.cmg.max_abs_momentum_nms": max(abs(float(row["adcs.cmg.wheel_momentum_nms"])) for row in rows),
        }
        return self._result(spec, rows, qoi)

    def iter_samples(self, spec, n_steps, times):
        from components.cmg.builder import SingleGimbalCmgState, propagate_single_cmg_state
        from components.cmg.schemas import SingleGimbalCmgConfig

        params = _mapping(spec.get("parameters"))
        from components.cmg.builder import effective_gimbal_acceleration
        accel_limit = effective_gimbal_acceleration(
            params.get("gimbal_accel_limit_rad_s2"), params.get("gimbal_drive_torque_limit_nm"),
            float(params.get("gimbal_inertia_kg_m2", 0.01)),
        )
        config = SingleGimbalCmgConfig(
            wheel_inertia_kg_m2=_float(params.get("wheel_inertia_kg_m2"), 1.0),
            wheel_speed_rad_s=_float(params.get("initial_wheel_speed_rad_s"), 10.0),
            gimbal_angle_rad=_float(params.get("initial_gimbal_angle_rad"), 0.0),
            gimbal_rate_limit_rad_s=_float(params.get("gimbal_rate_limit_rad_s"), 1.0),
            wheel_speed_limit_rad_s=_float(params.get("wheel_speed_limit_rad_s"), 100.0),
            gimbal_travel_limit_rad=params.get("gimbal_travel_limit_rad"),
            gimbal_accel_limit_rad_s2=accel_limit,
        )
        state = SingleGimbalCmgState(config.wheel_speed_rad_s, config.gimbal_angle_rad)
        state = propagate_single_cmg_state(state, config, 0., 0., 0.)
        rates = _numeric_profile(params, "gimbal_rate_profile_rad_s", "gimbal_rate_cmd_rad_s", 0.1, n_steps)
        torques = _numeric_profile(params, "wheel_torque_profile_nm", "wheel_torque_nm", 0.01, n_steps)
        faults = sampled_fault_view(spec, _normalized_events(spec, "faults", "fault_type"))
        degradations = _normalized_events(spec, "degradations", "degradation_type")
        mode = str(_mapping(spec.get("target")).get("mode") or "nominal")
        effective_rate, effective_torque = 0.0, 0.0
        previous_time = None
        for index, time_s in enumerate(times):
            if previous_time is not None:
                state = propagate_single_cmg_state(state, config, effective_rate, effective_torque, time_s - previous_time)
            previous_time = time_s
            profile_index = min(index, n_steps - 1)
            effective_rate = rates[profile_index]
            effective_torque = torques[profile_index]
            momentum_factor = 1.0
            fault_active = False
            degradation_active = False
            for event in faults:
                if not _event_active(event, time_s, include_end=False):
                    continue
                fault_active = True
                name = _event_name(event, "fault")
                severity = _event_severity(event)
                if name == "gimbal_stuck":
                    effective_rate = 0.0
                    state = replace(state, gimbal_rate_rad_s=0.0)
                elif name == "wheel_drive_fault":
                    effective_torque = 0.0
                else:
                    effective_rate *= max(0.0, 1.0 - severity)
            for event in degradations:
                fraction = _degradation_fraction(event, time_s)
                if fraction <= 0.0:
                    continue
                degradation_active = True
                if _event_name(event, "degradation") == "gimbal_friction_growth":
                    effective_rate *= max(0.0, 1.0 - fraction)
                else:
                    effective_torque *= max(0.0, 1.0 - fraction)
                    momentum_factor *= max(0.0, 1.0 - fraction)
            momentum = config.wheel_inertia_kg_m2 * state.wheel_speed_rad_s * momentum_factor
            row = _row_base(spec, self.target_name, index, time_s, mode)
            row.update({
                "adcs.cmg.wheel_speed_rad_s": float(state.wheel_speed_rad_s),
                "adcs.cmg.gimbal_angle_rad": float(state.gimbal_angle_rad),
                "adcs.cmg.gimbal_rate_rad_s": state.gimbal_rate_rad_s,
                "adcs.cmg.wheel_momentum_nms": float(momentum),
                "adcs.cmg.commanded_gimbal_rate_rad_s": effective_rate,
                "adcs.cmg.commanded_wheel_torque_nm": effective_torque,
                "label.fault_active": fault_active,
                "label.degradation_active": degradation_active,
                "label.health_state": "fault" if fault_active else ("degraded" if degradation_active else "nominal"),
            })
            yield row


class FuelTankAdapter(_BaseComponentAdapter):
    capability_id = "component.fuel_tank.v1"
    target_name = "fuel_tank"
    supported_modes = ("nominal", "fault", "degradation")
    fault_effects = ("leak", "outlet_blockage", "pressure_sensor_fault")
    degradation_effects = ("pressure_decay", "outlet_aging")
    modifiers_applied_by_adapter = True

    def validate(self, spec: Mapping[str, Any], capability: Mapping[str, Any] | None = None) -> Sequence[ValidationIssue]:
        backend = _mapping(spec.get("parameters")).get("physics_backend", "project_reference")
        if backend == "basilisk_native":
            from .component_fuel_tank_native import validate_native_fuel_tank

            return validate_native_fuel_tank(spec)
        if backend != "project_reference":
            return (ValidationIssue("error", "$.parameters.physics_backend", "unknown fuel-tank backend", "enum"),)
        from components.fuel_tank.model import validate_residual_mass

        issues = list(super().validate(spec, capability))
        params = _mapping(spec.get("parameters"))
        try:
            validate_residual_mass(params.get("unusable_residual_kg", 0.), _float(params.get("capacity_kg"), 3.))
        except ValueError as exc:
            issues.append(ValidationIssue("error", "$.parameters.unusable_residual_kg", str(exc), "range"))
        return tuple(issues)

    def run(self, spec: Mapping[str, Any], capability: Mapping[str, Any] | None = None) -> SimulationResult:
        params = _mapping(spec.get("parameters"))
        backend = params.get("physics_backend", "project_reference")
        if backend == "basilisk_native":
            from .component_fuel_tank_native import run_native_fuel_tank

            return run_native_fuel_tank(spec)
        if backend != "project_reference":
            raise ValueError("unknown fuel-tank backend")

        duration_s, sample_s, n_steps, times = _time_grid(spec)
        rows = list(self.iter_samples(spec, n_steps, times))
        qoi = {
            "propulsion.fuel_tank.initial_mass_kg": rows[0]["propulsion.fuel_tank.propellant_mass_kg"],
            "propulsion.fuel_tank.final_mass_kg": rows[-1]["propulsion.fuel_tank.propellant_mass_kg"],
            "propulsion.fuel_tank.final_pressure_pa": rows[-1]["propulsion.fuel_tank.pressure_pa"],
            "propulsion.fuel_tank.consumed_mass_kg": rows[0]["propulsion.fuel_tank.propellant_mass_kg"] - rows[-1]["propulsion.fuel_tank.propellant_mass_kg"],
        }
        return self._result(spec, rows, qoi)

    def iter_samples(self, spec, n_steps, times):
        params = _mapping(spec.get("parameters"))
        from components.fuel_tank.model import initialize_fuel_tank, step_fuel_tank, validate_residual_mass
        from components.fuel_tank.schemas import FuelTankConfig

        capacity = _float(params.get("capacity_kg"), 3.0)
        residual_kg = validate_residual_mass(params.get("unusable_residual_kg", 0.), capacity)
        config = FuelTankConfig(
            capacity_kg=capacity,
            initial_mass_kg=_float(params.get("initial_mass_kg"), 2.0),
            full_pressure_pa=_float(params.get("full_pressure_pa"), 2.5e6),
            dry_pressure_pa=_float(params.get("dry_pressure_pa"), 1.5e5),
            leak_rate_kg_s=_float(params.get("leak_rate_kg_s"), 0.0),
            unusable_residual_kg=residual_kg,
        )
        flow = _numeric_profile(params, "mass_flow_profile_kg_s", "mass_flow_kg_s", 0.001, n_steps)
        faults = sampled_fault_view(spec, _normalized_events(spec, "faults", "fault_type"))
        degradations = _normalized_events(spec, "degradations", "degradation_type")
        mode = str(_mapping(spec.get("target")).get("mode") or "nominal")
        state = initialize_fuel_tank(config)

        def effective_inputs(time_s, requested):
            effective_flow = requested
            leak_rate = config.leak_rate_kg_s
            pressure_factor = 1.0
            fault_active = False
            degradation_active = False
            for event in faults:
                if not _event_active(event, time_s, include_end=False):
                    continue
                fault_active = True
                name = _event_name(event, "fault")
                severity = _event_severity(event)
                options = _event_params(event)
                if name == "leak":
                    leak_rate += max(0.0, _float(options.get("leak_rate_kg_s"), max(0.001, requested) * (1.0 + 4.0 * severity)))
                elif name == "outlet_blockage":
                    effective_flow *= min(1.0, max(0.0, _float(options.get("remaining_flow_ratio"), 1.0 - severity)))
                else:
                    pressure_factor *= max(0.0, _float(options.get("reading_ratio"), 1.0 - severity))
            for event in degradations:
                fraction = _degradation_fraction(event, time_s)
                if fraction <= 0.0:
                    continue
                degradation_active = True
                if _event_name(event, "degradation") == "pressure_decay":
                    pressure_factor *= max(0.05, 1.0 - fraction)
                else:
                    effective_flow *= max(0.05, 1.0 - fraction)
            return effective_flow, leak_rate, pressure_factor, fault_active, degradation_active

        previous_time = None
        for index, time_s in enumerate(times):
            requested = flow[min(max(index - 1, 0), n_steps - 1)]
            if previous_time is not None:
                previous = previous_time
                boundaries = _event_boundaries(faults)
                for stop in (*[t for t in boundaries if previous_time < t < time_s], time_s):
                    outlet, leak, _, _, _ = effective_inputs(previous, requested)
                    state = step_fuel_tank(state, replace(config, leak_rate_kg_s=leak), outlet, stop - previous)
                    previous = stop
            previous_time = time_s
            effective_flow, leak_rate, pressure_factor, fault_active, degradation_active = effective_inputs(time_s, requested)
            measured_pressure = state.pressure_pa * pressure_factor
            row = _row_base(spec, self.target_name, index, float(time_s), mode)
            row.update({
                "propulsion.fuel_tank.propellant_mass_kg": float(state.propellant_mass_kg),
                "propulsion.fuel_tank.usable_mass_kg": max(0., state.propellant_mass_kg - residual_kg),
                "propulsion.fuel_tank.pressure_pa": float(measured_pressure),
                "propulsion.fuel_tank.true_pressure_pa": float(state.pressure_pa),
                "propulsion.fuel_tank.leak_rate_kg_s": leak_rate,
                "propulsion.fuel_tank.commanded_mass_flow_kg_s": effective_flow,
                "label.fault_active": fault_active,
                "label.degradation_active": degradation_active,
                "label.health_state": "fault" if fault_active else ("degraded" if degradation_active else "nominal"),
            })
            yield row


class ImuAdapter(_BaseComponentAdapter):
    capability_id = "component.imu.v1"
    target_name = "imu"
    supported_modes = ("nominal", "fault", "degradation")
    fault_effects = ("bias_step", "axis_dropout", "noise_burst")
    degradation_effects = ("bias_drift", "noise_density_growth")
    modifiers_applied_by_adapter = True

    def run(self, spec: Mapping[str, Any], capability: Mapping[str, Any] | None = None) -> SimulationResult:
        params = _mapping(spec.get("parameters"))
        duration_s, sample_s, n_steps, times = _time_grid(spec)
        gyro, accel, config = self._sensor_settings(params)
        faults = _normalized_events(spec, "faults", "fault_type")
        degradations = _normalized_events(spec, "degradations", "degradation_type")
        mode = str(_mapping(spec.get("target")).get("mode") or "nominal")
        backend = str(params.get("physics_backend") or "project_reference")
        if backend not in {"project_reference", "basilisk_native"}:
            raise ValueError("IMU_PHYSICS_BACKEND_UNSUPPORTED")
        if backend == "basilisk_native":
            if mode != "nominal" or faults or degradations:
                raise ValueError("NATIVE_IMU_ONLY_SUPPORTS_NOMINAL_NO_MODIFIERS")
            from sat_sim.bsk_engine.imu_measurement_timing import ImuMeasurementSchedule
            from sat_sim.bsk_engine.native_sensor_component import run_native_imu_probe

            period, delay = self._measurement_timing(params)
            schedule = ImuMeasurementSchedule(period, delay) if period is not None or delay else None
            if not 0.001 <= sample_s <= 1.0:
                raise ValueError("NATIVE_IMU_SAMPLE_INVALID")
            if sample_s > duration_s:
                raise ValueError("NATIVE_IMU_GRID_INVALID")
            native = run_native_imu_probe(
                duration_s=duration_s,
                sample_s=min(sample_s, period) if period is not None else sample_s,
                truth_omega_bn_b_rad_s=gyro,
                truth_specific_force_b_m_s2=accel,
                gyro_bias_rad_s=config.gyro_bias_rad_s,
                accel_bias_m_s2=config.accel_bias_m_s2,
                calibration=params,
                gyro_scale=config.gyro_scale,
                accel_scale=config.accel_scale,
            )
            native_rows = []
            record_times = (t for t in times[1:] if t <= duration_s + 1e-10) if schedule else native.times_s
            native_ns = tuple(round(t * 1e9) for t in native.times_s)
            source_index = 0
            measurement_index = None
            for index, time_s in enumerate(record_times):
                if schedule:
                    now = round(time_s * 1e9)
                    while source_index < len(native_ns) and native_ns[source_index] <= now:
                        schedule.acquire(native_ns[source_index], lambda: source_index)
                        source_index += 1
                    delivered = schedule.deliver(now)
                    if delivered is not None:
                        _, measurement_index = delivered
                else:
                    measurement_index = index
                valid = measurement_index is not None
                row = _row_base(spec, self.target_name, index, time_s, mode)
                gyro_values = native.angular_velocity_platform_rad_s[measurement_index] if valid else (None,) * 3
                accel_values = native.acceleration_platform_m_s2[measurement_index] if valid else (None,) * 3
                for axis_index, axis in enumerate("xyz"):
                    row[f"adcs.imu.gyro_{axis}_rad_s"] = gyro_values[axis_index]
                    row[f"adcs.imu.accel_{axis}_m_s2"] = accel_values[axis_index]
                measured_s = native.times_s[measurement_index] if valid else None
                row["adcs.imu.effective_gyro_bias_x_rad_s"] = native.effective_gyro_bias_x_rad_s[measurement_index] if valid else None
                row["adcs.imu.measurement_valid"] = valid
                row["adcs.imu.measurement_time_s"] = measured_s
                row["adcs.imu.measurement_age_s"] = max(0., time_s - measured_s) if valid else None
                row["label.fault_active"] = False
                row["label.degradation_active"] = False
                row["label.health_state"] = "nominal" if valid else "waiting_measurement"
                native_rows.append(row)
            last = native_rows[-1]
            delivered = last["adcs.imu.measurement_valid"]
            gyro_error = math.dist((last[f"adcs.imu.gyro_{axis}_rad_s"] for axis in "xyz"), gyro) if delivered else None
            accel_error = math.dist((last[f"adcs.imu.accel_{axis}_m_s2"] for axis in "xyz"), accel) if delivered else None
            qoi = {"adcs.imu.gyro_error_norm_rad_s": gyro_error, "adcs.imu.accel_error_norm_m_s2": accel_error}
            summary = self._summary(spec, native_rows, qoi)
            summary["physics_backend"] = "basilisk_native"
            labels = {"run_labels": [{
                "task_id": summary["task_id"],
                "mode": "nominal",
                "capability_id": self.capability_id,
                "physics_backend": "basilisk_native",
            }]}
            return SimulationResult(
                summary=summary,
                trace_rows=tuple(native_rows),
                labels=labels,
                metadata={
                    "capability_id": self.capability_id,
                    "physics_backend": "basilisk_native",
                    "basilisk_official_native": ["Basilisk.simulation.imuSensor.ImuSensor"],
                    "native_provenance": native.model_source,
                    "native_input_source": native.input_source,
                    "native_claim_scope": native.claim_scope,
                    "limits": ["nominal only", "no faults/degradation", "no sensor lever arm", "no stochastic characterization", "prescribed spacecraft truth fixture"],
                },
            )
        rows = list(self.iter_samples(spec, n_steps, times))
        delivered = rows[-1]["adcs.imu.measurement_valid"]
        gyro_error = math.sqrt(sum((float(rows[-1][f"adcs.imu.gyro_{axis}_rad_s"]) - gyro[i]) ** 2 for i, axis in enumerate("xyz"))) if delivered else None
        accel_error = math.sqrt(sum((float(rows[-1][f"adcs.imu.accel_{axis}_m_s2"]) - accel[i]) ** 2 for i, axis in enumerate("xyz"))) if delivered else None
        return self._result(spec, rows, {"adcs.imu.gyro_error_norm_rad_s": gyro_error, "adcs.imu.accel_error_norm_m_s2": accel_error})

    @staticmethod
    def _measurement_timing(params):
        period = params.get("measurement_period_s")
        delay = params.get("measurement_delay_s", 0.0)
        if (period is not None and (type(period) not in (float, int) or not math.isfinite(period) or period < .001)
                or type(delay) not in (float, int) or not math.isfinite(delay) or delay < 0):
            raise ValueError("IMU 测量周期须至少为 0.001 s，输出延迟须为有限非负数值")
        return period, delay

    @staticmethod
    def _sensor_settings(params):
        from components.imu.schemas import ImuConfig
        gyro = _vec3(params.get("true_gyro_rad_s"), (0.1, 0.2, 0.3))
        accel = _vec3(params.get("true_accel_m_s2"), (0.0, 0.0, 0.0))
        config = ImuConfig(
            gyro_scale=_vec3(params.get("gyro_scale"), (1.0, 1.0, 1.0)),
            accel_scale=_vec3(params.get("accel_scale"), (1.0, 1.0, 1.0)),
            gyro_bias_rad_s=_vec3(params.get("gyro_bias_rad_s"), (0.0, 0.0, 0.0)),
            accel_bias_m_s2=_vec3(params.get("accel_bias_m_s2"), (0.0, 0.0, 0.0)),
        )
        return gyro, accel, config

    def iter_samples(self, spec, n_steps, times):
        from itertools import count

        params = _mapping(spec.get("parameters"))
        period, delay = self._measurement_timing(params)
        if period is None and not delay:
            for row in self._iter_measurements(spec, times):
                row["adcs.imu.measurement_valid"] = True
                row["adcs.imu.measurement_time_s"] = row["time_s"]
                row["adcs.imu.measurement_age_s"] = 0.0
                yield row
            return
        if period is None:
            period = _mapping(spec.get("simulation")).get("sample_s", 10.0)
        measurements = self._iter_measurements(spec, (i * period for i in count()))
        next_measurement = next(measurements)
        delivered = None
        mode = str(_mapping(spec.get("target")).get("mode") or "nominal")
        for index, time_s in enumerate(times):
            while next_measurement["time_s"] + delay <= time_s + 1e-10:
                delivered = next_measurement
                next_measurement = next(measurements)
            if delivered is None:
                row = _row_base(spec, self.target_name, index, time_s, mode)
                row.update({"adcs.imu.measurement_valid": False, "label.health_state": "waiting_measurement"})
            else:
                row = dict(delivered, time_s=time_s, sample_index=index)
                row["adcs.imu.measurement_valid"] = True
                row["adcs.imu.measurement_time_s"] = delivered["time_s"]
                row["adcs.imu.measurement_age_s"] = max(0.0, time_s - delivered["time_s"])
            yield row

    def _iter_measurements(self, spec, times):
        from components.imu.builder import ImuBiasState, measure_imu
        params = _mapping(spec.get("parameters"))
        gyro, accel, config = self._sensor_settings(params)
        faults = sampled_fault_view(spec, _normalized_events(spec, "faults", "fault_type"))
        degradations = _normalized_events(spec, "degradations", "degradation_type")
        mode = str(_mapping(spec.get("target")).get("mode") or "nominal")
        import random
        white_noise = [random.Random(0), random.Random(1)]
        fault_noise = random.Random(0xB97F4A7C)
        bias_walk = [random.Random(0x9E3779B9), random.Random(0x85EBCA6B)]
        drift = [[0.0] * 3 for _ in range(2)]
        previous_time = 0.0
        for index, time_s in enumerate(times):
            bias = list(config.gyro_bias_rad_s)
            dropped = set()
            burst = [0.0] * 3
            fault_active = False
            degradation_active = False
            for event in faults:
                if not _event_active(event, time_s, include_end=False):
                    continue
                fault_active = True
                name = _event_name(event, "fault")
                severity = _event_severity(event)
                options = _event_params(event)
                axis = _sensor_fault_axis(options)
                if name == "bias_step":
                    bias[axis] += _float(options.get("bias_rad_s"), 0.2 * severity)
                elif name == "axis_dropout":
                    dropped.add(axis)
                else:
                    burst[axis] += fault_noise.gauss(0.0, max(0.0, _float(options.get("noise_std_rad_s"), 0.5 * severity)))
            for event in degradations:
                fraction = _degradation_fraction(event, time_s)
                if fraction <= 0.0:
                    continue
                degradation_active = True
                bias[0] += (0.1 if _event_name(event, "degradation") == "bias_drift" else 0.2) * fraction
            effective_config = replace(config, gyro_bias_rad_s=tuple(bias))
            measurement = measure_imu(gyro, accel, effective_config, ImuBiasState())
            row = _row_base(spec, self.target_name, index, time_s, mode)
            dt = float(time_s) - previous_time
            previous_time = float(time_s)
            for channel, (sensor, unit, vector) in enumerate((
                ("gyro", "rad_s", measurement.gyro_rad_s),
                ("accel", "m_s2", measurement.accel_m_s2),
            )):
                prefix = f"imu_{sensor}_"
                walk = params.get(prefix + f"bias_random_walk_std_{unit}_sqrt_s", 0)
                noise = params.get(prefix + "white_noise_std_" + unit, 0)
                lsb = params.get(prefix + "quantization_lsb_" + unit, 0)
                limit = params.get(prefix + "max_" + unit, 0)
                for n, (axis, value) in enumerate(zip("xyz", vector)):
                    if walk and dt:
                        drift[channel][n] += bias_walk[channel].gauss(0, walk * math.sqrt(dt))
                    value += drift[channel][n]
                    if noise:
                        value += white_noise[channel].gauss(0, noise)
                    if channel == 0:
                        value = 0.0 if n in dropped else value + burst[n]
                    if lsb:
                        value = math.trunc(value / lsb) * lsb  # ImuSensor discretizes toward zero.
                    if limit:
                        value = max(-limit, min(limit, value))
                    row[f"adcs.imu.{sensor}_{axis}_{unit}"] = float(value)
            row["adcs.imu.effective_gyro_bias_x_rad_s"] = 0.0 if 0 in dropped else bias[0] + drift[0][0]
            row["label.fault_active"] = fault_active
            row["label.degradation_active"] = degradation_active
            row["label.health_state"] = "fault" if fault_active else ("degraded" if degradation_active else "nominal")
            yield row


class MagnetometerAdapter(_BaseComponentAdapter):
    capability_id = "component.magnetometer.v1"
    target_name = "magnetometer"
    supported_modes = ("nominal", "fault", "degradation")
    fault_effects = ("axis_bias", "axis_dropout", "saturation")
    degradation_effects = ("bias_drift", "scale_factor_drift")
    modifiers_applied_by_adapter = True

    def run(self, spec: Mapping[str, Any], capability: Mapping[str, Any] | None = None) -> SimulationResult:
        params = _mapping(spec.get("parameters"))
        duration_s, sample_s, n_steps, times = _time_grid(spec)
        field, config = self._sensor_settings(params)
        faults = _normalized_events(spec, "faults", "fault_type")
        degradations = _normalized_events(spec, "degradations", "degradation_type")
        mode = str(_mapping(spec.get("target")).get("mode") or "nominal")
        backend = str(params.get("physics_backend") or "project_reference")
        if backend not in {"project_reference", "basilisk_native"}:
            raise ValueError("MAGNETOMETER_PHYSICS_BACKEND_UNSUPPORTED")
        if backend == "basilisk_native":
            if mode != "nominal" or faults or degradations:
                raise ValueError("NATIVE_MAGNETOMETER_ONLY_SUPPORTS_NOMINAL_NO_MODIFIERS")
            if max(config.axis_scale) - min(config.axis_scale) > 1.0e-12:
                raise ValueError("NATIVE_MAGNETOMETER_REQUIRES_UNIFORM_AXIS_SCALE")
            from components.magnetometer.readout import condition_magnetic_field
            from sat_sim.bsk_engine.native_sensor_component import run_native_magnetometer_probe
            native = run_native_magnetometer_probe(
                duration_s=duration_s,
                sample_s=sample_s,
                truth_magnetic_field_n_t=field,
                bias_tesla=config.bias_t,
                scale_factor=float(config.axis_scale[0]),
            )
            range_t, resolution_t, noise_std_t, generator = self._readout_settings(params)
            native_rows = []
            for index, time_s in enumerate(native.times_s):
                measured = condition_magnetic_field(
                    native.magnetic_field_sensor_t[index], limit_t=range_t,
                    resolution_t=resolution_t, noise_std_t=noise_std_t, generator=generator,
                )
                row = _row_base(spec, self.target_name, index, time_s, mode)
                for axis, value in zip("xyz", measured):
                    row[f"adcs.magnetometer.field_{axis}_t"] = float(value)
                row["adcs.magnetometer.field_norm_t"] = math.sqrt(sum(float(value) ** 2 for value in measured))
                row["adcs.magnetometer.effective_bias_x_t"] = float(config.bias_t[0])
                row["label.fault_active"] = False
                row["label.degradation_active"] = False
                row["label.health_state"] = "nominal"
                native_rows.append(row)
            error = math.sqrt(sum((float(native_rows[-1][f"adcs.magnetometer.field_{axis}_t"]) - field[index]) ** 2 for index, axis in enumerate("xyz")))
            qoi = {"adcs.magnetometer.field_norm_t": native_rows[-1]["adcs.magnetometer.field_norm_t"], "adcs.magnetometer.error_norm_t": error}
            summary = self._summary(spec, native_rows, qoi)
            summary["physics_backend"] = "basilisk_native"
            return SimulationResult(
                summary=summary,
                trace_rows=tuple(native_rows),
                labels={"run_labels": [{"task_id": summary["task_id"], "mode": "nominal", "capability_id": self.capability_id, "physics_backend": "basilisk_native"}]},
                metadata={
                    "capability_id": self.capability_id,
                    "physics_backend": "basilisk_native",
                    "basilisk_official_native": ["Basilisk.simulation.magnetometer.Magnetometer"],
                    "native_provenance": native.model_source,
                    "native_input_source": native.input_source,
                    "native_claim_scope": native.claim_scope,
                    "readout_model": "components.magnetometer.readout.condition_magnetic_field",
                    "limits": ["nominal only", "no faults/degradation", "uniform three-axis scale only", "prescribed uniform magnetic field fixture", "identity mounting and attitude"],
                },
            )
        rows = list(self.iter_samples(spec, n_steps, times))
        error = math.sqrt(sum((float(rows[-1][f"adcs.magnetometer.field_{axis}_t"]) - field[i]) ** 2 for i, axis in enumerate("xyz")))
        return self._result(spec, rows, {"adcs.magnetometer.field_norm_t": rows[-1]["adcs.magnetometer.field_norm_t"], "adcs.magnetometer.error_norm_t": error})

    @staticmethod
    def _sensor_settings(params):
        from components.magnetometer.schemas import MagnetometerConfig
        field = _vec3(params.get("magnetic_field_t"), (2.0e-5, 0.0, 4.0e-5))
        config = MagnetometerConfig(
            axis_scale=_vec3(params.get("axis_scale"), (1.0, 1.0, 1.0)),
            bias_t=_vec3(params.get("bias_t"), (0.0, 0.0, 0.0)),
        )
        return field, config

    @staticmethod
    def _readout_settings(params):
        return (float(params.get("measurement_range_t", math.inf)),
                float(params.get("resolution_t", 0.0)), float(params.get("noise_std_t", 0.0)),
                Random(int(params.get("noise_seed", 0))))

    def iter_samples(self, spec, n_steps, times):
        from components.magnetometer.builder import measure_magnetic_field_sensor
        from components.magnetometer.readout import condition_magnetic_field
        params = _mapping(spec.get("parameters"))
        field, config = self._sensor_settings(params)
        range_t, resolution_t, noise_std_t, generator = self._readout_settings(params)
        faults = sampled_fault_view(spec, _normalized_events(spec, "faults", "fault_type"))
        degradations = _normalized_events(spec, "degradations", "degradation_type")
        mode = str(_mapping(spec.get("target")).get("mode") or "nominal")
        for index, time_s in enumerate(times):
            bias = list(config.bias_t)
            scale = list(config.axis_scale)
            fault_active = False
            degradation_active = False
            saturation = False
            dropped = set()
            for event in faults:
                if not _event_active(event, time_s, include_end=False):
                    continue
                fault_active = True
                name = _event_name(event, "fault")
                severity = _event_severity(event)
                options = _event_params(event)
                axis = _sensor_fault_axis(options)
                if name == "axis_bias":
                    bias[axis] += _float(options.get("bias_ut"), 50.0 * severity) * 1e-6
                elif name == "axis_dropout":
                    dropped.add(axis)
                else:
                    saturation = True
            for event in degradations:
                fraction = _degradation_fraction(event, time_s)
                if fraction <= 0.0:
                    continue
                degradation_active = True
                if _event_name(event, "degradation") == "bias_drift":
                    bias[0] += 2.0e-5 * fraction
                else:
                    scale[0] *= max(0.0, 1.0 - fraction)
            effective_config = replace(config, axis_scale=tuple(scale), bias_t=tuple(bias))
            limit = min(range_t, 1.0e-6) if saturation else range_t
            measured = condition_magnetic_field(
                measure_magnetic_field_sensor(field, effective_config),
                limit_t=limit, resolution_t=resolution_t, noise_std_t=noise_std_t, generator=generator,
            )
            row = _row_base(spec, self.target_name, index, time_s, mode)
            for axis in dropped:
                measured[axis] = 0.0
            for axis, value in zip("xyz", measured):
                row[f"adcs.magnetometer.field_{axis}_t"] = float(value)
            row["adcs.magnetometer.field_norm_t"] = math.sqrt(sum(float(value) ** 2 for value in measured))
            row["adcs.magnetometer.effective_bias_x_t"] = 0.0 if 0 in dropped else bias[0]
            row["label.fault_active"] = fault_active
            row["label.degradation_active"] = degradation_active
            row["label.health_state"] = "fault" if fault_active else ("degraded" if degradation_active else "nominal")
            yield row


class PduAdapter(_BaseComponentAdapter):
    capability_id = "component.pdu.v1"
    target_name = "pdu"
    supported_modes = ("nominal", "fault", "degradation")
    fault_effects = ("channel_trip", "over_current", "switch_stuck")
    degradation_effects = ("contact_resistance_growth", "voltage_regulation_drift")
    modifiers_applied_by_adapter = True

    def validate(self, spec: Mapping[str, Any], capability: Mapping[str, Any] | None = None) -> Sequence[ValidationIssue]:
        issues = list(super().validate(spec, capability))
        loads = _mapping(spec.get("parameters")).get("loads_w", {"adcs": 35., "payload": 55., "comm": 25.})
        for index, fault in enumerate(_normalized_events(spec, "faults", "fault_type")):
            options = _event_params(fault)
            branch = options.get("branch")
            if branch is not None and (not isinstance(branch, str) or branch not in _mapping(loads)):
                issues.append(ValidationIssue("error", f"$.faults[{index}].parameters.branch", "故障目标须为已配置支路", "enum"))
            if _event_name(fault, "fault") == "switch_stuck" and options.get("position", "off") not in ("off", "on"):
                issues.append(ValidationIssue("error", f"$.faults[{index}].parameters.position", "开关卡滞位置须为接通或断开", "enum"))
        return tuple(issues)

    def _validate_parameters(self, params):
        from components.pdu.recovery import recovery_policy
        try:
            recovery_policy(params)
        except ValueError as error:
            return (ValidationIssue("error", "$.parameters.pdu_restore_order", str(error), "recovery"),)
        from components.pdu.branch_limits import branch_limits

        try:
            branch_limits(params)
        except ValueError as error:
            return (ValidationIssue("error", "$.parameters.branch_power_limits_w", str(error), "range"),)
        return ()

    def run(self, spec: Mapping[str, Any], capability: Mapping[str, Any] | None = None) -> SimulationResult:
        _, _, n_steps, times = _time_grid(spec)
        rows = list(self.iter_samples(spec, n_steps, times))
        return self._result(spec, rows, {
            "eps.pdu.requested_power_w": rows[-1]["eps.pdu.requested_power_w"],
            "eps.pdu.delivered_power_w": rows[-1]["eps.pdu.delivered_power_w"],
            "eps.pdu.shed_count": rows[-1]["eps.pdu.shed_count"],
        })

    def iter_samples(self, spec, n_steps, times):
        from components.pdu.builder import apply_load_shedding
        from components.pdu.branch_limits import BRANCH_NAMES, admitted_power, branch_limits
        from components.pdu.recovery import BRANCHES, BranchRecovery, recovery_policy
        from components.pdu.schemas import PduConfig

        params = _mapping(spec.get("parameters"))
        policy = recovery_policy(params)
        recovery = BranchRecovery(policy) if policy is not None else None
        raw_loads = params.get("loads_w")
        loads = {str(key): _float(value, 0.0) for key, value in raw_loads.items()} if isinstance(raw_loads, Mapping) else {"adcs": 35.0, "payload": 55.0, "comm": 25.0}
        limits = branch_limits(params)
        shed_order_raw = params.get("shed_order")
        shed_order = tuple(str(value) for value in shed_order_raw) if isinstance(shed_order_raw, list) else ("payload", "comm", "adcs")
        config = PduConfig(bus_max_w=_float(params.get("bus_max_w"), 100.0), shed_order=shed_order)
        faults = sampled_fault_view(spec, _normalized_events(spec, "faults", "fault_type"))
        degradations = _normalized_events(spec, "degradations", "degradation_type")
        mode = str(_mapping(spec.get("target")).get("mode") or "nominal")
        for index, time_s in enumerate(times):
            effective_loads = dict(loads)
            disconnected = set()
            stuck_on = set()
            bus_factor = 1.0
            delivery_factor = 1.0
            fault_active = False
            degradation_active = False
            for event in faults:
                if not _event_active(event, time_s, include_end=False):
                    continue
                fault_active = True
                name = _event_name(event, "fault")
                severity = _event_severity(event)
                options = _event_params(event)
                branch = options.get("branch")
                if branch is not None and branch not in loads:
                    raise ValueError(f"未配置故障目标支路 {branch}")
                if name == "channel_trip":
                    disconnected.add(branch or "payload")
                elif name == "over_current":
                    extra = max(0.0, _float(options.get("extra_load_w"), config.bus_max_w * (0.5 + severity)))
                    key = branch or "fault_over_current"
                    effective_loads[key] = effective_loads.get(key, 0.) + extra
                elif branch is not None:
                    position = options.get("position", "off")
                    if position not in {"off", "on"}:
                        raise ValueError("开关卡滞位置须为接通或断开")
                    (disconnected if position == "off" else stuck_on).add(branch)
                else:
                    bus_factor *= max(0.1, 1.0 - 0.8 * severity)
            for event in degradations:
                fraction = _degradation_fraction(event, time_s)
                if fraction <= 0.0:
                    continue
                degradation_active = True
                if _event_name(event, "degradation") == "contact_resistance_growth":
                    delivery_factor *= max(0.1, 1.0 - 0.5 * fraction)
                else:
                    bus_factor *= max(0.1, 1.0 - 0.5 * fraction)
            effective_config = replace(config, bus_max_w=config.bus_max_w * bus_factor)
            admitted_loads = {name: admitted_power(power, limits.get(name)) for name, power in effective_loads.items()}
            connected_loads = {name: power for name, power in admitted_loads.items() if name not in disconnected}
            active_loads = connected_loads
            if recovery is not None:
                active_loads = {name: power for name, power in connected_loads.items() if name not in recovery.off or name in stuck_on}
            result = apply_load_shedding(active_loads, effective_config)
            delivered_power = result.demand_after_w
            if recovery is not None:
                tripped = [branch for branch in BRANCHES if branch in result.shed or
                           branch in disconnected]
                def can_restore(branch):
                    return (branch in connected_loads and branch not in tripped and
                            sum(power for name, power in connected_loads.items() if name != branch and
                                (name not in recovery.off or name in stuck_on) and name not in result.shed)
                            + connected_loads[branch] <= effective_config.bus_max_w + 1e-9)
                recovery.update(time_s, tripped, can_restore)
                delivered_power = sum(power for name, power in connected_loads.items()
                                      if (name not in recovery.off or name in stuck_on) and name not in result.shed)
            delivered = float(delivered_power) * delivery_factor
            row = _row_base(spec, self.target_name, index, time_s, mode)
            row.update({
                "eps.pdu.requested_power_w": sum(effective_loads.values()),
                "eps.pdu.delivered_power_w": delivered,
                "eps.pdu.branch_limited_power_w": sum(effective_loads.values()) - sum(admitted_loads.values()),
                "eps.pdu.effective_bus_max_w": float(effective_config.bus_max_w),
                "eps.pdu.shed_count": len(result.shed),
                "eps.pdu.overload_remaining": bool(result.overload_remaining),
                **{f"eps.pdu.{branch}_enabled": int(branch in connected_loads and branch not in result.shed and
                                                    (recovery is None or branch not in recovery.off or branch in stuck_on)) for branch in BRANCHES},
                "label.fault_active": fault_active,
                "label.degradation_active": degradation_active,
                "label.health_state": "fault" if fault_active else ("degraded" if degradation_active else "nominal"),
            })
            for branch in BRANCH_NAMES:
                requested = effective_loads.get(branch, 0.)
                admitted = admitted_loads.get(branch, 0.)
                available = (branch in connected_loads and branch not in result.shed and
                             (recovery is None or branch not in recovery.off or branch in stuck_on))
                row[f"eps.pdu.{branch}_requested_power_w"] = requested
                row[f"eps.pdu.{branch}_delivered_power_w"] = admitted * delivery_factor if available else 0.
                row[f"eps.pdu.{branch}_limited_power_w"] = requested - admitted
            yield row


class StarTrackerAdapter(_BaseComponentAdapter):
    capability_id = "component.star_tracker.v1"
    target_name = "star_tracker"
    supported_modes = ("nominal", "fault", "degradation")
    fault_effects = ("blinding", "dropout", "misalignment")
    degradation_effects = ("centroid_noise_growth", "boresight_drift")
    modifiers_applied_by_adapter = True

    def _validate_parameters(self, params):
        exposure = params.get("exposure_time_s")
        period = params.get("frame_period_s")
        if isinstance(exposure, (int, float)) and isinstance(period, (int, float)) and exposure > period:
            return (ValidationIssue("error", "$.parameters.exposure_time_s", "曝光时间不得超过曝光周期", "range"),)
        if params.get("sun_exclusion_angle_deg") is not None and params.get("sun_separation_deg") is None:
            return (ValidationIssue("error", "$.parameters.sun_separation_deg", "须填写太阳离轴角", "required"),)
        if params.get("physics_backend") != "basilisk_native":
            return ()
        _, config = self._sensor_settings(params)
        if any(abs(value) > 1e-12 for value in config.drift_rate_mrp_s):
            return (ValidationIssue("error", "$.parameters.drift_rate_mrp_s", "原生星敏模型要求零漂移率", "native_scope"),)
        if params.get("max_drift_norm", 1.0) != 1.0:
            return (ValidationIssue("error", "$.parameters.max_drift_norm", "原生星敏模型未启用漂移，漂移上限固定为默认值", "range"),)
        return ()

    def run(self, spec: Mapping[str, Any], capability: Mapping[str, Any] | None = None) -> SimulationResult:
        params = _mapping(spec.get("parameters"))
        duration_s, sample_s, n_steps, times = _time_grid(spec)
        sigma, config = self._sensor_settings(params)
        faults = _normalized_events(spec, "faults", "fault_type")
        degradations = _normalized_events(spec, "degradations", "degradation_type")
        mode = str(_mapping(spec.get("target")).get("mode") or "nominal")
        backend = str(params.get("physics_backend") or "project_reference")
        if backend not in {"project_reference", "basilisk_native"}:
            raise ValueError("STAR_TRACKER_PHYSICS_BACKEND_UNSUPPORTED")
        if backend == "basilisk_native":
            if mode != "nominal" or faults or degradations:
                raise ValueError("NATIVE_STAR_TRACKER_ONLY_SUPPORTS_NOMINAL_NO_MODIFIERS")
            if any(abs(value) > 1.0e-12 for value in config.drift_rate_mrp_s):
                raise ValueError("NATIVE_STAR_TRACKER_DRIFT_RATE_NOT_SUPPORTED")
            from Basilisk.utilities import RigidBodyKinematics as rbk
            from sat_sim.bsk_engine.native_sensor_component import run_native_star_tracker_probe
            timing = self._exposure_timing(params, sample_s)
            excluded = self._sun_excluded(params)
            native = run_native_star_tracker_probe(
                duration_s=duration_s,
                sample_s=sample_s,
                truth_sigma_bn=sigma,
                noise_std_rad=math.radians(float(params.get("star_tracker_noise_std_arcsec", 0.0)) / 3600.0),
                frame_period_s=timing[0] if timing else None,
            )
            frames = []
            exposure = timing[1] if timing else 0.0
            for index, time_s in enumerate(native.times_s):
                measured_sigma = tuple(float(value) for value in rbk.EP2MRP(native.q_inrtl_to_case[index]))
                drift_norm = math.sqrt(sum((measured_sigma[axis] - sigma[axis]) ** 2 for axis in range(3)))
                # Prescribed truth and Sun geometry are constant over each exposure.
                frame_end = index * timing[0] + exposure if timing else time_s
                row = _row_base(spec, self.target_name, index, frame_end, mode)
                row["adcs.star_tracker.valid"] = not excluded
                row["adcs.star_tracker.sun_excluded"] = excluded
                for axis, value in zip("xyz", measured_sigma):
                    row[f"adcs.star_tracker.sigma_{axis}"] = None if excluded else value
                row["adcs.star_tracker.drift_norm"] = None if excluded else drift_norm
                row["label.fault_active"] = False
                row["label.degradation_active"] = False
                row["label.health_state"] = "nominal"
                frames.append(row)
            if timing:
                record_times = (time_s for time_s in times if time_s <= duration_s + 1e-10)
                native_rows = list(self._record_frames(spec, record_times, iter(frames), timing[2], excluded))
            else:
                native_rows = frames
                for row in native_rows:
                    row["adcs.star_tracker.measurement_age_s"] = None if excluded else 0.0
            qoi = {
                "adcs.star_tracker.valid_fraction": sum(row["adcs.star_tracker.valid"] for row in native_rows) / len(native_rows),
                "adcs.star_tracker.final_drift_norm": native_rows[-1].get("adcs.star_tracker.drift_norm"),
            }
            summary = self._summary(spec, native_rows, qoi)
            summary["physics_backend"] = "basilisk_native"
            return SimulationResult(
                summary=summary,
                trace_rows=tuple(native_rows),
                labels={"run_labels": [{"task_id": summary["task_id"], "mode": "nominal", "capability_id": self.capability_id, "physics_backend": "basilisk_native"}]},
                metadata={
                    "capability_id": self.capability_id,
                    "physics_backend": "basilisk_native",
                    "basilisk_official_native": ["Basilisk.simulation.starTracker.StarTracker"],
                    "native_provenance": native.model_source,
                    "native_input_source": native.input_source,
                    "native_claim_scope": native.claim_scope,
                    "validity_semantics": "delivered_normalized_sample_outside_prescribed_sun_exclusion_not_optical_star_visibility",
                    "limits": ["nominal only", "no faults/degradation", "no drift-rate modifier", "no optical scene/star catalog/FOV/occultation", "identity sensor-to-body mounting"],
                },
            )
        rows = list(self.iter_samples(spec, n_steps, times))
        return self._result(spec, rows, {
            "adcs.star_tracker.valid_fraction": sum(bool(row["adcs.star_tracker.valid"]) for row in rows) / len(rows),
            "adcs.star_tracker.final_drift_norm": rows[-1].get("adcs.star_tracker.drift_norm"),
        })

    @staticmethod
    def _sensor_settings(params):
        from components.star_tracker.schemas import StarTrackerConfig
        sigma = _vec3(params.get("true_sigma_bn"), (0.1, 0.0, 0.0))
        config = StarTrackerConfig(
            drift_rate_mrp_s=_vec3(params.get("drift_rate_mrp_s"), (0.0, 0.0, 0.0)),
            max_drift_norm=_float(params.get("max_drift_norm"), 1.0),
        )
        return sigma, config

    @staticmethod
    def _exposure_timing(params, sample_s):
        exposure = float(params.get("exposure_time_s", 0.0))
        delay = float(params.get("output_delay_s", 0.0))
        if params.get("frame_period_s") is None and not exposure and not delay:
            return None
        period = _float(params.get("frame_period_s"), exposure or sample_s)
        if not (math.isfinite(period) and period >= 0.001 and 0 <= exposure <= period and math.isfinite(delay) and delay >= 0):
            raise ValueError("曝光周期须至少为 0.001 s，曝光时间不得超过周期，延迟须为有限非负数值")
        return period, exposure, delay

    @staticmethod
    def _sun_excluded(params):
        limit = params.get("sun_exclusion_angle_deg")
        separation = params.get("sun_separation_deg")
        return limit is not None and separation is not None and separation <= limit

    def iter_samples(self, spec, n_steps, times):
        from itertools import count

        params = _mapping(spec.get("parameters"))
        sample_s = _float(_mapping(spec.get("simulation")).get("sample_s"), 10.0)
        timing = self._exposure_timing(params, sample_s)
        if timing is None:
            for row in self._iter_measurements(spec, times):
                row["adcs.star_tracker.measurement_age_s"] = 0.0
                yield row
            return
        period, exposure, delay = timing
        frames = self._iter_measurements(spec, (exposure + i * period for i in count()), exposure)
        yield from self._record_frames(spec, times, frames, delay, self._sun_excluded(params))

    def _record_frames(self, spec, times, frames, delay, excluded):
        next_frame = next(frames, None)
        delivered = None
        mode = str(_mapping(spec.get("target")).get("mode") or "nominal")
        for index, time_s in enumerate(times):
            while next_frame is not None and next_frame["time_s"] + delay <= time_s + 1e-10:
                delivered = next_frame
                next_frame = next(frames, None)
            if delivered is None:
                row = _row_base(spec, self.target_name, index, time_s, mode)
                row.update({"adcs.star_tracker.valid": False, "adcs.star_tracker.sun_excluded": excluded,
                            "label.health_state": "waiting_measurement"})
            else:
                row = dict(delivered, time_s=time_s, sample_index=index)
                row["adcs.star_tracker.measurement_age_s"] = None if excluded else max(0.0, time_s - delivered["time_s"])
            yield row

    def _iter_measurements(self, spec, times, exposure=0.0):
        from components.star_tracker.builder import StarTrackerState, measure_star_tracker
        params = _mapping(spec.get("parameters"))
        sigma, config = self._sensor_settings(params)
        faults = sampled_fault_view(spec, _normalized_events(spec, "faults", "fault_type"))
        degradations = _normalized_events(spec, "degradations", "degradation_type")
        mode = str(_mapping(spec.get("target")).get("mode") or "nominal")
        state = StarTrackerState()
        excluded = self._sun_excluded(params)
        previous_time = 0.0
        for index, time_s in enumerate(times):
            effective_sigma = list(sigma)
            drift_rate = list(config.drift_rate_mrp_s)
            forced_invalid = excluded
            fault_active = False
            degradation_active = False
            for event in faults:
                name = _event_name(event, "fault")
                exposure_start = time_s - exposure if name in {"blinding", "dropout"} and exposure else None
                if not _event_active(event, time_s, exposure_start, include_end=False):
                    continue
                fault_active = True
                severity = _event_severity(event)
                if name in {"blinding", "dropout"}:
                    forced_invalid = True
                else:
                    effective_sigma[0] += _float(_event_params(event).get("mrp_offset"), 0.2 * severity)
            for event in degradations:
                fraction = _degradation_fraction(event, time_s)
                if fraction <= 0.0:
                    continue
                degradation_active = True
                if _event_name(event, "degradation") == "centroid_noise_growth":
                    effective_sigma[0] += 0.1 * fraction
                else:
                    drift_rate[0] += 0.01 * fraction
            effective_config = replace(config, drift_rate_mrp_s=tuple(drift_rate))
            measurement = measure_star_tracker(tuple(effective_sigma), effective_config, time_s - previous_time, state)
            previous_time = time_s
            state = StarTrackerState(measurement.drift_bias_mrp)
            valid = bool(measurement.valid and not forced_invalid)
            row = _row_base(spec, self.target_name, index, time_s, mode)
            row["adcs.star_tracker.valid"] = valid
            row["adcs.star_tracker.sun_excluded"] = excluded
            for axis, value in zip("xyz", measurement.sigma_bn):
                row[f"adcs.star_tracker.sigma_{axis}"] = float(value) if valid else 0.0
            row["adcs.star_tracker.drift_norm"] = math.sqrt(sum(float(value) ** 2 for value in measurement.drift_bias_mrp))
            row["label.fault_active"] = fault_active
            row["label.degradation_active"] = degradation_active
            row["label.health_state"] = "fault" if fault_active else ("degraded" if degradation_active else "nominal")
            yield row


class SunSensorAdapter(_BaseComponentAdapter):
    capability_id = "component.sun_sensor.v1"
    target_name = "sun_sensor"
    supported_modes = ("nominal", "fault", "degradation")
    fault_effects = ("false_eclipse", "cell_failure", "contamination")
    degradation_effects = ("sensitivity_decay", "bias_drift")
    modifiers_applied_by_adapter = True

    def _validate_parameters(self, params: Mapping[str, Any]) -> Sequence[ValidationIssue]:
        if params.get("accuracy", 1.0) != 1.0:
            return (ValidationIssue("error", "$.parameters.accuracy", "理想方向测量模型的精度系数固定为 1", "range"),)
        return ()

    def run(self, spec: Mapping[str, Any], capability: Mapping[str, Any] | None = None) -> SimulationResult:
        _, _, n_steps, times = _time_grid(spec)
        rows = list(self.iter_samples(spec, n_steps, times))
        return self._result(spec, rows, {
            "adcs.sun_sensor.valid_fraction": sum(bool(row["adcs.sun_sensor.valid"]) for row in rows) / len(rows),
            "adcs.sun_sensor.mean_intensity": sum(float(row["adcs.sun_sensor.intensity"]) for row in rows) / len(rows),
        })

    def iter_samples(self, spec, n_steps, times):
        from components.sun_sensor.builder import measure_sun_sensor
        from components.sun_sensor.schemas import SunSensorConfig

        params = _mapping(spec.get("parameters"))
        sun = _vec3(params.get("sun_direction_b"), (1.0, 0.0, 0.0))
        shadow = _float(params.get("shadow_factor"), 1.0)
        config = SunSensorConfig(
            min_intensity=_float(params.get("min_intensity"), 1e-6),
            accuracy=_float(params.get("accuracy"), 1.0),
            n_hat_b=_vec3(params.get("n_hat_b"), (1.0, 0.0, 0.0)),
            fov_rad=_float(params.get("fov_rad"), math.pi / 2.0),
        )
        faults = sampled_fault_view(spec, _normalized_events(spec, "faults", "fault_type"))
        degradations = _normalized_events(spec, "degradations", "degradation_type")
        mode = str(_mapping(spec.get("target")).get("mode") or "nominal")
        for index, time_s in enumerate(times):
            effective_shadow = shadow
            effective_sun = list(sun)
            fault_active = False
            degradation_active = False
            for event in faults:
                if not _event_active(event, time_s, include_end=False):
                    continue
                fault_active = True
                name = _event_name(event, "fault")
                severity = _event_severity(event)
                options = _event_params(event)
                if name == "false_eclipse":
                    effective_shadow = 0.0
                elif name == "cell_failure":
                    effective_shadow *= 1.0 - min(1.0, max(0.0, _float(options.get("loss_fraction"), severity)))
                else:
                    effective_shadow *= min(1.0, max(0.0, _float(options.get("transmission_ratio"), 1.0 - 0.8 * severity)))
            for event in degradations:
                fraction = _degradation_fraction(event, time_s)
                if fraction <= 0.0:
                    continue
                degradation_active = True
                if _event_name(event, "degradation") == "sensitivity_decay":
                    effective_shadow *= max(0.0, 1.0 - fraction)
                else:
                    effective_sun[1] += 0.5 * fraction
            measurement = measure_sun_sensor(tuple(effective_sun), effective_shadow, config)
            row = _row_base(spec, self.target_name, index, time_s, mode)
            row["adcs.sun_sensor.valid"] = bool(measurement.valid)
            row["adcs.sun_sensor.intensity"] = float(measurement.intensity)
            row["adcs.sun_sensor.effective_shadow_factor"] = float(effective_shadow)
            for axis, value in zip("xyz", measurement.sun_direction_b):
                row[f"adcs.sun_sensor.direction_{axis}"] = float(value)
            row["label.fault_active"] = fault_active
            row["label.degradation_active"] = degradation_active
            row["label.health_state"] = "fault" if fault_active else ("degraded" if degradation_active else "nominal")
            yield row


class ThrusterAdapter(_BaseComponentAdapter):
    capability_id = "component.thruster.v1"
    target_name = "thruster"
    supported_modes = ("nominal", "fault", "degradation")
    fault_effects = ("valve_stuck_closed", "valve_stuck_open", "nozzle_blockage")
    degradation_effects = ("isp_decay", "thrust_coefficient_drift")
    modifiers_applied_by_adapter = True
    timing_fields = ("valve_open_delay_s", "valve_close_delay_s", "thrust_rise_time_s", "thrust_fall_time_s")

    def validate(self, spec: Mapping[str, Any], capability: Mapping[str, Any] | None = None) -> Sequence[ValidationIssue]:
        backend = _mapping(spec.get("parameters")).get("physics_backend", "project_reference")
        if backend == "basilisk_native":
            from .component_thruster_native import validate_native_thruster

            native_issues = validate_native_thruster(spec)
            if native_issues:
                return native_issues
        elif backend != "project_reference":
            return (ValidationIssue("error", "$.parameters.physics_backend", "unknown thruster backend", "enum"),)
        issues = list(super().validate(spec, capability))
        params = _mapping(spec.get("parameters"))
        if any(key in params for key in self.timing_fields):
            sample_s = _mapping(spec.get("simulation")).get("sample_s", 10.0)
            profile = params.get("on_time_profile_s")
            widths = profile if isinstance(profile, list) and profile else [params.get("on_time_s", 0.1)]
            if isinstance(sample_s, (int, float)) and any(
                type(width) not in (int, float) or not math.isfinite(width) or not 0 <= width <= sample_s + 1e-10
                for width in widths
            ):
                path = "on_time_profile_s" if isinstance(profile, list) and profile else "on_time_s"
                issues.append(ValidationIssue("error", f"$.parameters.{path}",
                                              "启用瞬态时，单周期点火时长须在 0 与记录周期之间", "range"))
        return tuple(issues)

    def run(self, spec: Mapping[str, Any], capability: Mapping[str, Any] | None = None) -> SimulationResult:
        backend = _mapping(spec.get("parameters")).get("physics_backend", "project_reference")
        if backend == "basilisk_native":
            from .component_thruster_native import compile_native_thruster, run_native_thruster

            case = compile_native_thruster(spec)
            issues = super().validate(spec, capability)
            if issues:
                raise ValueError(issues[0].message)
            return run_native_thruster(spec, case)
        if backend != "project_reference":
            raise ValueError("unknown thruster backend")

        duration_s, sample_s, n_steps, times = _time_grid(spec)
        rows = list(self.iter_samples(spec, n_steps, times))
        return self._result(spec, rows, {
            "propulsion.thruster.total_impulse_ns": rows[-1]["propulsion.thruster.cumulative_impulse_ns"],
            "propulsion.thruster.propellant_used_kg": rows[-1]["propulsion.thruster.cumulative_propellant_kg"],
        })

    def iter_samples(self, spec, n_steps, times):
        from components.thruster.model import ThrusterTransient, compute_thruster_pulse
        from components.thruster.schemas import ThrusterPhysicalConfig

        params = _mapping(spec.get("parameters"))
        thrust = _float(params.get("thrust_n"), 1.0)
        isp = _float(params.get("isp_s"), 280.0)
        config = ThrusterPhysicalConfig(thrust_n=(thrust,), isp_s=(isp,), directions_b=((1.0, 0.0, 0.0),), lever_arms_b_m=((0.0, 0.5, 0.0),))
        on_times = _numeric_profile(params, "on_time_profile_s", "on_time_s", 0.1, n_steps)
        sample_s = float(_mapping(spec.get("simulation")).get("sample_s", 10.0))
        use_transient = any(key in params for key in self.timing_fields)
        widths_fit = all(0 <= width <= sample_s + 1e-10 for width in on_times)
        if use_transient and not widths_fit:
            raise ValueError("启用瞬态时，单周期点火时长须在 0 与记录周期之间")
        transient = ThrusterTransient(*(float(params.get(key, 0.0)) for key in self.timing_fields)) if widths_fit else None
        previous_time = 0.0
        faults = sampled_fault_view(spec, _normalized_events(spec, "faults", "fault_type"))
        degradations = _normalized_events(spec, "degradations", "degradation_type")
        mode = str(_mapping(spec.get("target")).get("mode") or "nominal")
        cumulative_impulse = 0.0
        cumulative_propellant = 0.0

        def fault_inputs(time_s, requested_width):
            valve_position = None
            thrust_ratio = 1.0
            active = False
            for event in faults:
                if not _event_active(event, time_s, include_end=False):
                    continue
                active = True
                name = _event_name(event, "fault")
                options = _event_params(event)
                if name == "valve_stuck_closed":
                    valve_position = False
                elif name == "valve_stuck_open":
                    if "open_time_s" in options:
                        requested_width = max(requested_width, _float(options["open_time_s"], 1.0))
                    elif valve_position is not False:
                        valve_position = True
                elif name == "nozzle_blockage":
                    ratio = _float(options.get("remaining_thrust_ratio"), 1.0 - _event_severity(event))
                    thrust_ratio *= min(1.0, max(0.0, ratio))
            return valve_position, requested_width, thrust_ratio, active

        for index, time_s in enumerate(times):
            profile_index = min(max(index - 1, 0), n_steps - 1)
            effective_on_time = on_times[profile_index] if index else 0.0
            effective_thrust = thrust
            effective_isp = isp
            degradation_active = False
            for event in degradations:
                fraction = _degradation_fraction(event, time_s)
                if fraction <= 0.0:
                    continue
                degradation_active = True
                if _event_name(event, "degradation") == "isp_decay":
                    effective_isp *= max(0.05, 1.0 - fraction)
                else:
                    effective_thrust *= max(0.05, 1.0 - fraction)
            effective_config = replace(config, thrust_n=(effective_thrust,), isp_s=(effective_isp,))
            valve, width, ratio, fault_active = fault_inputs(time_s, effective_on_time)
            last_forced_position = None
            actual_thrust = average_thrust = 0.0
            if faults and index:
                start = previous_time
                dt = time_s - start
                thrust_area = 0.0
                boundaries = _event_boundaries(faults)
                for stop in (*[t for t in boundaries if start < t < time_s], time_s):
                    state, interval_width, interval_ratio, _ = fault_inputs(start, effective_on_time)
                    last_forced_position = state
                    if transient is None:
                        # Preserve the equivalent-duration pulse convention for legacy widths longer than a sample.
                        duty = interval_width / dt if state is None else float(state)
                        area = duty * (stop - start)
                    elif state is not None:
                        transient.hold_valve(state)
                        area = transient.advance(stop)
                    else:
                        command_stop = max(start, min(stop, previous_time + interval_width))
                        transient.command(command_stop > start)
                        area = transient.advance(command_stop)
                        if command_stop < stop:
                            transient.command(False)
                            area += transient.advance(stop)
                    thrust_area += area * interval_ratio
                    start = stop
                pulse = compute_thruster_pulse((thrust_area,), effective_config)
                cumulative_impulse += float(pulse.impulse_ns[0])
                cumulative_propellant += float(pulse.propellant_used_kg)
                average_thrust = effective_thrust * thrust_area / dt
            elif index:
                equivalent_on_time = effective_on_time
                if transient is not None:
                    dt = time_s - previous_time
                    width = min(dt, max(0.0, effective_on_time))
                    transient.command(width > 0)
                    if width < dt - 1e-10:
                        area = transient.advance(previous_time + width)
                        transient.command(False)
                        area += transient.advance(time_s)
                    else:
                        area = transient.advance(time_s)
                    actual_thrust = effective_thrust * transient.fraction
                    average_thrust = effective_thrust * area / dt
                    if use_transient:
                        equivalent_on_time = area
                pulse = compute_thruster_pulse((equivalent_on_time,), effective_config)
                cumulative_impulse += sum(float(value) for value in pulse.impulse_ns)
                cumulative_propellant += float(pulse.propellant_used_kg)
            if faults:
                if transient is not None:
                    if valve is not None:
                        transient.hold_valve(valve)
                    elif last_forced_position is not None:
                        transient.command(index < n_steps and on_times[index] > 0)
                actual_thrust = effective_thrust * ratio * (transient.fraction if transient else float(valve is True))
                effective_on_time = width if valve is None else sample_s * float(valve)
                effective_thrust *= ratio
            previous_time = time_s
            row = _row_base(spec, self.target_name, index, time_s, mode)
            row.update({
                "propulsion.thruster.on_time_s": effective_on_time,
                "propulsion.thruster.effective_thrust_n": effective_thrust,
                "propulsion.thruster.effective_isp_s": effective_isp,
                "propulsion.thruster.cumulative_impulse_ns": cumulative_impulse,
                "propulsion.thruster.cumulative_propellant_kg": cumulative_propellant,
                "label.fault_active": fault_active,
                "label.degradation_active": degradation_active,
                "label.health_state": "fault" if fault_active else ("degraded" if degradation_active else "nominal"),
            })
            if transient is not None or faults:
                row["propulsion.thruster.actual_thrust_n"] = actual_thrust
                row["propulsion.thruster.interval_mean_thrust_n"] = average_thrust
            yield row


__all__ = [
    "GroundStationAdapter",
    "AntennaAdapter",
    "TransmitterAdapter",
    "LinkBudgetAdapter",
    "PowerSinkAdapter",
    "HeaterAdapter",
    "RadiatorAdapter",
    "ThermalNodeAdapter",
    "PayloadAdapter",
    "PayloadSensorAdapter",
    "CmgAdapter",
    "FuelTankAdapter",
    "ImuAdapter",
    "MagnetometerAdapter",
    "PduAdapter",
    "StarTrackerAdapter",
    "SunSensorAdapter",
    "ThrusterAdapter",
]

"""Physical diagnostics must not masquerade as commands or scene geometry."""
from copy import deepcopy

import pytest

from sat_sim.capability_registry import get_adapter_for_capability
from sat_sim.form_schema import capability_form_schema
from sat_sim.interactive.models import InteractiveSessionSpec
from sat_sim.interactive.runtime_factory import build_persistent_runtime
from sat_sim.task_models import to_runtime_task_spec
from sat_sim.unified_agent import normalize_form_task_spec


def run_pair(name, kind, effect, values, arguments=None):
    cap = "component." + name + ".v1"
    schema = capability_form_schema(cap)
    form = deepcopy(schema["default_form"])
    form["simulation"].update(duration_s=8., step_s=.1, sample_s=.5, random_seed=127)
    form["parameters"]["values"].update(values)
    adapter = get_adapter_for_capability(cap)
    baseline = adapter.run(to_runtime_task_spec(normalize_form_task_spec(form))).trace_rows
    form["model"]["target"]["mode"] = kind
    template = next(r["default_event"] for r in schema["event_catalog"][kind + "s"] if r["effect"] == effect)
    form["events"][kind + "s"] = [dict(template, start_s=2., end_s=5.,
                                     parameters={**template["parameters"], **(arguments or {})})]
    task = normalize_form_task_spec(form)
    rows = adapter.run(to_runtime_task_spec(task)).trace_rows
    for continuous in (False, True):
        runtime, _ = build_persistent_runtime(InteractiveSessionSpec(
            session_id="carrier", capability_id=cap, task_spec=task, continuous=continuous,
        ), supervised=False)
        runtime.prepare()
        try:
            live = [r for t in range(1, 9) for r in runtime.advance_to(float(t))]
            for actual, expected in zip(live, rows, strict=True):
                for k, v in expected.items():
                    if k.startswith(("comm.", "payload.", "event.", "label.")):
                        assert actual[k] == v, (k, actual["time_s"])
        finally:
            runtime.abort()
    return baseline, rows


@pytest.mark.parametrize("profile", [1, 2, 3])
@pytest.mark.parametrize("kind,effect,params", [
    ("fault", "frequency_drift_fault", {"offset_hz": -1000.}),
    ("degradation", "frequency_stability_drift", {"offset_scale_hz": 5000., "rate_per_s": .1}),
])
def test_frequency_error_rotates_symbols_while_transmitter_keeps_its_rate(profile, kind, effect, params):
    baseline, rows = run_pair("transmitter", kind, effect, {
        "rf_modcod_mode": "fixed", "rf_modcod_profile": profile, "rf_modcod_symbol_rate": 20000.,
        "receiver_cn0_db_hz": 95.,
    }, params)
    for normal, actual in zip(baseline, rows, strict=True):
        for key in ("tx_power_w", "effective_rate_bps", "effective_max_rate_bps"):
            assert actual["comm.transmitter." + key] == normal["comm.transmitter." + key]
        if actual["time_s"] < 2. or actual["time_s"] > 5.:
            assert actual["comm.transmitter.residual_offset_hz"] == 0
            assert actual["comm.waveform.post_fec_ber"] == normal["comm.waveform.post_fec_ber"] == 0.
    at_four = rows[8]
    assert at_four["comm.transmitter.residual_offset_hz"] == (-1000 if kind == "fault" else 1000)
    assert not at_four["comm.transmitter.test_frame_decoded"]
    assert at_four["comm.waveform.ber"] > .1
    assert at_four["comm.waveform.post_fec_ber"] > .1


@pytest.mark.parametrize("kind,effect,field", [
    ("fault", "pixel_dropout", "live_pixel_fraction"),
    ("fault", "blur", "mtf_nyquist"),
    ("fault", "radiation_hit", "relative_snr"),
    ("degradation", "responsivity_decay", "relative_response"),
    ("degradation", "noise_growth", "relative_snr"),
])
def test_detector_effects_leave_scene_geometry_intact(kind, effect, field):
    baseline, rows = run_pair("payload_sensor", kind, effect, {"frame_rate_hz": 4., "bits_per_frame": 500})
    assert rows[8]["payload.sensor." + field] < 1.
    assert rows[8]["payload.sensor.quality_score"] < baseline[8]["payload.sensor.quality_score"]
    assert rows[-1]["payload.sensor.quality_score"] == baseline[-1]["payload.sensor.quality_score"]
    for normal, row in zip(baseline, rows, strict=True):
        assert row["payload.sensor.pointing_error_deg"] == normal["payload.sensor.pointing_error_deg"]
        assert row["payload.sensor.cloud_fraction"] == normal["payload.sensor.cloud_fraction"]
        assert row["payload.sensor.cumulative_generated_bits"] == 500 * row["payload.sensor.cumulative_frames"]

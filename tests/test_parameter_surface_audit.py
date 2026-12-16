from __future__ import annotations

from sat_sim.validation.parameter_surface_audit import (
    build_parameter_surface_audit, literal_runtime_keys, render_parameter_surface_markdown,
)


def test_source_lookup_is_ast_based_not_textual_or_physical_proof() -> None:
    source = '''
# values.get("comment_only")
doc = "values.get('string_only')"
def build(values, index):
    a = values.get("inertia_kg_m2", 1)
    b = values["battery_capacity_wh"]
    c = values.get(f"rw_initial_speed_rad_s_{index}", 0)
    return a, b, c
'''
    literal, prefix = literal_runtime_keys(source)
    assert literal == {"inertia_kg_m2", "battery_capacity_wh"}
    assert prefix == {"rw_initial_speed_rad_s_"}
    assert "comment_only" not in literal
    assert "string_only" not in literal


def test_each_active_component_and_subsystem_parameter_is_in_generated_form() -> None:
    report = build_parameter_surface_audit()
    assert report["schema_version"] == "sat-sim.parameter-surface-traceability.v1"
    assert report["status"] == "PASS", report["issues"]
    assert report["component_count"] == 24
    assert report["subsystem_count"] == 18
    assert report["selectable_subsystem_count"] == 12
    assert report["selectable_component_count"] == 24
    assert report["capability_count"] == 43  # 24 + 18 + integrated spacecraft
    assert report["form_issue_count"] == 0
    inactive = [c for c in report["capabilities"] if c["level"] == "subsystem" and not c["user_selectable"]]
    assert len(inactive) == 6
    assert all(c["lifecycle_status"] != "active" or not c["user_selectable"] for c in inactive)
    for item in report["capabilities"]:
        assert item["registered_parameter_count"] == item["form_parameter_count"]
        for entry in item["parameters"]:
            assert entry["form_path"] == "parameters.values." + entry["key"]
            assert not entry["physical_perturbation_verified_by_this_audit"]


def test_native_and_continuous_gaps_are_exposed_not_misreported_as_passed_physics() -> None:
    report = build_parameter_surface_audit()
    whole = report["whole_spacecraft"]
    assert report["physics_validated_by_this_audit"] is False
    assert report["source_lookup_is_not_physical_proof"] is True
    # DT-2 #216 is now integrated on main: this candidate MUST retain both
    # real RW driver controls alongside the two official IMU LSB controls.
    # A missing or partially dropped RW input is a blocking integration error.
    rw_driver_keys = ("rw_command_deadband_nm", "rw_motor_response_time_constant_s")
    rw_driver_present = tuple(
        key for key in rw_driver_keys if key in whole["continuous_groups"]["adcs"]
    )
    assert rw_driver_present == rw_driver_keys, rw_driver_present
    for key in rw_driver_present:
        assert key not in whole["native_source_keys_missing_whole_registry"]
        assert key not in whole["continuous_fields_without_source_lookup"]
        assert key not in whole["whole_registry_keys_without_direct_lookup"]
    assert whole["continuous_initial_field_count"] == 183
    assert len(whole["continuous_groups"]["propulsion"]) == 22
    assert len(whole["continuous_groups"]["thermal"]) == 17
    assert whole["registered_parameter_count"] == 505
    assert "propulsion_transfer_j2" not in whole["native_source_keys_missing_whole_registry"]
    assert "propulsion_transfer_j2" not in whole["whole_registry_keys_without_direct_lookup"]
    for key in ("imu_gyro_bias_random_walk_std_rad_s_sqrt_s",
                "imu_accel_bias_random_walk_std_m_s2_sqrt_s"):
        assert key in whole["continuous_groups"]["adcs"]
        assert key not in whole["native_source_keys_missing_whole_registry"]
        assert key not in whole["continuous_fields_without_source_lookup"]
    for key in ("imu_gyro_quantization_lsb_rad_s", "imu_accel_quantization_lsb_m_s2"):
        assert key in whole["continuous_groups"]["adcs"]
        assert key not in whole["native_source_keys_missing_whole_registry"]
        assert key not in whole["continuous_fields_without_source_lookup"]
    assert "earth_gravity_model" not in whole["native_source_keys_missing_whole_registry"]
    assert "magnetic_field_model" not in whole["whole_registry_keys_without_direct_lookup"]
    for key in ("srp_model", "srp_reference_area_m2", "srp_coefficient_reflection"):
        assert key not in whole["native_source_keys_missing_whole_registry"]
    assert "propulsion_power_w" not in whole["native_source_keys_missing_whole_registry"]
    assert "propulsion_power_w" in whole["continuous_groups"]["propulsion"]
    for key in (f"rw_initial_speed_rad_s_{i}" for i in range(4)):
        assert key not in whole["native_source_keys_missing_whole_registry"]
        assert key not in whole["whole_registry_keys_without_direct_lookup"]
    for key in ("star_tracker_earth_occlusion_half_fov_deg", "star_tracker_mount_yaw_deg", "star_tracker_mount_pitch_deg", "star_tracker_mount_roll_deg"):
        assert key in whole["continuous_groups"]["adcs"]
        assert key not in whole["native_source_keys_missing_whole_registry"]
    assert "solar_panel_structure_conductance_w_k" in whole["continuous_groups"]["thermal"]
    integrated = next(c for c in report["capabilities"] if c["capability_id"] == "whole_spacecraft.unified_native.v1")
    parameters = {p["key"] for p in integrated["parameters"]}
    assert {
        "magnetic_unloading_installed", "magnetic_unloading_gain_per_s",
        "spacecraft_antenna_mount_enabled", "spacecraft_antenna_mount_rate_deg_s",
        "spacecraft_antenna_mount_travel_deg",
    } <= parameters
    link = next(p for p in integrated["parameters"] if p["key"] == "solar_panel_structure_conductance_w_k")
    assert link["continuous_initial_exposed"] is True
    assert link["registry_unit"] == link["form_unit"] == "W/K"
    assert link["physical_perturbation_verified_by_this_audit"] is False
    for key in ('thermal_earth_ir_w_m2', 'thermal_earth_albedo',
                'thermal_panel_front_absorptivity', 'thermal_panel_back_absorptivity'):
        assert key in whole['continuous_groups']['thermal']
        assert key not in whole['continuous_fields_without_source_lookup']
        assert key not in whole['native_source_keys_missing_whole_registry']
    assert "rw_configuration" not in whole["native_source_keys_missing_whole_registry"]
    assert "rw_friction_mode" not in whole["native_source_keys_missing_whole_registry"]
    assert "gyro_base_noise_std_rad_s" not in whole["native_source_keys_missing_whole_registry"]
    assert "rw_motor_current_limit_a" not in whole["native_source_keys_missing_whole_registry"]
    assert "rw_motor_torque_constant_nm_per_a" not in whole["native_source_keys_missing_whole_registry"]
    assert "adcs_drive_efficiency" not in whole["native_source_keys_missing_whole_registry"]
    assert "adcs_max_power_w" not in whole["native_source_keys_missing_whole_registry"]
    assert "adcs" in whole["continuous_groups"]
    assert len(whole["continuous_groups"]["adcs"]) == 115
    assert len(whole["continuous_groups"]["orbit"]) == 12
    assert {"environment_profile", "epoch_utc", "raan_deg", "arg_perigee_deg"}.issubset(whole["continuous_groups"]["orbit"])
    assert "spacecraft_mass_kg" in whole["continuous_groups"]["orbit"]
    assert "sun_sensor_fov_deg" in whole["continuous_groups"]["adcs"]
    assert "sun_sensor_fov_deg" not in whole["native_source_keys_missing_whole_registry"]
    assert all(f"sun_sensor_normal_b_{axis}" not in whole["native_source_keys_missing_whole_registry"] for axis in "xyz")
    assert "rw_initial_speed_rad_s_0" not in whole["continuous_fields_without_source_lookup"]
    assert whole["native_keys_not_exposed_in_continuous_initial"]
    markdown = render_parameter_surface_markdown(report)
    assert "不代表物理生效验收通过" in markdown
    assert "gyro_base_noise_std_rad_s" in markdown


def test_registry_parameter_dropped_from_form_is_a_blocking_coverage_failure(monkeypatch) -> None:
    from sat_sim.validation import parameter_surface_audit as audit

    actual = audit.capability_form_schema

    def broken(capability_id, **kwargs):
        value = actual(capability_id, **kwargs)
        if capability_id == audit.WHOLE_ID:
            value["fields"] = [f for f in value["fields"]
                               if f["path"] != "parameters.values.controller_k"]
        return value

    monkeypatch.setattr(audit, "capability_form_schema", broken)
    report = audit.build_parameter_surface_audit()
    assert report["status"] == "FAIL"
    assert {"capability_id": audit.WHOLE_ID, "parameter": "controller_k",
            "code": "REGISTRY_PARAMETER_NOT_IN_FORM"} in report["issues"]


def test_thermal_parameter_audit_tracks_each_backend_and_the_catalog_union():
    report = build_parameter_surface_audit()
    thermal = next(row for row in report["capabilities"] if row["capability_id"] == "component.thermal_node.v1")
    assert report["status"] == "PASS", report["issues"]
    profiles = {row["physics_backend"]: row for row in thermal["backend_profiles"]}
    assert profiles["project_reference"]["basilisk_required"] is False
    assert profiles["basilisk_native"]["basilisk_required"] is True
    parameters = {row["key"]: row for row in thermal["parameters"]}
    assert parameters["ambient_k"]["available_backends"] == ["project_reference"]
    assert parameters["surface_area_m2"]["available_backends"] == ["basilisk_native"]
    assert set(parameters["initial_temp_k"]["available_backends"]) == set(profiles)


def test_missing_native_common_parameter_is_not_hidden_by_reference_form(monkeypatch):
    from sat_sim.validation import parameter_surface_audit as audit
    actual = audit.capability_form_schema

    def broken(capability_id, **kwargs):
        form = actual(capability_id, **kwargs)
        if capability_id == "component.thermal_node.v1" and kwargs.get("physics_backend") == "basilisk_native":
            form["fields"] = [row for row in form["fields"] if row["path"] != "parameters.values.power_w"]
        return form

    monkeypatch.setattr(audit, "capability_form_schema", broken)
    report = build_parameter_surface_audit()
    assert report["status"] == "FAIL"
    assert {"capability_id": "component.thermal_node.v1", "physics_backend": "basilisk_native",
            "parameter": "power_w", "code": "REGISTRY_PARAMETER_NOT_IN_FORM"} in report["issues"]


def test_reference_parameter_leaking_into_native_form_is_a_blocking_audit_failure(monkeypatch):
    from sat_sim.validation import parameter_surface_audit as audit
    actual = audit.capability_form_schema

    def broken(capability_id, **kwargs):
        form = actual(capability_id, **kwargs)
        if capability_id == "component.thermal_node.v1" and kwargs.get("physics_backend") == "basilisk_native":
            form["fields"].append({"path": "parameters.values.ambient_k", "unit": "K"})
        return form

    monkeypatch.setattr(audit, "capability_form_schema", broken)
    report = build_parameter_surface_audit()
    assert report["status"] == "FAIL"
    assert {"capability_id": "component.thermal_node.v1", "physics_backend": "basilisk_native",
            "parameter": "ambient_k", "code": "FORM_PARAMETER_NOT_IN_REGISTRY"} in report["issues"]

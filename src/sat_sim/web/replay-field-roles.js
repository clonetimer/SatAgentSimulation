'use strict';
// These trace channels publish settings, model inputs, or operating limits.
// A constant measurement remains a signal. A changing limit remains a boundary.
const replayBoundaries = new Set([
  'eps.battery.capacity_wh', 'eps.battery.effective_capacity_wh', 'eps.battery.applied_power_w',
  'eps.battery.effective_charge_efficiency', 'eps.battery.effective_discharge_efficiency',
  'battery_capacity_j', 'eps.battery_capacity_j', 'eps.effective_battery_capacity_wh',
  'eps.battery_capacity_ratio', 'coupled.derating.battery_capacity_ratio',
  'eps.solar.max_power_w', 'eps.solar.efficiency', 'eps.solar.panel_count',
  'eps.solar.deployment_fraction', 'eps.solar.fault_multiplier', 'eps.solar_array_efficiency_ratio',
  'eps.derating.payload_fraction', 'eps.pdu.bus_max_w', 'eps.pdu.effective_bus_max_w', 'eps.pdu.efficiency',
  'comm.data_queue.capacity_bits', 'comm.data_queue.effective_capacity_bits',
  'comm.storage.capacity_bits', 'comm.storage.effective_capacity_bits', 'comm.storage.high_watermark',
  'storage.capacity_bits', 'comm.data.storage_capacity_bits', 'comm_data.storage_capacity_bits',
  'data.storage_capacity_bits', 'comm_data.native_storage_drain_enabled',
  'ground_station.min_elevation_deg', 'ground_station.max_range_m',
  'comm.antenna.effective_peak_gain_dbi', 'comm.link_budget.effective_noise_temp_k',
  'comm.link_budget.effective_misc_loss_db', 'comm.transmitter.available_power_w',
  'adcs.imu.effective_gyro_bias_x_rad_s', 'adcs.magnetometer.effective_bias_x_t',
  'adcs.environment.gravity_gradient_enabled', 'adcs.environment.magnetic_enabled',
  'adcs.environment.aerodynamic_enabled', 'adcs.environment.srp_enabled',
  'adcs.sensor.effective_gyro_noise_scale', 'adcs.sun_sensor.effective_shadow_factor',
  'thermal.node.effective_tau_s', 'thermal.node.effective_heat_gain_k_per_w',
  'thermal.radiator.effective_emissivity', 'thermal.radiator.effective_area_m2',
  'thermal.radiator.area_m2', 'thermal.radiator.degradation_factor', 'thermal.radiator_rejection_ratio',
  'payload.instrument.effective_rate_factor', 'payload.sensor.effective_data_rate_bps',
  'propulsion.thruster.effective_isp_s', 'propulsion.thruster.effective_thrust_n',
  'propulsion.specific_impulse_s', 'propulsion.initial_propellant_kg',
  'propulsion.max_thrust_factor', 'propulsion.thrust_factor',
]);
function isReplayBoundary(key){
  return replayBoundaries.has(key) ||
    /(?:^|\.)(?:nominal_|effective_(?:max_|damping|drag_nms_|torque_ratio_|dipole_limit_am2_)|damping_nms_|num_wheels$)/.test(key);
}

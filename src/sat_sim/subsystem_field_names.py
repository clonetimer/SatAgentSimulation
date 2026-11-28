"""Chinese field names and owners for the satellite browser's subsystem contracts."""
import re


# The same hardware quantities also appear in the integrated spacecraft contract.
GROUPS = {
    "姿控工作模式与参考姿态": """
adcs_control_mode 工作模式
reference_mrp_x 参考姿态（惯性系 MRP 第一分量）
reference_mrp_y 参考姿态（惯性系 MRP 第二分量）
reference_mrp_z 参考姿态（惯性系 MRP 第三分量）
""",
    "星体与初始状态": """
initial_pointing_error_deg 初始星体姿态角
spacecraft_mass_kg 星体质量
""",
    "姿态控制器": """
controller_k 姿态反馈增益
controller_p 角速度反馈增益
""",
    "第二台敏感器标定": """
second_imu_gyro_bias_rad_s_x 陀螺零偏 X
second_imu_gyro_bias_rad_s_y 陀螺零偏 Y
second_imu_gyro_bias_rad_s_z 陀螺零偏 Z
second_imu_accel_bias_m_s2_x 加速度计零偏 X
second_imu_accel_bias_m_s2_y 加速度计零偏 Y
second_imu_accel_bias_m_s2_z 加速度计零偏 Z
second_magnetometer_bias_tesla_x 磁场零偏 X
second_magnetometer_bias_tesla_y 磁场零偏 Y
second_magnetometer_bias_tesla_z 磁场零偏 Z
second_star_tracker_noise_std_arcsec 测角噪声标准差
second_sun_sensor_scale_factor 光强比例系数
""",
    "点火计划": "pulse_schedule 逐台点火表",
    "任务时间线": "mission_schedule 模式切换表",
    "推进装机": "propulsion_thruster_count 推力器数量",
    "姿控装机与定姿": """
installed_sun_sensors 粗太阳敏感器数量
installed_magnetometers 磁强计数量
cmg_wheel_inertia_kg_m2 CMG 飞轮转动惯量
cmg_wheel_speed_limit_rad_s CMG 飞轮转速上限
cmg_wheel_speed_rad_s CMG 飞轮角速度
cmg_initial_gimbal_angle_rad CMG 初始框架角
cmg_gimbal_rate_limit_rad_s CMG 框架角速度上限
installed_imus IMU 数量
installed_star_trackers 星敏感器数量
attitude_sensor_combination 定姿观测组合
navigation_initial_yaw_deg 递推初始航向角
navigation_initial_pitch_deg 递推初始俯仰角
navigation_initial_roll_deg 递推初始滚转角
fusion_imu_units 角速度测量 · IMU
fusion_star_units 姿态观测 · 星敏感器
fusion_mag_units 磁场观测 · 磁强计
fusion_css_units 光强辅助 · 粗太阳敏感器
adcs_actuator_installation 姿控执行机构装机
active_attitude_actuator 初始主用执行机构
adcs_auto_handover 按指向误差自动切换
adcs_cmg_enter_error_deg CMG 接管误差门限
adcs_wheels_return_error_deg 反作用轮回切误差门限
adcs_actuator_min_hold_s 主用组最短保持时间
magnetic_bar_limit_am2 单根磁力矩器磁矩上限
""",
    "空间环境": """
environment_profile 空间环境模型
epoch_utc 起始历元 UTC
earth_gravity_model 地球非球形引力（星历环境）
third_body_gravity 第三体引力
magnetic_field_model 地磁模型（星历环境）
atmosphere_model 大气阻力模型
drag_area_m2 迎风面积
drag_coefficient 阻力系数
srp_model 太阳光压模型
srp_reference_area_m2 光压参考面积
srp_coefficient_reflection 光压反射系数
""",
    "初始轨道": """
eccentricity 偏心率
raan_deg 升交点赤经
arg_perigee_deg 近地点幅角
initial_true_anomaly_rad 初始真近点角
inclination_deg 轨道倾角
orbit_radius_m 轨道半长轴
""",
    "仿真设置": "simulation_seed 随机种子",
    "装机反作用轮": """
rw_configuration 轮组构型
rw_geometry_mode 安装方式
rw_mount_radius_m 安装半径
rw_initial_speed_rad_s 初始轮速
""",
    "反作用轮摩擦": """
rw_friction_mode 摩擦模型
rw_viscous_friction_nms 黏性摩擦系数
rw_coulomb_friction_nm 库仑摩擦力矩
""",
    "反作用轮驱动": """
rw_wheel_inertia_kg_m2 诊断模型用飞轮转动惯量
rw_command_deadband_nm 指令力矩死区
rw_motor_response_time_constant_s 电机响应时间常数
rw_motor_current_limit_a 电机电流上限
rw_motor_torque_constant_nm_per_a 电机力矩常数
rw_max_torque_nm 最大输出力矩
rw_max_momentum_nms 最大角动量
""",
    "惯性测量单元（IMU）": """
imu_gyro_scale 陀螺三轴比例因子
imu_accel_scale 加速度计三轴比例因子
gyro_base_noise_std_rad_s 陀螺基准噪声标准差
imu_gyro_white_noise_std_rad_s 陀螺白噪声标准差
imu_accel_white_noise_std_m_s2 加速度计白噪声标准差
imu_gyro_bias_random_walk_std_rad_s_sqrt_s 陀螺零偏随机游走强度
imu_accel_bias_random_walk_std_m_s2_sqrt_s 加速度计零偏随机游走强度
imu_gyro_quantization_lsb_rad_s 陀螺量化步长
imu_accel_quantization_lsb_m_s2 加速度计量化步长
imu_gyro_max_rad_s 陀螺量程上限
imu_accel_max_m_s2 加速度计量程上限
""",
    "太阳敏感器": """
sun_sensor_fov_deg 视场角
sun_sensor_scale_factor 比例因子
sun_sensor_bias_normalized 归一化偏置
sun_sensor_kelly_factor 凯利响应系数
sun_sensor_min_output 输出下限
sun_sensor_max_output 输出上限
""",
    "星敏感器": """
star_tracker_noise_std_arcsec 姿态测量噪声标准差
star_tracker_earth_occlusion_half_fov_deg 地球遮挡判定半视场角
""",
    "磁强计": "magnetometer_scale_factor 磁场测量比例因子",
    "通信任务请求": "downlink_requested 启动时请求下传",
    "温控策略": "heater_permitted 允许自动加热",
    "点火请求": """
ignition_permitted 允许点火
burn_requested 请求定时点火
burn_start_s 点火开始时刻
burn_on_time_s 点火持续时间
propulsion_min_pulse_s 最短点火脉宽
""",
    "推进剂贮箱": """
initial_propellant_kg 初始推进剂质量
tank_capacity_kg 贮箱容量
tank_full_pressure_pa 满箱压力
tank_dry_pressure_pa 空箱压力
""",
    "数据源": """
data_name 仪器输出数据名称
instrument_baud_bps 数据生成速率
""",
    "星上存储": """
initial_storage_bits 初始存储数据量
storage_capacity_bits 存储容量
native_storage_drain_enabled 启用下传数据扣减
""",
    "发射机": "transmitter_baud_bps 下传速率",
    "蓄电池": """
battery_capacity_wh 标称容量
initial_soc 初始荷电状态
""",
    "太阳电池阵": """
solar_power_w 发电功率
solar_efficiency 发电效率
use_simple_solar_panel 发电模型
""",
    "配电控制": """
adcs_min_soc 姿控供电最低荷电状态
heater_min_soc 加热器供电最低荷电状态
payload_min_soc 载荷供电最低荷电状态
comm_min_soc 通信供电最低荷电状态
recovery_soc 卸载后恢复充电提示阈值
""",
    "用电负载": """
adcs_power_w 姿控功耗
payload_power_w 载荷功耗
comm_power_w 通信功耗
bus_power_w 平台功耗
""",
    "载荷工作模式与请求": """
mode 工作模式
mode_profile 工作模式序列
payload_requested 载荷工作请求
payload_requested_profile 工作请求序列
""",
    "载荷仪器": """
observation_power_w 观测功耗
standby_power_w 待机功耗
data_rate_bps 数据生成速率
""",
    "指向条件": """
pointing_error_profile_deg 指向误差序列
pointing_error_deg 当前指向误差
max_pointing_error_deg 最大允许指向误差
""",
    "工作许可": """
thermal_allows_payload 热控许可
eps_allows_payload 供电许可
eps_allows_payload_profile 供电许可序列
thermal_allows_payload_profile 热控许可序列
""",
    "热节点": """
initial_bus_temp_c 平台初始温度
initial_battery_temp_c 电池初始温度
bus_thermal_capacity_j_k 平台热容
battery_thermal_capacity_j_k 电池热容
internal_power_w 平台内热源功率
internal_power_profile_w 平台内热源功率序列
battery_internal_power_w 电池内热源功率
thermal_conductance_bus_battery_w_k 平台与电池间热导
""",
    "轨道热环境": """
solar_heat_w 太阳热输入功率
shadow_factor 阴影系数
shadow_profile 阴影系数序列
eclipse_period_s 星蚀周期
eclipse_duration_s 星蚀持续时间
eclipse_start_s 星蚀开始时刻
""",
    "散热器": """
sink_temp_c 热沉温度
radiator_area_m2 散热面积
radiator_emissivity 表面发射率
radiator_degradation_factor 散热性能系数
""",
    "加热器": """
heater_power_w 加热功率
heater_setpoint_c 设定温度
heater_deadband_c 温控死区
""",
    "温度限值": """
bus_min_temp_c 平台温度下限
bus_max_temp_c 平台温度上限
battery_min_temp_c 电池温度下限
battery_max_temp_c 电池温度上限
""",
}

FIELDS = {}
for group, entries in GROUPS.items():
    for entry in entries.strip().splitlines():
        key, label = entry.split(" ", 1)
        FIELDS[key] = (group, label)

for axis in "xyz":
    for template, group, label in (
        ("imu_position_b_{}_m", "惯性测量单元（IMU）", "安装位置（星体系）"),
        ("imu_gyro_bias_rad_s_{}", "惯性测量单元（IMU）", "陀螺零偏"),
        ("imu_accel_bias_m_s2_{}", "惯性测量单元（IMU）", "加速度计零偏"),
        ("magnetometer_bias_tesla_{}", "磁强计", "磁场测量偏置"),
        ("initial_body_rate_{}_rad_s", "星体与初始状态", "初始星体角速度"),
        ("sun_sensor_normal_b_{}", "太阳敏感器", "敏感面法向（星体系）"),
        ("rw_axis_b_{}", "装机反作用轮", "旋转轴向（星体系）"),
        ("rw_mount_b_{}_m", "装机反作用轮", "安装位置（星体系）"),
    ):
        FIELDS[template.format(axis)] = (group, f"{label} {axis.upper()}")

FIELDS["magnetic_bar_lag_s"] = ("磁力矩器", "磁棒响应时间常数")
for unit, axis in enumerate("xyz", 1):
    FIELDS[f"magnetic_bar_axis_{unit}"] = ("磁力矩器", f"{unit} 号磁棒安装方向")
    FIELDS[f"magnetic_bar_polarity_{unit}"] = ("磁力矩器", f"{unit} 号磁棒极性")
    FIELDS["magnetic_bar_limit_am2_" + axis] = ("磁力矩器", f"{unit} 号磁棒磁矩上限")
    FIELDS["magnetic_bar_initial_am2_" + axis] = ("磁力矩器", f"{unit} 号磁棒初始磁矩")
    FIELDS[f"spacecraft_inertia_{axis}{axis}_kg_m2"] = ("星体与初始状态", f"星体主惯量 I{axis}{axis}")

# Optional second-unit calibration uses the same quantities as the primary sensor.
for key in (
    "imu_gyro_scale", "imu_accel_scale",
    "imu_position_b_x_m",
    "imu_position_b_y_m",
    "imu_position_b_z_m",
    "imu_gyro_white_noise_std_rad_s",
    "imu_accel_white_noise_std_m_s2",
    "imu_gyro_bias_random_walk_std_rad_s_sqrt_s",
    "imu_accel_bias_random_walk_std_m_s2_sqrt_s",
    "imu_gyro_quantization_lsb_rad_s",
    "imu_accel_quantization_lsb_m_s2",
    "imu_gyro_max_rad_s",
    "imu_accel_max_m_s2",
    "sun_sensor_fov_deg",
    "sun_sensor_bias_normalized",
    "sun_sensor_kelly_factor",
    "sun_sensor_min_output",
    "sun_sensor_max_output",
    "star_tracker_earth_occlusion_half_fov_deg",
    "magnetometer_scale_factor",
):
    FIELDS["second_" + key] = ("第二台敏感器标定", FIELDS[key][1])

for index in range(4):
    for key, label in (("wheel_inertia_kg_m2", "飞轮转动惯量"), ("wheel_speed_rad_s", "飞轮角速度"), ("wheel_speed_limit_rad_s", "飞轮转速上限"),
                       ("gimbal_rate_limit_rad_s", "框架角速度上限"), ("initial_gimbal_angle_rad", "初始框架角")):
        FIELDS[f"cmg_{index}_{key}"] = ("CMG 装机", f"{index+1} 号 CMG · {label}")

for index in range(2):
    for key, label in (("thrust_n", "额定推力"), ("isp_s", "比冲"),
                       ("valve_open_delay_s", "阀门开启延迟"), ("valve_close_delay_s", "阀门关闭延迟"),
                       ("thrust_rise_time_s", "推力上升时间"), ("thrust_fall_time_s", "推力关断时间")):
        FIELDS[f"propulsion_thruster_{index}_{key}"] = ("推进装机", f"{index+1} 号推力器 · {label}")
    for axis in "xyz":
        for key, label in (("direction_b_" + axis, "推力方向"), ("location_b_" + axis + "_m", "安装位置")):
            FIELDS[f"propulsion_thruster_{index}_{key}"] = ("推进装机", f"{index+1} 号推力器 · {label} {axis.upper()}")

for device, group in (("imu", "惯性测量单元（IMU）"), ("star_tracker", "星敏感器"), ("magnetometer", "磁强计")):
    for axis, label in (("yaw", "偏航"), ("pitch", "俯仰"), ("roll", "滚转")):
        for prefix, number in (("", 1), ("second_", 2)):
            FIELDS[f"{prefix}{device}_mount_{axis}_deg"] = ("敏感器安装姿态", f"{group} {number} 号 · {label}角")

for prefix, number in (("", 1), ("second_", 2)):
    for axis in "xyz":
        FIELDS[f"{prefix}sun_sensor_normal_b_{axis}"] = ("敏感器安装姿态", f"粗太阳敏感器 {number} 号 · 法线 {axis.upper()}")


def subsystem_field(key):
    wheel = re.fullmatch(r"(rw_.+)_(\d+)", key)
    if wheel and wheel[1] in FIELDS:
        group, label = FIELDS[wheel[1]]
        return group, f"{int(wheel[2]) + 1} 号轮 · {label}"
    return FIELDS.get(key)

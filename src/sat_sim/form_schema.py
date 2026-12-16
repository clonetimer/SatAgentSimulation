"""Schema-driven form contracts for capability-backed TaskSpec creation.

The form schema is a presentation contract, not a second source of truth. All
support, effect, output and default information is derived from the Capability
Registry and the canonical TaskSpec model. Submitted forms still pass through
the deterministic validators before planning or execution.
"""
from __future__ import annotations

import copy
import re
from typing import Any, Mapping

from .capability_backends import select_capability_backend, get_task_capability
from .capability_registry import active_capability_ids, get_capability
from .canonical_transport import task_spec_json
from .task_models import CANONICAL_TASK_SPEC_VERSION, CanonicalTaskSpec, canonicalize_task_spec
from .workbench_catalog import workbench_presentation_catalog
from .subsystem_field_names import subsystem_field

FORM_SCHEMA_VERSION = "sat-sim.capability-form-schema.v2"


CORE_FIELD_METADATA: dict[str, dict[str, str]] = {
    "task.id": {
        "label": "任务标识",
        "description": "任务的机器可读唯一标识，用于生成运行目录和追踪记录。仅使用字母、数字、下划线、点或短横线。",
    },
    "task.name": {
        "label": "任务名称",
        "description": "面向用户显示的任务名称，可使用中文；运行中心将优先显示该名称。",
    },
    "simulation.duration_s": {
        "label": "仿真时长",
        "description": "本次仿真的总持续时间。所有事件起止时间都必须落在该时间范围内。",
    },
    "simulation.sample_s": {
        "label": "输出采样间隔",
        "description": "保存遥测、曲线和结果数据的时间间隔。该值必须大于或等于积分步长，且不能超过仿真时长。",
    },
    "simulation.step_s": {
        "label": "积分步长",
        "description": "动力学或离散模型内部推进的时间步长。步长越小通常越精细，但运行时间和数据量可能增加；不得大于输出采样间隔。",
    },
}

TOKEN_LABELS = {
    "initial": "初始", "final": "最终", "max": "最大", "min": "最小", "nominal": "标称",
    "effective": "有效", "num": "数量", "count": "数量", "duration": "持续时间", "start": "开始",
    "end": "结束", "period": "周期", "sample": "采样", "step": "步长", "profile": "时序配置",
    "wheel": "轮", "wheels": "轮", "reaction": "反作用", "inertia": "转动惯量", "motor": "电机",
    "torque": "力矩", "speed": "转速", "speeds": "转速", "damping": "阻尼", "friction": "摩擦",
    "battery": "电池", "capacity": "容量", "charge": "充电", "discharge": "放电", "efficiency": "效率",
    "soc": "荷电状态", "solar": "太阳阵列", "panel": "帆板", "deployment": "展开", "shadow": "阴影",
    "sun": "太阳", "vector": "矢量", "tracking": "跟踪", "slew": "转动", "rate": "速率",
    "power": "功率", "bus": "平台母线", "payload": "载荷", "adcs": "姿态控制", "comm": "通信",
    "heater": "加热器", "load": "负载", "pdu": "配电单元", "shed": "卸载", "order": "顺序",
    "thermal": "热", "temp": "温度", "temperature": "温度", "ambient": "环境", "sink": "热沉",
    "radiator": "散热器", "area": "面积", "emissivity": "发射率", "conductance": "热导",
    "heat": "热量", "internal": "内部", "node": "节点", "setpoint": "设定值", "hysteresis": "回差",
    "deadband": "死区", "generated": "生成", "downlink": "下行", "queue": "队列", "storage": "存储",
    "backlog": "积压", "raw": "原始", "tx": "发射", "rx": "接收", "gain": "增益", "loss": "损耗",
    "freq": "频率", "noise": "噪声", "slant": "斜距", "range": "距离", "required": "要求",
    "ground": "地面", "station": "站", "altitude": "高度", "inclination": "倾角", "raan": "升交点赤经",
    "arg": "参数", "perigee": "近地点", "true": "真", "anomaly": "近点角", "eccentricity": "偏心率",
    "semi": "半", "major": "长轴", "axis": "轴", "attitude": "姿态", "error": "误差",
    "gyro": "陀螺", "bias": "偏置", "std": "标准差", "star": "星敏感器", "sensor": "传感器",
    "target": "目标", "mode": "模式", "allocation": "分配", "environment": "环境", "torques": "力矩",
    "dropout": "中断", "fuel": "推进剂", "burn": "点火", "requested": "请求", "allows": "允许",
    "observation": "观测", "standby": "待机", "data": "数据", "quality": "质量", "cloud": "云量",
    "pointing": "指向", "mass": "质量", "pressure": "压力", "thrust": "推力", "specific": "比",
    "impulse": "冲量", "fraction": "比例", "enable": "启用", "enabled": "启用", "factor": "系数",
    "threshold": "阈值", "timeout": "超时", "limit": "限制", "coefficient": "系数", "constant": "常数",
}


# Output labels are presentation metadata. Technical field names remain visible
# separately so the UI can be fully Chinese without hiding the data contract.
TOKEN_LABELS.update({
    "qoi": "质量指标", "time": "时间", "index": "序号", "task": "任务", "case": "工况",
    "status": "状态", "active": "激活", "flag": "标志", "measured": "测量", "residual": "残差",
    "applied": "实际施加", "command": "指令", "angular": "角", "omega": "角速度", "momentum": "动量矩",
    "rotational": "转动", "energy": "能量", "saturation": "饱和", "dropout": "中断", "cumulative": "累计",
    "downlinked": "已下行", "dropped": "已丢弃", "stored": "已存储", "overflow": "溢出", "fill": "填充",
    "high": "高", "watermark": "水位", "margin": "裕度", "served": "已供给", "unserved": "未供给",
    "remaining": "剩余", "used": "已用", "total": "总", "mean": "平均", "delta": "变化量",
    "radius": "轨道半径", "position": "位置", "velocity": "速度", "force": "力", "central": "中心",
    "gravity": "引力", "drag": "大气阻力", "srp": "太阳光压", "j2": "J2项", "magnetic": "磁场",
    "field": "场", "norm": "模", "elevation": "仰角", "access": "可见", "view": "视场内",
    "frame": "坐标系", "aligned": "已对齐", "conservation": "守恒", "balance": "平衡", "relative": "相对",
    "removed": "移除", "basis": "依据", "structural": "结构", "physical": "物理", "numerical": "数值",
    "mission": "任务", "success": "成功", "score": "评分", "runtime": "运行时", "triggered": "已触发",
    "recovery": "恢复", "mutation": "参数修改", "execution": "执行", "count": "数量", "reference": "参考",
    "blueprint": "蓝图", "benchmark": "基准验证", "graph": "连接图", "gate": "门禁", "metadata": "元数据",
    "native": "原生", "proxy": "代理", "coupling": "耦合", "bridge": "桥接", "exercised": "已执行",
    "state": "状态", "health": "健康", "cold": "低温", "hot": "高温", "full": "已满",
    "initial": "初始", "final": "最终", "max": "最大", "min": "最小", "abs": "绝对值",
    "settled": "稳定", "transition": "切换", "duty": "占空", "fraction": "比例", "error": "误差",
    "control": "控制", "pointing": "指向", "attitude": "姿态", "rate": "角速度", "sensor": "传感器",
    "gyro": "陀螺", "reaction": "反作用", "wheel": "轮", "rw": "反作用轮", "fsw": "飞行软件",
    "environment": "环境", "power": "功率", "battery": "电池", "solar": "太阳阵列", "loads": "负载",
    "thermal": "热控", "heater": "加热器", "radiator": "散热器", "temperature": "温度", "temp": "温度",
    "comm": "通信", "data": "数据", "storage": "存储", "queue": "队列", "link": "链路", "tx": "发射机",
    "ground": "地面站", "payload": "载荷", "propulsion": "推进", "propellant": "推进剂", "thrust": "推力",
    "burn": "点火", "orbit": "轨道", "altitude": "高度", "raan": "升交点赤经", "spacecraft": "航天器",
    "label": "状态标签", "effect": "效果", "target": "目标", "requested": "请求", "effective": "有效",
    "nominal": "标称", "efficiency": "效率", "capacity": "容量", "storage": "储能", "shunt": "分流",
    "dissipated": "耗散", "generated": "已生成", "incidence": "入射", "shadow": "阴影", "deployment": "展开",
    "panel": "帆板", "array": "阵列", "normal": "法向", "vector": "矢量", "eclipse": "食",
    "umbra": "本影", "penumbra": "半影", "specific": "比", "step": "单步", "internal": "内部",
    "integral": "积分", "pid": "PID", "electrical": "电能", "heat": "热量", "reject": "散热",
    "area": "面积", "degradation": "退化", "fault": "故障", "allows": "允许", "raw": "原始",
    "ebn0": "每比特能量噪声比", "range": "距离", "speed": "速度", "torque": "力矩",
    "damping": "阻尼", "inertia": "转动惯量", "bn": "本体系B相对惯性参考系N", "b": "本体系B", "n": "惯性参考系N",
    "x": "X轴", "y": "Y轴", "z": "Z轴", "rad": "弧度", "rpm": "转每分钟", "deg": "度",
    "bps": "比特率", "bits": "比特", "w": "功率", "wh": "能量", "j": "能量", "kg": "质量",
    "m": "距离", "s": "时间", "nm": "力矩", "nms": "动量矩", "m2": "面积", "t": "磁感应强度",
    "instrument": "仪器", "off": "关闭", "feed": "供给", "failure": "失效", "performance": "性能",
    "generation": "生成", "distribution": "配电", "heating": "加热", "rejection": "排热", "or": "或",
    "throughput": "吞吐量", "surface": "表面", "contamination": "污染", "open": "开路",
    "circuit": "回路", "gimbal": "万向节", "stuck": "卡滞", "growth": "增长", "decay": "衰减",
    "leak": "泄漏", "tracking": "跟踪", "gover": "地面站", "tdrift": "时钟漂移",
    "jamming": "干扰", "erosion": "衰减", "bad": "坏", "block": "块", "sensitivity": "灵敏度",
    "pixel": "像元", "responsivity": "响应度", "channel": "通道", "trip": "跳闸",
    "contact": "触点", "resistance": "电阻", "overload": "过载", "blinding": "致盲",
    "centroid": "质心", "false": "虚假", "eclipse": "食", "runaway": "失控",
    "valve": "阀门", "closed": "关闭", "isp": "比冲", "amplifier": "放大器", "output": "输出",
})


EFFECT_LABELS_ZH: dict[str, tuple[str, str]] = {
    "surface_contamination": ("天线表面污染", "降低天线有效增益。"),
    "pointing_bias_drift": ("天线指向偏差增大", "增大波束离轴角。"),
    "capacity_loss_pct": ("蓄电池容量衰减", "按百分比降低有效储能上限。"),
    "internal_resistance_increase_pct": ("蓄电池内阻增大", "按百分比增大等效内阻。"),
    "gimbal_friction_growth": ("框架摩擦增大", "观察框架转速和输出力矩的变化。"),
    "momentum_loss": ("转子角动量下降", "降低控制力矩陀螺的可用角动量。"),
    "throughput_decay": ("队列吞吐量下降", "降低队列可用下传速率。"),
    "packet_error_growth": ("队列有效容量下降", "以可用容量损失等效表示包错误增长。"),
    "pressure_decay": ("贮箱压力衰减", "降低实际供给压力及可用流量，仪表偏差单独计算。"),
    "outlet_aging": ("贮箱出口老化", "降低出口可供流量。"),
    "gover_tdrift": ("地面站接收性能下降", "以最大接收距离缩短等效表示。"),
    "pointing_accuracy_drift": ("地面站跟踪精度下降", "以最低可用仰角升高等效表示。"),
    "heating_efficiency_decay": ("加热效率下降", "同一输入功率下加热量减少。"),
    "resistance_drift": ("加热器电阻漂移", "观察等效电阻变化对加热功率的影响。"),
    "bias_drift": ("零偏漂移", "增大测量偏差。"),
    "noise_density_growth": ("陀螺噪声密度增大", "增大随机测量噪声。"),
    "margin_erosion": ("链路余量下降", "降低可用链路余量。"),
    "noise_figure_growth": ("接收噪声增大", "增大等效噪声温度。"),
    "scale_factor_drift": ("磁强计比例因子漂移", "改变测得磁场分量的比例。"),
    "capacity_loss": ("存储可用容量下降", "降低可写入的数据总量。"),
    "bit_error_growth": ("存储写入性能下降", "以写入速率下降等效表示误码增长。"),
    "sensitivity_decay": ("灵敏度下降", "降低有效信号响应。"),
    "dark_current_growth": ("暗电流增大", "观察有效观测数据率的变化。"),
    "contact_resistance_growth": ("配电触点电阻增大", "以配电损失增加等效表示。"),
    "voltage_regulation_drift": ("母线稳压性能下降", "以母线可供功率下降等效表示。"),
    "load_drift": ("负载功率漂移", "改变负载的实际需求功率。"),
    "efficiency_decay": ("负载效率下降", "增加维持相同输出所需的输入功率。"),
    "efficiency_loss_pct": ("太阳电池阵效率下降", "按百分比降低发电效率。"),
    "radiation_damage_factor": ("太阳电池阵辐照损伤", "降低太阳电池阵可用输出。"),
    "centroid_noise_growth": ("星敏感器质心噪声增大", "增大姿态测量随机误差。"),
    "boresight_drift": ("星敏感器视轴漂移", "使测量姿态逐渐偏离真实姿态。"),
    "thermal_resistance_growth": ("热阻增大", "改变热节点的等效温升。"),
    "heat_capacity_drift": ("热容漂移", "改变热节点的温度响应速度。"),
    "isp_decay": ("推力器比冲下降", "降低单位推进剂质量产生的冲量。"),
    "thrust_coefficient_drift": ("推力系数漂移", "改变实际输出推力。"),
    "output_power_decay": ("射频输出功率下降", "降低发射机输出功率。"),
    "quality_or_rate_degradation": ("观测质量与数据率下降", "降低数据生成率并增大等效指向误差。"),
    "performance_degradation": ("推进性能下降", "降低推进分系统的可用推力。"),
    "radiator_degradation_factor": ("散热器排热能力下降", "按剩余比例计算实际散热功率。"),
    "solar_panel_efficiency_loss": ("太阳电池阵效率下降", "按损失比例降低发电功率。"),
    "thermal_radiator_rejection_loss": ("散热器排热能力下降", "按损失比例降低排热功率。"),
    "power_safe_mode_threshold": ("低电量保护门限", "指定触发电源保护的荷电状态门限。"),
    "rw_jamming": ("反作用轮卡滞", "指定反作用轮在事件生效期间停止响应力矩，并将对应轮速约束为零。"),
    "reaction_wheel_speed_limit": ("反作用轮达到速度限制", "运行约束事件：指定反作用轮达到或采用更低的速度上限，不表示部件发生故障。"),
    "rw_speed_saturation": ("反作用轮达到速度限制（旧标识兼容）", "旧版兼容标识；保存时会规范化为 reaction_wheel_speed_limit。"),
    "rw_motor_failure": ("反作用轮电机失效", "指定反作用轮失去驱动力矩，轮体可继续惯性转动。"),
    "gimbal_stuck": ("框架卡滞", "故障期间框架保持当前角度。"),
    "wheel_drive_fault": ("飞轮驱动失效", "故障期间飞轮驱动力矩归零。"),
    "rate_limit_fault": ("框架速率限制异常", "按设定比例削减框架速率指令。"),
    "bias_step": ("陀螺零偏突变", "向选定陀螺轴叠加有符号偏置。"),
    "axis_dropout": ("单轴掉测", "故障期间选定轴输出归零。"),
    "noise_burst": ("陀螺噪声突增", "向选定陀螺轴叠加独立的零均值高斯噪声。"),
    "axis_bias": ("单轴偏置", "向选定磁场测量轴叠加有符号偏置。"),
    "blinding": ("致盲", "受故障影响的星敏样本标为无效。"),
    "dropout": ("掉测", "受故障影响的星敏样本标为无效。"),
    "misalignment": ("安装失准", "对姿态测量的第一 MRP 分量施加固定偏移。"),
    "false_eclipse": ("误报遮挡", "故障期间将测得光照置零。"),
    "cell_failure": ("感光单元失效", "按指定损失比例削弱感光响应。"),
    "contamination": ("表面污染", "按指定透光比例削弱入射光。"),
    "valve_stuck_closed": ("阀门卡闭", "故障期间阀门保持关闭，停止产生新的推力。"),
    "valve_stuck_open": ("阀门卡开", "故障期间阀门保持开启，即使没有点火请求。"),
    "nozzle_blockage": ("喷管堵塞", "按指定剩余比例降低有效推力。"),
    "leak": ("推进剂泄漏", "故障期间按设定流量额外损失推进剂。"),
    "outlet_blockage": ("贮箱出口堵塞", "按指定剩余比例降低出口流量。"),
    "pressure_sensor_fault": ("压力传感器故障", "改变测得压力，保留贮箱实际压力。"),
    "solar_panel_failure": ("阵板失效", "指定数量的阵板停止发电。"),
    "solar_panel_degradation": ("阵板性能突降", "按剩余发电比例降低阵列输出。"),
    "deployment_failure": ("展开失败", "按剩余展开比例限制参与发电的阵面。"),
    "open_circuit": ("蓄电池开路", "断开蓄电池充放电通路。"),
    "sudden_capacity_loss": ("蓄电池容量骤降", "在故障时刻降低可用容量，损失持续至仿真结束。"),
    "channel_trip": ("支路跳闸", "断开目标支路。故障结束后可按配电恢复策略重新供电。"),
    "over_current": ("支路过流", "增加目标支路的功率请求，触发支路限功率或母线卸载。"),
    "switch_stuck": ("支路开关卡滞", "把目标开关卡在接通或断开位置。过载保护仍可切断支路。"),
    "overload": ("负载过载", "幅值从 0 到 1，对应额外需求从 0 到标称功率的 2 倍。"),
    "open_load": ("负载断路", "故障期间负载功率需求归零。"),
    "intermittent_load": ("负载间歇断路", "每个周期先断开、再恢复。初始相位时间表示故障开始时在周期内已走过的时间。"),
    "stuck_off": ("加热器卡在断开", "故障期间实际加热功率归零。"),
    "stuck_on": ("加热器卡在接通", "故障期间持续加热。"),
    "relay_chatter": ("加热继电器抖动（功率等效）", "用平均功率表示抖动。加热期间可用功率降至额定值的 55%。"),
    "thermal_runaway": ("热节点异常发热", "幅值从 0 到 1，对应额外热输入从 0 到正常热输入的 4 倍。"),
    "sensor_bias": ("温度测量偏置", "幅值从 0 到 1，对应测温偏高 0 到 20 °C。"),
    "blocked_heat_path": ("导热路径受阻", "按幅值延长热响应时间，并增大同等热输入下的稳态温升。"),
    "instrument_off": ("载荷仪器停机", "暂停观测，数据生成率降为零。"),
    "pointing_limit": ("观测指向超限", "增大等效指向误差，触发观测门限。"),
    "pixel_dropout": ("像元失效", "幅值表示失效像元比例，观测质量随有效像元减少而降低。"),
    "blur": ("成像模糊", "按高斯点扩散宽度计算奈奎斯特频率处的对比度衰减，保持真实指向。"),
    "radiation_hit": ("辐射扰动", "叠加等效噪声功率，观测质量低于门限时停止生成有效数据。"),
    "responsivity_decay": ("感光响应衰减", "按退化量降低相对响应与信噪比。按帧采集时保留每帧数据量。"),
    "noise_growth": ("噪声增大", "按退化量增加等效噪声功率，降低相对信噪比。"),
    "pointing_loss": ("天线指向偏离", "按波束宽度和幅值增大离轴角。"),
    "feed_open": ("馈线开路", "将有效峰值增益降低 80 dB。"),
    "gain_drop": ("天线增益下降", "幅值从 0 到 1，对应增益损失 0 到 20 dB。"),
    "power_amplifier_fault": ("射频功放输出下降", "按幅值降低有效发射功率。"),
    "frequency_drift_fault": ("载波频偏", "接收端补偿后剩余的频差使基带相位旋转。比较测试帧译码前后的误码率，发射速率上限保持不变。"),
    "frequency_stability_drift": ("频率稳定性下降", "残余频偏按退化程度增大，单机试验每帧起始相位对齐。"),
    "signal_loss": ("发射信号中断", "中断发射，恢复时按发射机启动延时重新就绪。"),
    "tracking_loss": ("地面站跟踪中断", "故障期间停用本模型的站点可见与接收输出。"),
    "weather_fade": ("气象衰减（距离等效）", "按幅值缩短地面站最大有效接收距离。"),
    "receiver_outage": ("地面接收机停机", "故障期间停用本模型的站点可见与接收输出。"),
    "jamming": ("链路干扰（损耗等效）", "幅值从 0 到 1，对应附加链路损耗 0 到 30 dB。"),
    "fade": ("链路衰落", "幅值从 0 到 1，对应附加链路损耗 0 到 18 dB。"),
    "antenna_mispointing": ("天线失准（损耗等效）", "幅值从 0 到 1，对应附加链路损耗 0 到 12 dB。"),
    "bad_block": ("存储坏块", "降低有效存储容量，分区按相同比例变化。"),
    "read_only": ("存储进入只读", "暂停写入，保留现有数据的读取。"),
    "corruption": ("写入数据损坏（速率等效）", "按幅值降低有效写入速率。"),
    "overflow": ("队列溢出（容量缩减）", "降低有效容量，由当前溢出策略处理超出部分。"),
    "read_stall": ("队列读出停滞", "暂停从队列下传，仍可接收新数据。"),
    "priority_inversion": ("队列优先级反转", "严格优先级多队列按相反顺序调度。单队列或其他调度方式用速率下降表示。"),
    "friction_increase_pct": ("反作用轮摩擦增大", "增大整组反作用轮的等效阻尼，使相同力矩下的转速响应减弱。"),
    "bearing_wear_factor": ("反作用轮轴承磨损", "降低反作用轮有效力矩和最高转速，并增加等效阻尼。"),
    "adcs_star_tracker_dropout": ("星敏掉测", "在指定时间窗内将星敏测量置为无效，结束后恢复。"),
    "adcs_imu_unit_loss": ("惯性测量单元信号中断", "指定单元暂时无法参与角速度融合，保留原有启用状态和主用设置。"),
    "adcs_star_unit_dropout": ("单台星敏感器掉测", "指定星敏感器暂时无法参与姿态融合，其他可用星敏感器仍可工作。"),
    "gyro_bias_step": ("陀螺偏置突变", "在闭环控制测量链中叠加三轴陀螺偏置增量。"),
    "gyro_noise_increase": ("陀螺噪声增大", "在闭环控制测量链中按倍数提高陀螺测量噪声。"),
    "adcs_cmg_gimbal_stuck": ("CMG 框架卡滞", "指定框架停止转动，转子仍保留角动量。"),
    "adcs_cmg_rate_loss": ("CMG 框架驱动能力下降", "按比例降低指定框架的驱动速率，保留原有限速。"),
    "adcs_mtb_coil_open": ("磁棒线圈开路", "指定磁棒的实际磁矩归零。"),
    "adcs_mtb_coil_short": ("磁棒线圈短路", "按剩余磁矩上限模拟短路后的出力下降。"),
    "adcs_mtb_capacity_loss": ("磁棒磁矩能力下降", "按比例降低指定磁棒的可用磁矩上限。"),
    "adcs_rw_jamming": ("反作用轮卡滞", "对指定反作用轮施加制动力矩。"),
    "adcs_reaction_wheel_speed_limit": ("反作用轮达到速度限制", "限制闭环控制中指定反作用轮的最高转速。"),
    "adcs_rw_speed_saturation": ("ADCS反作用轮达到速度限制（旧标识兼容）", "旧版兼容标识；保存时会规范化为 adcs_reaction_wheel_speed_limit。"),
    "adcs_rw_motor_failure": ("反作用轮电机失效", "将指定反作用轮的可用驱动力矩清零。"),
    "adcs_rw_torque_authority_loss": ("反作用轮可用力矩下降", "按剩余比例降低指定反作用轮的最大输出力矩。"),
    "adcs_gyro_bias_step": ("ADCS陀螺偏置突变", "在闭环控制测量链中叠加陀螺偏置。"),
    "adcs_gyro_noise_increase": ("ADCS陀螺噪声增大", "在闭环控制测量链中提高陀螺噪声幅度。"),
    "adcs_rw_friction_increase": ("ADCS反作用轮摩擦退化", "增加反作用轮等效摩擦阻尼，影响轮速与姿态控制响应。"),
    "transmitter_rate_loss": ("发射机数据率下降", "按幅值降低发射机的节点数据率。幅值为 1 时降至原值的 35%。"),
    "transmitter_rate_degradation": ("发射机数据率退化", "随仿真时间逐步降低官方 SimpleTransmitter 的 nodeBaudRate 输入；不代表 RF 功率、链路裕度或地面站过站模型。"),
    "generation_storage_distribution_failure": ("发电、储能与配电组合故障", "按预设同时降低太阳电池阵输出和电池容量、限制放电，并触发载荷支路保护与负载过载。"),
    "eps_branch_trip": ("配电支路跳闸", "断开所选支路上的全部负载。故障解除后按供电条件和配电恢复策略重新供电。"),
    "thrust_or_feed_failure": ("推进剂供给受限", "通过阀门关闭模拟推进剂供给中断。请将故障时段与点火时段重叠。"),
    "heating_or_rejection_failure": ("加热与散热同时失效", "故障期间关闭加热输出，并使散热器有效排热能力归零。"),
    "instrument_failure": ("载荷仪器失效", "故障期间阻断载荷观测和业务数据生成。"),
    "payload_instrument_off": ("载荷仪器停机", "暂时禁止整星执行载荷观测，故障结束后按任务请求恢复。"),
    "comm_data_downlink_link_loss": ("星地下行链路中断", "暂时禁止业务数据下传，星上存储继续按任务配置工作。"),
    "eps_battery_capacity_loss": ("蓄电池有效容量下降", "故障期间按剩余比例限制电池容量，已损失的储电量不会随容量上限恢复而补回。"),
    "energy_margin_degradation": ("电源裕度下降", "受控组合退化场景：电池有效容量与太阳阵列输出随时间退化；不代表所有EPS退化机理均已独立建模。"),
    "rw_friction_degradation": ("反作用轮摩擦退化", "整星统一运行图中对指定反作用轮施加附加等效黏性阻尼，并由有效阻尼与轮速遥测验证。"),
    "propulsion_thruster_ignition_failure": ("推进器点火失败", "计划燃烧时窗内抑制官方推进器点火指令；通过命令时长、推力、推进剂消耗和轨道响应验证。"),
    "propulsion_thruster_valve_stuck_closed": ("推力器阀门卡闭", "指定推力器停止出力，其他推力器按原计划工作。"),
    "propulsion_thruster_thrust_loss": ("推力器推力衰减", "降低指定推力器的可用推力和推进剂流量，保留点火时序。"),
    "propulsion_burn_impulse_loss": ("推进燃烧冲量退化", "按剩余冲量比例缩短计划燃烧脉宽；不改变官方推进器模型，直接核对命令、推力、耗剂和轨道响应。"),
}


EFFECT_LABELS_ZH.update({
    "mtb_coil_open": ("磁力矩器线圈开路", "二值故障：指定轴线圈不再产生磁矩。"),
    "mtb_communication_loss": ("磁力矩器指令通信中断", "二值故障：事件期间磁力矩器不再接收新的磁矩指令。"),
    "mtb_coil_short": ("磁力矩器线圈短路", "降低指定轴可用磁矩上限，模拟线圈短路后的输出能力下降。"),
    "mtb_dipole_capacity_loss": ("磁力矩器磁矩能力退化", "按剩余能力比例降低磁力矩器可用磁矩上限。"),
    "mtb_response_lag_increase": ("磁力矩器响应迟滞增加", "放大磁力矩器一阶响应时间常数。"),
    "radiator_rejection_loss": ("散热器排热能力丧失", "按剩余能力比例降低散热器最大排热功率。"),
    "radiator_surface_contamination": ("散热器表面污染", "降低散热器有效发射率，影响辐射排热能力。"),
    "radiator_emissivity_decay": ("散热器发射率退化", "随退化事件降低散热器有效发射率。"),
    "radiator_area_degradation": ("散热器有效面积退化", "按面积损失比例降低有效辐射面积。"),
})


EVENT_FIELD_SCHEMAS: dict[str, dict[str, Any]] = {
    "capacity_loss_pct": {
        "magnitude_applicable": False,
        "instructions": "按容量损失百分比降低有效储能上限。事件解除后，已损失的储能不会自动补回。",
        "parameters": [{"name": "value_pct", "label": "容量损失", "type": "number", "unit": "%", "minimum": 0.0, "maximum": 100.0, "default": 30.0, "description": "有效容量相对标称容量的损失百分比。"}],
    },
    "internal_resistance_increase_pct": {
        "magnitude_applicable": False,
        "instructions": "在事件期间按内阻增加百分比调整电池的等效效率。",
        "parameters": [{"name": "value_pct", "label": "内阻增加", "type": "number", "unit": "%", "minimum": 0.0, "default": 30.0, "description": "等效内阻相对标称值的增加百分比。"}],
    },
    "efficiency_loss_pct": {
        "magnitude_applicable": False,
        "instructions": "在事件期间按效率损失百分比降低太阳电池阵输出功率。",
        "parameters": [{"name": "value_pct", "label": "效率损失", "type": "number", "unit": "%", "minimum": 0.0, "maximum": 100.0, "default": 20.0, "description": "太阳阵列转换效率损失百分比。"}],
    },
    "radiation_damage_factor": {
        "magnitude_applicable": False,
        "instructions": "使用0到1的辐射损伤因子描述太阳阵列退化；0表示无损伤，1表示最大损伤。",
        "parameters": [{"name": "factor", "label": "辐射损伤因子", "type": "number", "unit": "ratio", "minimum": 0.0, "maximum": 1.0, "default": 0.2, "description": "用于降低太阳阵列有效输出的损伤因子。"}],
    },
    "pdu_efficiency_loss_pct": {
        "magnitude_applicable": False,
        "instructions": "使用效率损失百分比描述配电单元退化；该能力按仿真开始时的构建参数生效。",
        "parameters": [{"name": "value_pct", "label": "PDU效率损失", "type": "number", "unit": "%", "minimum": 0.0, "maximum": 100.0, "default": 10.0, "description": "配电效率相对标称值的损失百分比。"}],
    },
    "radiator_degradation_factor": {
        "magnitude_applicable": False,
        "instructions": "填写散热能力保留比例；1表示无退化，0表示无有效辐射散热能力。",
        "parameters": [{"name": "factor", "label": "散热能力保留比例", "type": "number", "unit": "ratio", "minimum": 0.0, "maximum": 1.0, "default": 0.8, "description": "乘到散热器辐射热流上的有效比例。"}],
    },
    "comm_tx_power_loss_pct": {
        "magnitude_applicable": False,
        "instructions": "填写发射功率损失百分比；该基础通信能力按仿真开始时的参数生效。",
        "parameters": [{"name": "value_pct", "label": "发射功率损失", "type": "number", "unit": "%", "minimum": 0.0, "maximum": 100.0, "default": 30.0, "description": "有效发射功率的损失百分比。"}],
    },
    "eps_branch_trip": {
        "magnitude_applicable": False,
        "instructions": "选择已接入负载的支路。常通母线不参与跳闸。",
        "parameters": [{"name": "branch", "label": "目标支路", "type": "string", "default": "payload",
                        "enum": ["heater", "comm", "payload", "adcs"],
                        "enum_labels": {"heater": "加热器", "comm": "通信", "payload": "载荷", "adcs": "姿控"}}],
    },
    "generation_storage_distribution_failure": {
        "magnitude_applicable": False,
        "instructions": "受控EPS组合故障包含电池、太阳阵列、PDU载荷通道和负载效应。PDU通道跳闸是二值保护动作，不提供部分跳闸严重度；因此不显示 magnitude 调节。故障开始和结束时间仍可配置。",
    },
    "energy_margin_degradation": {
        "magnitude_applicable": True,
        "default_magnitude": 0.2,
        "instructions": "magnitude 为归一化退化强度，缩放电池有效容量与太阳阵列输出的连续退化速率；0 表示不施加退化，1 表示配置的完整退化强度。",
    },
    "blur": {
        "magnitude_applicable": True, "default_magnitude": 1.0,
        "parameters": [{"name": "sigma_px", "label": "点扩散标准差", "type": "number",
                        "unit": "px", "minimum": 0.0, "maximum": 100., "default": 1.0}],
    },
    "frequency_drift_fault": {
        "magnitude_applicable": False,
        "parameters": [{"name": "offset_hz", "label": "残余频偏", "type": "number", "unit": "Hz",
                        "minimum": -1000000, "maximum": 1000000, "default": 1000.0}],
    },
    "frequency_stability_drift": {
        "magnitude_applicable": True, "default_magnitude": 0.2,
        "parameters": [{"name": "offset_scale_hz", "label": "单位退化量对应频偏", "type": "number",
                        "unit": "Hz", "minimum": -1000000, "maximum": 1000000, "default": 10000.0},
                       {"name": "rate_per_s", "label": "每秒退化比例", "type": "number",
                        "minimum": 0., "default": 0.01}],
    },
    "transmitter_rate_loss": {
        "magnitude_applicable": True,
        "default_magnitude": 1.0,
        "instructions": "magnitude 为归一化故障严重度，按标称数据率到受控故障数据率之间插值。该事件只作用于官方 SimpleTransmitter.nodeBaudRate，不代表RF输出功率或链路中断。",
    },
    "transmitter_rate_degradation": {
        "magnitude_applicable": True,
        "default_magnitude": 0.2,
        "instructions": "magnitude 为归一化退化强度，缩放官方 SimpleTransmitter.nodeBaudRate 的时间退化速率；不代表RF功率、链路裕度或存储坏块。",
    },
    "comm_tx_gain_loss_db": {
        "magnitude_applicable": False,
        "instructions": "填写发射天线增益损失，运行时从标称增益中扣除。",
        "parameters": [{"name": "loss_db", "label": "发射增益损失", "type": "number", "unit": "dB", "minimum": 0.0, "default": 3.0, "description": "相对标称发射增益的损失。"}],
    },
    "comm_misc_loss_increase_db": {
        "magnitude_applicable": False,
        "instructions": "填写额外链路杂散损耗，运行时叠加到标称损耗。",
        "parameters": [{"name": "increase_db", "label": "附加杂散损耗", "type": "number", "unit": "dB", "minimum": 0.0, "default": 3.0, "description": "在链路预算中增加的损耗。"}],
    },
    "comm_storage_capacity_loss_pct": {
        "magnitude_applicable": False,
        "instructions": "填写星上通信数据存储容量损失百分比。",
        "parameters": [{"name": "value_pct", "label": "存储容量损失", "type": "number", "unit": "%", "minimum": 0.0, "maximum": 100.0, "default": 25.0, "description": "有效数据存储容量相对标称值的损失百分比。"}],
    },
    "rw_jamming": {
        "magnitude_applicable": False,
        "instructions": "二值故障：事件生效即表示目标轮完全卡滞，不需要填写幅值。请选择轮号并设置时间窗。",
        "parameters": [
            {"name": "wheel_index", "label": "目标轮号", "type": "integer", "minimum": 0, "maximum": 7, "default": 0, "description": "从0开始编号；0表示1号反作用轮。"},
        ],
    },
    "adcs_cmg_gimbal_stuck": {"magnitude_applicable": False, "parameters": [
        {"name": "unit", "label": "CMG 编号", "type": "integer", "minimum": 1, "maximum": 4, "default": 1},
    ]},
    "adcs_cmg_rate_loss": {"magnitude_applicable": False, "parameters": [
        {"name": "unit", "label": "CMG 编号", "type": "integer", "minimum": 1, "maximum": 4, "default": 1},
        {"name": "remaining_ratio", "label": "剩余能力比例", "type": "number", "minimum": 0., "maximum": 1., "default": 0.3},
    ]},
    "adcs_mtb_coil_open": {"magnitude_applicable": False, "parameters": [
        {"name": "unit", "label": "磁棒编号", "type": "integer", "minimum": 1, "maximum": 3, "default": 1},
    ]},
    "adcs_mtb_coil_short": {"magnitude_applicable": False, "parameters": [
        {"name": "unit", "label": "磁棒编号", "type": "integer", "minimum": 1, "maximum": 3, "default": 1},
        {"name": "remaining_ratio", "label": "剩余能力比例", "type": "number", "minimum": 0., "maximum": 1., "default": 0.3},
    ]},
    "adcs_mtb_capacity_loss": {"magnitude_applicable": False, "parameters": [
        {"name": "unit", "label": "磁棒编号", "type": "integer", "minimum": 1, "maximum": 3, "default": 1},
        {"name": "remaining_ratio", "label": "剩余能力比例", "type": "number", "minimum": 0., "maximum": 1., "default": 0.3},
    ]},
    "adcs_rw_jamming": {
        "magnitude_applicable": False,
        "instructions": "二值故障：事件生效即表示目标轮完全卡滞。幅值字段不适用，旧任务中的幅值会被忽略。",
        "parameters": [
            {"name": "wheel_index", "label": "目标轮号", "type": "integer", "minimum": 0, "maximum": 3, "default": 0, "description": "从0开始编号；构型为三正交轮时可选0~2，四轮构型可选0~3。"},
            {"name": "brake_torque_nm", "label": "卡滞制动力矩", "type": "number", "unit": "N*m", "minimum": 0.0, "maximum": 0.2, "default": 0.2, "description": "卡滞期间作用于目标轮的有界反向制动力矩。"},
        ],
    },
    "rw_motor_failure": {
        "magnitude_applicable": False,
        "instructions": "二值故障：事件生效即表示目标轮电机完全失效。部分力矩能力下降应建模为退化，而不是故障幅值。",
        "parameters": [{"name": "wheel_index", "label": "目标轮号", "type": "integer", "minimum": 0, "maximum": 7, "default": 0, "description": "从0开始编号。"}],
    },
    "adcs_rw_motor_failure": {
        "magnitude_applicable": False,
        "instructions": "目标轮电机在事件期间完全失去驱动力矩。部分降额请选择「反作用轮可用力矩下降」。",
        "parameters": [
            {"name": "wheel_index", "label": "目标轮号", "type": "integer", "minimum": 0, "maximum": 3, "default": 0, "description": "从0开始编号。"},
        ],
    },
    "adcs_rw_torque_authority_loss": {
        "magnitude_applicable": False,
        "instructions": "性能退化：使用0到1的剩余力矩比例描述目标轮仍可提供的力矩权限；0表示无可用力矩，1表示标称能力。",
        "parameters": [
            {"name": "wheel_index", "label": "目标轮号", "type": "integer", "minimum": 0, "maximum": 3, "default": 0, "description": "从0开始编号。"},
            {"name": "torque_scale", "label": "剩余力矩比例", "type": "number", "unit": "ratio", "minimum": 0.0, "maximum": 1.0, "default": 0.5, "description": "事件生效期间有效最大力矩相对标称值的比例。"},
        ],
    },
    "adcs_star_tracker_dropout": {"magnitude_applicable": False, "instructions": "设置掉测开始和结束时刻。"},
    "adcs_imu_unit_loss": {"magnitude_applicable": False, "parameters": [
        {"name": "unit", "label": "惯性测量单元编号", "type": "integer", "minimum": 1, "maximum": 2, "default": 1},
    ]},
    "adcs_star_unit_dropout": {"magnitude_applicable": False, "parameters": [
        {"name": "unit", "label": "星敏感器编号", "type": "integer", "minimum": 1, "maximum": 2, "default": 1},
    ]},
    "gyro_bias_step": {
        "magnitude_applicable": False,
        "instructions": "故障：在事件时间窗内叠加陀螺三轴偏置增量。使用 bias_step_deg_s，不使用通用幅值。",
        "parameters": [{"name": "bias_step_deg_s", "label": "陀螺偏置增量", "type": "vector3_or_number", "unit": "deg/s", "default": [0.2, 0.0, 0.0], "description": "叠加到官方 IMU 测量角速度的三轴偏置增量，可填写单值或三轴数组。"}],
    },
    "gyro_noise_increase": {
        "magnitude_applicable": False,
        "instructions": "退化：在事件时间窗内提高陀螺白噪声。使用 noise_scale，必须不小于1。",
        "parameters": [{"name": "noise_scale", "label": "噪声放大倍数", "type": "number", "minimum": 1.0, "maximum": 1000.0, "default": 10.0, "description": "将基准陀螺白噪声标准差放大的倍数。"}],
    },
    "adcs_gyro_bias_step": {
        "magnitude_applicable": False,
        "instructions": "使用偏置增量描述故障强度，不使用通用0~1幅值。可填写单值或三轴数组。",
        "parameters": [{"name": "bias_deg_s", "label": "偏置增量", "type": "vector3_or_number", "unit": "deg/s", "default": [0.1, 0.0, 0.0], "description": "叠加到陀螺测量值的偏置增量。"}],
    },
    "adcs_gyro_noise_increase": {
        "magnitude_applicable": False,
        "instructions": "使用噪声倍数描述退化程度。例如10表示噪声标准差放大到标称值的10倍。",
        "parameters": [{"name": "noise_multiplier", "label": "噪声放大倍数", "type": "number", "minimum": 1.0, "default": 10.0, "description": "必须不小于1。"}],
    },
    "adcs_rw_friction_increase": {
        "magnitude_applicable": False,
        "instructions": "使用等效摩擦力矩描述退化，不使用通用0~1幅值。",
        "parameters": [
            {"name": "wheel_index", "label": "目标轮号", "type": "integer", "minimum": 0, "maximum": 3, "default": 0, "description": "从0开始编号。"},
            {"name": "drag_torque_nm", "label": "附加等效摩擦力矩", "type": "number", "unit": "N*m", "minimum": 0.0, "default": 0.002, "description": "事件生效后施加到目标轮、方向与轮速相反的等效阻力矩。"},
        ],
    },
    "power_safe_mode_threshold": {"magnitude_applicable": False, "parameters": [
        {"name": "soc_threshold", "label": "荷电状态门限", "type": "number", "minimum": 0., "maximum": 1., "default": 0.3},
    ]},
    "reaction_wheel_speed_limit": {"magnitude_applicable": False, "parameters": [
        {"name": "wheel_index", "label": "目标轮号", "type": "integer", "minimum": 0, "maximum": 7, "default": 0},
        {"name": "max_speed_rad_s", "label": "最高转速", "type": "number", "unit": "rad/s", "minimum": 0.001, "default": 5.0},
    ]},
    "adcs_reaction_wheel_speed_limit": {
        "magnitude_applicable": False,
        "instructions": "运行约束：直接填写新的绝对转速上限，不使用故障幅值；请结合目标轮当前转速设置约束值。",
        "parameters": [
            {"name": "wheel_index", "label": "目标轮号", "type": "integer", "minimum": 0, "maximum": 3, "default": 0, "description": "从0开始编号。"},
            {"name": "max_speed_rad_s", "label": "约束后的最高转速", "type": "number", "unit": "rad/s", "minimum": 0.001, "default": 5.0, "description": "事件生效期间目标轮允许的最大绝对转速；若要触发超速制动，应低于当前轮速。"},
        ],
    },
    "rw_friction_degradation": {
        "magnitude_applicable": False,
        "instructions": "性能退化：对目标反作用轮施加附加等效黏性阻尼。使用 drag_nms，不使用通用幅值。",
        "parameters": [
            {"name": "wheel_index", "label": "目标轮号", "type": "integer", "minimum": 0, "maximum": 3, "default": 0, "description": "从0开始编号。"},
            {"name": "drag_nms", "label": "附加等效阻尼", "type": "number", "unit": "N*m*s", "minimum": 0.0, "default": 0.012, "description": "目标轮附加等效黏性阻尼系数。"},
        ],
    },
    "propulsion_thruster_valve_stuck_closed": {
        "magnitude_applicable": False,
        "instructions": "按装机编号选择推力器。解除后仅在仍有点火请求时恢复出力。",
        "parameters": [{"name": "unit", "label": "推力器编号", "type": "integer", "minimum": 1, "maximum": 2, "default": 1}],
    },
    "propulsion_thruster_thrust_loss": {
        "magnitude_applicable": False,
        "instructions": "损失比例为 0.2 时，所选推力器保留 80% 的额定推力。",
        "parameters": [
            {"name": "unit", "label": "推力器编号", "type": "integer", "minimum": 1, "maximum": 2, "default": 1},
            {"name": "loss_fraction", "label": "推力损失比例", "type": "number", "minimum": 0.0, "maximum": 1.0, "default": 0.2},
        ],
    },
    "propulsion_thruster_ignition_failure": {
        "magnitude_applicable": False,
        "instructions": "二值推进故障：在计划燃烧时窗内抑制点火指令。需配置推进燃烧开始时间与计划脉宽；推进器仍由官方 Basilisk 模块执行。",
    },
    "propulsion_burn_impulse_loss": {
        "magnitude_applicable": False,
        "instructions": "推进性能退化：按剩余冲量比例缩短计划燃烧脉宽。需配置推进燃烧开始时间与计划脉宽；1表示标称，0.25表示仅保留四分之一计划脉宽。",
        "parameters": [
            {"name": "remaining_impulse_ratio", "label": "剩余冲量比例", "type": "number", "unit": "ratio", "minimum": 0.0, "maximum": 1.0, "default": 0.25, "description": "计划燃烧的剩余有效脉宽比例。"},
        ],
    },
}

# Unit tokens are presentation metadata, not Chinese title words.  Only a
# recognized trailing combination is stripped; the symbolic unit is shown in
# the dedicated unit line/column.
_UNIT_SUFFIX_PATTERNS: tuple[tuple[str, ...], ...] = tuple(sorted({
    ("rad", "s"), ("deg", "s"), ("m", "s"), ("m", "s", "2"),
    ("kg", "m", "2"), ("n", "m"), ("n", "m", "s"), ("nm",), ("nms",),
    ("w",), ("wh",), ("j",), ("kg",), ("m",), ("s",), ("deg",), ("rad",),
    ("rpm",), ("bps",), ("bits",), ("pa",), ("hz",), ("t",), ("m2",),
}, key=len, reverse=True))

def _strip_unit_suffix(parts: list[str]) -> list[str]:
    """Remove symbolic unit tokens without translating them into title words.

    Vector fields usually end in an axis index, e.g. ``gyro_true_rad_s_1``.
    The previous implementation only recognized a unit at the absolute end and
    therefore rendered ``rad`` + ``s`` as “弧度时间”.
    """
    axis_tail: list[str] = []
    core = list(parts)
    if core and core[-1] in {"0", "1", "2", "3"}:
        axis_tail = [core.pop()]
    lowered = [part.lower() for part in core]
    for suffix in _UNIT_SUFFIX_PATTERNS:
        if len(lowered) > len(suffix) and tuple(lowered[-len(suffix):]) == suffix:
            return core[:-len(suffix)] + axis_tail
    return core + axis_tail

OUTPUT_LABEL_OVERRIDES: dict[str, str] = {
    "comm.storage.total_written_bits": "累计实际写入量",
    "comm.storage.total_read_bits": "累计实际读取量",
    "comm.storage.total_write_limited_bits": "累计总写入限速拦截量",
    **{f"comm.data_queue.stream_{index}.{field}": f"{index} 号队列{label}"
       for index in range(1, 5)
       for field, label in (("assembly_bits", "待组包数据量"), ("downlinked_packets", "累计下传包数"))},
    "comm.data_queue.packet_delivered_bps": "整包实际下传速率",
    "comm.data_queue.link_serviced_bps": "链路服务速率",
    **{f"comm.storage.partition_{index}.{field}": f"{index} 号分区" + label
       for index in range(1, 5)
       for field, label in (("initial_remaining_bits", "剩余初始数据量"), ("initial_downlinked_bits", "已下传初始数据量"),
                            ("rejected_bits", "拒收数据量"), ("overwritten_bits", "覆盖数据量"), ("read_bits", "累计读取量"))},
    **{f"eps.pdu.{name}_{kind}_power_w": label + quantity
       for name, label in {"bus": "平台支路", "adcs": "姿控支路", "payload": "载荷支路",
                           "comm": "通信支路", "heater": "加热器支路"}.items()
       for kind, quantity in (("requested", "需求功率"), ("delivered", "实际供电功率"), ("limited", "限额削减功率"))},
    **{f"thermal.node_{field}_{node}_w": label + quantity
       for node, label in {"bus": "母线", "battery": "蓄电池", "electronics": "电子设备",
                           "payload": "载荷", "adcs": "姿控", "structure": "星体结构",
                           "solar_panel": "太阳电池阵", "comm": "通信", "propulsion": "推进"}.items()
       for field, quantity in (("heat_input", "设备输入热功率"), ("conduction_net", "净导热功率"))},
    "comm.downlinked_bits": "本记录间隔下行数据量",
    "comm.cumulative_delivered_bits": "累计成功下传",
    "comm.link_budget.predicted_ebn0_db": "下行估算 Eb/N₀",
    "comm.radio.slant_range_m": "星地斜距",
    "comm.radio.elevation_deg": "地面站仰角",
    "comm.radio.off_boresight_deg": "发射天线离轴角",
    "comm.radio.gain_dbi": "发射天线增益",
    "comm.radio.tx_power_w": "射频发射功率",
    "comm.radio.ebn0_db": "原始速率估算 Eb/N₀",
    "comm.radio.effective_rate_bps": "链路可用速率",
    "comm.radio.has_access": "地面站可见状态",
    "comm.link_budget.carrier_frequency_hz": "载波频率",
    "comm.link_budget.free_space_path_loss_db": "自由空间路径损耗",
    "comm.waveform.ber": "译码前误码率",
    "comm.waveform.packet_sequence": "波形记录包序号",
    "comm.waveform.attempt": "波形记录发送次序",
    "comm.waveform.packet_tx_end_s": "波形记录发送完成时刻",
    "comm.fec.post_fec_ber": "译码后业务误码率",
    "comm.fec.pre_fec_ber": "译码前业务误码率",
    "comm.fec.pre_fec_bit_errors": "译码前业务累计错误比特数",
    "comm.fec.pre_fec_bit_count": "译码前业务累计统计比特数",
    "comm.fec.post_fec_bit_errors": "译码后业务累计错误比特数",
    "comm.fec.post_fec_bit_count": "译码后业务累计统计比特数",
    "comm.fec.attempted_packets": "累计分包发送次数",
    "comm.fec.window_probe_count": "累计零窗口探测次数",
    "comm.fec.window_probe_reply_count": "累计收到探测应答次数",
    "comm.fec.window_probe_recovery_count": "累计探测恢复次数",
    "comm.fec.window_reopen_loss_count": "累计恢复窗口通告丢失次数",
    "comm.fec.first_window_probe_time_s": "首次零窗口探测时刻",
    "comm.fec.last_window_probe_time_s": "最近零窗口探测时刻",
    "comm.fec.first_window_probe_reply_time_s": "首次探测应答到达时刻",
    "comm.fec.last_window_probe_reply_time_s": "最近探测应答到达时刻",
    "comm.fec.first_window_reopen_loss_time_s": "首次恢复窗口通告丢失时刻",
    "comm.fec.last_window_reopen_loss_time_s": "最近恢复窗口通告丢失时刻",
    "comm.fec.flow_paused": "发新包流控状态",
    "comm.fec.flow_pause_count": "累计流控暂停次数",
    "comm.fec.flow_resume_count": "累计流控恢复次数",
    "comm.fec.first_flow_pause_time_s": "首次流控暂停时刻",
    "comm.fec.last_flow_pause_time_s": "最近流控暂停时刻",
    "comm.fec.first_flow_resume_time_s": "首次流控恢复时刻",
    "comm.fec.last_flow_resume_time_s": "最近流控恢复时刻",
    "comm.fec.advertised_buffer_free_packets": "地面通告剩余缓存",
    "comm.fec.advertised_window_right_sequence": "地面通告的窗口末序号",
    "comm.ground_rx.buffered_packets": "乱序缓存占用",
    "comm.ground_rx.overflow_packets": "累计缓存溢出包数",
    "comm.ground_rx.gap_timeout_packets": "累计缺包等待超时数",
    "comm.ground_rx.late_packets": "累计迟到丢弃包数",
    "comm.ground_rx.first_overflow_time_s": "首次缓存溢出时刻",
    "comm.ground_rx.first_skip_time_s": "首次跳过缺包时刻",
    "comm.ground_rx.last_skip_time_s": "最近跳过缺包时刻",
    "comm.ground_rx.last_skipped_sequence": "最近跳过的包序号",
    "comm.ground_rx.first_late_time_s": "首次迟到丢弃时刻",
    "comm.ground_rx.last_late_sequence": "最近迟到丢弃包序号",
    "comm.ground_rx.peak_buffered_packets": "乱序缓存峰值",
    "comm.ground_rx.duplicate_packets": "累计去重包数",
    "comm.ground_rx.delivered_packets": "累计按序交付包数",
    "comm.ground_rx.delivered_bits": "累计按序交付量",
    "comm.ground_rx.skipped_packets": "累计跳过缺失包数",
    "comm.ground_rx.lost_acks": "累计注入 ACK 丢失次数",
    "comm.ground_rx.first_delivery_time_s": "首次按序交付时刻",
    "comm.ground_rx.last_delivery_time_s": "最近按序交付时刻",
    "comm.ground_rx.first_buffer_time_s": "首次乱序入缓存时刻",
    "comm.ground_rx.first_duplicate_time_s": "首次去重时刻",
    "comm.ground_rx.last_delivered_sequence": "最近按序交付包序号",
    "comm.fec.window_slots_used": "发送窗口占用包数",
    "comm.fec.waiting_feedback_packets": "等待反馈包数",
    "comm.fec.peak_waiting_feedback_packets": "等待反馈峰值包数",
    "comm.fec.last_ack_sequence": "最近 ACK 包序号",
    "comm.fec.last_nack_sequence": "最近 NACK 包序号",
    "comm.fec.last_timeout_sequence": "最近超时包序号",
    "comm.fec.last_retransmission_sequence": "最近重传包序号",
    "comm.fec.ack_count": "累计收到 ACK 次数",
    "comm.fec.nack_count": "累计收到 NACK 次数",
    "comm.fec.timeout_count": "累计重传超时次数",
    "comm.fec.first_ack_time_s": "首次ACK时刻",
    "comm.fec.last_ack_time_s": "最近ACK时刻",
    "comm.fec.first_nack_time_s": "首次NACK时刻",
    "comm.fec.last_nack_time_s": "最近NACK时刻",
    "comm.fec.first_timeout_time_s": "首次重传超时时刻",
    "comm.fec.last_timeout_time_s": "最近重传超时时刻",
    "comm.fec.first_retransmission_time_s": "首次重传启动时刻",
    "comm.fec.last_retransmission_time_s": "最近重传启动时刻",
    "comm.fec.retransmitted_packets": "累计重传次数",
    "comm.fec.failed_attempts": "累计译码失败次数",
    "comm.fec.dropped_packets": "累计丢包次数",
    "comm.fec.delivered_packets": "累计成功包数",
    "comm.fec.delivered_bits": "累计成功下传量",
    "comm.fec.backlog_bits": "业务下传队列积压",
    "comm.waveform.bit_errors": "译码前错误比特数",
    "comm.waveform.bit_count": "译码前统计比特数",
    "comm.waveform.post_fec_ber": "译码后误码率",
    "comm.waveform.post_fec_bit_errors": "译码后错误比特数",
    "comm.waveform.post_fec_bit_count": "译码后统计比特数",
    "comm.link_budget.margin_db": "下行链路余量",
    "comm.link_budget.margin_ok": "链路余量许可",
    "comm.link_budget.link_active": "下行链路许可",
    "comm.transmitter.modcod_profile": "调制编码档位",
    "comm.transmitter.modcod_rate_bps": "档位请求净比特率",
    "comm.transmitter.startup_requested": "发射机开机请求",
    "comm.transmitter.startup_powered": "发射机开机供电",
    "comm.transmitter.startup_ready": "发射机启动就绪",
    "comm.transmitter.startup_elapsed_s": "发射机连续上电时长",
    "comm.radio.selected_station": "使用的地面站编号（0 表示无站）",
    "comm.radio.selected_station_position_m_x": "选中地面站位置 X（惯性系）",
    "comm.radio.selected_station_position_m_y": "选中地面站位置 Y（惯性系）",
    "comm.radio.selected_station_position_m_z": "选中地面站位置 Z（惯性系）",
    "comm.radio.visible_station_count": "可见地面站数",
    "comm.radio.eligible_station_count": "可见且计划可用的地面站数",
    **{f"ground_station.station_{number}.available": f"地面站 {number} · 计划可用"
       for number in range(1, 5)},
    **{f"ground_station.station_{number}.has_access": f"地面站 {number} · 几何可见"
       for number in range(1, 5)},
    "payload.generated_data_bits": "本记录间隔载荷产数",
    "comm.geometric_access": "地面几何可见性",
    "time_s": "仿真时间", "t_s": "仿真时间", "times": "仿真时间", "utc": "UTC时间",
    "sample_index": "采样序号", "task_id": "任务标识", "case_id": "工况标识",
    "status": "运行状态", "mode": "运行模式", "domain": "数据领域", "qoi": "质量指标",
    "duration_s": "仿真时长", "sample_s": "输出采样间隔", "fidelity_level": "模型保真度等级",
    "mission_success_score": "任务成功评分", "physical_validation_status": "物理校验状态",
    "qoi.*": "全部质量指标", "adcs.attitude.*": "姿态全部曲线", "adcs.control.*": "控制全部曲线",
    "adcs.sensor.*": "传感器全部曲线", "adcs.fsw.*": "飞行软件全部曲线", "adcs.rw.*": "反作用轮全部曲线",
    "environment.force_torque.*": "环境力与力矩全部曲线", "reactionWheelStateEffector.*": "反作用轮状态全部曲线",
    "spacecraft.scStateOutMsg.*": "航天器状态全部曲线",
    "final_storage_bits": "最终存储数据量",
    "final_pointing_error_deg": "最终姿态指向误差",
    "attitude.truth.pointing_error_deg": "真实姿态指向误差",
    "final_battery_soc": "最终电池荷电状态",
    "qoi.adcs.initial_pointing_error_deg": "初始姿态指向误差",
    "qoi.adcs.final_pointing_error_deg": "最终姿态指向误差",
    "qoi.adcs.max_pointing_error_deg": "最大姿态指向误差",
    "qoi.adcs.min_pointing_error_deg": "最小姿态指向误差",
    "qoi.adcs.settled_time_s": "姿态收敛时间",
    "qoi.adcs.convergence_ratio": "姿态误差收敛比例",
    "qoi.adcs.quaternion_norm_max_error": "四元数归一化最大误差",
    "qoi.adcs.saturation_count": "执行机构饱和次数",
    "qoi.adcs.max_abs_rate_rad_s": "最大机体角速度",
    "qoi.adcs.max_abs_wheel_speed_rad_s": "最大反作用轮转速",
    "qoi.adcs.max_rw_power_w": "反作用轮最大功耗",
    "qoi.adcs.environment.total_torque_norm_nm": "环境扰动力矩合量",
    "qoi.adcs.sensor.dropout_count": "姿态传感器中断次数",
    "qoi.adcs.rw.max_abs_momentum_nms": "反作用轮最大角动量",
    "qoi.adcs.control.mode_trace_available": "控制模式记录可用",
    "adcs.attitude.q_bn_0": "姿态四元数标量分量 q₀（B相对N）",
    "adcs.attitude.q_bn_1": "姿态四元数X分量 q₁（B相对N）",
    "adcs.attitude.q_bn_2": "姿态四元数Y分量 q₂（B相对N）",
    "adcs.attitude.q_bn_3": "姿态四元数Z分量 q₃（B相对N）",
    "adcs.attitude.quaternion_norm": "姿态四元数模长",
    "adcs.attitude.quaternion_norm_error": "姿态四元数归一化误差",
    "adcs.control.wheel_configuration": "反作用轮构型",
    "adcs.control.wheel_allocation_method": "反作用轮力矩分配算法",
    "adcs.pointing.error_deg": "姿态指向误差",
    "adcs.rate.omega_bn_b_rad_s_0": "机体X轴真实角速度",
    "adcs.rate.omega_bn_b_rad_s_1": "机体Y轴真实角速度",
    "adcs.rate.omega_bn_b_rad_s_2": "机体Z轴真实角速度",
    "adcs.sensor.gyro_true_rad_s_0": "陀螺X轴真实角速度",
    "adcs.sensor.gyro_true_rad_s_1": "陀螺Y轴真实角速度",
    "adcs.sensor.gyro_true_rad_s_2": "陀螺Z轴真实角速度",
    "adcs.sensor.gyro_bias_rad_s_0": "陀螺X轴偏置",
    "adcs.sensor.gyro_bias_rad_s_1": "陀螺Y轴偏置",
    "adcs.sensor.gyro_bias_rad_s_2": "陀螺Z轴偏置",
    "adcs.rw.max_abs_speed_rad_s": "反作用轮最大绝对转速",
    "adcs.sensor.gyro_measured_rad_s_0": "陀螺X轴测量角速度",
    "adcs.sensor.gyro_measured_rad_s_1": "陀螺Y轴测量角速度",
    "adcs.sensor.gyro_measured_rad_s_2": "陀螺Z轴测量角速度",
    "adcs.sensor.gyro_noise_rad_s_0": "陀螺X轴随机噪声",
    "adcs.sensor.gyro_noise_rad_s_1": "陀螺Y轴随机噪声",
    "adcs.sensor.gyro_noise_rad_s_2": "陀螺Z轴随机噪声",
    "adcs.sensor.gyro_residual_rad_s_0": "陀螺X轴测量残差",
    "adcs.sensor.gyro_residual_rad_s_1": "陀螺Y轴测量残差",
    "adcs.sensor.gyro_residual_rad_s_2": "陀螺Z轴测量残差",
    "adcs.control.applied_torque_nm_0": "X轴实际控制力矩",
    "adcs.control.applied_torque_nm_1": "Y轴实际控制力矩",
    "adcs.control.applied_torque_nm_2": "Z轴实际控制力矩",
    "adcs.rw.speed_rad_s_0": "1号反作用轮转速",
    "adcs.rw.speed_rad_s_1": "2号反作用轮转速",
    "adcs.rw.speed_rad_s_2": "3号反作用轮转速",
    "adcs.rw.speed_rad_s_3": "4号反作用轮转速",
    **{f"adcs.cmg.gimbal_angle_rad_{i}": f"{i+1} 号 CMG 框架角" for i in range(4)},
    **{f"adcs.cmg.gimbal_rate_rad_s_{i}": f"{i+1} 号 CMG 框架角速度" for i in range(4)},
    **{f"adcs.imu_{i}.sample_time_s": f"{i} 号 IMU 当前测量采集时刻" for i in (1, 2)},
    **{f"adcs.imu_{i}.sample_age_s": f"{i} 号 IMU 当前测量年龄" for i in (1, 2)},
    **{f"adcs.star_tracker_{i}.{key}": f"{i} 号星敏 · {label}"
       for i in (1, 2) for key, label in (
           ("sample_time_s", "当前帧曝光完成时刻"), ("sample_age_s", "当前帧年龄"),
           ("sun_separation_deg", "太阳离轴角"), ("valid", "输出帧有效"), ("sun_excluded", "太阳规避"),
       )},
    **{f"adcs.cmg.body_torque_nm_{axis}": f"CMG 组星体系力矩 {axis.upper()}" for axis in "xyz"},
    **{f"propulsion.net_{key}_b_{axis}_{unit}": f"推力器组{label} {axis.upper()}（星体系）"
       for key, unit, label in (("force","n","合力"),("torque","nm","合力矩")) for axis in "xyz"},
    "adcs.sun_sensor_2.cosine_output": "2 号粗太阳敏感器光强读数",
    **{f"adcs.imu_2.gyro_rad_s_{axis}": f"2 号 IMU 原始角速度 {axis.upper()}" for axis in "xyz"},
    **{f"adcs.magnetometer_2.field_sensor_t_{axis}": f"2 号磁强计传感器系磁场 {axis.upper()}" for axis in "xyz"},
    **{f"adcs.magnetic_bars.dipole_am2_{axis}": f"{unit} 号磁棒驱动磁矩"
       for unit, axis in enumerate("xyz", 1)},
    **{f"adcs.mtb.command_dipole_am2_{index}": f"{index + 1} 号磁棒指令磁矩" for index in range(3)},
    **{f"adcs.mtb.actual_dipole_am2_{index}": f"{index + 1} 号磁棒实际磁矩" for index in range(3)},
    **{f"adcs.magnetic_bars.torque_nm_{axis}": f"磁力矩器星体系实际力矩 {axis.upper()}" for axis in "xyz"},
    "adcs.rw.max_abs_momentum_nms": "反作用轮最大角动量",
    "adcs.environment.total_torque_norm_nm": "环境扰动力矩合量",    "adcs.fusion.source_mode": "当前定姿方式",
    "propulsion.fuel_tank.usable_mass_kg": "可用推进剂质量",
    "propulsion.fuel_tank.feed_open": "贮箱供给状态",
    **{f"propulsion.thruster_available_ratio_{i}": f"{i+1} 号推力器可用推力比例" for i in range(2)},
    "payload.observation_phase": "载荷观测阶段",
    "eps.battery.terminal_power_w": "电池端实际充放电功率",
    "eps.battery.rejected_charge_w": "未吸收充电功率",
    "eps.battery.unserved_demand_w": "未满足净负载功率",
    "payload.sensor.off_axis_deg": "目标离轴角",
    "payload.sensor.target_in_fov": "目标在视场内",
    "payload.sensor.cumulative_frames": "累计成帧数",
    "payload.observation_duty": "载荷采集时间占比",
    "payload.cumulative_observation_data_bits": "载荷累计生成数据量",
    "adcs.fusion.css_used_mask": "光强辅助来源（0 未采用，1 或 2 为单台，3 为两台）",
    **{f"adcs.fusion.css_sun_direction_b_{axis}": f"光强辅助太阳方向 {axis.upper()}（星体系）"
       for axis in "xyz"},
    "adcs.fusion.magnetometer_used": "磁强计是否参与姿态融合",
    "adcs.fusion.body_rate_valid": "融合器陀螺角速度测量有效标记",
    "adcs.sensor.imu_sample_valid": "官方 IMU 输出样本有效标记",
    **{f"adcs.fusion.estimated_mrp_BN_{axis}": f"融合姿态 MRP {axis.upper()} 分量（B/N）" for axis in "xyz"},
    **{f"adcs.fusion.estimated_omega_BN_B_{axis}": f"估计机体角速度 {axis.upper()} 分量" for axis in "xyz"},
    **{f"adcs.magnetometer.reference_n_tesla_{axis}": f"惯性系磁场参考 {axis.upper()} 分量" for axis in "xyz"},
    **{f"adcs.magnetometer.measured_body_tesla_{axis}": f"本体系磁场测量 {axis.upper()} 分量" for axis in "xyz"},
    **{f"adcs.sensor.gyro_measured_platform_rad_s_{axis}": f"IMU 平台系陀螺测量 {axis.upper()} 分量" for axis in "xyz"},
    **{f"adcs.sensor.gyro_measured_body_rad_s_{axis}": f"本体系陀螺测量 {axis.upper()} 分量" for axis in "xyz"},
}

# These numeric suffixes identify physical devices, irrespective of mounting axis.
for _index in range(4):
    for _prefix, _label in {
        "adcs.star_tracker.q": "星敏感器姿态四元数",
        "adcs.star_tracker_2.q": "2 号星敏感器原始四元数",
        "adcs.star_tracker.raw_q": "星敏感器原始四元数",
        "attitude.truth.quaternion_BN_q": "星体姿态真值四元数",
    }.items():
        OUTPUT_LABEL_OVERRIDES[f"{_prefix}{_index}"] = f"{_label} q{_index}"
    for _field, _quantity in {
        "adcs.rw.speed_rad_s": "转速",
        "adcs.rw.measured_speed_rad_s": "测量通道转速",
        "adcs.rw.actual_speed_rad_s": "动力学轮速",
        "adcs.rw.command_torque_nm": "分配力矩指令",
        "adcs.rw.actual_applied_torque_nm": "电机施加力矩（动力学）",
        "adcs.rw.effective_max_torque_nm": "可用力矩上限",
        "adcs.rw.effective_torque_ratio": "可用力矩比例",
        "adcs.rw.effective_max_speed_rad_s": "有效轮速上限",
        "adcs.rw.effective_drag_nms": "故障附加黏性阻尼系数",
        "adcs.rw.motor_current_a": "估算电机电流",
        "adcs.rw.actual_mechanical_power_w": "轴机械功率",
    }.items():
        OUTPUT_LABEL_OVERRIDES[f"{_field}_{_index}"] = f"{_index + 1}号反作用轮{_quantity}"

PLOT_METADATA_FIELDS = {
    "time_s", "t_s", "times", "utc", "sample_index", "task_id", "case_id", "domain", "target_level",
    "target_name", "mode", "status", "qoi", "mission_status", "physical_validation_status", "physics_status",
    "structural_status", "numerical_status", "basilisk_status", "mission_success_score_basis",
}

def output_label(name: str, *, capability_id: str | None = None) -> str:
    raw = str(name).strip()
    if capability_id in {"whole_spacecraft.unified_native.v1", "subsystem.adcs_unified_native.v1"}:
        wheel_input = re.fullmatch(r"adcs\.control\.applied_torque_nm_(\d+)", raw)
        if wheel_input:
            return f"{int(wheel_input[1]) + 1}号反作用轮执行器输入力矩"
    try:
        from .workbench_quantity_names import output_display_name
        reviewed = output_display_name(raw)
        if reviewed:
            return reviewed
    except ImportError:
        pass
    heat_match = re.fullmatch(r'thermal\.(battery|electronics|payload|adcs|structure|solar_panel|comm|propulsion)_(direct_solar_heat_w|albedo_heat_w|earth_ir_heat_w|electrical_extracted_w)', raw)
    if heat_match:
        node = {'battery':'电池', 'electronics':'电子设备', 'payload':'载荷', 'adcs':'姿态控制',
                'structure':'结构', 'solar_panel':'太阳翼', 'comm':'通信', 'propulsion':'推进'}[heat_match[1]]
        quantity = {'direct_solar_heat_w':'直射太阳净热功率', 'albedo_heat_w':'地球反照热功率',
                    'earth_ir_heat_w':'地球红外热功率', 'electrical_extracted_w':'已扣除发电功率'}[heat_match[2]]
        return node + quantity
    if raw in OUTPUT_LABEL_OVERRIDES:
        return OUTPUT_LABEL_OVERRIDES[raw]
    wildcard = raw.endswith(".*")
    cleaned = raw[:-2] if wildcard else raw
    parts = [part for part in re.split(r"[_\-.]+", cleaned) if part]
    parts = _strip_unit_suffix(parts)
    labels: list[str] = []
    # Numeric tokens can be wheel numbers, quaternion components or array indices.
    for part in parts:
        lower = part.lower()
        if lower.isdecimal():
            labels.append(f"[{lower}]")
            continue
        translated = TOKEN_LABELS.get(lower)
        if translated:
            labels.append(translated)
        elif re.fullmatch(r"\d+dof\d*", lower):
            labels.append("六自由度")
        elif lower in {"adcs", "eps", "pid", "utc", "j2", "bsk"}:
            labels.append({"adcs": "姿态控制", "eps": "能源", "pid": "PID", "utc": "UTC", "j2": "J2项", "bsk": "Basilisk"}[lower])
        # Unknown technical tokens stay in the code line, not in the Chinese title.
    label = "".join(labels) or "可观测量"
    if wildcard:
        label += "全部字段"
    return label

def _is_plottable_trace(name: str, payload: Mapping[str, Any]) -> bool:
    raw = str(name)
    leaf = raw.rsplit(".", 1)[-1]
    if raw in PLOT_METADATA_FIELDS or leaf in PLOT_METADATA_FIELDS:
        return False
    dtype = str(payload.get("dtype") or payload.get("type") or "").lower()
    if dtype in {"string", "str", "object", "mapping", "array[string]", "bool", "boolean"}:
        return False
    if raw.startswith("label."):
        return False
    if raw.startswith("bsk.") or raw.endswith("active_effects"):
        return False
    return True

UNIT_HINTS = {
    "s": "秒", "rad/s": "弧度每秒", "deg/s": "度每秒", "deg": "度", "N*m": "牛·米",
    "N*m*s": "牛·米·秒", "kg*m^2": "千克·平方米", "W": "瓦", "Wh": "瓦时", "K": "开尔文",
    "degC": "摄氏度", "bit": "比特", "bit/s": "比特每秒", "m": "米", "m^2": "平方米",
    "kg": "千克", "ratio": "0至1比例", "count": "个数", "bool": "布尔值", "Hz": "赫兹",
    "dB": "分贝", "dBi": "dBi", "J/K": "焦耳每开尔文", "W/K": "瓦每开尔文",
}

PARAMETER_LABELS = {
    "mission_mode": "初始任务模式", "mission_payload_request": "观测请求", "mission_downlink_request": "数传请求",
    "srp_model": "太阳光压模型", "srp_reference_area_m2": "光压参考面积",
    "srp_coefficient_reflection": "光压反射系数", "earth_gravity_model": "地球引力模型",
    "magnetic_field_model": "地磁场模型", "atmosphere_model": "大气密度模型",
    "drag_area_m2": "迎风面积", "solar_panel_area_m2": "太阳电池阵面积",
    "solar_tracking_enabled": "启用太阳跟踪", "solar_tracking_max_slew_rad_s": "最大跟踪角速度",
    "adcs_drive_efficiency": "姿控驱动效率", "adcs_max_power_w": "姿控功率上限",
    "downlink_power_w": "下传功耗", "min_operational_soc": "工作所需最低荷电状态",
    "payload_max_pointing_error_deg": "载荷允许指向误差", "payload_data_rate_bps": "载荷数据生成速率",
    "downlink_rate_bps": "下传速率", "initial_payload_temp_k": "载荷初始温度",
    "initial_battery_temp_k": "蓄电池初始温度",
    "payload_thermal_mass_kg": "载荷热节点质量", "payload_specific_heat_j_kg_k": "载荷比热容",
    "payload_thermal_emissivity": "载荷表面发射率", "payload_radiator_area_m2": "载荷散热面积",
    "battery_heater_power_w": "电池加热功率", "battery_heater_setpoint_k": "电池加热设定温度",
    "propulsion_transfer_j2": "启用地球 J2 摄动（全程）",
    "propulsion_enabled": "启用推进分系统", "propulsion_power_w": "推进功耗",
    "propulsion_burn_start_s": "点火开始时刻", "propulsion_burn_on_time_s": "点火持续时间",
    "propulsion_thrust_n": "推力器推力", "propulsion_isp_s": "推力器比冲",
    "propulsion_tank_capacity_kg": "推进剂贮箱容量", "propulsion_min_pulse_s": "最短点火脉宽",
    "comm_max_pointing_error_deg": "通信允许指向误差", "spacecraft_antenna_orientation_b": "天线指向（星体系）",
    "downlink_frequency_hz": "下行频率", "downlink_bandwidth_hz": "下行带宽",
    "downlink_receiver_frequency_hz": "地面接收中心频率（留空跟随下行频率）",
    "downlink_packet_size_bits": "下行数据包长度", "downlink_max_retransmissions": "最大重传次数",
    **{f"spacecraft_inertia_{a}{a}_kg_m2": f"星体 {a.upper()} 轴转动惯量" for a in "xyz"},
    **{f"solar_normal_b_{a}": f"太阳电池阵法向（星体系）{a.upper()}" for a in "xyz"},
    **{f"propulsion_thruster_{i}_direction_b_{a}": f"{i+1} 号推力器推力方向（星体系）{a.upper()}"
       for i in range(2) for a in "xyz"},
    **{f"propulsion_thruster_{i}_location_b_{a}_m": f"{i+1} 号推力器安装位置（星体系）{a.upper()}"
       for i in range(2) for a in "xyz"},
    "mode": "工作模式",
    "mode_profile": "工作模式序列",
    "pointing_error_profile_deg": "指向误差序列",
    "payload_requested": "载荷工作请求",
    "battery_max_charge_power_w": "最大充电功率",
    "battery_max_discharge_power_w": "最大放电功率",
    "payload_sensor_boresight_b": "星体系视轴",
    "payload_sensor_target_direction_b": "星体系目标方向",
    "payload_sensor_field_of_view_half_angle_deg": "视场半角",
    "payload_sensor_frame_rate_hz": "帧率",
    "payload_sensor_bits_per_frame": "每帧数据量",
    "payload_sensor_integration_time_s": "积分时间",
    "payload_requested_profile": "载荷工作请求序列",
    "eps_allows_payload_profile": "供电许可序列",
    "thermal_allows_payload_profile": "热控许可序列",
    "gimbal_rate_limit_rad_s": "框架角速度上限",
    "wheel_speed_limit_rad_s": "飞轮角速度上限",
    "leak_rate_kg_s": "推进剂泄漏率",
    "min_temp_k": "最低温度",
    "max_temp_k": "最高温度",
    "planet_radius_m": "中心天体半径",
    "angular_rate_rad_s": "轨道角速度",
    "amp_type": "功放类型",
    "gain_db": "功放增益",
    "input_power_w": "射频输入功率",
    "min_input_power_w": "最小输入功率",
    "max_input_power_w": "最大输入功率",
    "adcs_min_soc": "姿控负载最低荷电状态",
    "heater_min_soc": "加热器最低荷电状态",
    "recovery_soc": "卸载后恢复充电提示阈值",
    "heater_power_w": "加热器功率",
    "use_simple_solar_panel": "使用太阳电池阵模型",
    "data_name": "仪器输出数据名称",
    "rw_viscous_friction_nms": "轮组黏性摩擦系数",
    "rw_coulomb_friction_nm": "轮组库仑摩擦力矩",
    "rw_mount_radius_m": "轮组安装半径",
    "pdu_recovery_soc": "卸载后恢复充电提示阈值",
    "comm_min_soc": "通信负载最低荷电状态",
    "payload_min_soc": "载荷最低荷电状态",
    "comm_thermal_mass_kg": "通信设备热质量",
    "comm_specific_heat_j_kg_k": "通信设备比热容",
    "comm_radiating_area_m2": "通信设备辐射面积",
    "comm_emissivity": "通信设备发射率",
    "comm_absorptivity": "通信设备吸收率",
    "comm_min_temp_k": "通信设备最低工作温度",
    "comm_max_temp_k": "通信设备最高工作温度",
    "comm_structure_conductance_w_k": "通信设备对结构热导",
    "initial_comm_temp_k": "通信设备初始温度",
    "propulsion_thermal_mass_kg": "推进设备热质量",
    "propulsion_specific_heat_j_kg_k": "推进设备比热容",
    "propulsion_radiating_area_m2": "推进设备辐射面积",
    "propulsion_emissivity": "推进设备发射率",
    "propulsion_absorptivity": "推进设备吸收率",
    "propulsion_min_temp_k": "推进设备最低工作温度",
    "propulsion_max_temp_k": "推进设备最高工作温度",
    "propulsion_structure_conductance_w_k": "推进设备对结构热导",
    "initial_propulsion_temp_k": "推进设备初始温度",
    "link_atmospheric_attenuation_enabled": "大气衰减",
    "link_frequency_loss_enabled": "收发频偏损耗",
    "link_pointing_loss_enabled": "指向损耗",

    "physics_backend": "物理计算后端",
    "num_wheels": "反作用轮数量",
    "wheel_inertia_kg_m2": "反作用轮转动惯量",
    "max_motor_torque_nm": "最大电机力矩",
    "max_speed_rad_s": "最大允许转速",
    "damping_nms": "黏性阻尼系数",
    "initial_wheel_speeds_rad_s": "初始轮速",
    "command_torque_nm": "指令力矩",
    "torque_profile_nm": "指令力矩时序",
    "thermal_earth_ir_w_m2": "地球红外出射度",
    "thermal_earth_albedo": "地球均匀反照率",
    "thermal_panel_front_absorptivity": "太阳翼正面短波吸收率",
    "thermal_panel_back_absorptivity": "太阳翼背面短波吸收率",
    "solar_panel_structure_conductance_w_k": "太阳翼—结构等效导热系数",
    "initial_attitude_error_deg": "初始姿态误差",
    "initial_rate_deg_s": "初始角速度",
    "target_mode": "姿态目标模式",
    "environment_torques": "环境扰动力矩配置",
    "gyro_bias_deg_s": "陀螺偏置",
    "gyro_noise_std_deg_s": "陀螺噪声标准差",
    "star_tracker_noise_deg": "星敏感器噪声",
    "sun_sensor_noise_deg": "太阳敏感器噪声",
    "sensor_dropout": "传感器中断窗口",
    "wheel_configuration": "反作用轮构型",
    "wheel_allocation_method": "反作用轮力矩分配算法",
    "wheel_allocation": "反作用轮旧版配置（兼容）",
    "num_wheels": "反作用轮数量",
    "wheel_inertia_kg_m2": "反作用轮转动惯量",
    "max_motor_torque_nm": "最大电机力矩",
    "max_speed_rad_s": "最大允许转速",
    "damping_nms": "黏性阻尼系数",
    "initial_wheel_speeds_rad_s": "初始轮速",
    "command_torque_nm": "指令力矩",
    "torque_profile_nm": "指令力矩时序",
}

ENUM_VALUE_LABELS: dict[str, dict[str, str]] = {
    "mission_mode": {"standby":"待机", "observation":"观测", "downlink":"数传", "safe":"安全"},
    **{key: {"auto":"按任务模式", "on_request":"请求执行", "off_request":"取消请求"}
       for key in ("mission_payload_request","mission_downlink_request")},
    "adcs_actuator_installation": {"auto":"随初始主用装机","wheels_only":"仅反作用轮组","wheels_and_cmg":"反作用轮组与四机 CMG"},
    "active_attitude_actuator": {"cmg_pyramid":"控制力矩陀螺（四机金字塔）","wheels":"反作用轮组","magnetic_bars":"三轴磁力矩器（轮组随动）"},
    **{f"fusion_{kind}_units": {"installed": "全部已装机", "off": "关闭", "first": "1 号", "second": "2 号", "both": "1 号和 2 号"} for kind in ("imu", "star", "mag", "css")},
    "attitude_sensor_combination": {"automatic":"星敏与双矢量融合（自动降级）","star":"仅星敏定姿","imu_only":"纯 IMU 姿态递推","star_imu":"星敏定姿，失锁时 IMU 接替","vectors":"双矢量自动选对","sun_magnetic":"太阳方向与磁场","earth_magnetic":"地心方向与磁场"},
    "third_body_gravity": {"profile_default":"随环境（简化无、星历含日月）","none":"关闭","sun":"太阳","moon":"月球","sun_moon":"太阳与月球"},
    "srp_model": {"disabled": "关闭", "cannonball": "等效球体"},
    "earth_gravity_model": {"legacy_j2_only": "仅 J2 项", **{
        f"ggm03s_degree{n}": f"GGM03S（{n} 阶）" for n in (2, 3, 4)}},
    "magnetic_field_model": {"wmm2025": "世界地磁模型（WMM2025）", "igrf14": "国际地磁参考场（IGRF-14）"},
    "atmosphere_model": {"none": "关闭", "nrlmsise00": "经验大气模型（NRLMSISE-00）"},
    "adcs_control_mode": {"inertial_pointing": "惯性指向", "coast": "关闭姿态反馈"},
    "rw_friction_mode": {"disabled": "关闭", "coulomb_viscous": "轮组统一摩擦", "per_wheel": "逐轮设置"},
    "rw_geometry_mode": {"legacy_axis_offset": "沿轮轴布置", "per_wheel": "逐轮设置"},
    "rw_configuration": {"orthogonal_3": "三轮正交", "pyramid_4": "四轮金字塔"},
    "environment_profile": {"simplified": "简化环境", "spice_wmm": "星历与地磁模型（SPICE/WMM）"},
    "physics_backend": {
        "project_reference": "项目参考模型（非 Basilisk 原生物理）",
        "basilisk_native": "Basilisk 原生物理（仅支持标称模式）",
    },
    "target_mode": {
        "inertial": "惯性定向", "nadir": "对地定向", "sun": "对日定向", "detumble": "消旋模式",
    },
    "wheel_configuration": {
        "orthogonal_3": "三正交轮构型",
        "four_skew": "四轮斜装构型（45°十字）",
        "pyramid_4": "四轮金字塔构型（54.7356°）",
    },
    "wheel_allocation_method": {
        "weighted_pseudoinverse": "加权伪逆最小范数分配",
    },
    "wheel_allocation": {
        "three_axis_plus_null_space_proxy": "旧版三轴代理（自动迁移）",
    },
}


_SENSOR_FAULT_AXIS = {"name": "axis_index", "label": "目标轴", "type": "integer",
                      "minimum": 0, "maximum": 2, "default": 0}

EVENT_FIELD_SCHEMAS.update({
    "gimbal_stuck": {"magnitude_applicable": False},
    "wheel_drive_fault": {"magnitude_applicable": False},
    "rate_limit_fault": {"default_magnitude": 0.5},
    "bias_step": {"magnitude_applicable": False, "parameters": [_SENSOR_FAULT_AXIS,
        {"name": "bias_rad_s", "label": "陀螺偏置增量", "type": "number", "unit": "rad/s", "default": 0.2}]},
    "axis_dropout": {"magnitude_applicable": False, "parameters": [_SENSOR_FAULT_AXIS]},
    "noise_burst": {"magnitude_applicable": False, "parameters": [_SENSOR_FAULT_AXIS,
        {"name": "noise_std_rad_s", "label": "附加噪声标准差", "type": "number", "unit": "rad/s", "minimum": 0.0, "default": 0.5}]},
    "axis_bias": {"magnitude_applicable": False, "parameters": [_SENSOR_FAULT_AXIS,
        {"name": "bias_ut", "label": "磁场偏置增量", "type": "number", "unit": "μT", "default": 50.0}]},
    "blinding": {"magnitude_applicable": False},
    "dropout": {"magnitude_applicable": False},
    "misalignment": {"magnitude_applicable": False, "parameters": [
        {"name": "mrp_offset", "label": "第一 MRP 分量偏移", "type": "number", "default": 0.2}]},
    "false_eclipse": {"magnitude_applicable": False},
    "cell_failure": {"magnitude_applicable": False, "parameters": [
        {"name": "loss_fraction", "label": "感光响应损失比例", "type": "number", "minimum": 0.0, "maximum": 1.0, "default": 1.0}]},
    "contamination": {"magnitude_applicable": False, "parameters": [
        {"name": "transmission_ratio", "label": "剩余透光比例", "type": "number", "minimum": 0.0, "maximum": 1.0, "default": 0.2}]},
    "valve_stuck_closed": {"magnitude_applicable": False},
    "valve_stuck_open": {"magnitude_applicable": False},
    "nozzle_blockage": {"magnitude_applicable": False, "parameters": [
        {"name": "remaining_thrust_ratio", "label": "剩余推力比例", "type": "number", "minimum": 0.0, "maximum": 1.0, "default": 0.5}]},
    "leak": {"magnitude_applicable": False, "parameters": [
        {"name": "leak_rate_kg_s", "label": "附加泄漏流量", "type": "number", "unit": "kg/s", "minimum": 0.0, "default": 0.005}]},
    "outlet_blockage": {"magnitude_applicable": False, "parameters": [
        {"name": "remaining_flow_ratio", "label": "剩余出口流量比例", "type": "number", "minimum": 0.0, "maximum": 1.0, "default": 0.0}]},
    "pressure_sensor_fault": {"magnitude_applicable": False, "parameters": [
        {"name": "reading_ratio", "label": "压力读数比例", "type": "number", "minimum": 0.0, "default": 0.5}]},
    "solar_panel_failure": {"magnitude_applicable": False, "parameters": [
        {"name": "failed_panel_count", "label": "失效阵板数量", "type": "integer", "minimum": 1, "default": 1}]},
    "solar_panel_degradation": {"magnitude_applicable": False, "parameters": [
        {"name": "remaining_power_ratio", "label": "剩余发电比例", "type": "number", "minimum": 0.0, "maximum": 1.0, "default": 0.5}]},
    "deployment_failure": {"magnitude_applicable": False, "parameters": [
        {"name": "remaining_deployment_ratio", "label": "剩余展开比例", "type": "number", "minimum": 0.0, "maximum": 1.0, "default": 0.0}]},
    "open_circuit": {"magnitude_applicable": False},
    **{effect: {"magnitude_applicable": False} for effect in (
        "open_load", "stuck_off", "stuck_on", "relay_chatter",
        "instrument_off", "feed_open", "signal_loss", "tracking_loss", "receiver_outage", "read_only", "read_stall",
        "thrust_or_feed_failure", "heating_or_rejection_failure", "instrument_failure",
        "payload_instrument_off", "comm_data_downlink_link_loss",
    )},
    "intermittent_load": {"magnitude_applicable": False, "parameters": [
        {"name": "period_s", "label": "断续周期", "type": "number", "unit": "s", "minimum": 0.001, "default": 2.0},
        {"name": "duty_cycle", "label": "断开时间占比", "type": "number", "minimum": 0.0, "maximum": 1.0, "default": 0.5},
        {"name": "phase_s", "label": "初始相位时间", "type": "number", "unit": "s", "minimum": 0.0, "default": 0.0}]},
    "eps_battery_capacity_loss": {"magnitude_applicable": False, "parameters": [
        {"name": "remaining_capacity_ratio", "label": "剩余容量比例", "type": "number", "minimum": 0.0, "maximum": 1.0, "default": 0.5}]},
    "sudden_capacity_loss": {"magnitude_applicable": False, "persistent": True, "parameters": [
        {"name": "remaining_capacity_ratio", "label": "剩余容量比例", "type": "number", "minimum": 0.0, "maximum": 1.0, "default": 0.5}]},
    "channel_trip": {"magnitude_applicable": False, "parameters": [
        {"name": "branch", "label": "目标支路", "type": "string", "default": "payload"}]},
    "over_current": {"magnitude_applicable": False, "parameters": [
        {"name": "branch", "label": "目标支路", "type": "string", "default": "payload"},
        {"name": "extra_load_w", "label": "额外功率请求", "type": "number", "unit": "W", "minimum": 0.0, "default": 50.0}]},
    "switch_stuck": {"magnitude_applicable": False, "parameters": [
        {"name": "branch", "label": "目标支路", "type": "string", "default": "payload"},
        {"name": "position", "label": "开关卡滞位置", "type": "string", "enum": ["off", "on"],
         "enum_labels": {"off": "断开", "on": "接通"}, "default": "off"}]},
    "mtb_coil_open": {
        "magnitude_applicable": False,
        "instructions": "二值故障：选择发生开路的磁力矩器轴，不填写通用幅值。",
        "parameters": [{"name": "axis_index", "label": "目标轴号", "type": "integer", "minimum": 0, "maximum": 2, "default": 0, "description": "0、1、2分别对应本体系X、Y、Z轴磁力矩器。"}],
    },
    "mtb_communication_loss": {
        "magnitude_applicable": False,
        "instructions": "二值故障：事件时间窗内保持上一时刻指令或按安全策略归零。",
        "parameters": [],
    },
    "mtb_coil_short": {
        "magnitude_applicable": False,
        "instructions": "使用剩余磁矩比例描述线圈短路后的输出能力。",
        "parameters": [
            {"name": "axis_index", "label": "目标轴号", "type": "integer", "minimum": 0, "maximum": 2, "default": 0, "description": "0、1、2分别对应本体系X、Y、Z轴。"},
            {"name": "remaining_dipole_ratio", "label": "剩余磁矩比例", "type": "number", "minimum": 0.0, "maximum": 1.0, "default": 0.3, "unit": "ratio", "description": "短路后仍可输出的磁矩比例；0表示完全无输出，1表示无损失。"},
        ],
    },
    "mtb_dipole_capacity_loss": {
        "magnitude_applicable": False,
        "instructions": "使用剩余能力比例描述磁矩输出能力退化。",
        "parameters": [{"name": "remaining_capacity_ratio", "label": "剩余磁矩能力比例", "type": "number", "minimum": 0.0, "maximum": 1.0, "default": 0.7, "unit": "ratio", "description": "1表示无退化，0表示完全丧失磁矩能力。"}],
    },
    "mtb_response_lag_increase": {
        "magnitude_applicable": False,
        "instructions": "通过时间常数放大倍数描述响应变慢程度。",
        "parameters": [{"name": "lag_multiplier", "label": "响应时间常数倍数", "type": "number", "minimum": 1.0, "maximum": 100.0, "default": 2.0, "unit": "ratio", "description": "1表示无退化，数值越大响应越慢。"}],
    },
    "radiator_rejection_loss": {
        "magnitude_applicable": False,
        "instructions": "通过剩余排热能力比例描述散热器能力丧失。",
        "parameters": [{"name": "remaining_capacity_ratio", "label": "剩余排热能力比例", "type": "number", "minimum": 0.0, "maximum": 1.0, "default": 0.5, "unit": "ratio", "description": "1表示标称能力，0表示完全失去排热能力。"}],
    },
    "radiator_surface_contamination": {
        "magnitude_applicable": False,
        "instructions": "通过发射率损失比例描述表面污染。",
        "parameters": [{"name": "emissivity_loss_ratio", "label": "发射率损失比例", "type": "number", "minimum": 0.0, "maximum": 1.0, "default": 0.2, "unit": "ratio", "description": "0表示无损失，1表示有效发射率降为零。"}],
    },
    "radiator_emissivity_decay": {
        "magnitude_applicable": False,
        "instructions": "通过发射率损失比例描述渐进退化。",
        "parameters": [{"name": "emissivity_loss_ratio", "label": "发射率损失比例", "type": "number", "minimum": 0.0, "maximum": 1.0, "default": 0.1, "unit": "ratio", "description": "0表示无退化，1表示有效发射率降为零。"}],
    },
    "radiator_area_degradation": {
        "magnitude_applicable": False,
        "instructions": "通过有效面积损失比例描述散热器可用面积退化。",
        "parameters": [{"name": "area_loss_ratio", "label": "有效面积损失比例", "type": "number", "minimum": 0.0, "maximum": 1.0, "default": 0.2, "unit": "ratio", "description": "0表示面积无损失，1表示有效面积降为零。"}],
    },
})


COMMON_PARAMETER_DESCRIPTIONS = {
    "physics_backend": "选择当前设备的物理计算实现；可用参数、事件和输出以所选后端合同为准。默认项目参考模型不等同于 Basilisk 原生物理。",
    "initial_attitude_error_deg": "仿真开始时航天器相对目标姿态的角度误差。数值越大，控制器需要更长时间或更大力矩完成收敛。",
    "initial_rate_deg_s": "仿真开始时机体三轴角速度，可填写单个数值或三元素数组 [x, y, z]。",
    "target_mode": "姿态控制目标模式：惯性定向、对地定向、对日定向或消旋。",
    "gyro_bias_deg_s": "陀螺三轴固定偏置，可填写单值或三元素数组；该偏置会叠加到真实角速度测量上。",
    "gyro_noise_std_deg_s": "陀螺测量噪声标准差。默认值较小，建议结合“陀螺噪声/残差”曲线观察。",
    "star_tracker_noise_deg": "星敏感器姿态测量噪声幅度，用于传感器代理模型。",
    "sun_sensor_noise_deg": "太阳敏感器测量噪声幅度，用于对日矢量测量代理。",
    "wheel_configuration": "反作用轮安装构型。三正交轮使用3个轮；四轮斜装和四轮金字塔使用4个轮，并通过显式体坐标系轴矩阵参与力矩分配。",
    "wheel_allocation_method": "由期望本体控制力矩求解各轮电机力矩的算法。当前实现为加权伪逆最小范数分配。",
    "wheel_allocation": "旧版兼容字段；新任务请使用反作用轮构型和力矩分配算法。",
    "environment_torques": "环境扰动力矩配置对象，可启用重力梯度、磁、气动和太阳光压等代理项。高级用户可用 JSON 编辑。",
    "sensor_dropout": "传感器中断窗口配置对象，例如 {\"start_s\": 20, \"duration_s\": 5}。高级用户可用 JSON 编辑。",
    "num_wheels": "反作用轮数量。标量参数会复制到所有轮，也可对各轮分别填写数组参数。",
    "wheel_inertia_kg_m2": "单个反作用轮转动惯量；可填写一个数值应用到全部轮，或填写与轮数一致的数组。",
    "max_motor_torque_nm": "反作用轮电机可输出的最大绝对力矩；可填单值或逐轮数组。",
    "max_speed_rad_s": "反作用轮允许的最大绝对转速；超过限制时会触发饱和。",
    "damping_nms": "反作用轮黏性阻尼系数；可填单值或逐轮数组。",
    "initial_wheel_speeds_rad_s": "各反作用轮的初始角速度，单位为 rad/s；可填单值或与轮数一致的数组。",
    "command_torque_nm": "施加到反作用轮的指令力矩；正负号决定加速方向，可填单值或逐轮数组。",
    "torque_profile_nm": "按采样步给出的力矩时序。填写 JSON 数组，例如 [0.01, 0.02, 0]；多轮时每个元素也可为数组。留空表示使用固定指令力矩。",
}

ADVANCED_TOKENS = {
    "profile", "matrix", "coefficient", "conductance", "emissivity", "inertia", "noise", "bias",
    "allocation", "environment", "dropout", "raan", "perigee", "anomaly", "eccentricity", "solver",
    "hysteresis", "deadband", "tracking", "specific", "impulse", "registry", "override",
}

SUBSYSTEM_PARAMETER_GROUPS: dict[str, tuple[dict[str, Any], ...]] = {
    "subsystem.adcs_fidelity.v1": (
        {"id": "spacecraft", "title": "航天器本体与初始状态", "description": "惯量、初始姿态、初始角速度和目标姿态。", "prefixes": ("inertia_", "spacecraft_", "initial_attitude", "initial_rate", "initial_quaternion", "initial_error", "target_quaternion", "target_reference", "target_mode")},
        {"id": "controller", "title": "姿态控制器", "description": "控制增益、指向要求和控制模式相关参数。", "prefixes": ("control_", "pointing_requirement")},
        {"id": "reaction_wheel", "title": "反作用轮组件", "description": "轮组数量、惯量、力矩/转速限制、初始轮速、功耗和分配策略。", "prefixes": ("num_reaction", "reaction_wheel", "wheel_", "max_wheel", "max_rw", "rw_", "initial_wheel")},
        {"id": "gyro", "title": "惯性测量单元 / 陀螺", "description": "陀螺偏置、测量噪声及传感器中断窗口。", "prefixes": ("gyro_", "sensor_dropout")},
        {"id": "star_tracker", "title": "星敏感器", "description": "星敏感器可用状态与测量噪声。", "prefixes": ("star_tracker",)},
        {"id": "sun_sensor", "title": "太阳敏感器", "description": "太阳敏感器可用状态与测量噪声。", "prefixes": ("sun_sensor",)},
        {"id": "environment", "title": "环境扰动力矩", "description": "重力梯度、磁、气动、太阳光压及外部扰动力矩配置。", "prefixes": ("environment_", "disturbance_", "external_disturbance")},
    ),
    "subsystem.eps.basic.v1": (
        {"id": "battery", "title": "蓄电池组件", "description": "容量、初始荷电状态和温度约束。", "prefixes": ("battery_", "initial_soc")},
        {"id": "solar_panel", "title": "太阳电池阵组件", "description": "阵列功率、效率、展开、入射方向、跟踪和阴影/食配置。", "prefixes": ("solar_", "sun_vector", "shadow_", "eclipse_")},
        {"id": "loads", "title": "功率负载组件", "description": "平台、载荷、姿控、通信和热控负载及负载时序。", "prefixes": ("bus_load", "payload_load", "adcs_load", "comm_load", "heater_load", "load_profile")},
        {"id": "pdu", "title": "配电单元组件", "description": "母线限值、配电效率和负载卸载策略。", "prefixes": ("pdu_", "enable_load_shedding", "shed_order", "payload_min_soc", "comm_min_soc", "heater_min_soc", "adcs_min_soc")},
    ),
    "subsystem.eps.source_native.v1": (
        {"id": "battery", "title": "蓄电池组件", "description": "电池容量和初始荷电状态。", "prefixes": ("battery_", "initial_soc")},
        {"id": "solar_panel", "title": "太阳电池阵组件", "description": "发电功率和阴影系数。", "prefixes": ("solar_", "shadow_")},
        {"id": "loads", "title": "功率负载组件", "description": "平台及各分系统功率负载。", "prefixes": ("bus_power", "payload_power", "comm_power", "adcs_power", "thermal_power")},
        {"id": "pdu", "title": "配电单元组件", "description": "配电母线最大功率。", "prefixes": ("pdu_",)},
    ),
    "subsystem.thermal.basic_lumped.v1": (
        {"id": "thermal_node", "title": "热节点组件", "description": "平台和电池节点的初始温度、热容、内热源和耦合热导。", "prefixes": ("initial_bus", "initial_battery", "bus_thermal", "battery_thermal", "internal_power", "battery_internal", "thermal_conductance")},
        {"id": "heater", "title": "加热器组件", "description": "加热功率、设定温度和回差。", "prefixes": ("heater_",)},
        {"id": "radiator", "title": "散热器组件", "description": "散热面积、发射率、退化和热沉温度。", "prefixes": ("radiator_", "sink_temp")},
        {"id": "environment", "title": "轨道热环境", "description": "太阳热输入、阴影和食段时序。", "prefixes": ("solar_heat", "shadow_", "eclipse_")},
        {"id": "limits", "title": "温度限值", "description": "平台和电池节点的冷热阈值。", "prefixes": ("bus_min", "bus_max", "battery_min", "battery_max")},
    ),
    "subsystem.thermal.source_native.v1": (
        {"id": "thermal_node", "title": "热节点组件", "description": "电池初始温度和分系统发热。", "prefixes": ("initial_battery", "payload_power", "eps_power")},
        {"id": "heater", "title": "加热器组件", "description": "加热器启用状态。", "prefixes": ("heater_",)},
        {"id": "environment", "title": "轨道热环境", "description": "阴影系数。", "prefixes": ("shadow_",)},
    ),
    "subsystem.comm.basic_ground_pass.v1": (
        {"id": "data", "title": "数据队列与星上存储", "description": "数据生成、初始积压、存储容量和下行请求。", "prefixes": ("generated_", "initial_backlog", "storage_capacity", "downlink_requested")},
        {"id": "transmitter", "title": "发射机组件", "description": "发射功率、待机功耗、原始码率和最大下行码率。", "prefixes": ("tx_power", "transmitter_", "raw_rate", "max_downlink")},
        {"id": "link", "title": "天线与链路预算", "description": "收发增益、链路损耗、频率、噪声温度和 Eb/N0 要求。", "prefixes": ("tx_gain", "rx_gain", "misc_loss", "freq_", "noise_temp", "downlink_eff", "required_ebn0")},
        {"id": "ground_station", "title": "地面站与轨道可见性", "description": "地面站配置及轨道高度、倾角和初始相位。", "prefixes": ("ground_station", "altitude_", "inclination_", "raan_", "arg_lat")},
        {"id": "eps", "title": "电源许可接口", "description": "电源分系统对下行任务的许可时序。", "prefixes": ("eps_allows",)},
    ),
    "subsystem.comm_data.source_native.v1": (
        {"id": "data", "title": "数据队列与星上存储", "description": "队列容量、初始积压和数据生成速率。", "prefixes": ("queue_", "initial_queue", "generated_")},
        {"id": "transmitter", "title": "发射机与下行", "description": "最大下行码率和可见性覆盖。", "prefixes": ("max_downlink", "access_override")},
        {"id": "eps", "title": "电源许可接口", "description": "电源分系统对下行任务的许可。", "prefixes": ("eps_allows",)},
    ),
    "subsystem.propulsion.source_native.v1": (
        {"id": "fuel_tank", "title": "燃料贮箱组件", "description": "推进剂容量和初始推进剂质量。", "prefixes": ("fuel_", "initial_fuel")},
        {"id": "thruster", "title": "推力器组件", "description": "点火请求和执行条件。", "prefixes": ("burn_requested",)},
        {"id": "eps", "title": "电源许可接口", "description": "点火所需最低 SOC、当前 SOC 和电源许可。", "prefixes": ("min_soc", "battery_soc", "eps_allows")},
    ),
    "subsystem.payload.source_native.v1": (
        {"id": "payload", "title": "载荷仪器组件", "description": "观测/待机功率和数据生成速率。", "prefixes": ("observation_power", "standby_power", "data_rate")},
        {"id": "pointing", "title": "姿态指向接口", "description": "载荷允许的最大指向误差和当前指向误差。", "prefixes": ("max_pointing", "pointing_error")},
        {"id": "permissions", "title": "电源与热控许可接口", "description": "电源和热控分系统对载荷工作的许可。", "prefixes": ("eps_allows", "thermal_allows")},
    ),
}

ADCS_COMMON_PARAMETERS = {
    "initial_attitude_error_deg", "initial_rate_deg_s", "target_mode", "gyro_bias_deg_s",
    "gyro_noise_std_deg_s", "star_tracker_noise_deg", "sun_sensor_noise_deg",
}


def _mapping(value: Any) -> dict[str, Any]:
    return copy.deepcopy(dict(value)) if isinstance(value, Mapping) else {}


def _canonical_level(level: str) -> str:
    value = str(level or "").strip().lower()
    return {"orbit": "orbit_environment", "environment": "orbit_environment", "integrated": "orbit_environment"}.get(value, value)


def _widget(field_type: str, payload: Mapping[str, Any]) -> str:
    explicit = payload.get("widget")
    if isinstance(explicit, str) and explicit.strip():
        return explicit.strip()
    if payload.get("enum"):
        return "select"
    normalized = field_type.lower()
    if normalized in {"boolean", "bool"}:
        return "checkbox"
    if normalized == "number":
        return "number"
    if normalized == "integer":
        return "integer"
    if normalized in {"number_or_array[number]", "vector3_or_number"}:
        return normalized
    if normalized.startswith("array") or normalized == "array":
        return "array"
    if normalized == "object":
        return "object_editor"
    return "text"


def _human_label(name: str) -> str:
    raw = str(name).strip()
    parts = [part for part in re.split(r"[_\-.]+", raw) if part]
    translated = [TOKEN_LABELS.get(part.lower(), part) for part in parts]
    label = "".join(translated)
    return label or raw


def _fallback_description(name: str, payload: Mapping[str, Any], label: str) -> str:
    if name in COMMON_PARAMETER_DESCRIPTIONS:
        return COMMON_PARAMETER_DESCRIPTIONS[name]
    field_type = str(payload.get("type") or "string")
    unit = str(payload.get("unit") or "").strip()
    type_hint = {
        "number": "数值参数",
        "integer": "整数参数",
        "boolean": "开关参数",
        "bool": "开关参数",
        "string": "文本或枚举参数",
        "object": "结构化配置对象",
        "array[number]": "数值数组",
        "array[bool]": "布尔数组",
        "array[string]": "文本数组",
        "array[array[number]]": "二维数值数组",
        "number_or_array[number]": "单个数值或逐对象数值数组",
        "vector3_or_number": "单个数值或三轴向量",
        "array[number_or_array[number]]": "按时间排列的数值或数组序列",
    }.get(field_type, "配置参数")
    text = f"{label}，属于{type_hint}。"
    if unit:
        text += f"单位为 {unit}（{UNIT_HINTS.get(unit, '以字段单位为准')}）。"
    if "default" in payload:
        text += f"默认值为 {payload.get('default')!r}。"
    bounds: list[str] = []
    if payload.get("min") is not None:
        bounds.append(f"不小于 {payload.get('min')}")
    if payload.get("max") is not None:
        bounds.append(f"不大于 {payload.get('max')}")
    if bounds:
        text += "取值应" + "且".join(bounds) + "。"
    if field_type.startswith("array") or "array" in field_type or field_type == "object":
        text += "页面支持 JSON 格式；简单一维数组也可使用逗号分隔输入。"
    return text


def _field_importance(capability_id: str, name: str) -> str:
    if name in {"environment_profile", "epoch_utc"}:
        return "common"
    if capability_id == "subsystem.adcs_fidelity.v1":
        return "common" if name in ADCS_COMMON_PARAMETERS else "advanced"
    tokens = set(name.lower().split("_"))
    return "advanced" if tokens & ADVANCED_TOKENS else "common"


def _field(
    path: str,
    payload: Mapping[str, Any],
    *,
    label: str | None = None,
    description: str | None = None,
    importance: str = "common",
) -> dict[str, Any]:
    field_type = str(payload.get("type") or "string")
    metadata = CORE_FIELD_METADATA.get(path, {})
    field_name = path.rsplit(".", 1)[-1]
    resolved_label = label or metadata.get("label") or _human_label(field_name)
    resolved_description = description or str(payload.get("description") or metadata.get("description") or "").strip()
    if not resolved_description:
        resolved_description = _fallback_description(field_name, payload, resolved_label)
    out: dict[str, Any] = {
        "path": path,
        "label": resolved_label,
        "type": field_type,
        "widget": _widget(field_type, payload),
        "required": bool(payload.get("required", False)),
        "description": resolved_description,
        "importance": importance,
        "input_examples": [],
    }
    for source, target in (
        ("default", "default"), ("unit", "unit"), ("min", "minimum"), ("max", "maximum"), ("enum", "enum"),
        ("enum_labels", "enum_labels"), ("editor_schema", "editor_schema"),
        ("fallback_path", "fallback_path"), ("profile_kind", "profile_kind"),
        ("uniform_input_length", "uniform_input_length"), ("input_hint", "input_hint"),
    ):
        if source in payload:
            out[target] = copy.deepcopy(payload[source])
    if out["widget"] in {"array", "number_or_array[number]", "vector3_or_number"}:
        out["input_examples"] = ["1.0", "[1.0, 2.0, 3.0]"]
    if out["widget"] == "object_editor":
        out["input_examples"] = ["{}", '{"start_s": 20, "duration_s": 5}']
    if out.get("enum") and not out.get("enum_labels"):
        out["enum_labels"] = {str(value): ENUM_VALUE_LABELS.get(field_name, {}).get(str(value), str(value)) for value in out["enum"]}
    return out


def _parameter_group(capability_id: str, name: str) -> dict[str, str]:
    """Return user-facing physical parameter groups without changing model semantics."""
    for group in SUBSYSTEM_PARAMETER_GROUPS.get(capability_id, ()):
        if any(str(name).startswith(prefix) for prefix in group.get("prefixes", ())):
            return {"group_id": str(group["id"]), "group_title": str(group["title"]), "group_description": str(group.get("description") or "")}
    if capability_id == "whole_spacecraft.unified_native.v1" and name.startswith(("downlink_", "link_")):
        return {"group_id": "whole_comm", "group_title": "整星通信", "group_description": "下行链路与地面接收机设置。"}

    key = str(name).lower()
    groups = (
        ("backend", "计算实现与模型选项", "选择计算实现或模型兼容方式；这些选项可能改变模型保真度和可用事件范围。", ("physics_backend", "backend", "solver_backend")),
        ("initial_state", "初始状态", "设置仿真开始时的状态；不确定时优先使用模型默认值。", ("initial_", "epoch_", "environment_profile")),
        ("actuator_mechanics", "执行机构与机械特性", "设置执行机构数量、惯量、力矩、转速、阻尼及相关机械特性。", ("num_wheels", "wheel_", "reaction_wheel", "max_motor_torque", "max_speed", "damping", "friction", "command_torque", "torque_profile")),
        ("sensing", "传感器与测量特性", "设置传感器偏置、噪声、精度和可用状态。", ("gyro_", "star_tracker", "sun_sensor", "sensor_", "bias", "noise", "measurement")),
        ("electrical", "电气与能源特性", "设置电压、电流、功率、容量、效率和电气限制。", ("battery_", "solar_", "power_", "voltage", "current", "capacity", "efficiency", "pdu_")),
        ("thermal", "热特性", "设置温度、热容、热导、加热和散热特性。", ("thermal_", "temperature", "temp_", "heater_", "radiator_", "conductance")),
        ("orbit_environment", "轨道与环境条件", "设置轨道参数、环境模型和外部扰动。", ("orbit_", "altitude", "inclination", "raan", "environment_", "disturbance_", "shadow_", "eclipse_")),
        ("limits", "能力边界与约束", "设置模型能力上限、阈值和保护限制。", ("max_", "min_", "limit_", "threshold", "timeout")),
    )
    for group_id, title, description, prefixes in groups:
        if any(key.startswith(prefix) for prefix in prefixes):
            return {"group_id": group_id, "group_title": title, "group_description": description}
    return {"group_id": "other", "group_title": "其他模型参数", "group_description": "当前能力合同支持的其他参数。"}


def _parameter_fields(contract: Any) -> list[dict[str, Any]]:
    capability_id = contract.capability_id
    fields: list[dict[str, Any]] = []
    for name, payload in _mapping(contract.data.get("parameters")).items():
        if not isinstance(payload, Mapping):
            continue
        label = PARAMETER_LABELS.get(str(name), _human_label(str(name)))
        reviewed = None
        if capability_id in {
            "subsystem.adcs_unified_native.v1", "subsystem.eps.unified_native.v1",
            "subsystem.propulsion.unified_native.v1", "subsystem.comm_data.unified_native.v1",
            "subsystem.payload.source_native.v1", "subsystem.thermal.basic_lumped.v1",
            "whole_spacecraft.unified_native.v1",
        }:
            reviewed = subsystem_field(str(name))
            if reviewed:
                label = reviewed[1]
            declared_label = payload.get("label")
            if isinstance(declared_label, str) and re.search(r"[\u3400-\u9fff]", declared_label):
                label = declared_label
        if _canonical_level(str(contract.target_level)) == "component":
            from .workbench_quantity_names import parameter_definition
            definition = parameter_definition(capability_id, str(name))
            if definition is None:
                raise ValueError(f"COMPONENT_PARAMETER_NAME_NOT_REVIEWED:{capability_id}:{name}")
            if payload.get("unit", "none") != definition["unit"]:
                raise ValueError(f"COMPONENT_PARAMETER_UNIT_MISMATCH:{capability_id}:{name}")
            label = definition["display_name_zh"]
        field = _field(
            f"parameters.values.{name}",
            payload,
            label=label,
            description=(COMMON_PARAMETER_DESCRIPTIONS["physics_backend"] + " " + str(payload.get("description") or "")
                         if name == "physics_backend" else COMMON_PARAMETER_DESCRIPTIONS.get(str(name))),
            importance=_field_importance(capability_id, str(name)),
        )
        field.update(_parameter_group(capability_id, str(name)))
        if reviewed and (capability_id.startswith("subsystem.") or reviewed[0] in {"空间环境", "姿控装机与定姿", "CMG 装机", "推进装机", "点火计划", "任务时间线", "第二台敏感器标定", "敏感器安装姿态"}):
            field.update(group_id=reviewed[0], group_title=reviewed[0], group_description="")
        fields.append(field)
    return fields


GUIDED_EFFECT_ALLOWLISTS: dict[str, dict[str, frozenset[str]]] = {
    "subsystem.adcs_unified_native.v1": {
        "fault": frozenset({"adcs_cmg_gimbal_stuck", "adcs_mtb_coil_open", "adcs_mtb_coil_short", "adcs_rw_jamming", "adcs_rw_motor_failure", "gyro_bias_step", "adcs_imu_unit_loss", "adcs_star_unit_dropout"}),
        "degradation": frozenset({"adcs_cmg_rate_loss", "adcs_mtb_capacity_loss", "adcs_rw_torque_authority_loss", "gyro_noise_increase"}),
        "constraint": frozenset(),
    },
    "subsystem.eps.unified_native.v1": {
        "fault": frozenset({"generation_storage_distribution_failure", "eps_branch_trip"}),
        "degradation": frozenset({"energy_margin_degradation"}),
        "constraint": frozenset(),
    },
    "subsystem.comm_data.unified_native.v1": {
        "fault": frozenset({"transmitter_rate_loss"}),
        "degradation": frozenset({"transmitter_rate_degradation"}),
        "constraint": frozenset(),
    },
    "whole_spacecraft.unified_native.v1": {
        "fault": frozenset({
            "adcs_cmg_gimbal_stuck", "adcs_mtb_coil_open", "adcs_mtb_coil_short",
            "payload_instrument_off",
            "comm_data_downlink_link_loss",
            "eps_battery_capacity_loss",
            "eps_branch_trip",
            "adcs_rw_jamming",
            "adcs_rw_motor_failure",
            "adcs_star_tracker_dropout",
            "adcs_imu_unit_loss", "adcs_star_unit_dropout",
            "gyro_bias_step",
            "propulsion_thruster_ignition_failure",
            "propulsion_thruster_valve_stuck_closed",
        }),
        "degradation": frozenset({
            "adcs_cmg_rate_loss", "adcs_mtb_capacity_loss",
            "solar_panel_efficiency_loss",
            "thermal_radiator_rejection_loss",
            "gyro_noise_increase",
            "rw_friction_degradation",
            "adcs_rw_torque_authority_loss",
            "propulsion_burn_impulse_loss",
            "propulsion_thruster_thrust_loss",
        }),
        "constraint": frozenset({
            "power_safe_mode_threshold",
            "adcs_reaction_wheel_speed_limit",
        }),
    },
}


def event_display(effect_id: str, owner: str, fallback: tuple[str, str]) -> tuple[str, str]:
    if effect_id == "saturation" and owner == "magnetometer":
        return "磁场测量饱和", "故障期间三轴磁场读数受 ±1 μT 的上限约束。"
    if effect_id == "saturation" and owner == "payload":
        return "仪器饱和（速率等效）", "按幅值降低观测数据生成率。"
    return EFFECT_LABELS_ZH.get(effect_id, fallback)


def _effect_templates(contract: Any, kind: str) -> list[dict[str, Any]]:
    templates: list[dict[str, Any]] = []
    guided_allowlist = GUIDED_EFFECT_ALLOWLISTS.get(contract.capability_id)
    for effect in contract.operator_contract.effects:
        if effect.kind != kind:
            continue
        if guided_allowlist is not None and effect.effect_id not in guided_allowlist.get(kind, frozenset()):
            continue
        label, detail = event_display(
            effect.effect_id, effect.owner,
            (output_label(effect.effect_id), f"作用对象：{effect.owner}；运行时验证方式：{effect.verification}。"),
        )
        event_schema = copy.deepcopy(EVENT_FIELD_SCHEMAS.get(effect.effect_id, {}))
        if effect.effect_id == "saturation" and effect.owner == "magnetometer":
            event_schema["magnitude_applicable"] = False
        parameter_fields = list(event_schema.get("parameters") or [])
        parameter_defaults = {
            str(field["name"]): copy.deepcopy(field.get("default"))
            for field in parameter_fields if field.get("name") and "default" in field
        }
        templates.append({
            "effect": effect.effect_id,
            "label": label,
            "kind": effect.kind,
            "owner": effect.owner,
            "implementation": effect.implementation,
            "evidence_fields": list(effect.evidence_fields),
            "description": detail,
            "instructions": str(event_schema.get("instructions") or detail),
            "magnitude_applicable": bool(event_schema.get("magnitude_applicable", True)),
            **({"persistent": True} if event_schema.get("persistent") else {}),
            "parameter_fields": parameter_fields,
            "default_event": {
                "id": f"{effect.effect_id}_1", "event_type": kind, "target": effect.owner,
                "effect": effect.effect_id, "label": label, "start_s": 0.0, "implementation": "auto",
                "delivery": "runtime_constraint" if kind == "constraint" else "modifier", "parameters": parameter_defaults,
                **({"magnitude": copy.deepcopy(event_schema.get("default_magnitude", 1.0 if kind == "fault" else 0.2))}
                   if bool(event_schema.get("magnitude_applicable", True)) and kind in {"fault", "degradation"} else {}),
            },
        })
    return templates


def _default_qoi(contract: Any) -> list[str]:
    observability = contract.operator_contract.observability
    preferred = [
        "mission_success_score", "energy_conservation_status", "data_conservation_status",
        "proxy_coupling_runtime_status",
    ]
    available = set(observability.qoi)
    selected = [name for name in preferred if name in available]
    return selected or list(observability.qoi[:8])


def _output_description(name: str, unit: str | None, *, destination: str) -> str:
    lower = name.lower()
    known = {
        "time_s": "仿真时间轴。",
        "attitude.truth.pointing_error_deg": "由官方 Basilisk Spacecraft 状态记录的真实姿态相对惯性参考误差，不是传感器融合估计值。",
        "adcs.pointing.error_deg": "当前姿态相对目标姿态的最短旋转角误差。",
        "adcs.sensor.gyro_measured_rad_s_0": "陀螺 X 轴测量值，包含真实角速度、固定偏置和配置的测量噪声。",
        "adcs.sensor.gyro_measured_rad_s_1": "陀螺 Y 轴测量值，包含真实角速度、固定偏置和配置的测量噪声。",
        "adcs.sensor.gyro_measured_rad_s_2": "陀螺 Z 轴测量值，包含真实角速度、固定偏置和配置的测量噪声。",
        "adcs.sensor.gyro_noise_rad_s_0": "陀螺 X 轴本次采样叠加的确定性噪声分量。",
        "adcs.sensor.gyro_noise_rad_s_1": "陀螺 Y 轴本次采样叠加的确定性噪声分量。",
        "adcs.sensor.gyro_noise_rad_s_2": "陀螺 Z 轴本次采样叠加的确定性噪声分量。",
    }
    if lower in known:
        text = known[lower]
    elif "pointing" in lower and "error" in lower:
        text = "姿态或指向误差，用于判断控制收敛程度。"
    elif "soc" in lower:
        text = "电池荷电状态，通常范围为 0 至 1。"
    elif "speed" in lower:
        text = "转速时序或转速统计量。"
    elif "torque" in lower:
        text = "控制、扰动或执行机构力矩。"
    elif "temperature" in lower or "temp" in lower:
        text = "温度时序或温度统计量。"
    elif "power" in lower:
        text = "功率时序或功率统计量。"
    elif "data" in lower or "queue" in lower or "storage" in lower:
        text = "数据生成、积压、存储或下行相关量。"
    elif name.endswith(".*"):
        text = "通配输出：匹配该命名空间下的全部可观测字段。"
    else:
        text = f"{output_label(name)}，用于{destination}。"
    if unit:
        text += f"单位：{unit}。"
    return text


OUTPUT_GROUPS: tuple[tuple[str, str, str], ...] = (
    ("attitude.", "adcs_attitude", "姿态状态"),
    ("control.", "adcs_control", "姿态控制器"),
    ("rw.", "adcs_rw", "反作用轮"),
    ("adcs.attitude.", "adcs_attitude", "姿态状态"),
    ("adcs.pointing.", "adcs_pointing", "姿态指向"),
    ("adcs.rate.", "adcs_rate", "机体角速度"),
    ("adcs.sensor.", "adcs_sensor", "姿态传感器"),
    ("adcs.fusion.", "adcs_fusion", "姿态融合估计器"),
    ("adcs.control.", "adcs_control", "姿态控制器"),
    ("adcs.rw.", "adcs_rw", "反作用轮"),
    ("adcs.power.", "adcs_power", "姿态控制功耗"),
    ("adcs.environment.", "adcs_environment", "姿态环境扰动"),
    ("adcs.cmg.", "adcs_cmg", "控制力矩陀螺"),
    ("adcs.imu.", "adcs_imu", "惯性测量单元"),
    ("adcs.magnetometer.", "adcs_magnetometer", "磁强计"),
    ("adcs.mtb.", "adcs_mtb", "磁力矩器"),
    ("adcs.reaction_wheel.", "adcs_rw", "反作用轮"),
    ("adcs.star_tracker.", "adcs_star_tracker", "星敏感器"),
    ("adcs.sun_sensor.", "adcs_sun_sensor", "太阳敏感器"),
    ("adcs.event.", "adcs_event", "姿态事件"),
    ("adcs.pointing_error", "adcs_pointing", "姿态指向"),
    ("adcs.angular_rate", "adcs_rate", "机体角速度"),
    ("adcs.disturbance", "adcs_environment", "姿态环境扰动"),
    ("adcs.", "adcs_state", "姿态控制综合"),
    ("eps.battery.", "eps_battery", "电池"),
    ("eps.solar.", "eps_solar", "太阳阵列"),
    ("eps.loads.", "eps_loads", "用电负载"),
    ("eps.pdu.", "eps_pdu", "配电单元"),
    ("eps.power.", "eps_power", "能源平衡"),
    ("eps.source_native.", "eps_native", "能源分系统综合"),
    ("eps.", "eps_native", "能源分系统综合"),
    ("thermal.node.", "thermal_nodes", "热节点"),
    ("thermal.heat.", "thermal_heat", "热流与热源"),
    ("thermal.heater.", "thermal_heater", "加热器"),
    ("thermal.radiator.", "thermal_radiator", "散热器"),
    ("thermal.coupling.", "thermal_coupling", "热耦合"),
    ("thermal.source_native.", "thermal_native", "热控分系统综合"),
    ("thermal.control.", "thermal_control", "热控控制器"),
    ("thermal.energy_balance.", "thermal_balance", "热平衡"),
    ("thermal.", "thermal_native", "热控分系统综合"),
    ("ground.", "comm_ground", "地面站可见性"),
    ("comm.access.", "comm_access", "地面站可见性"),
    ("comm.link.", "comm_link", "通信链路"),
    ("comm.transmitter.", "comm_tx", "发射机"),
    ("comm.tx.", "comm_tx", "发射机"),
    ("comm.downlink", "comm_downlink", "下行链路"),
    ("comm.power", "comm_power", "通信功耗"),
    ("comm.data.", "comm_data", "通信数据队列"),
    ("comm.data_queue.", "comm_data_queue", "数据队列"),
    ("comm.storage.", "comm_storage", "星上存储"),
    ("comm.", "comm_native", "通信分系统综合"),
    ("comm_data.", "comm_native", "通信数据分系统综合"),
    ("storage.", "comm_storage", "数据存储"),
    ("data.", "comm_storage", "数据存储"),
    ("coupled.data.", "coupled_data", "数据耦合校核"),
    ("payload.", "payload", "载荷"),
    ("comm_data.source_native.", "comm_native", "通信数据分系统综合"),
    ("payload.source_native.", "payload", "载荷"),
    ("propulsion.source_native.", "propulsion", "推进分系统"),
    ("propulsion.", "propulsion", "推进与点火"),
    ("orbit.", "orbit", "轨道状态"),
    ("environment.", "environment", "空间环境"),
    ("spacecraft.attitude.", "whole_adcs", "整星姿态"),
    ("spacecraft.power.", "whole_eps", "整星能源"),
    ("spacecraft.thermal.", "whole_thermal", "整星热控"),
    ("spacecraft.", "whole_spacecraft", "整星综合"),
    ("coupled.", "coupled", "跨分系统耦合"),
    ("int1.", "coupled", "跨分系统耦合"),
    ("event.", "runtime_event", "运行事件"),
    ("battery_", "whole_eps", "整星能源"),
    ("net_power_", "whole_eps", "整星能源"),
    ("data_", "whole_data", "整星数据"),
    ("thermal_", "whole_thermal", "整星热控"),
    ("attitude_", "whole_adcs", "整星姿态"),
    ("adcs_control_", "whole_adcs", "整星姿态"),
    ("rate_error_", "whole_adcs", "整星姿态"),
    ("payload_", "whole_payload", "整星载荷"),
    ("downlink_", "whole_comm", "整星通信"),
    ("propellant_", "whole_propulsion", "整星推进"),
    ("tank_", "whole_propulsion", "整星推进"),
    ("orbit_", "orbit", "轨道状态"),
    ("eclipse_", "environment", "空间环境"),
    ("cumulative_", "whole_data", "整星数据"),
    ("instrument_", "whole_payload", "整星载荷"),
    ("ground_", "whole_comm", "整星通信"),
    ("rf_", "whole_comm", "整星通信"),
    ("transmitter_", "whole_comm", "整星通信"),
    ("heater_", "whole_thermal", "整星热控"),
    ("pdu_", "whole_eps", "整星能源"),
    ("power_", "whole_eps", "整星能源"),
    ("shunt_", "whole_eps", "整星能源"),
    ("fuel_", "whole_propulsion", "整星推进"),
    ("propulsion_", "whole_propulsion", "整星推进"),
)

def output_group(name: str) -> tuple[str, str]:
    raw = str(name)
    for prefix, group_id, label in OUTPUT_GROUPS:
        if raw.startswith(prefix):
            return group_id, label
    return "other", "其他可观测量"


_COMPONENT_OUTPUT_GROUPS = {
    "adcs_sensor", "adcs_rw", "adcs_cmg", "adcs_imu", "adcs_magnetometer", "adcs_mtb",
    "adcs_star_tracker", "adcs_sun_sensor",
    "eps_battery", "eps_solar", "eps_loads", "eps_pdu",
    "thermal_nodes", "thermal_heater", "thermal_radiator",
    "comm_ground", "comm_link", "comm_tx", "comm_storage", "comm_data_queue",
}

_WHOLE_SPACECRAFT_OUTPUT_GROUPS = {
    "orbit", "environment", "coupled_data",
    "whole_eps", "whole_data", "whole_thermal", "whole_adcs",
    "whole_payload", "whole_comm", "whole_propulsion", "whole_spacecraft",
}

_OUTPUT_SUBSYSTEM_PREFIXES: tuple[tuple[str, str, str], ...] = (
    ("attitude", "adcs", "姿态控制分系统"),
    ("control", "adcs", "姿态控制分系统"),
    ("rw", "adcs", "姿态控制分系统"),
    ("adcs", "adcs", "姿态控制分系统"),
    ("eps", "eps", "能源分系统"),
    ("thermal", "thermal", "热控分系统"),
    ("comm_data", "comm_data", "通信与数据分系统"),
    ("comm", "comm_data", "通信与数据分系统"),
    ("ground", "comm_data", "通信与数据分系统"),
    ("storage", "comm_data", "通信与数据分系统"),
    ("coupled_data", "comm_data", "通信与数据分系统"),
    ("coupled", "coupled", "跨分系统耦合"),
    ("payload", "payload", "载荷分系统"),
    ("propulsion", "propulsion", "推进分系统"),
)

_TRACE_PATTERN_EXPANSIONS: dict[str, tuple[str, ...]] = {
    **{f'thermal.*_{field}': tuple(f'thermal.{node}_{field}' for node in
        ('battery', 'electronics', 'payload', 'adcs', 'structure', 'solar_panel', 'comm', 'propulsion'))
       for field in ('direct_solar_heat_w', 'albedo_heat_w', 'earth_ir_heat_w', 'electrical_extracted_w')},
    "adcs.body_rate_rad_s_*": tuple(f"adcs.body_rate_rad_s_{axis}" for axis in "xyz"),
    "adcs.rw.speed_rad_s_*": tuple(f"adcs.rw.speed_rad_s_{index}" for index in range(3)),
    **{f"adcs.cmg.{key}_*": tuple(f"adcs.cmg.{key}_{i}" for i in indices)
       for key, indices in (("gimbal_angle_rad", range(4)), ("gimbal_rate_rad_s", range(4)), ("body_torque_nm", "xyz"))},
    "adcs.magnetic_bars.torque_nm_*": tuple(f"adcs.magnetic_bars.torque_nm_{axis}" for axis in "xyz"),
    "adcs.magnetometer_2.field_sensor_t_*": tuple(f"adcs.magnetometer_2.field_sensor_t_{axis}" for axis in "xyz"),
    "adcs.magnetic_bars.dipole_am2_*": tuple(f"adcs.magnetic_bars.dipole_am2_{axis}" for axis in "xyz"),
    "adcs.imu_2.gyro_rad_s_*": tuple(f"adcs.imu_2.gyro_rad_s_{axis}" for axis in "xyz"),
    "adcs.star_tracker_2.q*": tuple(f"adcs.star_tracker_2.q{i}" for i in range(4)),
    "adcs.star_tracker.q*": tuple(f"adcs.star_tracker.q{index}" for index in range(4)),
    "adcs.magnetometer.tesla_*": tuple(f"adcs.magnetometer.tesla_{axis}" for axis in "xyz"),
    "adcs.sensor.gyro_measured_rad_s_*": tuple(f"adcs.sensor.gyro_measured_rad_s_{axis}" for axis in "xyz"),    "adcs.sensor.gyro_measured_platform_rad_s_*": tuple(f"adcs.sensor.gyro_measured_platform_rad_s_{axis}" for axis in "xyz"),
    "adcs.sensor.gyro_measured_body_rad_s_*": tuple(f"adcs.sensor.gyro_measured_body_rad_s_{axis}" for axis in "xyz"),
    "adcs.fusion.estimated_mrp_BN_*": tuple(f"adcs.fusion.estimated_mrp_BN_{axis}" for axis in "xyz"),
    "adcs.fusion.estimated_omega_BN_B_*": tuple(f"adcs.fusion.estimated_omega_BN_B_{axis}" for axis in "xyz"),
    "adcs.magnetometer.reference_n_tesla_*": tuple(f"adcs.magnetometer.reference_n_tesla_{axis}" for axis in "xyz"),
    "adcs.magnetometer.measured_body_tesla_*": tuple(f"adcs.magnetometer.measured_body_tesla_{axis}" for axis in "xyz"),
    "adcs.sensor.gyro_bias_rad_s_*": tuple(f"adcs.sensor.gyro_bias_rad_s_{axis}" for axis in "xyz"),
    "adcs.sensor.gyro_noise_rad_s_*": tuple(f"adcs.sensor.gyro_noise_rad_s_{axis}" for axis in "xyz"),
    "adcs.rw.command_torque_nm_*": tuple(f"adcs.rw.command_torque_nm_{index}" for index in range(3)),
    "adcs.control.applied_torque_nm_*": tuple(f"adcs.control.applied_torque_nm_{index}" for index in range(3)),
    "adcs.rw.effective_drag_nms_*": tuple(f"adcs.rw.effective_drag_nms_{index}" for index in range(3)),
    "adcs.rw.effective_max_torque_nm_*": tuple(f"adcs.rw.effective_max_torque_nm_{index}" for index in range(3)),
    "adcs.rw.effective_torque_ratio_*": tuple(f"adcs.rw.effective_torque_ratio_{index}" for index in range(3)),
    "adcs.rw.effective_max_speed_rad_s_*": tuple(f"adcs.rw.effective_max_speed_rad_s_{index}" for index in range(3)),
    "propulsion.thrust_force_n_*": ("propulsion.thrust_force_n_0", "propulsion.thrust_force_n_1"),
    "thermal.*_temp_k": tuple(
        f"thermal.{node}_temp_k"
        for node in ("battery", "electronics", "payload", "adcs", "structure", "solar_panel", "comm", "propulsion")
    ),
    "thermal.*_safe": tuple(
        f"thermal.{node}_safe"
        for node in ("battery", "electronics", "payload", "adcs", "structure", "solar_panel", "comm", "propulsion")
    ),
    "thermal.*_heat_input_w": tuple(
        f"thermal.{node}_heat_input_w"
        for node in ("battery", "electronics", "payload", "adcs", "structure", "solar_panel", "comm", "propulsion")
    ),
}


def _explicit_output_rows(contract: Any, key: str) -> list[Any]:
    outputs = _mapping(contract.data.get("outputs"))
    aliases = (key, "trace_fields") if key == "trace" else (key, "qoi")
    for alias in aliases:
        value = outputs.get(alias)
        if isinstance(value, list) and value:
            # Keep trace patterns as expansion instructions. Only patterns
            # registered in _TRACE_PATTERN_EXPANSIONS become selectable fields;
            # unknown patterns remain visible in unresolved_trace_patterns.
            include_trace_patterns = key == "trace"
            return [
                item for item in value
                if (
                    isinstance(item, Mapping)
                    and item.get("name")
                    and (
                        include_trace_patterns
                        or not any(token in str(item.get("name")) for token in ("*", "?", "["))
                    )
                )
                or (
                    isinstance(item, str)
                    and item.strip()
                    and (include_trace_patterns or not any(token in item for token in ("*", "?", "[")))
                )
            ]
    return []


def _expand_trace_name(name: str) -> tuple[str, ...]:
    if name in {"orbit.position_m_*", "orbit.velocity_m_s_*", "orbit.sun_position_m_*"}:
        return tuple(name.replace("*",axis) for axis in "xyz")
    if not any(token in name for token in ("*", "?", "[")):
        return (name,)
    return _TRACE_PATTERN_EXPANSIONS.get(name, ())


def output_hierarchy(
    name: str,
    *,
    group_id: str | None = None,
    group_label: str | None = None,
    target_level: str | None = None,
) -> dict[str, str]:
    """Return stable UI hierarchy metadata for one observable output."""

    resolved_group_id, resolved_group_label = output_group(name)
    group_id = str(group_id or resolved_group_id)
    group_label = str(group_label or resolved_group_label)
    raw_prefix = str(name).split(".", 1)[0].lower()
    subsystem_id = "whole_spacecraft"
    subsystem_label = "整星综合"
    for prefix, candidate_id, candidate_label in _OUTPUT_SUBSYSTEM_PREFIXES:
        if raw_prefix == prefix or str(name).lower().startswith(f"{prefix}."):
            subsystem_id = candidate_id
            subsystem_label = candidate_label
            break

    canonical_target_level = _canonical_level(str(target_level or ""))
    if group_id in _WHOLE_SPACECRAFT_OUTPUT_GROUPS:
        scope_id, scope_label = "whole_spacecraft", "整星"
        subsystem_id, subsystem_label = "whole_spacecraft", "整星综合"
    elif group_id in _COMPONENT_OUTPUT_GROUPS or canonical_target_level == "component":
        scope_id, scope_label = "component", "部件"
    else:
        scope_id, scope_label = "subsystem", "分系统"

    return {
        "scope_id": scope_id,
        "scope_label": scope_label,
        "subsystem_id": subsystem_id,
        "subsystem_label": subsystem_label,
        "node_id": group_id,
        "node_label": group_label,
    }


def _output_options(contract: Any, key: str, fallback: tuple[str, ...] | list[str]) -> list[dict[str, Any]]:
    rows = _explicit_output_rows(contract, key)
    by_name = {
        str(item.get("name")): item
        for item in rows
        if isinstance(item, Mapping) and item.get("name")
    }
    if key == "trace":
        metadata = _mapping(_mapping(contract.data.get("outputs")).get("trace_metadata"))
        by_name = {**metadata, **by_name}
    source_names = [
        str(item.get("name")) if isinstance(item, Mapping) else str(item)
        for item in rows
        if (isinstance(item, Mapping) and item.get("name")) or isinstance(item, str)
    ] or list(fallback)
    names: list[str] = []
    for source_name in source_names:
        expanded = _expand_trace_name(source_name) if key == "trace" else (source_name,)
        for name in expanded:
            if name not in names:
                names.append(name)
    destination = "结果摘要" if key == "summary" else "曲线和遥测"
    options: list[dict[str, Any]] = []
    for name in names:
        source_pattern = next(
            (pattern for pattern in source_names if name in _expand_trace_name(pattern)),
            name,
        ) if key == "trace" else name
        payload = by_name.get(name, by_name.get(source_pattern, {}))
        if key == "trace" and not _is_plottable_trace(name, payload):
            continue
        unit = payload.get("unit")
        for prefix, physical_unit in (("adcs.cmg.body_torque_nm_", "N*m"), ("adcs.cmg.gimbal_angle_rad_", "rad"),
                                      ("adcs.cmg.gimbal_rate_rad_s_", "rad/s"), ("propulsion.net_force_b_", "N"),
                                      ("propulsion.net_torque_b_", "N*m")):
            if name.startswith(prefix):
                unit = physical_unit
                break
        component_definition = None
        if _canonical_level(str(contract.target_level)) == "component":
            from .workbench_quantity_names import output_definition
            component_definition = output_definition(
                name, capability_id=contract.capability_id, kind=key,
            )
            if component_definition is None:
                continue
            if unit != component_definition["unit"]:
                raise ValueError(f"COMPONENT_OUTPUT_UNIT_MISMATCH:{contract.capability_id}:{name}")
            if component_definition["dtype"] is not None and payload.get("dtype") != component_definition["dtype"]:
                raise ValueError(f"COMPONENT_OUTPUT_TYPE_MISMATCH:{contract.capability_id}:{name}")
        group_id, group_label = output_group(name)
        hierarchy = output_hierarchy(
            name,
            group_id=group_id,
            group_label=group_label,
            target_level=contract.target_level,
        )
        options.append({
            "name": name,
            "label": component_definition["display_name_zh"] if component_definition else output_label(name, capability_id=contract.capability_id),
            "object_id": component_definition["object_id"] if component_definition else None,
            "unit": unit,
            "dtype": payload.get("dtype"),
            "plottable": key == "trace",
            "group_id": group_id,
            "group_label": group_label,
            **hierarchy,
            "description": str(payload.get("description") or _output_description(name, str(unit) if unit else None, destination=destination)),
        })
    return options


def _default_plots(contract: Any) -> list[str]:
    observability = contract.operator_contract.observability
    return [item["name"] for item in _output_options(contract, "trace", observability.trace_fields)[:4]]


def capability_output_defaults(capability: Any) -> dict[str, list[str]]:
    """One default output policy shared by UI, prompts and synthetic SFT labels."""
    contract = get_capability(capability) if isinstance(capability,str) else capability
    return {"qoi":_default_qoi(contract),"plots":_default_plots(contract)}


def _capability_display_name(capability_id: str, fallback: str) -> str:
    try:
        for item in workbench_presentation_catalog().get("objects", []):
            for variant in item.get("variants", []):
                if variant.get("capability_id") != capability_id:
                    continue
                object_name = str(item.get("name_zh") or fallback)
                variant_name = str(variant.get("name_zh") or "").strip()
                if len(item.get("variants", [])) > 1 and variant_name and variant_name != object_name:
                    return f"{object_name} · {variant_name}"
                return object_name
    except Exception:
        pass
    return fallback


def _simulation_defaults(contract: Any) -> dict[str, float]:
    """Resolve capability-owned simulation defaults without creating a second source of truth."""

    resolved = {"duration_s": 60.0, "sample_s": 10.0, "step_s": 10.0}
    parameters = _mapping(contract.data.get("simulation_parameters"))
    for form_key, contract_key in (
        ("duration_s", "duration_s"),
        ("sample_s", "sample_s"),
        ("step_s", "solver.step_s"),
    ):
        payload = parameters.get(contract_key)
        if not isinstance(payload, Mapping) or "default" not in payload:
            continue
        try:
            value = float(payload["default"])
        except (TypeError, ValueError):
            continue
        if value > 0.0:
            resolved[form_key] = value
    return resolved


def _default_form(contract: Any) -> dict[str, Any]:
    data = contract.data
    parameter_values = {
        name: copy.deepcopy(payload["default"])
        for name, payload in _mapping(data.get("parameters")).items()
        if isinstance(payload, Mapping) and "default" in payload
    }
    level = _canonical_level(contract.target_level)
    implementation = _mapping(data.get("implementation"))
    accepted_backends = implementation.get("accepted_task_backends")
    backend = "selective_unified_basilisk_assembly"
    if isinstance(accepted_backends, (list, tuple)):
        normalized_backends = [str(item).strip() for item in accepted_backends if str(item).strip()]
        if len(normalized_backends) == 1:
            backend = normalized_backends[0]
    simulation_defaults = _simulation_defaults(contract)
    task_id = contract.capability_id.replace(".", "_")
    technical_name = str(data.get("name") or contract.capability_id)
    display_name = _capability_display_name(contract.capability_id, technical_name)
    return {
        "capability_id": contract.capability_id,
        "task": {"id": task_id, "name": display_name, "description": "", "tags": ["schema_form"]},
        "simulation": {
            "level": level,
            **({"subsystem": contract.target_name} if level == "subsystem" else {}),
            "duration_s": simulation_defaults["duration_s"],
            "sample_s": simulation_defaults["sample_s"],
            "step_s": simulation_defaults["step_s"],
            "backend": backend, "random_seed": 0,
        },
        "parameters": {"profile": "demo", "values": parameter_values},
        "events": {"faults": [], "degradations": [], "constraints": []},
        "outputs": {
            "output_root": f"runs/{task_id}", "trace_format": "csv",
            **capability_output_defaults(contract),
            "telemetry_streams": [], "fmea": {"enabled": False, "formats": ["csv", "json"]},
            "include_summary": True, "include_trace": True, "include_labels": True, "include_manifest": True,
        },
        "assurance": {
            "fidelity_level": "declared_by_capability", "claim_level": "analysis_only",
            "validation_profile": "default", "parameter_profile": "demo", "allow_proxy": False,
        },
        "model": {"capability_id": contract.capability_id, "target": {"level": level, "name": contract.target_name, "mode": "nominal"}},
    }


def _parameter_sections(contract: Any, fields: list[dict[str, Any]]) -> list[dict[str, Any]]:
    parameter_fields = [item for item in fields if item["path"].startswith("parameters.")]
    if contract.capability_id == "whole_spacecraft.unified_native.v1":
        from .interactive.continuous_initial_config import initial_configuration_catalog

        groups = initial_configuration_catalog()["groups"]
        assigned: set[str] = set()
        sections = []
        for group_id, title in (("orbital_environment", "空间环境"), ("adcs_installation", "姿控装机与定姿"), ("cmg_installation", "CMG 装机"), ("propulsion_installation", "推进装机"), ("sensor_mounts", "敏感器安装姿态"), ("second_sensor_calibration","第二台敏感器标定"), ("pulse_schedule","点火计划"), ("mission_schedule","任务时间线")):
            paths = [field["path"] for field in parameter_fields if field.get("group_title") == title]
            if paths:
                assigned.update(paths)
                sections.append({"id": f"parameters_{group_id}", "title": title, "description": "", "field_paths": paths, "parameter_group": group_id})
        for group in groups:
            names = {field["name"] for field in group["fields"]}
            if group["group"] == "propulsion":
                names.add("propulsion_transfer_j2")
            paths = [field["path"] for field in parameter_fields if field["path"].split(".")[-1] in names and field["path"] not in assigned]
            if paths:
                assigned.update(paths)
                sections.append({"id": f"parameters_{group['group']}", "title": group["label"],
                                 "description": "展开配置该子系统参数；搜索可直接定位字段。",
                                 "field_paths": paths, "parameter_group": group["group"]})
        remaining = [field["path"] for field in parameter_fields if field["path"] not in assigned]
        if remaining:
            sections.insert(0, {"id": "parameters_general", "title": "整星公共参数", "description": "环境与公共模型配置。",
                                "field_paths": remaining, "parameter_group": "general"})
        return sections
    has_display_groups = any(str(item.get("group_id") or "other") != "other" for item in parameter_fields)
    if not has_display_groups:
        return [{"id": "parameters", "title": "模型参数", "description": "参数按物理意义分组；专业参数可按需展开。", "field_paths": [item["path"] for item in parameter_fields]}]
    sections: list[dict[str, Any]] = []
    seen: set[str] = set()
    for field in parameter_fields:
        group_id = str(field.get("group_id") or "other")
        if group_id in seen:
            continue
        seen.add(group_id)
        grouped = [item["path"] for item in parameter_fields if str(item.get("group_id") or "other") == group_id]
        sections.append({
            "id": f"parameters_{group_id}",
            "title": str(field.get("group_title") or "模型参数"),
            "description": str(field.get("group_description") or "常用参数默认显示，专业参数可按需展开。"),
            "field_paths": grouped,
            "parameter_group": group_id,
        })
    return sections


def capability_form_schema(capability_id: str, *, physics_backend: str | None = None) -> dict[str, Any]:
    """Return a registry-derived form contract for one capability."""

    base_contract = get_capability(capability_id)
    contract = select_capability_backend(base_contract, physics_backend)
    data = contract.data
    observability = contract.operator_contract.observability
    simulation_defaults = _simulation_defaults(contract)
    fields = [
        _field("task.id", {"type": "string", "required": True}, importance="common"),
        _field("task.name", {"type": "string", "required": False}, importance="common"),
        _field("simulation.duration_s", {"type": "number", "required": True, "min": 1e-9, "unit": "s", "default": simulation_defaults["duration_s"]}, importance="common"),
        _field("simulation.sample_s", {"type": "number", "required": True, "min": 1e-9, "unit": "s", "default": simulation_defaults["sample_s"]}, importance="common"),
        _field("simulation.step_s", {"type": "number", "required": False, "min": 1e-9, "unit": "s", "default": simulation_defaults["step_s"]}, importance="advanced"),
        *_parameter_fields(contract),
    ]
    summary_options = _output_options(contract, "summary", observability.qoi)
    trace_options = _output_options(contract, "trace", observability.trace_fields)
    explicit_trace_rows = _explicit_output_rows(contract, "trace")
    trace_source_names = [
        str(item.get("name")) if isinstance(item, Mapping) else str(item)
        for item in explicit_trace_rows
        if (isinstance(item, Mapping) and item.get("name")) or isinstance(item, str)
    ] or list(observability.trace_fields)
    unresolved_trace_patterns = [
        name
        for name in trace_source_names
        if any(token in name for token in ("*", "?", "[")) and not _expand_trace_name(name)
    ]
    modes = _mapping(data.get("modes"))
    catalog = {
        "faults": _effect_templates(contract, "fault"),
        "degradations": _effect_templates(contract, "degradation"),
        "constraints": _effect_templates(contract, "constraint"),
        "timed_degradation_supported": bool(modes.get("degradation", {}).get("timed_events_supported", True)),
    }
    if data.get("selected_physics_backend") and set(modes) == {"nominal"}:
        catalog["timed_degradation_supported"] = False
        catalog["unavailable_reason"] = "当前物理计算后端仅支持正常工况。切换到项目参考模型后可配置事件。"
    return {
        "schema_version": FORM_SCHEMA_VERSION,
        "task_spec_schema_version": CANONICAL_TASK_SPEC_VERSION,
        "capability": {
            "capability_id": contract.capability_id, "name": data.get("name"), "summary": data.get("summary"),
            "level": _canonical_level(contract.target_level), "target": contract.target_name, "trust_level": contract.trust_level,
            "lifecycle": contract.lifecycle, "limitations": list(contract.operator_contract.assurance.limitations),
        },
        "sections": [
            {"id": "identity", "title": "任务信息", "description": "定义任务的显示名称和机器标识。", "field_paths": ["task.id", "task.name"]},
            {"id": "simulation", "title": "仿真时间配置", "description": "控制仿真总时长、结果采样和内部推进步长。", "field_paths": ["simulation.duration_s", "simulation.sample_s", "simulation.step_s"]},
            *_parameter_sections(contract, fields),
            {"id": "events", "title": "故障、退化与运行约束", "repeatable": True},
            {"id": "outputs", "title": "输出与曲线", "repeatable": True},
            {"id": "assurance", "title": "可信度与声明边界"},
        ],
        "fields": fields,
        "event_catalog": catalog,
        "outputs": {
            "summary_qoi": [item["name"] for item in summary_options],
            "trace_fields": [item["name"] for item in trace_options],
            "summary_options": summary_options, "trace_options": trace_options,
            "unresolved_trace_patterns": unresolved_trace_patterns,
            "time_axis": {"name": "time_s", "label": "仿真时间", "unit": "s", "description": "运行结果自动使用 time_s 作为曲线横轴，不需要在纵轴曲线中勾选。"},
            "metadata_fields": ["task_id", "case_id", "sample_index", "utc"],
            "coverage_note": (
                "曲线只展示当前运行器可逐项验证的具体字段；有限维通配输出已展开为轴、轮号或节点叶子，无法可靠展开的模式不会作为可勾选参量。"
            ),
            "produces": list(observability.produces), "default_qoi": _default_qoi(contract),
            "multi_rate_telemetry": {
                "supported": True,
                "contract_path": "outputs.telemetry_streams",
                "policy": "record at simulation.sample_s and export slower integer-multiple streams without interpolation",
                "formats": ["csv", "jsonl"],
            },
            "fmea_export": {
                "supported": True,
                "contract_path": "outputs.fmea",
                "formats": ["csv", "json"],
                "risk_policy": "RPN is computed only from explicit severity/occurrence/detectability ratings",
            },
        },
        "cross_field_rules": [
            {
                "rule_id": "time_grid_order",
                "expression": "simulation.step_s <= simulation.sample_s <= simulation.duration_s",
                "message": "积分步长不得大于输出采样间隔，输出采样间隔不得大于仿真时长。",
                "paths": ["simulation.step_s", "simulation.sample_s", "simulation.duration_s"],
            }
        ],
        "canonical_taskspec_schema": CanonicalTaskSpec.model_json_schema(),
        "default_form": _default_form(contract),
        "backend_profiles": ([
            {"physics_backend": backend, "summary": select_capability_backend(base_contract, backend).data.get("summary", "")}
            for backend in base_contract.data["parameters"]["physics_backend"]["enum"]
        ] if base_contract.data.get("backend_profiles") else []),
        "submission_contract": {
            "input_kind": "form", "endpoint": "/tasks/parse", "registry_is_authoritative": True,
            "arbitrary_python_allowed": False,
        },
    }


def _deep_merge(base: dict[str, Any], override: Mapping[str, Any]) -> dict[str, Any]:
    for key, value in override.items():
        if isinstance(value, Mapping) and isinstance(base.get(key), dict):
            _deep_merge(base[key], value)
        else:
            base[key] = copy.deepcopy(value)
    return base


def task_spec_to_form_data(capability_id: str, task_spec: Mapping[str, Any]) -> dict[str, Any]:
    """Project a canonical TaskSpec back into the authoritative capability form."""

    if not isinstance(task_spec, Mapping):
        raise TypeError("task_spec must be a mapping")
    task_spec = canonicalize_task_spec(task_spec)
    declared = str(_mapping(task_spec.get("model")).get("capability_id") or "")
    if declared and declared != capability_id:
        raise ValueError(f"TaskSpec capability_id {declared!r} does not match requested form {capability_id!r}")
    effective = get_task_capability(task_spec, capability_id)
    schema = capability_form_schema(capability_id, physics_backend=effective.data.get("selected_physics_backend"))
    form_data = copy.deepcopy(schema["default_form"])
    allowed = ("task", "simulation", "parameters", "events", "outputs", "assurance", "model")
    for key in allowed:
        value = task_spec.get(key)
        if isinstance(value, Mapping):
            _deep_merge(form_data[key], value)
    if schema["backend_profiles"] and not task_spec["parameters"]["values"]:
        # Execution uses model.config when parameters.values is empty. Show the
        # bound values while retaining their original location in the context.
        _deep_merge(form_data["parameters"]["values"], task_spec["model"]["config"])
    # Keep the editable metadata view concise. The canonical context below
    # retains the full history; validation and planning are always rerun and
    # no approval or compiled-result cache is accepted by this projection.
    source_metadata = _mapping(task_spec.get('metadata'))
    retained_metadata = {key: copy.deepcopy(source_metadata[key])
                         for key in ('engineering_scope', 'scenario_template')
                         if isinstance(source_metadata.get(key), Mapping)}
    if retained_metadata:
        form_data['metadata'] = retained_metadata
    form_data["capability_id"] = capability_id
    form_data["model"]["capability_id"] = capability_id
    events = form_data.setdefault("events", {})
    for key in ("faults", "degradations", "constraints"):
        value = events.get(key)
        events[key] = copy.deepcopy(value) if isinstance(value, list) else []
    outputs = form_data.setdefault("outputs", {})
    for key in ("qoi", "plots"):
        value = outputs.get(key)
        outputs[key] = list(value) if isinstance(value, (list, tuple)) else []
    # This is a validated TaskSpec input, not a trusted compiler/plan cache.
    # Keep it alongside the editable view so undo/load snapshots retain the
    # same base. It contains neither another form nor a projection context.
    form_data["_canonical_projection"] = {
        "schema_version": "sat-sim.canonical-form-context.v1",
        "task_spec": copy.deepcopy(task_spec),
        "task_spec_json": task_spec_json(task_spec),
    }
    return {
        "schema_version": FORM_SCHEMA_VERSION,
        "capability_id": capability_id,
        "form_data": form_data,
        "form_schema": schema,
        "projected_field_paths": [item["path"] for item in schema["fields"]],
        "projection_is_lossless": True,
        "projection_note": "Canonical context is retained and revalidated; only actual form value changes receive new field provenance and a new execution plan.",
    }


def capability_form_catalog(*, include_compatibility: bool = False, include_explicit: bool = False) -> dict[str, Any]:
    """Return form metadata for all active Agent capabilities."""

    items: list[dict[str, Any]] = []
    for capability_id in active_capability_ids():
        contract = get_capability(capability_id)
        items.append({
            "capability_id": capability_id, "name": contract.data.get("name"), "level": _canonical_level(contract.target_level),
            "target": contract.target_name, "trust_level": contract.trust_level,
            "form_schema_path": f"/forms/capabilities/{capability_id}",
            "supports_faults": any(item.kind == "fault" for item in contract.operator_contract.effects),
            "supports_degradations": any(item.kind == "degradation" for item in contract.operator_contract.effects),
        })
    return {
        "schema_version": FORM_SCHEMA_VERSION, "count": len(items), "capabilities": items,
        "presentation": workbench_presentation_catalog(include_compatibility=include_compatibility, include_explicit=include_explicit),
    }


__all__ = ["FORM_SCHEMA_VERSION", "capability_form_schema", "capability_form_catalog", "task_spec_to_form_data", "output_label", "output_hierarchy"]

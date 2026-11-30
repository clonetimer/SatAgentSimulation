"""Validate communications configuration without importing the native runtime."""
from dataclasses import dataclass
import math
from sys import float_info

from components.data_queue.multi_queue import OVERFLOW_POLICIES, SCHEDULERS
from components.ground_station.schemas import GroundAccessNativeConfig
from components.transmitter.modcod import FEC_DELIVERY_KEY
from .packet_waveform import selected_waveform_packet

def station_config(values):
    return GroundAccessNativeConfig(
        ground_lat_rad=math.radians(values.get("rf_ground_lat_deg", 0.0)),
        ground_lon_rad=math.radians(values.get("rf_ground_lon_deg", 0.0)),
        ground_alt_m=values.get("rf_ground_alt_m", 0.0),
        minimum_elevation_rad=math.radians(values.get("rf_min_elevation_deg", 0.0)),
        maximum_range_m=values.get("rf_max_range_m", 2_500_000.0),
    )


def station_configs(values):
    network = values.get("rf_station_network")
    if network is None:
        return (station_config(values),)
    if not isinstance(network, (list, tuple)) or not 2 <= len(network) <= 4:
        raise ValueError("装机地面站数量须为 2 至 4")
    for row in network:
        if (not isinstance(row, (list, tuple)) or len(row) != 5
                or not all(type(x) in (int, float) and math.isfinite(x) for x in row)
                or not (-90 <= row[0] <= 90 and -180 <= row[1] <= 180 and row[2] >= 0
                        and 0 <= row[3] <= 90 and row[4] >= 0)):
            raise ValueError("装机地面站的经纬度、海拔、最低仰角或最大斜距超出范围")
    return tuple(GroundAccessNativeConfig(
        ground_lat_rad=math.radians(lat), ground_lon_rad=math.radians(lon), ground_alt_m=alt,
        minimum_elevation_rad=math.radians(elevation), maximum_range_m=distance,
    ) for lat, lon, alt, elevation, distance in network)


def partition_settings(values):
    rows = values.get("storage_partitions")
    if rows is None:
        return None
    if not isinstance(rows, (list, tuple)) or not 2 <= len(rows) <= 4:
        raise ValueError("请配置 2 至 4 个存储分区")
    for row in rows:
        if (not isinstance(row, (list, tuple)) or len(row) != 4
                or not all(type(x) in (int, float) and math.isfinite(x) and x >= 0 for x in row)
                or not 0 < row[0] or row[1] > row[0]):
            raise ValueError("分区容量须大于 0，初始占用须在容量内，读写上限须为非负有限数")
    write = values.get("storage_write_partition", 1)
    read = values.get("storage_read_partition", 1)
    if any(type(index) is not int or not 1 <= index <= len(rows) for index in (write, read)):
        raise ValueError("读写分区编号须对应已配置的分区")
    return tuple(tuple(float(x) for x in row) for row in rows), write - 1, read - 1


def storage_policy(values):
    policy = values.get("storage_full_disk_policy")
    if policy is not None and policy not in ("drop_newest", "overwrite_oldest"):
        raise ValueError("请选择拒绝新数据或覆盖最早数据")
    return policy


def storage_rate_limits(values):
    limits = tuple(values.get(f"storage_max_{kind}_rate_bps") for kind in ("write", "read"))
    if any(type(limit) not in (int, float) or not math.isfinite(limit) or limit < 0
           for limit in limits if limit is not None):
        raise ValueError("存储总读写速率上限须为非负有限数")
    if any(limit is not None for limit in limits):
        return tuple(float(limit) if limit is not None else math.inf for limit in limits)
    return None


def installed_storage_settings(values):
    settings = partition_settings(values)
    limits = storage_rate_limits(values)
    if settings is not None or (storage_policy(values) is None and limits is None):
        return settings
    capacity = float(values.get("storage_capacity_bits", 6.0e9))
    initial = float(values.get("initial_storage_bits", 0.))
    if not (math.isfinite(capacity) and 0. < capacity and 0. <= initial <= capacity):
        raise ValueError("初始占用须在存储容量内")
    # An interval cannot admit or withdraw more than the scheduled source can supply.
    return ((capacity, initial, float_info.max, float_info.max),), 0, 0


@dataclass(frozen=True)
class QueueRouting:
    priorities: tuple
    capacities: tuple
    weights: tuple
    scheduler: str
    overflow: str
    packet_bits: int | None = None


def normalize_queue_weights(weights):
    if any(type(weight) not in (int, float) or not math.isfinite(weight) or not 0 <= weight <= 100
           for weight in weights):
        raise ValueError("载荷分流权重须为 0 至 100 的有限数")
    total = sum(weights)
    if total <= 0:
        raise ValueError("至少一条队列的载荷分流权重须大于 0")
    return tuple(weight / total for weight in weights)


def queue_routing(values, partitions):
    streams = values.get("storage_queue_routes")
    packet_bits = values.get("storage_queue_packet_size_bits")
    if streams is None:
        if packet_bits is not None:
            raise ValueError("设置固定包长前须配置下传队列")
        return None
    if packet_bits is not None and (type(packet_bits) is not int or packet_bits <= 0):
        raise ValueError("固定包长须为正整数")
    if partitions is None or not isinstance(streams, (list, tuple)) or len(streams) != len(partitions[0]):
        raise ValueError("请先配置分区，每个分区须对应一条队列")
    priorities, capacities, weights = [], [], []
    for row, partition in zip(streams, partitions[0], strict=True):
        if (not isinstance(row, (list, tuple)) or len(row) != 3
                or not all(type(value) in (int, float) and math.isfinite(value) for value in row)
                or row[0] not in (1, 2, 3, 4) or not partition[1] <= row[1] <= partition[0]
                or not 0 <= row[2] <= 100):
            raise ValueError("优先级须为 1 至 4，队列容量须在分区初始占用和分区容量之间，载荷分流权重须为 0 至 100")
        priorities.append(row[0])
        capacities.append(row[1])
        weights.append(row[2])
    normalized_weights = normalize_queue_weights(weights)
    scheduler = values.get("storage_queue_scheduler", "strict_priority")
    overflow = values.get("storage_queue_overflow_policy", "drop_newest")
    if scheduler not in SCHEDULERS or overflow not in OVERFLOW_POLICIES:
        raise ValueError("未知的下传调度或溢出策略")
    return QueueRouting(tuple(priorities), tuple(capacities), normalized_weights,
                        scheduler, overflow, packet_bits)


def delivery_settings(values, queue_packets=None):
    packet = queue_packets or values.get("downlink_packet_size_bits", 256)
    retries = values.get("downlink_max_retransmissions", 10)
    if values.get(FEC_DELIVERY_KEY):
        selected_waveform_packet(values)
        if type(packet) not in (int, float) or not math.isfinite(packet) or packet < 1 or int(packet) != packet:
            raise ValueError("业务纠错的分包长度须为正整数")
        if type(retries) is not int or retries < 0:
            raise ValueError("业务纠错的最大重传次数须为非负整数")
        delay = values.get("downlink_feedback_delay_s", 0.0)
        timeout = values.get("downlink_retransmission_timeout_s", 1.0)
        if not all(type(value) in (int, float) and math.isfinite(value) for value in (delay, timeout)):
            raise ValueError("确认延时与重传超时须为有限数值")
        if delay < 0 or timeout <= 0:
            raise ValueError("确认延时须大于等于零，重传超时须大于零")
        window = values.get("downlink_window_size", 1)
        if type(window) is not int or not 1 <= window <= 256:
            raise ValueError("下传窗口大小须为 1 至 256 个包")
        first_failure = values.get("downlink_fail_first_sequence", 0)
        ack_loss = values.get("downlink_lose_first_ack_sequence", 0)
        if not all(type(value) is int and value >= 0 for value in (first_failure, ack_loss)):
            raise ValueError("故障包序号须为非负整数，0 表示关闭")
        capacity = values.get("downlink_ground_buffer_packets", 256)
        gap_wait = values.get("downlink_ground_gap_wait_s", 0.0)
        missing = values.get("downlink_missing_sequence", 0)
        if type(capacity) is not int or not 0 <= capacity <= 256:
            raise ValueError("地面乱序缓存上限须为 0 至 256 个包")
        if type(gap_wait) not in (int, float) or not math.isfinite(gap_wait) or gap_wait < 0:
            raise ValueError("缺包等待超时须为非负有限数值，0 表示关闭")
        if type(missing) is not int or missing < 0:
            raise ValueError("持续丢失包序号须为非负整数，0 表示关闭")
        flow_control = values.get("downlink_ground_flow_control", False)
        if type(flow_control) is not bool:
            raise ValueError("地面接收流控须为启用或关闭")
        probe_interval = values.get("downlink_window_probe_interval_s", 0.0)
        drop_reopen = values.get("downlink_drop_first_window_reopen", False)
        if (type(probe_interval) not in (int, float) or not math.isfinite(probe_interval)
                or (probe_interval != 0 and probe_interval < 0.000001)):
            raise ValueError("零窗口探测间隔须为 0 或至少 0.000001 秒")
        if type(drop_reopen) is not bool:
            raise ValueError("首次恢复窗口通告丢失须为启用或关闭")
        if not flow_control and (probe_interval or drop_reopen):
            raise ValueError("零窗口探测和通告丢失工况须先启用地面接收流控")
        return (int(packet), retries, delay, timeout, window, first_failure, ack_loss, capacity,
                gap_wait, missing, flow_control, probe_interval, drop_reopen)
    return None

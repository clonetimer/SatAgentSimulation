"""Conservation bounds against actual Basilisk integer-bit storage updates."""
from types import SimpleNamespace

import pytest

from whole_spacecraft.runner import _storage_rounding_budget_bits
from whole_spacecraft.task_cadence import TaskCadenceProbe


def _run_storage(capacity_bits):
    from Basilisk.architecture import messaging
    from Basilisk.simulation import simpleStorageUnit
    from Basilisk.utilities import SimulationBaseClass, macros

    sim = SimulationBaseClass.SimBaseClass()
    process = sim.CreateNewProcess("storageProcess")
    process.addTask(sim.CreateNewTask("storageTask", macros.sec2nano(0.1)))
    storage = simpleStorageUnit.SimpleStorageUnit()
    storage.storageCapacity = capacity_bits
    messages = []
    for rate in (101.3, -10.7):
        payload = messaging.DataNodeUsageMsgPayload()
        payload.baudRate = rate
        message = messaging.DataNodeUsageMsg().write(payload)
        messages.append(message)
        storage.addDataNodeToModel(message)
    recorder = storage.storageUnitDataOutMsg.recorder()
    probe = TaskCadenceProbe("storageTask", 0.1)
    sim.AddModelToTask("storageTask", storage)
    sim.AddModelToTask("storageTask", recorder)
    sim.AddModelToTask("storageTask", probe)
    sim.InitializeSimulation()
    sim.ConfigureStopTime(macros.sec2nano(10))
    sim.ExecuteSimulation()
    return storage, probe, recorder


def test_fractional_native_node_increments_have_integer_rounding_budget():
    storage, probe, recorder = _run_storage(10000)
    # 100 physical updates: round(10.13) + round(-1.07) = 9 bits/update.
    assert recorder.storageLevel[-1] == 900
    continuous_bits = (101.3 - 10.7) * 10
    residual = continuous_bits - recorder.storageLevel[-1]
    assert residual == pytest.approx(6)
    budget = _storage_rounding_budget_bits(storage, probe, recorder)
    assert budget == 100  # 0.5 bit * 2 native input nodes * 100 actual intervals.
    assert abs(residual) <= budget
    # An additional unaccounted 101-bit loss cannot be excused as rounding.
    assert abs(residual + 101) > budget


def test_capacity_loss_is_not_covered_by_native_rounding_budget():
    storage, probe, recorder = _run_storage(100)
    residual = (101.3 - 10.7) * 10 - recorder.storageLevel[-1]
    assert residual > _storage_rounding_budget_bits(storage, probe, recorder)


def test_unknown_storage_implementation_gets_no_native_rounding_allowance():
    assert _storage_rounding_budget_bits(SimpleNamespace(), None, None) == 0


@pytest.mark.parametrize("read_limit", [0, 60])
def test_total_rate_limits_enable_installed_storage_without_explicit_partitions_or_policy(read_limit):
    from sat_sim.adapters.subsystem_comm_data_unified_native import comm_data_configuration
    from subsystems.comm_data.runner import run_comm_data_basilisk_scenario

    config = comm_data_configuration({
        "storage_capacity_bits": 1000,
        "initial_storage_bits": 200,
        "instrument_baud_bps": 300,
        "transmitter_baud_bps": 800,
        "storage_max_write_rate_bps": 100,
        "storage_max_read_rate_bps": read_limit,
    }, 2, 1)
    assert len(config.partition_settings[0]) == 1
    summary, rows = run_comm_data_basilisk_scenario(config)
    totals = rows[-1].radio
    assert totals["comm.storage.total_written_bits"] == pytest.approx(200)
    assert totals["comm.storage.partition_1.written_bits"] == totals["comm.storage.total_written_bits"]
    assert totals["comm.storage.total_read_bits"] == pytest.approx(2 * read_limit)
    assert totals["comm.storage.total_write_limited_bits"] == pytest.approx(400)
    assert summary.estimated_native_downlinked_bits == pytest.approx(2 * read_limit)
    assert rows[-1].storage_level_bits == pytest.approx(400 - 2 * read_limit)


def test_total_read_cap_limits_link_service_before_packet_completion():
    from Basilisk.architecture import messaging
    from Basilisk.utilities import macros
    from subsystems.comm_data.installed_queues import InstalledStorageQueues, queue_routing

    partitions = (((400, 200, 0, 90), (400, 200, 0, 90)), 0, 0)
    routing = queue_routing({
        "storage_queue_routes": [[1, 400, 1], [2, 400, 1]],
        "storage_queue_packet_size_bits": 100,
        "storage_queue_scheduler": "round_robin",
    }, partitions)
    offered = messaging.DataNodeUsageMsg().write(messaging.DataNodeUsageMsgPayload())
    drain = messaging.DataNodeUsageMsg().write(messaging.DataNodeUsageMsgPayload(baudRate=-60))
    storage = InstalledStorageQueues(partitions, routing, "payload", offered, 1, rate_limits=(0, 60))
    storage.addDataNodeToModel(drain)
    storage.Reset(0)
    assert storage.readStorageOutMsg.read().storageLevel == 60
    storage.UpdateState(macros.sec2nano(1))
    assert storage.link_serviced_bps == 60 and storage.withdrawn_bits == 0
    storage.UpdateState(macros.sec2nano(2))
    assert storage.link_serviced_bps == 60 and storage.withdrawn_bits == 100
    assert storage.valid and storage.max_error_bits == 0


def test_installed_packet_waits_for_complete_service_after_an_interruption():
    from Basilisk.architecture import messaging
    from Basilisk.utilities import macros
    from subsystems.comm_data.installed_queues import InstalledStorageQueues, queue_routing

    partitions = (((400, 220, 0, 60), (400, 0, 0, 0)), 0, 0)
    routing = queue_routing({
        "storage_queue_routes": [[1, 400, 1], [2, 400, 0]],
        "storage_queue_packet_size_bits": 100,
    }, partitions)
    generated = messaging.DataNodeUsageMsg().write(messaging.DataNodeUsageMsgPayload())
    drain = messaging.DataNodeUsageMsg()
    storage = InstalledStorageQueues(partitions, routing, "payload", generated, 1)
    storage.addDataNodeToModel(drain)
    storage.Reset(0)

    def tick(index, rate):
        assert -rate <= storage.readStorageOutMsg.read().storageLevel
        drain.write(messaging.DataNodeUsageMsgPayload(baudRate=rate))
        storage.UpdateState(macros.sec2nano(index))
        return storage.queue_1_downlinked_packets, storage.queue_1_queue_bits

    assert tick(1, -60) == (0, 220)
    assert tick(2, 0) == (0, 220)
    assert tick(3, -60) == (0, 220)
    assert tick(4, -60) == (1, 120)
    assert tick(5, -60) == (1, 120)
    assert tick(6, -20) == (2, 20)
    assert storage.readStorageOutMsg.read().storageLevel == 0
    assert storage.queue_1_assembly_bits == 20
    assert storage.max_error_bits == 0


def test_installed_round_robin_alternates_complete_packets_with_sub_packet_steps():
    from Basilisk.architecture import messaging
    from Basilisk.utilities import macros
    from subsystems.comm_data.installed_queues import InstalledStorageQueues, queue_routing

    partitions = (((400, 400, 0, 60), (400, 400, 0, 60)), 0, 0)
    routing = queue_routing({
        "storage_queue_routes": [[1, 400, 1], [2, 400, 1]],
        "storage_queue_packet_size_bits": 100,
        "storage_queue_scheduler": "round_robin",
    }, partitions)
    generated = messaging.DataNodeUsageMsg().write(messaging.DataNodeUsageMsgPayload())
    drain = messaging.DataNodeUsageMsg().write(messaging.DataNodeUsageMsgPayload(baudRate=-50))
    storage = InstalledStorageQueues(partitions, routing, "payload", generated, 1)
    storage.addDataNodeToModel(drain)
    storage.Reset(0)
    counts = []
    for index in range(1, 7):
        storage.UpdateState(macros.sec2nano(index))
        counts.append((storage.queue_1_downlinked_packets, storage.queue_2_downlinked_packets))
    assert counts == [(0, 0), (1, 0), (1, 0), (1, 1), (1, 1), (2, 1)]


def test_installed_queue_evicts_an_entire_inflight_packet_and_restarts_transmission():
    from Basilisk.architecture import messaging
    from Basilisk.utilities import macros
    from subsystems.comm_data.installed_queues import InstalledStorageQueues, queue_routing

    partitions = (((200, 200, 20, 50), (200, 0, 0, 0)), 0, 0)
    routing = queue_routing({
        "storage_queue_routes": [[1, 200, 1], [2, 200, 0]],
        "storage_queue_packet_size_bits": 100,
        "storage_queue_overflow_policy": "drop_oldest",
    }, partitions)
    generated = messaging.DataNodeUsageMsg().write(messaging.DataNodeUsageMsgPayload(baudRate=20))
    drain = messaging.DataNodeUsageMsg().write(messaging.DataNodeUsageMsgPayload(baudRate=-50))
    storage = InstalledStorageQueues(partitions, routing, "payload", generated, 1)
    storage.addDataNodeToModel(drain)
    storage.Reset(0)

    storage.UpdateState(macros.sec2nano(1))
    assert storage.queue_1_evicted_bits == 100
    assert storage.partition_1_written_bits == 20
    assert storage.partition_2_written_bits == 0
    assert storage.queue_1_assembly_bits == 20
    storage.UpdateState(macros.sec2nano(2))
    assert storage.queue_1_downlinked_packets == 0
    storage.UpdateState(macros.sec2nano(3))
    assert storage.queue_1_downlinked_packets == 1
    assert storage.queue_1_queue_bits == 60
    assert storage.partition_1_written_bits == storage.admitted_bits == 60
    assert storage.max_error_bits == 0


def test_queue_selection_preserves_the_previous_offer_and_restores_strict_priority():
    from Basilisk.architecture import messaging
    from Basilisk.utilities import macros
    from subsystems.comm_data.installed_queues import InstalledStorageQueues, queue_routing

    partitions = (((300, 300, 0, 100), (100, 100, 0, 100)), 0, 0)
    routing = queue_routing({
        "storage_queue_routes": [[1, 300, 1], [2, 100, 1]],
        "storage_queue_scheduler": "round_robin",
    }, partitions)
    offered = messaging.DataNodeUsageMsg().write(messaging.DataNodeUsageMsgPayload())
    drain = messaging.DataNodeUsageMsg()
    storage = InstalledStorageQueues(partitions, routing, "payload", offered, 1)
    storage.addDataNodeToModel(drain)
    storage.Reset(0)

    def tick(second):
        amount = min(storage.readStorageOutMsg.read().storageLevel, 100)
        drain.write(messaging.DataNodeUsageMsgPayload(baudRate=-amount))
        storage.UpdateState(macros.sec2nano(second))
        return storage.queue_1_downlinked_bits, storage.queue_2_downlinked_bits

    assert storage.scheduler_policy == 1
    storage.request_queue(2)
    assert tick(1) == (50, 50)
    assert storage.scheduler_policy == 2
    assert tick(2) == (50, 100)
    assert tick(3) == (50, 100)
    assert storage.queue_1_queue_bits == 250
    storage.request_queue(0)
    assert tick(4) == (50, 100)
    assert storage.scheduler_policy == 0
    assert tick(5) == (150, 100)
    assert storage.valid and storage.max_error_bits == 0


def test_installed_queue_routing_changes_future_writes_and_service_without_moving_data():
    from Basilisk.architecture import messaging
    from subsystems.comm_data.installed_queues import InstalledStorageQueues, queue_routing

    partitions = (((2000, 500, 100, 100), (2000, 500, 100, 100)), 0, 0)
    routing = queue_routing({"storage_queue_routes": [[1, 2000, 1], [2, 2000, 1]]}, partitions)
    payload = messaging.DataNodeUsageMsgPayload
    offered = messaging.DataNodeUsageMsg()
    drain = messaging.DataNodeUsageMsg()
    storage = InstalledStorageQueues(partitions, routing, "payload", offered, 1)
    storage.addDataNodeToModel(drain)
    storage.Reset(0)

    def tick(second, generated, downlink):
        offered.write(payload(baudRate=generated))
        drain.write(payload(baudRate=-downlink))
        storage.UpdateState(second * 1_000_000_000)
        assert storage.valid and storage.max_error_bits == 0
        return [state.stored_bits for state in storage.states], [state.downlinked_bits for state in storage.states]

    assert tick(1, 100, 100) == ([450, 550], [100, 0])
    storage.request_routing(priorities=[2, 1], weights=[0, 100])
    assert tick(2, 100, 100) == ([350, 650], [200, 0])  # Settle the pre-command offer.
    assert storage.queue_1_priority == 2 and storage.queue_2_write_fraction == 1
    assert tick(3, 100, 100) == ([350, 650], [200, 100])
    with pytest.raises(ValueError, match="分流权重须大于"):
        storage.request_routing(priorities=[1, 2], weights=[0, 0])
    assert tick(4, 100, 0) == ([350, 750], [200, 100])
    storage.request_routing(restore=True)
    assert tick(5, 100, 100) == ([400, 700], [200, 200])
    assert tick(6, 100, 100) == ([350, 750], [300, 200])
    assert not storage.routing_override


def test_partition_fifo_range_applies_after_the_previous_offer_is_settled():
    from Basilisk.architecture import messaging
    from subsystems.comm_data.installed_storage import InstalledStoragePartitions

    payload = messaging.DataNodeUsageMsgPayload
    offered = messaging.DataNodeUsageMsg().write(payload())
    drain = messaging.DataNodeUsageMsg()
    storage = InstalledStoragePartitions((((1024, 512, 0, 128),), 0, 0), "payload", offered,
                                         rate_limits=(0, 128))
    storage.addDataNodeToModel(drain)
    storage.Reset(0)

    def tick(second):
        readable = storage.readStorageOutMsg.read().storageLevel
        drain.write(payload(baudRate=-readable))
        storage.UpdateState(second * 1_000_000_000)
        assert storage.valid and storage.max_error_bits == 0
        return storage.partition_1_read_bits

    storage.set_read_range(1, 190)
    assert tick(1) == 128  # Already published before the command.
    assert storage.partition_1_range_remaining_bits == 190
    assert tick(2) == 256
    assert tick(3) == tick(4) == 318
    assert storage.partition_1_range_remaining_bits == 0
    assert storage.states[0].stored_bits == 194
    storage.set_read_range(1, None)
    assert tick(5) == 318
    assert tick(6) == 446

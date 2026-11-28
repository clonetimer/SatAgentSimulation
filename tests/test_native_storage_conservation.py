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

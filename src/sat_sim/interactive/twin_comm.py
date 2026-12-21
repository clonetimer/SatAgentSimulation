"""V3 dual-queue checkpoint. Only values cross native runtime boundaries."""
from collections import deque
from dataclasses import asdict
import math

STORAGE = """previous_time read_permissions read_range_limit read_range_remaining
write_permissions write_denied_bits last_credit_tick acknowledged_readable_bits
initial_remaining initial_downlinked offered_bits admitted_bits withdrawn_bits steps
write_limited_bits evicted_bits max_error_bits valid requested_queue active_queue
pending_scheduler active_scheduler routing_override initial_bits packet_progress
reserved_bits confirmed_bits waiting_acks packet_cursor packet_delivered_bps
link_serviced_bps refresh_packet_credit offer""".split()
TX = """previous retry_window_update next_sequence unresolved unsettled_acks
removed_bits retained_received_packets progress inflight_profile air_bits""".split()
RX = "next_sequence highest_seen gap_sequence".split()
SETS = ("buffer", "abandoned", "skipped")


def take(obj, names):
    return {key: getattr(obj, key) for key in names}


def transport_keys():
    from subsystems.comm_data import fec_delivery as f
    return (*TX, *f.COUNTERS, *f.TIMES, *f.SEQUENCES, *f.FLOW_WINDOW), (
        *RX, *f.RECEIVER_COUNTERS, *f.RECEIVER_DETAILS)


def capture(storage, tx):
    if not hasattr(storage, "packet_cursor"):
        return {}
    q = dict(values=take(storage, STORAGE), states=[asdict(s) for s in storage.states],
             credit=list(map(list, storage.packet_read_credit.items())),
             ranges=list(map(list, storage.pending_read_ranges.items())),
             net=storage.storageUnitDataOutMsg.read().currentNetBaud)
    if hasattr(tx, "receiver"):
        send, recv = transport_keys()
        rx = tx.receiver
        packets = {}
        def ref(p):
            if p is not None:
                packets[str(p.sequence)] = asdict(p)
                return p.sequence
        q["transport"] = dict(
            values=take(tx, send), receiver=take(rx, recv),
            sets={k: sorted(getattr(rx, k)) for k in SETS},
            probe=None if math.isinf(tx.probe_due) else tx.probe_due,
            gap=None if math.isinf(rx.gap_deadline) else rx.gap_deadline,
            window=[ref(p) for p in tx.window], ready=[ref(p) for p in tx.ready],
            sending=ref(tx.sending),
            feedback=[[t, n, event, deadline, ref(p), list(ad) if ad else None]
                      for t, n, event, deadline, p, ad in tx.feedback],
            updates=[[t, list(ad), probe] for t, ad, probe in tx.window_updates],
            packets=packets)
    return {"queues": q}


def restore(clock, q, storage, tx):
    from components.onboard_storage.builder import OnboardStorageState
    storage.states = [OnboardStorageState(**s) for s in q["states"]]
    storage.packet_read_credit = dict(q["credit"])
    storage.pending_read_ranges = dict(q["ranges"])
    for key in STORAGE:
        setattr(storage, key, q["values"][key])
    storage._publish_partition_counters()
    storage._publish_counters()
    storage._publish(clock, q["net"])
    storage.refresh_packet_credit = q["values"]["refresh_packet_credit"]
    if "transport" not in q:
        tx.UpdateState(clock)
        return
    from subsystems.comm_data.fec_delivery import Packet
    d = q["transport"]
    send, recv = transport_keys()
    for key in send:
        setattr(tx, key, d["values"][key])
    for key in recv:
        setattr(tx.receiver, key, d["receiver"][key])
    for key in SETS:
        setattr(tx.receiver, key, set(d["sets"][key]))
    tx.probe_due = math.inf if d["probe"] is None else d["probe"]
    tx.receiver.gap_deadline = math.inf if d["gap"] is None else d["gap"]
    # A feedback event and a window slot must reference the very same packet.
    packets = {int(k): Packet(**v) for k, v in d["packets"].items()}
    tx.window = deque(packets[i] for i in d["window"])
    tx.ready = deque(packets[i] for i in d["ready"])
    tx.sending = packets[d["sending"]] if d["sending"] is not None else None
    tx.feedback = [(t,n,event,deadline,packets[i],tuple(ad) if ad else None)
                   for t,n,event,deadline,i,ad in d["feedback"]]
    tx.window_updates = deque((t,tuple(ad),probe) for t,ad,probe in d["updates"])
    tx._publish_receiver()


STATION = ("selected_station", "requested_station", "visible_station_count", "eligible_station_count")
GATE = ("transmitter_mode", "startup_requested", "startup_powered", "startup_ready",
        "startup_elapsed_s", "modcod_profile", "modcod_rate_bps", "modcod_requested_profile",
        "margin_ok", "link_active")


def capture_radio(selector, gate):
    if selector is None or selector.station_count < 2:
        return {}
    return {"radio": dict(
        station=take(selector, STATION), gate=take(gate, GATE),
        windows=[[list(span) for span in row] for row in selector.windows],
        reception=[list(v) if v is not None else None for v in selector.remote_reception],
        visible=list(selector.station_visibility), available=list(selector.station_availability),
        since=gate.startup.powered_since, delay=gate.startup.delay_s,
        current=gate.modcod.current, requested=gate.modcod.requested_profile,
    )}


def restore_radio(state, selector, gate):
    # Keep simulation epochs absolute. The next native tick reevaluates visibility
    # and link budget from the restored orbit before making a rate decision.
    windows = tuple(tuple(tuple(span) for span in row) for row in state["windows"])
    if windows != selector.windows or state["delay"] != gate.startup.delay_s:
        raise ValueError("地面站窗口或发射机启动延时与快照不一致")
    selector.remote_reception = [tuple(v) if v is not None else None for v in state["reception"]]
    selector.station_visibility = tuple(state["visible"])
    selector.station_availability = tuple(state["available"])
    for i, row in enumerate(zip(selector.station_availability, selector.station_visibility,
                                selector.remote_reception, strict=True), 1):
        selector._record_station(i, *row)
    for k in STATION:
        setattr(selector, k, state["station"][k])
    for k in GATE:
        setattr(gate, k, state["gate"][k])
    gate.startup.powered_since = state["since"]
    gate.modcod.current = state["current"]
    gate.modcod.requested_profile = state["requested"]

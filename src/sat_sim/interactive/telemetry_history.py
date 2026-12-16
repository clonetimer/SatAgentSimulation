"""Exact, original-sample time-window retrieval for paused/terminal live sessions.

Provenance is the append-only, hash-validated SessionWorkspace journal, not
a short in-memory WebSocket replay buffer. It deliberately refuses live
RUNNING reads, which could race with a segment rotation or append.
No interpolation, truncation, normalization, or invented measurements.
"""
from __future__ import annotations

from math import isfinite
from pathlib import Path
from typing import Any

from .workspace import SessionWorkspace


def exact_telemetry_window(
    path: Path, *, session_id: str, stream: str,
    start_s: float, end_s: float,
    fields: tuple[str, ...], max_rows: int = 3000,
    expected_tail: tuple[int, str] | None = None,
    maneuver: bool = False,
) -> dict[str, Any]:
    if not isfinite(start_s) or not isfinite(end_s) or start_s < 0 or end_s <= start_s:
        raise ValueError("HISTORY_INVALID_TIME_WINDOW")
    if not isinstance(max_rows, int) or not 1 <= max_rows <= 5000:
        raise ValueError("HISTORY_INVALID_MAX_ROWS")
    # The sealed maneuver view needs several vectors at the exact same instant.
    # Bound its window and field families instead of scanning the journal per vector.
    if (len(fields) > (64 if maneuver else 6) or len(set(fields)) != len(fields)
            or any(not isinstance(x, str) or not x or len(x) > 128 for x in fields)):
        raise ValueError("HISTORY_INVALID_FIELDS")
    if maneuver:
        if max_rows > 1001 or end_s - start_s > 60.000001:
            raise ValueError("HISTORY_INVALID_MANEUVER_WINDOW")
        if not fields or any(
            not key.startswith(("orbit.", "propulsion.", "transfer."))
            and key != "adcs.pointing_error_deg"
            and key not in {f"attitude.truth.quaternion_BN_q{i}" for i in range(4)}
            for key in fields
        ):
            raise ValueError("HISTORY_INVALID_FIELDS")
    path = Path(path)
    if not path.is_dir() or path.name != session_id:
        raise ValueError("HISTORY_WORKSPACE_NOT_FOUND")
    rows: list[dict[str, Any]] = []
    scanned = 0
    count, last_hash = 0, "0" * 64
    previous_sequence = -1
    previous_sim_time_s = -1.0
    for count, event in enumerate(SessionWorkspace.iter_telemetry(path), start=1):
        last_hash = event["entry_hash"]
        frame = event.get("frame", {})
        if not isinstance(frame, dict) or frame.get("stream") != stream:
            continue
        scanned += 1
        value = frame.get("sim_time_s")
        if type(value) not in (int, float) or not isfinite(value):
            raise ValueError("HISTORY_INVALID_STORED_TIMESTAMP")
        sequence = frame.get("sequence")
        if type(sequence) is not int or sequence <= previous_sequence:
            raise ValueError("HISTORY_NON_MONOTONIC_SEQUENCE")
        if float(value) <= previous_sim_time_s:
            raise ValueError("HISTORY_NON_MONOTONIC_SIMULATION_TIME")
        previous_sequence = sequence
        previous_sim_time_s = float(value)
        if float(value) < start_s or float(value) > end_s:
            continue
        if len(rows) >= max_rows:
            raise ValueError("HISTORY_TOO_MANY_SAMPLES_NARROW_WINDOW")
        raw = frame.get("values")
        if not isinstance(raw, dict):
            raise ValueError("HISTORY_INVALID_STORED_VALUES")
        selected = {key: raw.get(key) for key in (fields or tuple(raw.keys()))}
        rows.append({
            "sequence": frame["sequence"],
            "sim_time_s": value,
            "quality": frame.get("quality", "GOOD"),
            "values": selected,
        })
    if expected_tail is not None and (count, last_hash) != expected_tail:
        raise ValueError("TELEMETRY_SEAL_MISMATCH")
    gaps = [
        {"after_sequence": older["sequence"], "next_sequence": newer["sequence"]}
        for older, newer in zip(rows, rows[1:])
        if newer["sequence"] != older["sequence"] + 1
    ]
    return {
        "schema_version": "sat-sim.durable-tm-history.v1",
        "session_id": session_id, "stream": stream,
        "start_s": start_s, "end_s": end_s,
        "frames": rows, "frame_count": len(rows),
        "scanned_stream_frames": scanned, "gaps": gaps,
        "source": "hash_verified_append_only_workspace",
        "exact_original_samples": True,
        "decimated": False, "interpolated": False,
        "limit": max_rows,
        "note": "Full hash chain verified; no frame limit is silently applied. If too many records exist, request a narrower time window.",
    }

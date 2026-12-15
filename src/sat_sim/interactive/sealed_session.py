"""Read-only access to completed interactive sessions, without a runtime or writer."""
from __future__ import annotations

import json
import logging
from collections import deque
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from typing import Any

from .models import CommandAck, InteractiveSessionSpec, SessionEvent, SessionSnapshot, SessionState
from .workspace import SessionWorkspace, WorkspaceInspection


class SessionStreams:
    """Live and historical views expose the same configured public streams."""

    spec: InteractiveSessionSpec

    @cached_property
    def _telemetry_stream_specs(self) -> tuple[tuple[str, float, tuple[str, ...]], ...]:
        outputs = self.spec.task_spec.get("outputs")
        raw_streams = outputs.get("telemetry_streams", ()) if isinstance(outputs, dict) else ()
        return tuple(
            (str(item["stream_id"]), float(item["sample_s"]), tuple(str(key) for key in item["fields"]))
            for item in raw_streams
            if isinstance(item, dict) and item.get("stream_id") and float(item.get("sample_s", 0.0)) > 0.0 and item.get("fields")
        )

    @property
    def allowed_telemetry_streams(self) -> tuple[str, ...]:
        return tuple(item[0] for item in self._telemetry_stream_specs)

    @property
    def telemetry_catalog(self) -> tuple[dict[str, Any], ...]:
        return tuple({"stream_id": stream_id, "sample_s": sample_s, "fields": fields}
                     for stream_id, sample_s, fields in self._telemetry_stream_specs)


@dataclass(frozen=True)
class ArchivePaths:
    path: Path
    telemetry_tail: tuple[int, str]

    @property
    def commands_path(self) -> Path:
        return self.path / "run_bundle" / "interactive" / "command_events.jsonl"


@dataclass(frozen=True)
class SealedSession(SessionStreams):
    spec: InteractiveSessionSpec
    _workspace: ArchivePaths
    _snapshot: SessionSnapshot
    state = SessionState.COMPLETED

    @classmethod
    def open(cls, root: Path, inspection: WorkspaceInspection) -> SealedSession | None:
        """Index only a verified seal bound to this workspace and its entire journal."""
        if not inspection.valid or inspection.state != SessionState.COMPLETED:
            return None
        from sat_sim.run_bundle import verify_run_bundle

        path = root / inspection.session_id
        bundle = path / "run_bundle"
        try:
            if path.resolve() != path or bundle.resolve() != bundle:
                raise ValueError("ARCHIVE_PATH_MISMATCH")
            result = verify_run_bundle(bundle)
            if not result["ok"]:
                raise ValueError(result["reason_code"])
            manifest = result["manifest"]
            files = manifest["files"]
            required = {"interactive/" + name for name in (
                "session_spec.json", "state_events.jsonl", "telemetry_manifest.json",
            )}
            if manifest["run_id"] != path.name or not required.issubset(files):
                raise ValueError("ARCHIVE_MANIFEST_MISMATCH")
            evidence = bundle / "interactive"
            spec = InteractiveSessionSpec.model_validate(
                json.loads((evidence / "session_spec.json").read_bytes())["session_spec"]
            )
            telemetry = json.loads((evidence / "telemetry_manifest.json").read_bytes())
            tail = (telemetry["frame_count"], telemetry["final_entry_hash"])
            if (spec.session_id != path.name or telemetry["session_id"] != path.name
                    or inspection.telemetry_tail != tail
                    or (tail[0] and files["interactive/telemetry.jsonl"]["sha256"] != telemetry["telemetry_sha256"])):
                raise ValueError("ARCHIVE_WORKSPACE_MISMATCH")
            if (evidence / "command_events.jsonl").exists() != ("interactive/command_events.jsonl" in files):
                raise ValueError("ARCHIVE_COMMANDS_MISMATCH")
            last, = deque(SessionWorkspace.iter_hash_chain(evidence / "state_events.jsonl"), maxlen=1)
            if last["state"] != cls.state or last["session_id"] != path.name:
                raise ValueError("ARCHIVE_STATE_MISMATCH")
            snapshot = SessionSnapshot(
                session_id=spec.session_id, capability_id=spec.capability_id,
                state=cls.state, revision=last["revision"], sim_time_s=last["sim_time_s"],
                rate=spec.rate, paced=spec.paced, worker_alive=False, archive_status="SEALED",
                updated_at=manifest["sealed_at"],
            )
            view = cls(spec, ArchivePaths(path, tail), snapshot)
            # Validate the stream contract before exposing this entry in the shared list.
            _ = view.allowed_telemetry_streams
            return view
        except (ValueError, TypeError, KeyError, OSError, RuntimeError, AttributeError) as exc:
            logging.getLogger(__name__).warning("Skipping archive %s: %s", path.name, exc)
            return None

    def snapshot(self) -> SessionSnapshot:
        return self._snapshot

    def command_acks(self, command_id: str | None = None) -> tuple[CommandAck, ...]:
        rows = (CommandAck.model_validate(row["ack"])
                for row in SessionWorkspace.iter_hash_chain(self._workspace.commands_path)
                if command_id is None or row["command_id"] == command_id)
        if self.spec.continuous and command_id is None:
            return tuple(deque(rows, maxlen=4096))
        return tuple(rows)

    def session_events(self, after_sequence: int = -1) -> tuple[SessionEvent, ...]:
        events = deque(maxlen=4096 if self.spec.continuous else None)
        previous = SessionState.CREATED
        sequence = 0
        for row in SessionWorkspace.iter_hash_chain(self._workspace.commands_path.with_name("state_events.jsonl")):
            state = SessionState(row["state"])
            if state == previous:  # Initial record or heartbeat, not a transition.
                continue
            if sequence > after_sequence:
                events.append(SessionEvent(
                    session_id=self.spec.session_id, sequence=sequence, previous_state=previous,
                    state=state, revision=row["revision"], sim_time_s=row["sim_time_s"],
                    reason_code=row["reason_code"], wall_time=row["wall_time"],
                ))
            previous = state
            sequence += 1
        return tuple(events)

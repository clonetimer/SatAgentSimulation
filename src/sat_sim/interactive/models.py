"""Versioned immutable contracts for interactive sessions, TC, ACK, and TM."""
from __future__ import annotations

from datetime import datetime, timezone
from enum import StrEnum
from typing import Any, Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue, field_validator, model_validator

INTERACTIVE_SCHEMA_VERSION = "interactive.v1"
ALLOWED_RATES = (0.1, 0.25, 0.5, 1.0, 2.0, 5.0, 10.0)
Identifier = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")]


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


class SessionState(StrEnum):
    CREATED = "CREATED"
    PREPARING = "PREPARING"
    READY = "READY"
    RUNNING = "RUNNING"
    PAUSED = "PAUSED"
    STOPPING = "STOPPING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    ABORTED = "ABORTED"
    INTERRUPTED = "INTERRUPTED"


class CommandState(StrEnum):
    RECEIVED = "RECEIVED"
    VALIDATED = "VALIDATED"
    QUEUED = "QUEUED"
    EXECUTING = "EXECUTING"
    ACKED = "ACKED"
    REJECTED = "REJECTED"
    FAILED = "FAILED"
    EXPIRED = "EXPIRED"


class ActorRole(StrEnum):
    VIEWER = "viewer"
    OPERATOR = "operator"
    FAULT_OPERATOR = "fault_operator"
    ADMIN = "admin"


class FrozenModel(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class ConfigurationPreviewRow(FrozenModel):
    key: Identifier
    level: Literal["总体", "分系统", "单机"]
    name: str = Field(max_length=250)
    value: JsonValue
    display: str = Field(max_length=32000)
    source: Literal["default", "inherited", "override", "mixed", "linked"]
    device: str | None = Field(default=None, max_length=128)


class InteractiveSessionSpec(FrozenModel):
    schema_version: Literal["interactive.v1"] = INTERACTIVE_SCHEMA_VERSION
    session_id: Identifier
    capability_id: Identifier
    task_spec: dict[str, Any]
    configuration_preview: Annotated[tuple[ConfigurationPreviewRow, ...], Field(max_length=1000)] = ()
    quantum_s: float = Field(default=0.5, gt=0.0, le=10.0)
    rate: float = 1.0
    paced: bool = True
    # When enabled, a whole-spacecraft session advances until an explicit stop/abort.
    # The finite duration fields remain as setup/legacy defaults, not session deadlines.
    continuous: bool = False
    max_sim_time_s: float = Field(default=3600.0, gt=0.0, le=86400.0)
    max_wall_time_s: float = Field(default=14400.0, gt=0.0, le=86400.0)
    idle_timeout_s: float = Field(default=300.0, gt=0.0, le=3600.0)
    heartbeat_interval_s: float = Field(default=15.0, gt=0.0, le=300.0)
    control_queue_capacity: int = Field(default=128, ge=1, le=4096)
    command_queue_capacity: int = Field(default=1024, ge=1, le=10000)
    telemetry_buffer_frames: int = Field(default=10000, ge=1, le=1000000)
    # Opt-in guard only for continuous sessions. Zero disables this particular cap.
    telemetry_log_max_bytes: int = Field(default=0, ge=0)
    # 64 MiB default active log segment; 0 disables rotation.
    telemetry_segment_max_bytes: int = Field(default=64 * 1024 * 1024, ge=0)
    telemetry_min_free_disk_bytes: int = Field(default=64 * 1024 * 1024, ge=0)
    drift_tolerance_s: float = Field(default=0.2, gt=0.0, le=10.0)
    created_at: datetime = Field(default_factory=utc_now)

    @model_validator(mode="after")
    def validate_configuration_preview(self):
        parameters = self.task_spec.get("parameters")
        values = parameters.get("values") if isinstance(parameters, dict) else None
        if self.configuration_preview and not isinstance(values, dict):
            raise ValueError("配置预览需要对应的会话参数")
        by_key = {row.key: row for row in self.configuration_preview}
        if len(by_key) != len(self.configuration_preview):
            raise ValueError("配置预览包含重复参数")
        for key, row in by_key.items():
            if key in values and row.value != values[key]:
                raise ValueError(f"配置预览与会话取值不一致：{key}")
            if key not in values and row.source != "default":
                raise ValueError(f"配置预览包含未提交的参数：{key}")
        return self

    @field_validator("rate")
    @classmethod
    def validate_rate(cls, value: float) -> float:
        value = float(value)
        if value not in ALLOWED_RATES:
            raise ValueError(f"rate must be one of {ALLOWED_RATES}")
        return value


class SessionSnapshot(FrozenModel):
    schema_version: Literal["interactive.v1"] = INTERACTIVE_SCHEMA_VERSION
    session_id: Identifier
    capability_id: Identifier
    state: SessionState
    revision: int = Field(ge=0)
    sim_time_s: float = Field(ge=0.0)
    rate: float
    paced: bool
    worker_alive: bool
    archive_status: Literal["NOT_CONFIGURED", "NOT_READY", "SEALING", "SEALED", "FAILED", "NOT_APPLICABLE"] = "NOT_CONFIGURED"
    archive_error: str | None = None
    terminal_error: str | None = None
    pace_observation_count: int = Field(default=0, ge=0)
    last_drift_s: float = 0.0
    max_abs_drift_s: float = Field(default=0.0, ge=0.0)
    timing_status: Literal["GOOD", "DEGRADED"] = "GOOD"
    updated_at: datetime = Field(default_factory=utc_now)

    @field_validator("rate")
    @classmethod
    def validate_rate(cls, value: float) -> float:
        value = float(value)
        if value not in ALLOWED_RATES:
            raise ValueError(f"rate must be one of {ALLOWED_RATES}")
        return value


class SessionEvent(FrozenModel):
    schema_version: Literal["interactive.v1"] = INTERACTIVE_SCHEMA_VERSION
    session_id: Identifier
    sequence: int = Field(ge=0)
    previous_state: SessionState
    state: SessionState
    revision: int = Field(ge=1)
    sim_time_s: float = Field(ge=0.0)
    reason_code: Identifier = "OK"
    wall_time: datetime = Field(default_factory=utc_now)


class Telecommand(FrozenModel):
    schema_version: Literal["interactive.v1"] = INTERACTIVE_SCHEMA_VERSION
    command_id: Identifier
    session_id: Identifier
    session_revision: int = Field(ge=0)
    operation: Identifier
    target: Identifier
    parameters: dict[str, Any] = Field(default_factory=dict)
    actor_id: Identifier
    actor_role: ActorRole
    execute_at_sim_time_s: float = Field(ge=0.0)
    expires_at: datetime | None = None
    received_at: datetime = Field(default_factory=utc_now)


class CommandAck(FrozenModel):
    schema_version: Literal["interactive.v1"] = INTERACTIVE_SCHEMA_VERSION
    command_id: Identifier
    session_id: Identifier
    state: CommandState
    reason_code: Identifier = "OK"
    detail: str = Field(default="", max_length=1024)
    sim_time_s: float | None = Field(default=None, ge=0.0)
    sequence: int = Field(ge=0)
    timestamp: datetime = Field(default_factory=utc_now)


class TelemetryFrame(FrozenModel):
    schema_version: Literal["interactive.v1"] = INTERACTIVE_SCHEMA_VERSION
    session_id: Identifier
    stream: Identifier
    sequence: int = Field(ge=0)
    sim_time_s: float = Field(ge=0.0)
    wall_time: datetime = Field(default_factory=utc_now)
    quality: Literal["GOOD", "SUSPECT", "INVALID", "GAP"] = "GOOD"
    values: dict[str, Any]


class StreamGap(FrozenModel):
    schema_version: Literal["interactive.v1"] = INTERACTIVE_SCHEMA_VERSION
    session_id: Identifier
    stream: Identifier
    after_sequence: int = Field(ge=-1)
    next_sequence: int = Field(ge=0)
    dropped_count: int = Field(ge=1)
    reason_code: Literal["BUFFER_EVICTED", "SUBSCRIBER_BACKPRESSURE"]

"""Authenticated local/remote FastAPI control plane and Web simulation workbench.

The API exposes constrained TaskSpec, planning, execution and evidence operations.
It never exposes arbitrary Python or raw Basilisk object construction. The production API adds
Token/RBAC controls, audit evidence, and a sealed remote-Worker bundle protocol.
"""
from __future__ import annotations

import copy
import hashlib
import csv
import io
import json
import os
import sqlite3
from contextlib import asynccontextmanager
import shutil
import tempfile
import zipfile
from time import monotonic
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, ClassVar, Literal, Mapping
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .canonical_transport import CanonicalTransportError, parse_canonical_transport, task_spec_json
from .assertions import normalize_assertions
from .reporting import run_model_scope

from .agent_guards import agent_tool_policy_payload, evaluate_agent_guards
from .capability_registry import capability_summary_payload
from .model_governance import capability_governance_matrix, validate_capability_governance
from .product_closure import product_capability_closure
from .execution_planner import plan_task_spec
from .durable_queue import DurableExecutionQueue, TERMINAL_STATES
from .execution_worker import ExecutionQueueWorker
from .model_providers import ModelProviderProfile, ModelProviderRegistry
from .task_source import TaskSourceValidationError, validate_task_source
from .task_center import TaskCenterStore
from .experiment_manager import ExperimentStore
from .agent_tools import AgentExperimentTools, AgentOperationStore, AgentToolError, agent_experiment_tool_surface
from .evidence_analysis import build_experiment_evidence
from .evidence_interpreter import (
    InterpretationValidationError,
    interpret_evidence,
    interpretation_response_schema,
)
from .goal_runs import GoalRunError, GoalRunStore, TERMINAL_GOAL_STATES
from .llm_backends import LLMCallConfig
from .experience import ExperienceScope, ExperienceStore
from .experience_lessons import ExperienceLessonService
from .experiments.dispersion_registry import dispersion_parameter_options

from .workbench_integration import (
    agent_tool_surface,
    experiment_design_options,
    list_workbench_fault_models,
    preview_experiment_plan,
)
from .diagnostic_bundle import create_diagnostic_bundle
from .diagnostic_mapping_bundle import (
    build_astrograph_diagnostic_mapping_bundle,
    get_astrograph_diagnostic_mapping,
)
from .diagnostic_pipeline_registry import list_diagnostic_pipelines
from .diagnostic_pipeline_runtime import DiagnosticPipelineExecutor
from .observability import WorkbenchLogStore
from .scenario_templates import list_scenario_templates, instantiate_scenario_template
from .remote_worker import (
    REMOTE_WORKER_PROTOCOL_VERSION,
    prepared_bundle_identity,
    build_bundle_archive,
    install_remote_result_bundle,
    safe_extract_bundle_archive,
    validate_remote_result_bundle,
)
from .security import AuthManager, AuditLogger, required_roles_for_request
from .form_schema import capability_form_catalog, capability_form_schema, event_display, output_label, task_spec_to_form_data
from .release_closure import release_manifest, run_environment_doctor
from .run_bundle import execute_prepared_run, prepare_run, request_cancel, verify_run_bundle
from .task_models import CanonicalTaskSpec, canonicalize_task_spec
from .task_validator import validate_task_spec
from .visual_graph import validate_visual_graph
from .assembly_graph import (
    assembly_catalog,
    assembly_contract,
    assembly_runtime_metadata,
    validate_assembly_graph,
    validate_assembly_task_spec_binding,
)
from .module_replacements import module_library_catalog
from .visual_diagnostics import diagnose_visual_failure
from .visual_results import build_visual_run_overlay, resolve_observer_signal_fields
from .visual_tuning import build_tuning_plan, rank_tuning_rows, tuning_options
from .unified_agent import UnifiedAgentRequest, run_unified_agent

API_VERSION = "workbench-api.v1"
WEB_WORKBENCH_VERSION = "sidebar-observability-workbench.v1"
_MAX_TELEMETRY_ROWS = 5000


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")
    _normalize_task_spec_objects: ClassVar[bool] = True

    @model_validator(mode="before")
    @classmethod
    def bind_canonical_text(cls, value):
        if not isinstance(value, Mapping):
            return value
        result = dict(value)
        for field in ("task_spec", "base_task_spec"):
            text_field = field + "_json"
            if text_field not in cls.model_fields:
                continue
            if text_field in result:
                result[field] = parse_canonical_transport(result.get(field), result[text_field])
            elif result.get(field) is not None and cls._normalize_task_spec_objects:
                result[field] = parse_canonical_transport(result[field])
        return result


def _with_canonical_text(value: Any) -> Any:
    """Add text beside TaskSpec documents without modifying their opaque contents."""
    if isinstance(value, list):
        return [_with_canonical_text(item) for item in value]
    if not isinstance(value, Mapping):
        return value
    # A TaskSpec's metadata may contain historical raw answers or other specs.
    # Those are document contents, never response envelopes to rewrite.
    if "simulation" in value and ("task" in value or "task_id" in value) and "schema_version" in value:
        return dict(value)
    result = {key: _with_canonical_text(item) for key, item in value.items()}
    for field in ("task_spec", "base_task_spec"):
        if field in value:
            result.pop(field + "_json", None)
        document = value.get(field)
        if not isinstance(document, Mapping) or "simulation" not in document:
            continue
        version = document.get("schema_version")
        complete_v1 = version == "1.0.0" and isinstance(document.get("task"), Mapping)
        declared_legacy = version in (None, "0.1") and isinstance(document.get("task_id"), str) and bool(document["task_id"].strip())
        if not (complete_v1 or declared_legacy):
            continue
        try:
            text = task_spec_json(document)
        except CanonicalTransportError as exc:
            # Invalid drafts keep their actual validation errors and receive
            # no promise of a valid canonical transport document.
            if exc.reason_code == "CANONICAL_TRANSPORT_SCHEMA_INVALID":
                continue
            raise
        result[field] = document
        result[field + "_json"] = text
    return result


class TaskCreateBody(_Strict):
    input_kind: Literal["natural_language", "form", "task_spec", "patch"]
    request_text: str = ""
    form_data: dict[str, Any] | None = None
    task_spec: dict[str, Any] | None = None
    task_spec_json: str | None = Field(default=None, exclude=True, repr=False)
    base_task_spec: dict[str, Any] | None = None
    base_task_spec_json: str | None = Field(default=None, exclude=True, repr=False)
    patch: dict[str, Any] | None = None
    backend: str = "auto"
    local_backend: str = "template"
    remote_backend: str | None = None
    model_name: str | None = None
    model_base_url: str | None = None
    model_api_key_env: str = "OPENAI_API_KEY"
    model_timeout_s: float = Field(default=60.0, gt=0.0, le=600.0)
    model_temperature: float | None = None
    model_max_output_tokens: int | None = Field(default=None, ge=1, le=65536)
    model_structured_output: str = "json_object"
    provider_id: str | None = None
    routing_mode: Literal["legacy", "auto", "local", "remote"] = "auto"
    compile_if_valid: bool = True
    experience_reuse_enabled: bool = False
    experience_tenant_id: str | None = Field(default=None, min_length=1, max_length=128)
    experience_project_id: str | None = Field(default=None, min_length=1, max_length=128)


class TaskBody(_Strict):
    task_spec: dict[str, Any]
    task_spec_json: str | None = Field(default=None, exclude=True, repr=False)


class ScriptExportBody(_Strict):
    task_spec: dict[str, Any]
    task_spec_json: str | None = Field(default=None, exclude=True, repr=False)


class GraphCompileBody(_Strict):
    graph: dict[str, Any]
    form_data: dict[str, Any]
    require_code: bool = True
    require_run: bool = True


class AssemblyCompileBody(_Strict):
    assembly_graph: dict[str, Any]
    form_data: dict[str, Any]
    require_all_bindings: bool = True


class AssemblyScriptExportBody(_Strict):
    assembly_graph: dict[str, Any]
    task_spec: dict[str, Any]
    task_spec_json: str | None = Field(default=None, exclude=True, repr=False)
    require_all_bindings: bool = True


class ProgramExportBody(_Strict):
    task_spec: dict[str, Any]
    task_spec_json: str | None = Field(default=None, exclude=True, repr=False)
    visual_graph: dict[str, Any] | None = None
    assembly_graph: dict[str, Any] | None = None
    require_all_bindings: bool = True


class VisualDiagnoseBody(_Strict):
    # A read-only diagnostic may contain only a capability/context fragment.
    # Explicit text still takes the canonical boundary; ordinary fragments do
    # not become default migrated executable documents.
    _normalize_task_spec_objects: ClassVar[bool] = False
    error_text: str = Field(default="", max_length=20_000)
    reason_code: str | None = Field(default=None, max_length=200)
    task_spec: dict[str, Any] | None = None
    task_spec_json: str | None = Field(default=None, exclude=True, repr=False)
    visual_graph: dict[str, Any] | None = None
    assembly_graph: dict[str, Any] | None = None


class VisualRunOverlayBody(_Strict):
    run_id: str = Field(min_length=1, max_length=200)
    visual_graph: dict[str, Any] | None = None
    assembly_graph: dict[str, Any] | None = None
    telemetry_limit: int = Field(default=2000, ge=1, le=_MAX_TELEMETRY_ROWS)


class VisualObserverExportBody(_Strict):
    run_id: str = Field(min_length=1, max_length=200)
    assembly_graph: dict[str, Any]
    observer_id: str = Field(min_length=1, max_length=200)
    format: Literal["csv", "json"] = "csv"


class VisualTuningOptionsBody(_Strict):
    task_spec: dict[str, Any]
    task_spec_json: str | None = Field(default=None, exclude=True, repr=False)


class VisualTuningPlanBody(_Strict):
    task_spec: dict[str, Any]
    task_spec_json: str | None = Field(default=None, exclude=True, repr=False)
    parameters: dict[str, list[float | int]]
    objective_metric: str = Field(min_length=1, max_length=300)
    direction: Literal["minimize", "maximize"] = "minimize"


class VisualTuningRankBody(_Strict):
    experiment_id: str = Field(min_length=1, max_length=200)
    objective_metric: str = Field(min_length=1, max_length=300)
    direction: Literal["minimize", "maximize"] = "minimize"


class RunCreateBody(_Strict):
    source_request_id: str | None = None
    task_spec: dict[str, Any]
    task_spec_json: str | None = Field(default=None, exclude=True, repr=False)
    run_id: str | None = None
    supersedes_run_id: str | None = None
    execute: bool = False
    execution_mode: Literal["sync", "async"] = "sync"
    max_attempts: int = Field(default=2, ge=1, le=2)
    hard_timeout: bool = True


class RunExecuteBody(_Strict):
    execution_plan_sha256: str = Field(min_length=64, max_length=64)
    max_attempts: int = Field(default=2, ge=1, le=2)
    hard_timeout: bool = True


class EvaluationMetricBody(_Strict):
    metric_id: str = Field(min_length=1, max_length=100)
    source_id: str = Field(min_length=1, max_length=64)
    formula: str = Field(min_length=1, max_length=64)
    minimum_samples: int = Field(default=1, ge=1, le=250000)
    limits: dict[str, Any] | None = None


class EvaluationPlanBody(_Strict):
    schema_version: Literal["evaluation-plan.v1"]
    plan_id: str = Field(min_length=1, max_length=100)
    version: str = Field(min_length=1, max_length=40)
    display_name_zh: str | None = Field(default=None, max_length=100)
    window_s: list[Any]
    max_sample_gap_s: Any = None
    metrics: list[EvaluationMetricBody] = Field(min_length=1, max_length=64)

class EvaluationDraftBody(_Strict):
    name: str | None = Field(default=None, min_length=1, max_length=300)


class FormProjectionBody(_Strict):
    task_spec: dict[str, Any]
    task_spec_json: str | None = Field(default=None, exclude=True, repr=False)


class CancelBody(_Strict):
    reason: str = "user_requested"


class ProviderRouteBody(_Strict):
    request_text: str
    input_kind: Literal["natural_language", "form", "task_spec", "patch"] = "natural_language"
    routing_mode: Literal["auto", "local", "remote"] = "auto"
    provider_id: str | None = None




class ProviderProbeBody(_Strict):
    timeout_s: float = Field(default=180.0, gt=0.0, le=900.0)
    include_taskspec_probe: bool = True


class LocalModelDiscoveryBody(_Strict):
    service_type: Literal["ollama", "lmstudio", "vllm", "modelscope", "openai_compatible"]
    provider_id: str | None = None
    base_url: str | None = None
    api_key: str | None = Field(default=None, max_length=4096)
    timeout_s: float = Field(default=5.0, gt=0.0, le=30.0)


class LocalModelServiceBody(_Strict):
    service_type: Literal["ollama", "lmstudio", "vllm", "modelscope", "openai_compatible"]
    provider_id: str | None = None
    label: str | None = None
    base_url: str | None = None
    model: str = Field(min_length=1, max_length=300)
    api_key: str | None = Field(default=None, max_length=4096)
    enabled: bool = True
    timeout_s: float | None = Field(default=None, gt=0.0, le=900.0)
    max_output_tokens: int | None = Field(default=None, ge=1, le=65536)
    structured_output: str | None = None


class TaskCenterSaveBody(_Strict):
    task_spec: dict[str, Any]
    task_spec_json: str | None = Field(default=None, exclude=True, repr=False)
    task_id: str | None = None
    name: str | None = None
    source: str = "workbench"
    status: str = "DRAFT"
    notes: str = ""
    change_summary: str = ""
    force_new_version: bool = False


class TaskCenterCloneBody(_Strict):
    name: str | None = Field(default=None, max_length=300)


class TaskCenterVersionActionBody(_Strict):
    change_summary: str = ""


class TaskCenterRunBody(_Strict):
    max_attempts: int = Field(default=2, ge=1, le=2)
    hard_timeout: bool = True



class ScenarioTemplateInstantiateBody(_Strict):
    task_id: str | None = Field(default=None, max_length=200)
    name: str | None = Field(default=None, max_length=300)


class ExperimentCreateBody(_Strict):
    name: str = Field(min_length=1, max_length=300)
    base_task_spec: dict[str, Any]
    base_task_spec_json: str | None = Field(default=None, exclude=True, repr=False)
    sweep: dict[str, list[Any]] = Field(default_factory=dict)
    assertions: list[dict[str, Any]] = Field(default_factory=list)
    experiment_type: str = Field(default="sweep", max_length=40)
    sampling_plan: dict[str, Any] = Field(default_factory=dict)


class AgentExperimentCreateBody(_Strict):
    operation_id: str = Field(min_length=1, max_length=128)
    name: str = Field(min_length=1, max_length=300)
    base_task_spec: dict[str, Any]
    base_task_spec_json: str | None = Field(default=None, exclude=True, repr=False)
    sweep: dict[str, list[Any]] = Field(default_factory=dict)
    assertions: list[dict[str, Any]] = Field(default_factory=list)
    experiment_type: str = Field(default="sweep", max_length=40)
    sampling_plan: dict[str, Any] = Field(default_factory=dict)


class ExperimentOptionsBody(_Strict):
    base_task_spec: dict[str, Any]
    base_task_spec_json: str | None = Field(default=None, exclude=True, repr=False)


class ExperimentPlanBody(_Strict):
    base_task_spec: dict[str, Any]
    base_task_spec_json: str | None = Field(default=None, exclude=True, repr=False)
    sweep: dict[str, list[Any]] = Field(default_factory=dict)
    assertions: list[dict[str, Any]] = Field(default_factory=list)
    experiment_type: str = Field(default="sweep", max_length=40)
    sampling_plan: dict[str, Any] = Field(default_factory=dict)
    preview_limit: int = Field(default=8, ge=0, le=64)


class ExperimentLaunchBody(_Strict):
    max_attempts: int = Field(default=2, ge=1, le=2)
    hard_timeout: bool = True


class AgentExperimentLaunchBody(_Strict):
    operation_id: str = Field(min_length=1, max_length=128)
    max_attempts: int = Field(default=1, ge=1, le=2)
    hard_timeout: bool = True
    max_run_count: int = Field(ge=1, le=64)
    max_execution_attempts: int = Field(ge=1, le=128)


class AgentEvidenceInterpretBody(_Strict):
    question: str = Field(min_length=1, max_length=4000)
    mode: Literal["deterministic", "model"] = "deterministic"
    provider_id: str | None = Field(default=None, max_length=200)
    metrics: list[str] = Field(default_factory=list, max_length=64)


class AgentGoalCreateBody(_Strict):
    operation_id: str = Field(min_length=1, max_length=128)
    objective: str = Field(min_length=1, max_length=4000)
    base_task_spec: dict[str, Any]
    base_task_spec_json: str | None = Field(default=None, exclude=True, repr=False)
    allowed_parameter_paths: list[str] = Field(default_factory=list, max_length=64)
    success_criteria: list[dict[str, Any]] = Field(default_factory=list, max_length=64)
    budget: dict[str, int] = Field(default_factory=dict)
    activate: bool = True


class AgentGoalCancelBody(_Strict):
    reason: str = Field(min_length=1, max_length=4000)


class AgentGoalResolveBody(_Strict):
    operation_id: str = Field(min_length=1, max_length=128)
    status: Literal["COMPLETED", "PARTIAL", "NEEDS_REVISION"]
    reason: str = Field(min_length=1, max_length=4000)


class AgentGoalExperimentCreateBody(_Strict):
    operation_id: str = Field(min_length=1, max_length=128)
    name: str = Field(min_length=1, max_length=300)
    sweep: dict[str, list[Any]] = Field(default_factory=dict)
    assertions: list[dict[str, Any]] = Field(default_factory=list)
    experiment_type: str = Field(default="sweep", max_length=40)
    sampling_plan: dict[str, Any] = Field(default_factory=dict)
    plan_revision: int = Field(default=1, ge=1, le=10000)
    purpose: str = Field(min_length=1, max_length=2000)


class AgentGoalLaunchBody(_Strict):
    operation_id: str = Field(min_length=1, max_length=128)
    max_attempts: int = Field(default=1, ge=1, le=2)
    hard_timeout: bool = True
    max_run_count: int = Field(ge=1, le=64)
    max_execution_attempts: int = Field(ge=1, le=128)


class AgentGoalInterpretBody(_Strict):
    operation_id: str = Field(min_length=1, max_length=128)
    question: str = Field(min_length=1, max_length=4000)
    mode: Literal["deterministic", "model"] = "deterministic"
    provider_id: str | None = Field(default=None, max_length=200)
    metrics: list[str] = Field(default_factory=list, max_length=64)


class RunComparisonBody(_Strict):
    run_ids: list[str] = Field(min_length=2, max_length=32)
    metrics: list[str] = Field(default_factory=list, max_length=64)


class ExperienceCaptureBody(_Strict):
    tenant_id: str = Field(min_length=1, max_length=128)
    project_id: str = Field(min_length=1, max_length=128)
    run_id: str = Field(min_length=1, max_length=300)
    request_text: str = Field(min_length=1, max_length=100_000)
    model_identity: dict[str, Any] = Field(default_factory=dict)
    feedback: dict[str, Any] = Field(default_factory=dict)
    environment_tags: list[str] = Field(default_factory=list, max_length=64)


class ExperienceRevokeBody(_Strict):
    tenant_id: str = Field(min_length=1, max_length=128)
    project_id: str = Field(min_length=1, max_length=128)
    reason: str = Field(min_length=1, max_length=2_000)


class ExperienceLessonCompileBody(_Strict):
    tenant_id: str = Field(min_length=1, max_length=128)
    project_id: str = Field(min_length=1, max_length=128)
    experience_ids: list[str] = Field(min_length=1, max_length=100)


class ExperienceEvaluationArtifactBody(_Strict):
    payload: dict[str, Any]


class ExperienceLessonEvaluateBody(_Strict):
    tenant_id: str = Field(min_length=1, max_length=128)
    project_id: str = Field(min_length=1, max_length=128)
    held_out_case_ids: list[str] = Field(min_length=1, max_length=10_000)
    baseline_metrics: dict[str, float]
    candidate_metrics: dict[str, float]
    evaluation_evidence: dict[str, Any]
    require_evidence_objects: bool = False


class ExperienceLessonReviewBody(_Strict):
    tenant_id: str = Field(min_length=1, max_length=128)
    project_id: str = Field(min_length=1, max_length=128)
    decision: Literal["APPROVE", "REJECT"]
    reason: str = Field(min_length=1, max_length=2_000)


class ExperienceLessonScopeBody(_Strict):
    tenant_id: str = Field(min_length=1, max_length=128)
    project_id: str = Field(min_length=1, max_length=128)


class ExperienceLessonReuseBody(ExperienceLessonScopeBody):
    enabled: bool


class ExperienceLessonRollbackBody(ExperienceLessonScopeBody):
    snapshot_id: str = Field(min_length=1, max_length=100)


class DiagnosticPipelineExecuteBody(_Strict):
    fault_case_id: str = Field(min_length=1, max_length=500)
    nominal_case_id: str = Field(min_length=1, max_length=500)
    external_stage_outputs: dict[str, Any] = Field(default_factory=dict)
    persist: bool = True

class RemoteWorkerRegisterBody(_Strict):
    worker_host: str = Field(min_length=1, max_length=255)
    capabilities: dict[str, Any] = Field(default_factory=dict)


class RemoteWorkerClaimBody(_Strict):
    lease_seconds: float = Field(default=30.0, ge=5.0, le=300.0)


class RemoteWorkerStateBody(_Strict):
    pid: int | None = Field(default=None, ge=1)
    lease_seconds: float = Field(default=30.0, ge=5.0, le=300.0)


def _json(path: Path) -> dict[str, Any] | None:
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _safe_bundle(runs_root: Path, run_id: str) -> Path:
    root = runs_root.resolve()
    candidate = (root / run_id).resolve()
    if candidate.parent != root:
        raise ValueError("invalid run_id")
    return candidate


def _safe_diagnostic_case(cases_root: Path, case_id: str) -> Path:
    root = cases_root.resolve()
    candidate = (root / case_id).resolve()
    if candidate == root or root not in candidate.parents:
        raise ValueError("invalid diagnostic case id")
    if not candidate.is_dir():
        raise FileNotFoundError(case_id)
    return candidate


def _safe_artifact(bundle_root: Path, artifact_path: str) -> Path:
    candidate = (bundle_root / artifact_path).resolve()
    root = bundle_root.resolve()
    if candidate == root or root not in candidate.parents:
        raise ValueError("invalid artifact path")
    if not candidate.is_file():
        raise FileNotFoundError(artifact_path)
    return candidate


def _artifact_inventory(root: Path) -> list[dict[str, Any]]:
    if not root.exists():
        return []
    return [
        {
            "path": str(path.relative_to(root)).replace(os.sep, "/"),
            "size_bytes": path.stat().st_size,
        }
        for path in sorted(root.rglob("*"))
        if path.is_file()
    ]


def _dataset_inventory(dataset_root: Path) -> list[dict[str, Any]]:
    """Return regular files that can safely be exported from a run dataset."""

    root = dataset_root.resolve()
    if not root.is_dir():
        return []
    inventory: list[dict[str, Any]] = []
    for path in sorted(dataset_root.rglob("*")):
        if path.is_symlink() or not path.is_file():
            continue
        resolved = path.resolve()
        if root not in resolved.parents:
            continue
        inventory.append({
            "path": resolved.relative_to(root).as_posix(),
            "size_bytes": resolved.stat().st_size,
        })
    return inventory


def _run_payload(root: Path) -> dict[str, Any]:
    validation = _json(root / "validation" / "validation_outcome.json")
    claims = _json(root / "validation" / "claim_report.json")
    environment = _json(root / "runtime" / "environment.json")
    return {
        "run_id": root.name,
        "exists": root.exists(),
        "task_spec": _json(root / "input" / "task_spec.json"),
        "prepared_run": _json(root / "runtime" / "prepared_run.json"),
        "run_record": _json(root / "run_record.json"),
        "validation_outcome": validation,
        "claim_report": claims,
        "model_scope": run_model_scope(environment or {}, claims or {}, validation or {}),
        "summary": _json(root / "results" / "summary.json"),
        "metrics": _json(root / "results" / "metrics.json"),
        "events": _json(root / "results" / "events.json"),
        "assertions": _json(root / "results" / "assertions.json"),
        "plot_manifest": _json(root / "results" / "plot_manifest.json"),
        "available_outputs": {
            "fmea": (root / "results" / "dataset" / "fmea" / "fmea_manifest.json").is_file(),
            "fault_traceability": (root / "results" / "dataset" / "traceability" / "fault_traceability.json").is_file(),
        },
        "sealed": (root / "SEALED.json").exists(),
        "integrity": verify_run_bundle(root) if (root / "bundle_manifest.json").exists() else None,
    }


def _metric_presentation_payload(root: Path, payload: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    task_spec = _json(root / "input" / "task_spec.json") or {}
    outputs = task_spec.get("outputs") if isinstance(task_spec.get("outputs"), dict) else {}
    requested_qoi = [str(item) for item in (outputs.get("qoi") or [])]
    capability_id = str((task_spec.get("model") or {}).get("capability_id") or "")
    metadata: dict[str, Any] = {}
    if capability_id:
        try:
            form_schema = capability_form_schema(capability_id)
            output_catalog = [
                *form_schema.get("outputs", {}).get("summary_options", []),
                *form_schema.get("outputs", {}).get("trace_options", []),
            ]
            for item in output_catalog:
                if not isinstance(item, dict) or not item.get("name"):
                    continue
                metadata[str(item["name"])] = {
                    "label_zh": str(item.get("label") or output_label(str(item["name"]))),
                    "unit": item.get("unit"),
                    "description_zh": str(item.get("description") or "该指标由当前仿真能力计算。"),
                    "technical_name": str(item["name"]),
                }
        except Exception:
            pass
    metric_values = payload.get("metrics") if isinstance(payload.get("metrics"), dict) else payload
    for key in metric_values:
        metadata.setdefault(str(key), {
            "label_zh": output_label(str(key)),
            "unit": {"final_storage_bits": "bit", "final_pointing_error_deg": "deg", "final_battery_soc": "ratio"}.get(str(key)),
            "description_zh": "该指标来自本次运行结果；技术字段用于日志、接口与数据导出。",
            "technical_name": str(key),
        })
    return metadata, requested_qoi


def _public_queue_job(payload: dict[str, Any]) -> dict[str, Any]:
    public = dict(payload)
    public.pop("bundle_root", None)
    public["bundle_ref"] = public.get("run_id")
    public["bundle_root_exposed"] = False
    return public


def _assert_remote_worker_binding(request: Any, worker_id: str) -> None:
    principal = getattr(request.state, "principal", None)
    if principal is None:
        raise PermissionError("missing authenticated principal")
    if "admin" in principal.roles:
        return
    if "worker" not in principal.roles or principal.worker_id != worker_id:
        raise PermissionError("worker token is not bound to this worker_id")


def _run_list_payload(run_root: Path, *, limit: int, offset: int, status: str | None) -> dict[str, Any]:
    rows: list[dict[str, Any]] = []
    if run_root.exists():
        for root in run_root.iterdir():
            if not root.is_dir():
                continue
            record = _json(root / "run_record.json") or {}
            prepared = _json(root / "runtime" / "prepared_run.json") or {}
            validation = _json(root / "validation" / "validation_outcome.json") or {}
            row_status = str(record.get("status") or "PREPARED")
            if status and row_status.upper() != status.upper():
                continue
            modified = max(
                (path.stat().st_mtime for path in (root / "run_record.json", root / "runtime" / "prepared_run.json") if path.exists()),
                default=root.stat().st_mtime,
            )
            task_spec = _json(root / "input" / "task_spec.json") or {}
            task_info = task_spec.get("task") if isinstance(task_spec.get("task"), dict) else {}
            rows.append({
                "run_id": root.name,
                "task_id": record.get("task_id") or prepared.get("task_id"),
                "task_name": task_info.get("name") or record.get("task_id") or prepared.get("task_id"),
                "status": row_status,
                "validation_result": validation.get("result") or record.get("validation_result"),
                "primary_capability_id": prepared.get("primary_capability_id"),
                "updated_at": record.get("updated_at") or prepared.get("prepared_at"),
                "sealed": (root / "SEALED.json").exists(),
                "modified_epoch": modified,
            })
    rows.sort(key=lambda item: float(item["modified_epoch"]), reverse=True)
    total = len(rows)
    selected = rows[offset:offset + limit]
    for item in selected:
        item.pop("modified_epoch", None)
    return {"count": len(selected), "total": total, "offset": offset, "limit": limit, "runs": selected}


def _read_telemetry(root: Path, *, offset: int, limit: int) -> dict[str, Any]:
    source = root / "results" / "telemetry.jsonl"
    if not source.exists():
        return {"source": None, "offset": offset, "limit": limit, "count": 0, "total": 0, "rows": []}
    rows: list[dict[str, Any]] = []
    total = 0
    with source.open("r", encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            if offset <= total < offset + limit:
                value = json.loads(line)
                if isinstance(value, dict):
                    rows.append(value)
            total += 1
    return {
        "source": "results/telemetry.jsonl",
        "offset": offset,
        "limit": limit,
        "count": len(rows),
        "total": total,
        "truncated": offset + len(rows) < total,
        "rows": rows,
    }


def _read_dataset_stream(
    root: Path,
    stream_id: str,
    *,
    offset: int,
    limit: int,
    start_s: float | None = None,
    end_s: float | None = None,
) -> dict[str, Any]:
    manifest_path = root / "results" / "dataset" / "telemetry" / "multi_rate_manifest.json"
    manifest = _json(manifest_path)
    if not isinstance(manifest, dict):
        raise FileNotFoundError("multi-rate telemetry manifest not found")
    selected = None
    for item in manifest.get("streams", []):
        if isinstance(item, dict) and str(item.get("stream_id")) == stream_id:
            selected = item
            break
    if selected is None:
        raise KeyError(stream_id)
    source = root / "results" / "dataset" / str(selected["file"])
    all_rows: list[dict[str, Any]] = []
    if source.suffix.lower() == ".jsonl":
        with source.open("r", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                value = json.loads(line)
                if isinstance(value, dict):
                    all_rows.append(value)
    else:
        import csv
        with source.open("r", encoding="utf-8-sig", newline="") as handle:
            all_rows.extend(dict(value) for value in csv.DictReader(handle))

    def in_window(row: Mapping[str, Any]) -> bool:
        if start_s is None and end_s is None:
            return True
        try:
            value = float(row.get("time_s"))
        except (TypeError, ValueError):
            return False
        if start_s is not None and value < start_s - 1e-9:
            return False
        if end_s is not None and value > end_s + 1e-9:
            return False
        return True

    filtered = [row for row in all_rows if in_window(row)]
    total = len(filtered)
    rows = filtered[offset:offset + limit]
    return {
        "stream": selected,
        "source": str(source.relative_to(root)),
        "offset": offset,
        "limit": limit,
        "count": len(rows),
        "total": total,
        "truncated": offset + len(rows) < total,
        "start_s": start_s,
        "end_s": end_s,
        "rows": rows,
    }


def create_app(
    *,
    runs_root: str | Path | None = None,
    artifacts_root: str | Path | None = None,
    queue_database: str | Path | None = None,
    embedded_worker: bool | None = None,
    auth_mode: str | None = None,
    auth_config: str | Path | None = None,
    audit_log_path: str | Path | None = None,
    trusted_hosts: list[str] | None = None,
    max_request_bytes: int | None = None,
    remote_upload_max_bytes: int | None = None,
    diagnostic_cases_root: str | Path | None = None,
):
    try:
        from fastapi import FastAPI, HTTPException, Query, Request
        from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, StreamingResponse
        from starlette.background import BackgroundTask
        from starlette.middleware.trustedhost import TrustedHostMiddleware
        from fastapi.staticfiles import StaticFiles
        globals()["Request"] = Request
    except ImportError as exc:  # pragma: no cover - optional dependency boundary
        raise RuntimeError("FastAPI is not installed; install satellite-simulation-platform[api]") from exc

    run_root = Path(runs_root or os.getenv("SAT_SIM_RUNS_ROOT", "runs")).resolve()
    artifact_root = Path(artifacts_root or os.getenv("SAT_SIM_API_ARTIFACTS_ROOT", ".sat_sim_api")).resolve()
    diagnostic_root = Path(diagnostic_cases_root or os.getenv("SAT_SIM_DIAGNOSTIC_CASES_ROOT", run_root)).resolve()
    web_root = Path(__file__).with_name("web").resolve()
    run_root.mkdir(parents=True, exist_ok=True)
    artifact_root.mkdir(parents=True, exist_ok=True)
    diagnostic_root.mkdir(parents=True, exist_ok=True)

    queue_path = Path(
        queue_database
        or os.getenv("SAT_SIM_QUEUE_DATABASE")
        or artifact_root / "execution_queue.sqlite3"
    ).resolve()
    execution_queue = DurableExecutionQueue(queue_path)
    task_center_path = Path(os.getenv("SAT_SIM_TASK_CENTER_DATABASE") or artifact_root / "task_center.sqlite3").resolve()
    task_center = TaskCenterStore(task_center_path)
    experiment_path = Path(os.getenv("SAT_SIM_EXPERIMENT_DATABASE") or artifact_root / "experiments.sqlite3").resolve()
    experiment_store = ExperimentStore(experiment_path)
    goal_run_path = Path(
        os.getenv("SAT_SIM_GOAL_RUN_DATABASE") or artifact_root / "goal_runs.sqlite3"
    ).resolve()
    goal_run_store = GoalRunStore(goal_run_path)
    agent_operation_path = Path(
        os.getenv("SAT_SIM_AGENT_OPERATION_DATABASE") or artifact_root / "agent_operations.sqlite3"
    ).resolve()
    agent_operation_store = AgentOperationStore(agent_operation_path)
    agent_experiment_tools = AgentExperimentTools(
        experiment_store=experiment_store,
        operation_store=agent_operation_store,
        max_create_variants=int(os.getenv("SAT_SIM_AGENT_MAX_CREATE_VARIANTS") or "12"),
    )
    agent_max_launch_runs = int(os.getenv("SAT_SIM_AGENT_MAX_LAUNCH_RUNS") or "12")
    agent_max_execution_attempts = int(os.getenv("SAT_SIM_AGENT_MAX_EXECUTION_ATTEMPTS") or "24")
    agent_operation_lease_s = float(os.getenv("SAT_SIM_AGENT_OPERATION_LEASE_S") or "600")
    experience_store = ExperienceStore(artifact_root / "experiences")
    experience_lessons = ExperienceLessonService(experience_store)
    from .evaluation_store import EvaluationStore
    evaluation_store = EvaluationStore(artifact_root / "evaluations.sqlite3")
    provider_config_path = Path(os.getenv("SAT_SIM_MODEL_PROVIDERS_FILE") or artifact_root / "model_providers.json").resolve()

    workbench_log = WorkbenchLogStore(os.getenv("SAT_SIM_WORKBENCH_LOG") or artifact_root / "logs" / "workbench.jsonl")

    def provider_registry() -> ModelProviderRegistry:
        return ModelProviderRegistry(config_path=provider_config_path if provider_config_path.exists() else None)

    if embedded_worker is None:
        embedded_worker = os.getenv("SAT_SIM_EMBEDDED_WORKER", "1").strip().lower() not in {"0", "false", "no", "off"}
    queue_worker = ExecutionQueueWorker(execution_queue) if embedded_worker else None
    interactive_manager = None
    twins = None

    @asynccontextmanager
    async def lifespan(_app):
        """Start and stop the embedded worker using the ASGI lifespan protocol.

        FastAPI recommends lifespan handlers instead of the deprecated startup/
        shutdown event registration API.  Keeping the worker lifecycle here also
        makes startup portable across supported FastAPI/Starlette versions.
        """
        if queue_worker is not None:
            queue_worker.start()
        try:
            yield
        finally:
            if interactive_manager is not None:
                interactive_manager.shutdown()
            if twins is not None:
                twins.shutdown()
            if queue_worker is not None:
                queue_worker.stop()

    class CanonicalJSONResponse(JSONResponse):
        def render(self, content: Any) -> bytes:
            try:
                return super().render(_with_canonical_text(content))
            except CanonicalTransportError as exc:
                raise HTTPException(status_code=422, detail={"reason_code": exc.reason_code, "message": str(exc)}) from exc

    app = FastAPI(
        title="Satellite Simulation Agent API",
        version=API_VERSION,
        description="Local-first deterministic TaskSpec, planning, execution, evidence and Web workbench API.",
        lifespan=lifespan,
        default_response_class=CanonicalJSONResponse,
    )
    app.state.execution_queue = execution_queue
    app.state.queue_worker = queue_worker
    app.state.task_center = task_center
    app.state.experiment_store = experiment_store
    app.state.agent_operation_store = agent_operation_store
    app.state.agent_experiment_tools = agent_experiment_tools
    app.state.goal_run_store = goal_run_store
    app.state.experience_store = experience_store
    app.state.experience_lessons = experience_lessons
    app.state.evaluation_store = evaluation_store
    app.state.provider_config_path = provider_config_path
    app.state.workbench_log = workbench_log
    resolved_trusted_hosts = trusted_hosts
    if resolved_trusted_hosts is None:
        raw_hosts = os.getenv("SAT_SIM_TRUSTED_HOSTS", "*")
        resolved_trusted_hosts = [item.strip() for item in raw_hosts.split(",") if item.strip()]
    if resolved_trusted_hosts and resolved_trusted_hosts != ["*"]:
        app.add_middleware(TrustedHostMiddleware, allowed_hosts=resolved_trusted_hosts)
    # Keep the short-lived .htm URL compatible while the packaged workbench uses .html.
    @app.get("/assets/workbench-v2.htm", include_in_schema=False)
    def workbench_v2_legacy_entry():
        return RedirectResponse(url="/assets/workbench-v2.html", status_code=307)

    if web_root.is_dir():
        app.mount("/assets", StaticFiles(directory=web_root), name="workbench-assets")

    from .orbit.transfer_api import create_transfer_router

    app.include_router(create_transfer_router(artifact_root / "orbit_transfers"))

    from .learning_api import learning_router

    app.include_router(learning_router(artifact_root / "learning_v5"))

    from .formation.api import formation_router

    app.include_router(formation_router(artifact_root / "formation_v4"))

    auth_manager = AuthManager.from_env(mode=auth_mode, config_path=auth_config)
    audit_logger = AuditLogger(audit_log_path or os.getenv("SAT_SIM_AUDIT_LOG") or artifact_root / "audit" / "api_audit.jsonl")
    from .interactive import interactive_enabled

    if interactive_enabled():
        from .interactive.api import create_interactive_router
        from .interactive.manager import InteractiveSessionManager

        interactive_manager = InteractiveSessionManager(
            enabled=True,
            max_sessions=int(os.getenv("SAT_SIM_INTERACTIVE_MAX_SESSIONS", "4")),
            workspace_root=artifact_root / "interactive_sessions",
        )
        from .interactive.twin import TwinStore, twin_router
        twins = TwinStore(artifact_root)
        app.include_router(twin_router(twins))
        app.state.interactive_manager = interactive_manager
        app.include_router(create_interactive_router(interactive_manager, auth_manager, audit_logger))
    request_limit = int(max_request_bytes or os.getenv("SAT_SIM_MAX_REQUEST_BYTES", 16 * 1024 * 1024))
    remote_upload_limit = int(remote_upload_max_bytes or os.getenv("SAT_SIM_REMOTE_UPLOAD_MAX_BYTES", 1024 * 1024 * 1024))
    public_paths = {"/", "/workspace", "/health", "/auth/status", "/favicon.ico"}

    @app.middleware("http")
    async def security_middleware(request: Request, call_next):
        started_clock = monotonic()
        path = request.url.path
        principal = auth_manager.authenticate_header(request.headers.get("Authorization"))
        request.state.principal = principal
        request.state.request_id = request.headers.get("X-Request-ID") or uuid4().hex
        is_public = path in public_paths or path.startswith("/assets/")
        required_roles = frozenset() if is_public else required_roles_for_request(request.method, path)
        denied_reason = None
        if auth_manager.enabled and not is_public:
            if principal is None:
                denied_reason = "AUTHENTICATION_REQUIRED"
            elif not principal.has_any_role(required_roles):
                denied_reason = "AUTHORIZATION_DENIED"
        content_length = request.headers.get("content-length")
        route_limit = remote_upload_limit if path.endswith("/result") and path.startswith("/remote-workers/") else request_limit
        if content_length:
            try:
                if int(content_length) > route_limit:
                    denied_reason = "REQUEST_BODY_TOO_LARGE"
            except ValueError:
                denied_reason = "INVALID_CONTENT_LENGTH"
        if denied_reason:
            status = 413 if denied_reason == "REQUEST_BODY_TOO_LARGE" else (400 if denied_reason == "INVALID_CONTENT_LENGTH" else (401 if denied_reason == "AUTHENTICATION_REQUIRED" else 403))
            audit_logger.log({
                "event": "api_request_denied",
                "request_id": request.state.request_id,
                "method": request.method,
                "path": path,
                "status_code": status,
                "reason_code": denied_reason,
                "principal_id": principal.principal_id if principal else None,
                "remote_address": request.client.host if request.client else None,
            })
            headers = {"WWW-Authenticate": "Bearer"} if status == 401 else {}
            return JSONResponse(status_code=status, content={"detail": {"reason_code": denied_reason}}, headers=headers)
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
        response.headers["Content-Security-Policy"] = "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'"
        response.headers["X-Request-ID"] = request.state.request_id
        if path == "/" or path == "/workspace" or path.startswith("/assets/"):
            response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
            response.headers["Pragma"] = "no-cache"
            response.headers["Expires"] = "0"
        elapsed_ms = round((monotonic() - started_clock) * 1000.0, 3)
        if not path.startswith("/assets/"):
            workbench_log.append(
                category="api",
                event="request_complete",
                level="ERROR" if response.status_code >= 500 else "WARNING" if response.status_code >= 400 else "INFO",
                message=f"{request.method} {path} -> {response.status_code}",
                details={
                    "request_id": request.state.request_id,
                    "method": request.method,
                    "path": path,
                    "status_code": response.status_code,
                    "elapsed_ms": elapsed_ms,
                    "principal_id": principal.principal_id if principal else None,
                },
            )
        if request.method not in {"GET", "HEAD", "OPTIONS"} or path.startswith("/remote-workers"):
            audit_logger.log({
                "event": "api_request",
                "request_id": request.state.request_id,
                "method": request.method,
                "path": path,
                "status_code": response.status_code,
                "principal_id": principal.principal_id if principal else None,
                "roles": sorted(principal.roles) if principal else [],
                "remote_address": request.client.host if request.client else None,
            })
        return response

    def now_iso() -> str:
        return datetime.now(timezone.utc).isoformat()

    def request_actor(request: Request) -> str:
        principal = getattr(request.state, "principal", None)
        return str(principal.principal_id if principal else "anonymous")

    def reconcile_execution(run_id: str) -> dict[str, Any] | None:
        job = execution_queue.get_by_run_id(run_id)
        if job is None:
            return None
        root = Path(job.bundle_root)
        record = _json(root / "run_record.json") or {}
        validation = _json(root / "validation" / "validation_outcome.json") or {}
        terminal = str(record.get("status") or "").upper()
        sealed = (root / "SEALED.json").is_file()
        if terminal in TERMINAL_STATES and sealed and job.state not in TERMINAL_STATES:
            job = execution_queue.finish(
                job.job_id,
                state=terminal,
                return_code=record.get("return_code", 0 if terminal == "SUCCEEDED" else None),
                validation_result=validation.get("result") or record.get("validation_result"),
                error=None if terminal == "SUCCEEDED" else record.get("terminal_reason_code"),
            )
        task_center.mark_run_by_run_id(
            run_id,
            run_status=job.state,
            validation_result=job.validation_result,
        )
        return _public_queue_job(job.to_dict())

    def execution_snapshot(run_id: str) -> dict[str, Any]:
        queued = reconcile_execution(run_id)
        if queued is not None:
            return queued
        root = _safe_bundle(run_root, run_id)
        record = _json(root / "run_record.json") or {}
        prepared = _json(root / "runtime" / "prepared_run.json") or {}
        if record:
            state = str(record.get("status") or "UNKNOWN")
        elif prepared:
            state = "PREPARED"
        else:
            state = "NOT_FOUND"
        task_center.mark_run_by_run_id(
            run_id,
            run_status=state,
            validation_result=record.get("validation_result"),
        )
        return {
            "run_id": run_id,
            "state": state,
            "submitted_at": None,
            "started_at": record.get("started_at"),
            "finished_at": record.get("finished_at") or record.get("updated_at"),
            "validation_result": record.get("validation_result"),
            "error": None if state == "SUCCEEDED" else record.get("terminal_reason_code"),
            "persistent": bool(record or prepared),
            "queue_persistent": False,
        }

    def submit_execution(
        run_id: str,
        bundle_root: str,
        expected_plan_sha256: str,
        max_attempts: int,
        hard_timeout: bool,
        submission_metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        metadata = {"submitted_by": "api", "submitted_at": now_iso()}
        metadata.update(dict(submission_metadata or {}))
        job = execution_queue.enqueue(
            run_id=run_id,
            bundle_root=bundle_root,
            execution_plan_sha256=expected_plan_sha256,
            max_attempts=max_attempts,
            hard_timeout=hard_timeout,
            metadata=metadata,
        )
        return _public_queue_job(job.to_dict())

    def agent_launch_snapshot(experiment_id: str, operation_id: str | None = None) -> dict[str, Any]:
        record = experiment_store.get(experiment_id)
        if record is None:
            raise HTTPException(status_code=404, detail={"reason_code": "EXPERIMENT_NOT_FOUND"})
        members = reconcile_experiment(experiment_id)
        rows: list[dict[str, Any]] = []
        assigned = 0
        observed = 0
        terminal = 0
        for member in members:
            variant_index = int(member["variant_index"])
            deterministic_run_id = f"{experiment_id}_v{variant_index + 1:03d}"
            run_id = str(member.get("run_id") or deterministic_run_id)
            job = execution_queue.get_by_run_id(run_id)
            snapshot = execution_snapshot(run_id)
            is_assigned = bool(member.get("run_id"))
            is_observed = is_assigned or job is not None or str(snapshot.get("state")) != "NOT_FOUND"
            if is_assigned:
                assigned += 1
            if is_observed:
                observed += 1
            if str(snapshot.get("state")) in TERMINAL_STATES:
                terminal += 1
            rows.append({
                "variant_index": variant_index,
                "run_id": run_id,
                "assigned": is_assigned,
                "observed": is_observed,
                "member_state": member.get("state"),
                "execution_state": snapshot.get("state"),
                "validation_result": snapshot.get("validation_result"),
                "job_id": job.job_id if job is not None else None,
                "job_metadata": dict(job.metadata or {}) if job is not None else None,
            })
        return {
            "experiment_id": experiment_id,
            "operation_id": operation_id,
            "variant_count": len(rows),
            "assigned_count": assigned,
            "observed_count": observed,
            "terminal_count": terminal,
            "all_assigned": bool(rows) and assigned == len(rows),
            "all_observed": bool(rows) and observed == len(rows),
            "all_terminal": bool(rows) and terminal == len(rows),
            "members": rows,
        }

    def launch_agent_experiment(
        *,
        operation_id: str,
        experiment_id: str,
        max_attempts: int,
        hard_timeout: bool,
        max_run_count: int,
        max_execution_attempts: int,
    ) -> dict[str, Any]:
        record = experiment_store.get(experiment_id)
        if record is None:
            raise AgentToolError("EXPERIMENT_NOT_FOUND", "experiment not found")
        members = experiment_store.members(experiment_id)
        variant_count = len(members)
        attempt_capacity = variant_count * int(max_attempts)
        if variant_count > int(max_run_count):
            raise AgentToolError(
                "AGENT_RUN_BUDGET_EXCEEDED",
                f"experiment has {variant_count} variants; request budget allows {max_run_count} runs",
            )
        if variant_count > int(agent_max_launch_runs):
            raise AgentToolError(
                "AGENT_GLOBAL_RUN_BUDGET_EXCEEDED",
                f"experiment has {variant_count} variants; Agent global launch limit is {agent_max_launch_runs}",
            )
        if attempt_capacity > int(max_execution_attempts):
            raise AgentToolError(
                "AGENT_ATTEMPT_BUDGET_EXCEEDED",
                f"launch reserves {attempt_capacity} attempts; request budget allows {max_execution_attempts}",
            )
        if attempt_capacity > int(agent_max_execution_attempts):
            raise AgentToolError(
                "AGENT_GLOBAL_ATTEMPT_BUDGET_EXCEEDED",
                f"launch reserves {attempt_capacity} attempts; Agent global limit is {agent_max_execution_attempts}",
            )

        lease_owner = uuid4().hex
        request_payload = {
            "schema_version": "agent-experiment-launch.v1",
            "operation_kind": "launch_experiment",
            "experiment_id": experiment_id,
            "max_attempts": int(max_attempts),
            "hard_timeout": bool(hard_timeout),
            "max_run_count": int(max_run_count),
            "max_execution_attempts": int(max_execution_attempts),
            "reserved_run_capacity": variant_count,
            "reserved_attempt_capacity": attempt_capacity,
        }
        reservation, input_sha256 = agent_operation_store.reserve_payload(
            operation_id=operation_id,
            operation_kind="launch_experiment",
            request_payload=request_payload,
            lease_seconds=agent_operation_lease_s,
            lease_owner=lease_owner,
        )
        if reservation.state == "REPLAY":
            replay = dict(reservation.result or {})
            replay["replayed"] = True
            return replay
        if reservation.state == "FAILED":
            return {
                "ok": False,
                "operation_id": operation_id,
                "operation_state": "FAILED",
                "error": dict(reservation.error or {}),
                "replayed": True,
            }
        if reservation.state == "IN_PROGRESS":
            return {
                "ok": False,
                "operation_id": operation_id,
                "operation_state": "IN_PROGRESS",
                "replayed": True,
                "reconciliation": agent_launch_snapshot(experiment_id, operation_id),
            }
        if reservation.state == "RECONCILE":
            if not agent_operation_store.resume_reconciliation(
                operation_id,
                lease_owner=lease_owner,
                lease_seconds=agent_operation_lease_s,
            ):
                return {
                    "ok": False,
                    "operation_id": operation_id,
                    "operation_state": "IN_PROGRESS",
                    "replayed": True,
                    "reconciliation": agent_launch_snapshot(experiment_id, operation_id),
                }

        launched: list[dict[str, Any]] = []
        recovered: list[dict[str, Any]] = []
        try:
            for member in experiment_store.members(experiment_id):
                if not agent_operation_store.heartbeat(
                    operation_id,
                    lease_owner=lease_owner,
                    lease_seconds=agent_operation_lease_s,
                ):
                    raise AgentToolError(
                        "AGENT_OPERATION_LEASE_LOST",
                        "launch operation lease was lost before the next side effect",
                    )
                variant_index = int(member["variant_index"])
                run_id = f"{experiment_id}_v{variant_index + 1:03d}"
                if member.get("run_id"):
                    recovered.append({
                        "variant_index": variant_index,
                        "run_id": str(member["run_id"]),
                        "source": "experiment_member",
                    })
                    continue

                existing_job = execution_queue.get_by_run_id(run_id)
                if existing_job is not None:
                    state = _public_queue_job(existing_job.to_dict())
                    experiment_store.assign_run(
                        experiment_id,
                        variant_index,
                        run_id,
                        state=str(state.get("state") or "QUEUED"),
                    )
                    recovered.append({
                        "variant_index": variant_index,
                        "run_id": run_id,
                        "source": "execution_queue",
                        "execution_state": state,
                    })
                    continue

                spec = canonicalize_task_spec(member["task_spec"])
                root = _safe_bundle(run_root, run_id)
                if root.exists():
                    stored_spec = _json(root / "input" / "task_spec.json")
                    if not stored_spec or canonicalize_task_spec(stored_spec) != spec:
                        raise AgentToolError(
                            "AGENT_PREPARED_RUN_CONFLICT",
                            f"existing Run Bundle does not match experiment variant {variant_index}",
                        )
                    identity = prepared_bundle_identity(root)
                    expected_plan_sha256 = str(identity.get("execution_plan_sha256") or "")
                    if not expected_plan_sha256:
                        raise AgentToolError(
                            "AGENT_PREPARED_RUN_INVALID",
                            f"existing Run Bundle lacks execution plan identity for variant {variant_index}",
                        )
                    bundle_root = str(root)
                    source = "prepared_bundle"
                else:
                    prepared = prepare_run(spec, output_root=run_root, run_id=run_id)
                    expected_plan_sha256 = prepared.execution_plan_sha256
                    bundle_root = prepared.bundle_root
                    source = "new_prepare"

                state = submit_execution(
                    run_id,
                    bundle_root,
                    expected_plan_sha256,
                    int(max_attempts),
                    bool(hard_timeout),
                    submission_metadata={
                        "submitted_by": "agent",
                        "agent_operation_id": operation_id,
                        "experiment_id": experiment_id,
                        "variant_index": variant_index,
                        "reserved_run_capacity": variant_count,
                        "reserved_attempt_capacity": attempt_capacity,
                    },
                )
                experiment_store.assign_run(
                    experiment_id,
                    variant_index,
                    run_id,
                    state=str(state.get("state") or "QUEUED"),
                )
                launched.append({
                    "variant_index": variant_index,
                    "run_id": run_id,
                    "source": source,
                    "execution_state": state,
                })
                if not agent_operation_store.heartbeat(
                    operation_id,
                    lease_owner=lease_owner,
                    lease_seconds=agent_operation_lease_s,
                ):
                    raise AgentToolError(
                        "AGENT_OPERATION_LEASE_LOST",
                        "launch operation lease was lost after queue submission",
                    )

            reconciliation = agent_launch_snapshot(experiment_id, operation_id)
            result = {
                "ok": True,
                "schema_version": "agent-experiment-launch.v1",
                "operation_id": operation_id,
                "operation_state": "SUCCEEDED",
                "experiment_id": experiment_id,
                "input_sha256": input_sha256,
                "reserved_run_capacity": variant_count,
                "reserved_attempt_capacity": attempt_capacity,
                "launched_count": len(launched),
                "recovered_count": len(recovered),
                "launched": launched,
                "recovered": recovered,
                "reconciliation": reconciliation,
                "replayed": False,
            }
            if not agent_operation_store.complete(
                operation_id,
                result,
                lease_owner=lease_owner,
            ):
                raise AgentToolError(
                    "AGENT_OPERATION_LEASE_LOST",
                    "launch operation lost ownership before completion",
                )
            return result
        except Exception as exc:
            agent_operation_store.require_reconciliation(
                operation_id,
                {
                    "reason_code": getattr(exc, "reason_code", "AGENT_LAUNCH_RECONCILIATION_REQUIRED"),
                    "message": str(exc),
                    "experiment_id": experiment_id,
                },
                lease_owner=lease_owner,
            )
            raise

    def reconcile_experiment(experiment_id: str) -> list[dict[str, Any]]:
        members = experiment_store.members(experiment_id)
        for member in members:
            run_id = member.get("run_id")
            if not run_id:
                continue
            snapshot = execution_snapshot(str(run_id))
            state = str(snapshot.get("state") or member.get("state") or "UNKNOWN")
            root = _safe_bundle(run_root, str(run_id))
            assertion_payload = _json(root / "results" / "assertions.json") or {}
            experiment_store.update_member(
                experiment_id, int(member["variant_index"]), state=state,
                validation_result=snapshot.get("validation_result"),
                assertion_status=assertion_payload.get("status"),
            )
        return experiment_store.members(experiment_id)

    def comparison_payload(run_ids: list[str], requested_metrics: list[str] | None = None) -> dict[str, Any]:
        rows: list[dict[str, Any]] = []
        metric_names: set[str] = set(requested_metrics or [])
        for run_id in run_ids:
            root = _safe_bundle(run_root, run_id)
            metrics_payload = _json(root / "results" / "metrics.json") or {}
            metrics = metrics_payload.get("metrics") if isinstance(metrics_payload.get("metrics"), dict) else {}
            if not requested_metrics:
                metric_names.update(str(key) for key in metrics)
            record = _json(root / "run_record.json") or {}
            assertions = _json(root / "results" / "assertions.json") or {}
            rows.append({
                "run_id": run_id,
                "status": record.get("status"),
                "validation_result": record.get("validation_result"),
                "assertion_status": assertions.get("status"),
                "metrics": metrics,
            })
        if requested_metrics:
            selected = list(dict.fromkeys(str(name) for name in requested_metrics if str(name).strip()))[:64]
        else:
            selected = sorted(metric_names)[:64]
        table = [{
            "run_id": row["run_id"], "status": row["status"],
            "validation_result": row["validation_result"], "assertion_status": row["assertion_status"],
            "values": {name: row["metrics"].get(name) for name in selected},
        } for row in rows]
        from .experiments.statistics import summarize_result_metrics
        return {
            "schema_version": "scenario.run-comparison.v2",
            "run_count": len(rows),
            "metrics": selected,
            "rows": table,
            "statistics": summarize_result_metrics(rows, selected),
        }

    @app.get("/")
    @app.get("/workspace")
    def workspace():
        index = web_root / "index.html"
        if not index.is_file():
            raise HTTPException(status_code=503, detail={"reason_code": "WORKBENCH_ASSET_MISSING"})
        return FileResponse(index, media_type="text/html", headers={"Cache-Control": "no-store"})

    @app.get("/health")
    def health() -> dict[str, Any]:
        return {
            "ok": True,
            "api_version": API_VERSION,
            "workbench_version": WEB_WORKBENCH_VERSION,
            "workbench_available": (web_root / "index.html").is_file(),
            "runs_root": str(run_root),
            "diagnostic_cases_root": str(diagnostic_root),
            "queue": execution_queue.health(),
            "embedded_worker": bool(queue_worker),
            "features": {"interactive": interactive_manager is not None},
            "auth": {"mode": auth_manager.mode, "enabled": auth_manager.enabled},
            "remote_worker_protocol": REMOTE_WORKER_PROTOCOL_VERSION,
            "experiments": experiment_store.health(),
            "observability": {"schema_version": "release.observability-health.v1", "log_available": workbench_log.path.exists()},
        }

    @app.get("/workbench/single-run/readiness")
    def single_run_readiness() -> dict[str, Any]:
        """Read-only installation hint; NEVER represent successful TaskSpec execution."""
        from .simulation_fidelity import inspect_basilisk_runtime

        native = inspect_basilisk_runtime()
        return {
            "schema_version": "sat-sim.single-run-workbench-readiness.v1",
            "ok": True,
            "simulation_mode": "finite_single_run",
            "execution_protocol": "taskspec_prepare_then_persistent_async_run",
            "native_basilisk": {
                "ready": native.ready,
                "version": native.version,
                "reason": native.reason,
                "preflight_only": True,
            },
            "endpoints": {
                "validate": "/tasks/parse",
                "submit": "/runs",
                "track": "/runs/{run_id}/execution",
                "result": "/runs/{run_id}",
            },
            "native_execution_result_proven": False,
            "automatic_cross_process_resume_supported": False,
            "automatic_tc_replay_allowed": False,
        }

    @app.get("/auth/status")
    def auth_status(request: Request) -> dict[str, Any]:
        principal = getattr(request.state, "principal", None)
        return {
            "ok": True,
            "auth": {
                "schema_version": "auth-status.v1",
                "mode": auth_manager.mode,
                "enabled": auth_manager.enabled,
                "authenticated": bool(principal and principal.authenticated),
                "principal": principal.to_public_dict() if principal else None,
                "secret_values_exposed": False,
            },
        }

    @app.get("/auth/config")
    def auth_config_payload() -> dict[str, Any]:
        return {"ok": True, "auth": auth_manager.catalog()}

    @app.get("/health/details")
    def health_details() -> dict[str, Any]:
        doctor = run_environment_doctor(
            runs_root=run_root,
            artifacts_root=artifact_root,
            strict_assets=False,
            require_api=True,
            smoke=True,
        )
        return {"ok": doctor.ok, "doctor": doctor.model_dump(mode="json")}

    @app.get("/release")
    def release() -> dict[str, Any]:
        return {"ok": True, "release": release_manifest()}

    @app.get("/capabilities")
    def capabilities() -> dict[str, Any]:
        return {"ok": True, "capabilities": capability_summary_payload()}

    @app.get("/workbench/scene/catalog")
    def workbench_scene_catalog_endpoint() -> dict[str, Any]:
        """Return a read-only spacecraft object tree and reviewed component quantities."""
        from .workbench_catalog import workbench_presentation_catalog
        from .workbench_scene_catalog import build_scene_catalog
        from .workbench_object_tree import build_object_tree
        from .workbench_quantity_names import DICTIONARY_VERSION

        if interactive_manager is None:
            policy = {"enabled": False, "creation": []}
        else:
            from .interactive.runtime_factory import runtime_capability_catalog
            policy = runtime_capability_catalog()
            policy["enabled"] = True
        scene = build_scene_catalog(workbench_presentation_catalog(), policy)
        schemas: dict[str, Any] = {}
        for item in scene["objects"]:
            capability_id = item.get("execution_capability_id")
            if capability_id:
                schemas[capability_id] = capability_form_schema(capability_id)
        tree = build_object_tree(scene, schemas)
        return {
            "ok": True,
            "catalog": scene,
            "tree": tree,
            "quantity_dictionary_version": DICTIONARY_VERSION,
        }

    @app.get("/workbench/engineering-mapping")
    def workbench_engineering_mapping_endpoint() -> dict[str, Any]:
        """Return validated mapping status without loading or rendering CAD geometry."""
        configured = os.environ.get("SAT_SIM_ENGINEERING_MAPPING_BUNDLE")
        expected_sha256 = os.environ.get("SAT_SIM_ENGINEERING_MAPPING_BUNDLE_SHA256")
        if not configured or not expected_sha256:
            return {
                "ok": True, "configured": False, "status": "not_configured",
                "message_zh": "尚未部署带 SHA-256 校验的工程映射清单；当前不显示参考 CAD 或实装几何。",
                "summary": None, "mappings": [],
            }
        path = Path(configured).expanduser()
        if not path.is_file():
            return {
                "ok": False, "configured": True, "status": "invalid",
                "message_zh": "工程映射清单不可读取，请检查部署配置。",
                "summary": None, "mappings": [],
            }
        try:
            from .engineering_asset_mapping import validate_mapping_bundle
            actual_sha256 = hashlib.sha256(path.read_bytes()).hexdigest()
            if actual_sha256 != expected_sha256.strip().lower():
                raise ValueError("P9M4_MAPPING_BUNDLE_DIGEST_MISMATCH")
            bundle = json.loads(path.read_text(encoding="utf-8"))
            if bundle.get("intake", {}).get("scope") != "reference_registration_only_not_as_built_approval":
                raise ValueError("P9M4_REFERENCE_REGISTRY_SCOPE_REQUIRED")
            validation = validate_mapping_bundle(bundle)
            summary = bundle.get("summary", {})
            if (
                validation["as_built_verified_count"] != 0
                or summary.get("as_built_verified_count") != 0
                or summary.get("telemetry_binding_count") != 0
                or summary.get("node_renderable_count") != 0
            ):
                raise ValueError("P9M4_REFERENCE_REGISTRY_PROMOTION_FORBIDDEN")
            # Only publish a deliberately small, candidate-only projection.
            # The browser must independently hash the user-selected GLB before
            # it may use these node indices to focus the existing reference viewer.
            has_reference_rows = any(row["mapping_kind"] == "reference_cad" for row in validation["mappings"])
            glb_sha256 = bundle.get("intake", {}).get("glb_sha256")
            inventory = bundle.get("glb_node_inventory", {})
            node_count = inventory.get("node_count") if isinstance(inventory, dict) else None
            mesh_count = inventory.get("mesh_count") if isinstance(inventory, dict) else None
            if has_reference_rows and (
                not isinstance(glb_sha256, str) or len(glb_sha256) != 64
                or any(ch not in "0123456789abcdef" for ch in glb_sha256.lower())
                or type(node_count) is not int or node_count < 1
                or type(mesh_count) is not int or mesh_count < 1
            ):
                raise ValueError("P9M4_REFERENCE_GLB_PROVENANCE_REQUIRED")
            mappings = []
            for index, row in enumerate(validation["mappings"]):
                source_row = bundle["mappings"][index]
                projected = {
                    "object_id": row["object_id"],
                    "name_zh": source_row.get("name_zh") if isinstance(source_row.get("name_zh"), str) else row["object_id"],
                    "mapping_kind": row["mapping_kind"],
                    "as_built_eligible": row["as_built_eligible"],
                    "render_views": row["render_views"],
                }
                if row["mapping_kind"] == "reference_cad":
                    source_asset = source_row.get("geometry_asset")
                    source_render = source_row.get("render")
                    if (
                        not isinstance(source_asset, dict)
                        or source_asset.get("glb_node_binding") is not None
                        or not isinstance(source_render, dict)
                        or source_render.get("renderable") is not False
                        or source_render.get("as_built_eligible") is not False
                        or source_row.get("spatial_anchor") is not None
                        or source_row.get("telemetry_binding") is not None
                    ):
                        raise ValueError("P9M4_REFERENCE_PROMOTION_FORBIDDEN")
                    candidate = source_asset.get("glb_node_binding_candidate")
                    if not isinstance(candidate, dict):
                        raise ValueError("P9M4_REFERENCE_CANDIDATE_REQUIRED")
                    status = candidate.get("status")
                    if status not in (
                        "unique_exact_name_parent_match_candidate",
                        "unique_exact_name_parent_match_group_candidate",
                    ):
                        raise ValueError("P9M4_REFERENCE_CANDIDATE_STATUS_INVALID")
                    node_index = candidate.get("candidate_glb_node_index")
                    descendants = candidate.get("candidate_descendant_mesh_nodes")
                    node_name = candidate.get("candidate_glb_node_name")
                    node_mesh_index = candidate.get("candidate_glb_mesh_index")
                    geometry_node_count = candidate.get("candidate_geometry_node_count")
                    if (
                        type(node_index) is not int or not 0 <= node_index < node_count
                        or not isinstance(node_name, str) or not node_name
                        or (node_mesh_index is not None and (type(node_mesh_index) is not int or not 0 <= node_mesh_index < mesh_count))
                        or type(geometry_node_count) is not int or geometry_node_count < 1
                        or candidate.get("selector_promoted") is not False
                        or candidate.get("requires_visual_review") is not True
                        or not isinstance(descendants, list)
                    ):
                        raise ValueError("P9M4_REFERENCE_CANDIDATE_BOUNDARY_INVALID")
                    safe_descendants = []
                    descendant_indices = set()
                    for child in descendants:
                        if not isinstance(child, dict):
                            raise ValueError("P9M4_REFERENCE_DESCENDANT_INVALID")
                        child_index, mesh_index, child_name = child.get("node_index"), child.get("mesh_index"), child.get("name")
                        if (
                            type(child_index) is not int or not 0 <= child_index < node_count
                            or type(mesh_index) is not int or not 0 <= mesh_index < mesh_count
                            or not isinstance(child_name, str) or not child_name
                        ):
                            raise ValueError("P9M4_REFERENCE_DESCENDANT_INVALID")
                        if child_index == node_index or child_index in descendant_indices:
                            raise ValueError("P9M4_REFERENCE_DESCENDANT_DUPLICATE")
                        descendant_indices.add(child_index)
                        safe_descendants.append({
                            "node_index": child_index,
                            "name": child_name,
                            "mesh_index": mesh_index,
                        })
                    if geometry_node_count != len(safe_descendants) + (1 if node_mesh_index is not None else 0):
                        raise ValueError("P9M4_REFERENCE_GEOMETRY_COUNT_INVALID")
                    projected["review_candidate"] = {
                        "status": status,
                        "node_index": node_index,
                        "node_name": node_name,
                        "mesh_index": node_mesh_index,
                        "geometry_node_count": geometry_node_count,
                        "descendant_mesh_nodes": safe_descendants,
                        "selector_promoted": False,
                        "requires_visual_review": True,
                    }
                mappings.append(projected)
            return {
                "ok": True, "configured": True, "status": "validated",
                "message_zh": "映射清单已校验；参考 CAD、仿真构型与实装视图严格隔离。",
                "summary": {
                    "mapping_count": validation["mapping_count"],
                    "counts_by_kind": validation["counts_by_kind"],
                    "as_built_verified_count": validation["as_built_verified_count"],
                    "render_eligible_as_built_count": validation["render_eligible_as_built_count"],
                    "visual_review_candidate_count": sum(1 for row in mappings if row.get("review_candidate")),
                },
                "intake": {"glb_sha256": glb_sha256.lower() if isinstance(glb_sha256, str) else None},
                "glb_node_inventory": {"node_count": node_count, "mesh_count": mesh_count} if type(node_count) is int and type(mesh_count) is int else None,
                "mappings": mappings,
            }
        except Exception:
            return {
                "ok": False, "configured": True, "status": "invalid",
                "message_zh": "工程映射清单未通过完整性校验，已阻止加载。",
                "summary": None, "mappings": [],
            }

    @app.get("/visual-composer/assemblies")
    def visual_assembly_catalog() -> dict[str, Any]:
        return {"ok": True, "assemblies": assembly_catalog()}

    @app.get("/visual-composer/assemblies/{capability_id}")
    def visual_assembly_contract(capability_id: str) -> dict[str, Any]:
        try:
            return {"ok": True, "assembly": assembly_contract(capability_id)}
        except Exception as exc:
            raise HTTPException(
                status_code=404,
                detail={"reason_code": "ASSEMBLY_CONTRACT_NOT_FOUND", "message": str(exc)},
            ) from exc

    @app.get("/visual-composer/simulation-ports/{capability_id}")
    def visual_simulation_port_contract(capability_id: str) -> dict[str, Any]:
        """Return the normalized V5 simulation-port contract for one assembly."""
        try:
            payload = assembly_contract(capability_id)
            return {
                "ok": bool(payload.get("port_contract_valid")),
                "parent_capability_id": capability_id,
                "simulation_ports": payload.get("simulation_ports") or {},
            }
        except Exception as exc:
            raise HTTPException(
                status_code=404,
                detail={"reason_code": "SIMULATION_PORT_CONTRACT_NOT_FOUND", "message": str(exc)},
            ) from exc

    @app.get("/visual-composer/module-replacements/{capability_id}")
    def visual_module_replacement_contract(capability_id: str) -> dict[str, Any]:
        """Return V7 constrained module slots and compatibility results."""
        try:
            payload = assembly_contract(capability_id)
            return {
                "ok": bool(payload.get("module_contract_valid")),
                "parent_capability_id": capability_id,
                "module_replacements": payload.get("module_replacements") or {},
            }
        except Exception as exc:
            raise HTTPException(
                status_code=404,
                detail={"reason_code": "MODULE_REPLACEMENT_CONTRACT_NOT_FOUND", "message": str(exc)},
            ) from exc

    @app.get("/visual-composer/module-library")
    def visual_module_library() -> dict[str, Any]:
        """Return the V7 interface-centric module library.

        Library membership is informational; a parent assembly slot remains the
        authority for insertion/replacement compatibility.
        """
        payload = module_library_catalog()
        return {"ok": True, "module_library": payload}

    @app.post("/visual-composer/diagnose")
    def visual_composer_diagnose(body: VisualDiagnoseBody) -> dict[str, Any]:
        if body.visual_graph is not None and body.assembly_graph is not None:
            raise HTTPException(
                status_code=422,
                detail={
                    "reason_code": "VISUAL_DIAGNOSE_MULTIPLE_GRAPH_SOURCES",
                    "message": "Provide either visual_graph or assembly_graph, not both.",
                },
            )
        return {
            "ok": True,
            "diagnostics": diagnose_visual_failure(
                error_text=body.error_text,
                reason_code=body.reason_code,
                task_spec=body.task_spec,
                visual_graph=body.visual_graph,
                assembly_graph=body.assembly_graph,
            ),
        }

    @app.post("/visual-composer/run-overlay")
    def visual_composer_run_overlay(body: VisualRunOverlayBody) -> dict[str, Any]:
        if body.visual_graph is not None and body.assembly_graph is not None:
            raise HTTPException(
                status_code=422,
                detail={
                    "reason_code": "VISUAL_RUN_OVERLAY_MULTIPLE_GRAPH_SOURCES",
                    "message": "Provide either visual_graph or assembly_graph, not both.",
                },
            )
        if body.visual_graph is None and body.assembly_graph is None:
            raise HTTPException(
                status_code=422,
                detail={
                    "reason_code": "VISUAL_RUN_OVERLAY_GRAPH_REQUIRED",
                    "message": "A visual_graph or assembly_graph snapshot is required for result projection.",
                },
            )
        try:
            root = _safe_bundle(run_root, body.run_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if not root.exists():
            raise HTTPException(status_code=404, detail="run not found")
        telemetry = _read_telemetry(root, offset=0, limit=body.telemetry_limit)
        overlay = build_visual_run_overlay(
            run_id=body.run_id,
            run_record=_json(root / "run_record.json") or {},
            validation_outcome=_json(root / "validation" / "validation_outcome.json") or {},
            metrics_payload=_json(root / "results" / "metrics.json") or {},
            telemetry_rows=telemetry.get("rows") or [],
            visual_graph=body.visual_graph,
            assembly_graph=body.assembly_graph,
        )
        overlay["telemetry_total_rows"] = telemetry.get("total", overlay.get("telemetry_row_count", 0))
        overlay["telemetry_truncated"] = bool(telemetry.get("truncated", False))
        return {"ok": True, "overlay": overlay}

    @app.post("/visual-composer/export-observer-data")
    def visual_composer_export_observer_data(body: VisualObserverExportBody):
        """Stream selected To Workspace telemetry from a sealed Run Bundle.

        The observer stays non-physical: this endpoint only filters already-recorded
        telemetry using registered simulation-port ownership.  It never changes
        TaskSpec, recorder configuration, solver state, or generated Python.
        """

        try:
            root = _safe_bundle(run_root, body.run_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        source = root / "results" / "telemetry.jsonl"
        if not root.exists():
            raise HTTPException(status_code=404, detail="run not found")
        if not source.exists():
            raise HTTPException(status_code=404, detail="telemetry not found")

        available_fields: set[str] = set()
        with source.open("r", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(row, dict):
                    available_fields.update(str(key) for key in row)

        resolved = resolve_observer_signal_fields(
            assembly_graph=body.assembly_graph,
            observer_id=body.observer_id,
            available_fields=sorted(available_fields),
        )
        if not resolved.get("ok"):
            raise HTTPException(
                status_code=422,
                detail={
                    "reason_code": resolved.get("reason_code") or "OBSERVER_FIELDS_UNRESOLVED",
                    "message": "Observer telemetry fields could not be resolved from the registered source port.",
                    "observer": resolved,
                },
            )
        if resolved.get("observer_kind") != "workspace":
            raise HTTPException(
                status_code=422,
                detail={
                    "reason_code": "OBSERVER_EXPORT_REQUIRES_WORKSPACE_SINK",
                    "message": "Only a To Workspace observer may export telemetry data.",
                },
            )

        time_candidates = ["time_s", "sim_time_s", "t_s", "time", "timestamp_s"]
        time_field = next((field for field in time_candidates if field in available_fields), None)
        fields = ([time_field] if time_field else []) + [str(field) for field in resolved.get("fields") or []]
        safe_name = "".join(ch if (ch.isalnum() or ch in "-_.") else "_" for ch in str(resolved.get("name") or "workspace")).strip("._") or "workspace"
        filename = f"{safe_name}_{body.run_id}.{body.format}"

        def iter_rows():
            with source.open("r", encoding="utf-8") as handle:
                for line in handle:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        row = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(row, dict):
                        yield {field: row.get(field) for field in fields}

        if body.format == "json":
            def json_stream():
                prefix = {
                    "schema_version": "sat-sim.observer-export.v1",
                    "run_id": body.run_id,
                    "observer_id": body.observer_id,
                    "observer_kind": "workspace",
                    "fields": fields,
                    "runtime_effect": "none",
                }
                head = json.dumps(prefix, ensure_ascii=False)[:-1]
                yield head + ',"rows":['
                first = True
                for row in iter_rows():
                    if not first:
                        yield ","
                    first = False
                    yield json.dumps(row, ensure_ascii=False, separators=(",", ":"))
                yield "]}\n"
            response = StreamingResponse(json_stream(), media_type="application/json; charset=utf-8")
        else:
            def csv_stream():
                buffer = io.StringIO()
                writer = csv.writer(buffer, lineterminator="\n")
                writer.writerow(fields)
                yield buffer.getvalue()
                for row in iter_rows():
                    buffer.seek(0); buffer.truncate(0)
                    writer.writerow([row.get(field) for field in fields])
                    yield buffer.getvalue()
            response = StreamingResponse(csv_stream(), media_type="text/csv; charset=utf-8")
        response.headers["Content-Disposition"] = f'attachment; filename="{filename}"'
        response.headers["X-Sat-Sim-Observer-Runtime-Effect"] = "none"
        return response

    @app.post("/visual-composer/tuning-options")
    def visual_composer_tuning_options(body: VisualTuningOptionsBody) -> dict[str, Any]:
        try:
            return {"ok": True, "tuning": tuning_options(body.task_spec)}
        except Exception as exc:
            raise HTTPException(
                status_code=422,
                detail={"reason_code": "VISUAL_TUNING_OPTIONS_FAILED", "message": str(exc)},
            ) from exc

    @app.post("/visual-composer/tuning-plan")
    def visual_composer_tuning_plan(body: VisualTuningPlanBody) -> dict[str, Any]:
        try:
            return {
                "ok": True,
                "plan": build_tuning_plan(
                    body.task_spec,
                    body.parameters,
                    objective_metric=body.objective_metric,
                    direction=body.direction,
                ),
            }
        except Exception as exc:
            raise HTTPException(
                status_code=422,
                detail={"reason_code": "VISUAL_TUNING_PLAN_INVALID", "message": str(exc)},
            ) from exc

    @app.post("/visual-composer/tuning-rank")
    def visual_composer_tuning_rank(body: VisualTuningRankBody) -> dict[str, Any]:
        record = experiment_store.get(body.experiment_id)
        if record is None:
            raise HTTPException(status_code=404, detail={"reason_code": "VISUAL_TUNING_EXPERIMENT_NOT_FOUND"})
        try:
            option_payload = tuning_options(record.base_task_spec)
            allowed_metrics = {str(item.get("metric") or "") for item in option_payload.get("objectives", [])}
            if body.objective_metric not in allowed_metrics:
                raise ValueError(f"unsupported tuning objective: {body.objective_metric}")
            members = reconcile_experiment(body.experiment_id)
            rows: list[dict[str, Any]] = []
            pending_count = 0
            failed_count = 0
            for member in members:
                run_id = member.get("run_id")
                state = str(member.get("state") or "UNKNOWN")
                if state not in TERMINAL_STATES:
                    pending_count += 1
                    continue
                if state != "SUCCEEDED" or not run_id:
                    failed_count += 1
                    continue
                root = _safe_bundle(run_root, str(run_id))
                metrics_payload = _json(root / "results" / "metrics.json") or {}
                metrics = metrics_payload.get("metrics") if isinstance(metrics_payload.get("metrics"), dict) else {}
                rows.append({
                    "variant_index": int(member.get("variant_index") or 0),
                    "run_id": str(run_id),
                    "state": state,
                    "validation_result": member.get("validation_result"),
                    "parameters": dict(member.get("parameters") or {}),
                    "objective_value": metrics.get(body.objective_metric),
                })
            ranked = rank_tuning_rows(rows, objective_metric=body.objective_metric, direction=body.direction)
            return {
                "ok": True,
                "schema_version": "sat-sim.visual-tuning.v1",
                "experiment_id": body.experiment_id,
                "objective_metric": body.objective_metric,
                "direction": body.direction,
                "variant_count": len(members),
                "ranked_count": len(ranked),
                "pending_count": pending_count,
                "failed_count": failed_count,
                "complete": pending_count == 0,
                "best": ranked[0] if ranked else None,
                "ranked": ranked,
            }
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(
                status_code=422,
                detail={"reason_code": "VISUAL_TUNING_RANK_FAILED", "message": str(exc)},
            ) from exc

    @app.get("/capabilities/product-closure")
    def capability_product_closure() -> dict[str, Any]:
        return {"ok": True, "product_closure": product_capability_closure()}

    @app.get("/capabilities/governance")
    def capability_governance() -> dict[str, Any]:
        matrix = capability_governance_matrix()
        issues = validate_capability_governance()
        return {
            "ok": not any(item.get("severity") == "error" for item in issues),
            "governance": matrix,
            "validation_issues": issues,
        }

    def _provider_config_payload() -> dict[str, Any]:
        if not provider_config_path.exists():
            return {"schema_version": "taskcenter.local-model-services.v2", "providers": [], "active_provider_id": "local-template"}
        try:
            payload = json.loads(provider_config_path.read_text(encoding="utf-8"))
        except Exception:
            return {"schema_version": "taskcenter.local-model-services.v2", "providers": [], "active_provider_id": "local-template"}
        if not isinstance(payload, dict) or not isinstance(payload.get("providers"), list):
            return {"schema_version": "taskcenter.local-model-services.v2", "providers": [], "active_provider_id": "local-template"}
        payload.setdefault("schema_version", "taskcenter.local-model-services.v2")
        payload.setdefault("active_provider_id", "local-template")
        return payload

    def _write_provider_config_payload(payload: Mapping[str, Any]) -> None:
        provider_config_path.parent.mkdir(parents=True, exist_ok=True)
        provider_config_path.write_text(
            json.dumps(dict(payload), ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )

    def _provider_catalog_payload(*, live_probe: bool = False) -> dict[str, Any]:
        catalog = provider_registry().catalog(live_probe=live_probe)
        config = _provider_config_payload()
        configured = {str(item.get("provider_id")): item for item in config.get("providers", []) if isinstance(item, dict) and item.get("provider_id")}
        active_provider_id = str(config.get("active_provider_id") or "local-template")
        for item in catalog.get("providers", []):
            provider_id = str(item.get("provider_id") or "")
            stored = configured.get(provider_id)
            item["saved"] = stored is not None or provider_id == "local-template"
            item["active"] = provider_id == active_provider_id
            item["last_probe"] = copy.deepcopy(stored.get("last_probe")) if isinstance(stored, dict) else None
            readiness = item.get("readiness") if isinstance(item.get("readiness"), dict) else {}
            last_probe = item.get("last_probe") if isinstance(item.get("last_probe"), dict) else None
            if last_probe is not None:
                state = "FULL_TEST_PASSED" if last_probe.get("ok") else "FULL_TEST_FAILED"
            elif readiness.get("live_probe") and readiness.get("ready"):
                state = "ENDPOINT_REACHABLE"
            elif readiness.get("configured"):
                state = "CONFIGURED_NOT_TESTED"
            else:
                state = "NOT_CONFIGURED"
            if provider_id == "local-template":
                state = "FULL_TEST_PASSED"
            item["availability_state"] = state
        catalog["active_provider_id"] = active_provider_id
        catalog["saved_provider_ids"] = sorted(configured)
        return catalog

    @app.get("/models/providers")
    def model_providers(live_probe: bool = Query(default=False)) -> dict[str, Any]:
        return {"ok": True, "catalog": _provider_catalog_payload(live_probe=live_probe)}

    @app.get("/models/local-services")
    def local_model_services(live_probe: bool = Query(default=False)) -> dict[str, Any]:
        catalog = _provider_catalog_payload(live_probe=live_probe)
        saved_ids = set(catalog.get("saved_provider_ids", [])) | {"local-template"}
        local = [
            item for item in catalog.get("providers", [])
            if item.get("location") in {"local", "deterministic"} and item.get("provider_id") in saved_ids
        ]
        return {
            "ok": True, "config_path": str(provider_config_path), "providers": local,
            "active_provider_id": catalog.get("active_provider_id"),
            "supported_service_types": ["ollama", "lmstudio", "vllm", "modelscope", "openai_compatible"],
            "secret_values_exposed": False,
        }

    @app.post("/models/local-services/discover")
    def discover_local_model_service(body: LocalModelDiscoveryBody) -> dict[str, Any]:
        defaults = {
            "modelscope": ("local-modelscope", "ModelScope 微调模型", "openai_compatible", "http://127.0.0.1:8031/v1"),
            "ollama": ("local-ollama", "本地 Ollama", "openai_compatible", "http://127.0.0.1:11434/v1"),
            "lmstudio": ("local-lmstudio", "本地 LM Studio", "openai_compatible", "http://127.0.0.1:1234/v1"),
            "vllm": ("local-vllm", "本地 vLLM / Qwen", "vllm", "http://127.0.0.1:8001/v1"),
            "openai_compatible": ("local-openai-compatible", "本地 OpenAI 兼容服务", "openai_compatible", "http://127.0.0.1:8000/v1"),
        }
        default_id, label, backend, default_url = defaults[body.service_type]
        provider_id = (body.provider_id or default_id).strip()
        if not provider_id.startswith("local-"):
            raise HTTPException(status_code=422, detail={"reason_code": "LOCAL_PROVIDER_ID_REQUIRED"})
        env_name = "SAT_SIM_RUNTIME_DISCOVERY_API_KEY"
        if body.api_key:
            os.environ[env_name] = body.api_key
        profile = ModelProviderProfile(
            provider_id=provider_id, label=label, backend=backend, location="local", tier="L2",
            model=None, base_url=(body.base_url or default_url).rstrip("/"), api_key_env=env_name,
            priority=1, description="临时本地模型发现配置。",
        )
        discovery = ModelProviderRegistry(profiles=[profile]).discover_models(provider_id, timeout_s=body.timeout_s)
        return {"ok": bool(discovery.get("ok")), "discovery": discovery, "api_key_persisted": False}

    @app.post("/models/local-services")
    def configure_local_model_service(body: LocalModelServiceBody) -> dict[str, Any]:
        defaults = {
            "modelscope": ("local-modelscope", "ModelScope 微调模型", "openai_compatible", "http://127.0.0.1:8031/v1"),
            "ollama": ("local-ollama", "本地 Ollama", "openai_compatible", "http://127.0.0.1:11434/v1"),
            "lmstudio": ("local-lmstudio", "本地 LM Studio", "openai_compatible", "http://127.0.0.1:1234/v1"),
            "vllm": ("local-vllm", "本地 vLLM / Qwen", "vllm", "http://127.0.0.1:8001/v1"),
            "openai_compatible": ("local-openai-compatible", "本地 OpenAI 兼容服务", "openai_compatible", "http://127.0.0.1:8000/v1"),
        }
        default_id, default_label, backend, default_url = defaults[body.service_type]
        provider_id = (body.provider_id or default_id).strip()
        if not provider_id.startswith("local-"):
            raise HTTPException(status_code=422, detail={"reason_code": "LOCAL_PROVIDER_ID_REQUIRED"})
        env_name = "SAT_SIM_RUNTIME_" + "".join(ch if ch.isalnum() else "_" for ch in provider_id.upper()) + "_API_KEY"
        if body.api_key:
            os.environ[env_name] = body.api_key
        config_payload = _provider_config_payload()
        rows = config_payload.get("providers", [])
        rows = [item for item in rows if isinstance(item, dict) and item.get("provider_id") != provider_id]
        structured_local = body.service_type in {"lmstudio", "modelscope"}
        default_timeout = 300.0 if structured_local else 180.0
        default_max_tokens = {"lmstudio": 2048, "modelscope": 4096}.get(body.service_type, 4000)
        default_structured_output = "json_schema" if structured_local else "json_object"
        rows.append({
            "provider_id": provider_id,
            "label": body.label or default_label,
            "backend": backend,
            "location": "local",
            "tier": "L2",
            "model": body.model,
            "base_url": (body.base_url or default_url).rstrip("/"),
            "api_key_env": env_name,
            "structured_output": body.structured_output or default_structured_output,
            "timeout_s": float(body.timeout_s or default_timeout),
            "max_output_tokens": int(body.max_output_tokens or default_max_tokens),
            "priority": 22,
            "enabled": body.enabled,
            "description": f"由 Web 工作台配置的 {body.service_type} 本地模型服务。",
            "capabilities": ["taskspec_generation"],
        })
        config_payload["schema_version"] = "taskcenter.local-model-services.v2"
        config_payload["providers"] = rows
        _write_provider_config_payload(config_payload)
        readiness = provider_registry().readiness(provider_id, live_probe=False)
        return {
            "ok": True,
            "provider_id": provider_id,
            "readiness": readiness.to_dict(),
            "api_key_persisted": False,
            "config_path": str(provider_config_path),
        }

    @app.delete("/models/local-services/{provider_id}")
    def delete_local_model_service(provider_id: str) -> dict[str, Any]:
        payload = _provider_config_payload()
        before = len(payload.get("providers", []))
        payload["providers"] = [item for item in payload.get("providers", []) if isinstance(item, dict) and item.get("provider_id") != provider_id]
        if payload.get("active_provider_id") == provider_id:
            payload["active_provider_id"] = "local-template"
        _write_provider_config_payload(payload)
        return {"ok": True, "deleted": len(payload["providers"]) < before, "provider_id": provider_id, "active_provider_id": payload.get("active_provider_id")}

    @app.post("/models/providers/{provider_id}/activate")
    def activate_model_provider(provider_id: str) -> dict[str, Any]:
        try:
            profile = provider_registry().get(provider_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail={"reason_code": "MODEL_PROVIDER_NOT_FOUND", "message": str(exc)}) from exc
        readiness = provider_registry().readiness(provider_id, live_probe=False)
        if not readiness.configured:
            raise HTTPException(status_code=422, detail={"reason_code": "MODEL_PROVIDER_NOT_CONFIGURED", "message": readiness.reason})
        payload = _provider_config_payload()
        payload["active_provider_id"] = provider_id
        _write_provider_config_payload(payload)
        return {"ok": True, "provider_id": provider_id, "active_provider_id": provider_id, "profile": profile.to_dict()}

    @app.get("/models/providers/{provider_id}/readiness")
    def model_provider_readiness(provider_id: str, live_probe: bool = Query(default=False)) -> dict[str, Any]:
        try:
            readiness = provider_registry().readiness(provider_id, live_probe=live_probe)
            return {"ok": readiness.ready, "readiness": readiness.to_dict()}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail={"reason_code": "MODEL_PROVIDER_NOT_FOUND", "message": str(exc)}) from exc

    @app.get("/models/providers/{provider_id}/models")
    def model_provider_models(
        provider_id: str,
        timeout_s: float = Query(default=5.0, gt=0.0, le=30.0),
    ) -> dict[str, Any]:
        try:
            discovery = provider_registry().discover_models(provider_id, timeout_s=timeout_s)
            return {"ok": bool(discovery.get("ok")), "discovery": discovery}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail={"reason_code": "MODEL_PROVIDER_NOT_FOUND", "message": str(exc)}) from exc

    @app.post("/models/providers/{provider_id}/probe")
    def model_provider_probe(provider_id: str, body: ProviderProbeBody) -> dict[str, Any]:
        try:
            registry = provider_registry()
            profile = registry.get(provider_id)
            readiness = registry.readiness(provider_id, live_probe=True, timeout_s=min(body.timeout_s, 10.0))
            discovery = registry.discover_models(provider_id, timeout_s=min(body.timeout_s, 10.0))
            inference = registry.probe_generation(provider_id, timeout_s=body.timeout_s)
            taskspec_probe: dict[str, Any] | None = None
            if body.include_taskspec_probe and inference.get("ok") and profile.location != "remote":
                probe_id = uuid4().hex
                result = run_unified_agent(UnifiedAgentRequest(
                    input_kind="natural_language",
                    request_text="创建一个反作用轮正常仿真，运行10秒，输出轮速。",
                    output_dir=artifact_root / "model_diagnostics" / probe_id,
                    backend="auto",
                    provider_id=provider_id,
                    provider_config_path=provider_config_path if provider_config_path.exists() else None,
                    routing_mode="local",
                    compile_if_valid=True,
                    model_timeout_s=max(float(body.timeout_s), float(profile.timeout_s)),
                    model_max_output_tokens=profile.max_output_tokens,
                    model_structured_output=profile.structured_output,
                ))
                facade_payload = result.facade_result.to_dict() if result.facade_result is not None else {}
                backend_identity = facade_payload.get("backend_identity") if isinstance(facade_payload.get("backend_identity"), dict) else {}
                invocation_verified = bool(backend_identity.get("actual_model_execution_verified"))
                taskspec_probe = {
                    "ok": bool(result.ok and result.route.provider_id == provider_id and invocation_verified),
                    "selected_provider_id": result.route.provider_id,
                    "validation_ok": result.validation.ok,
                    "guards_ok": result.guards.ok,
                    "compiled": result.compiled is not None,
                    "capability_id": (result.task_spec.get("model") or {}).get("capability_id") if isinstance(result.task_spec, dict) else None,
                    "reason_codes": list(result.reason_codes),
                    "evidence_dir": str(artifact_root / "model_diagnostics" / probe_id),
                    "fallback_detected": result.route.provider_id != provider_id,
                    "model_invocation_verified": invocation_verified,
                    "backend_identity": backend_identity,
                    "invocation_evidence": backend_identity.get("invocation_evidence"),
                }
            service_usable = bool(readiness.ready and inference.get("ok"))
            taskspec_ready = bool(taskspec_probe is None or taskspec_probe.get("ok"))
            overall = bool(service_usable and taskspec_ready)
            probe_payload = {
                "ok": overall,
                "service_usable": service_usable,
                "taskspec_ready": taskspec_ready,
                "provider_id": provider_id, "readiness": readiness.to_dict(),
                "discovery": discovery, "inference_probe": inference, "taskspec_probe": taskspec_probe,
                "diagnostic_level": "FULL_TASKSPEC" if taskspec_probe else "CONNECTIVITY_AND_JSON",
                "diagnostic_summary": (
                    "连接、JSON结构化输出和TaskSpec语义校验均通过" if overall else
                    "连接和JSON结构化输出通过，但TaskSpec语义校验未通过" if service_usable else
                    "连接或JSON结构化输出未通过"
                ),
                "fallback_must_be_explicit": True, "secret_values_exposed": False,
            }
            config_payload = _provider_config_payload()
            for row in config_payload.get("providers", []):
                if isinstance(row, dict) and row.get("provider_id") == provider_id:
                    row["last_probe"] = {
                        "ok": overall, "service_usable": service_usable, "taskspec_ready": taskspec_ready, "tested_at": now_iso(),
                        "diagnostic_level": probe_payload["diagnostic_level"],
                        "readiness_status": readiness.status,
                        "inference_status": inference.get("status"),
                        "reason": inference.get("reason") or readiness.reason,
                        "taskspec_ok": taskspec_probe.get("ok") if isinstance(taskspec_probe, dict) else None,
                        "structured_output_transport": inference.get("structured_output_transport"),
                    }
                    break
            if overall:
                config_payload["active_provider_id"] = provider_id
            _write_provider_config_payload(config_payload)
            probe_payload["active_provider_id"] = config_payload.get("active_provider_id")
            return probe_payload
        except KeyError as exc:
            raise HTTPException(status_code=404, detail={"reason_code": "MODEL_PROVIDER_NOT_FOUND", "message": str(exc)}) from exc
        except Exception as exc:
            raise HTTPException(status_code=422, detail={"reason_code": "MODEL_PROVIDER_PROBE_FAILED", "message": str(exc)}) from exc

    @app.post("/models/route")
    def model_route(body: ProviderRouteBody) -> dict[str, Any]:
        try:
            selected = provider_registry().select(
                input_kind=body.input_kind,
                request_text=body.request_text,
                routing_mode=body.routing_mode,
                provider_id=body.provider_id,
            )
            return {"ok": True, "selection": selected.to_dict()}
        except Exception as exc:
            raise HTTPException(status_code=422, detail={"reason_code": "MODEL_ROUTE_FAILED", "message": str(exc)}) from exc

    @app.get("/schema/taskspec")
    def task_schema() -> dict[str, Any]:
        return {"ok": True, "schema": CanonicalTaskSpec.model_json_schema()}

    @app.get("/scenario-templates")
    def scenario_templates(
        level: str | None = Query(default=None),
        capability_id: str | None = Query(default=None),
        object_id: str | None = Query(default=None),
        include_compatibility: bool = Query(default=False),
        include_explicit: bool = Query(default=False),
    ) -> dict[str, Any]:
        return {"ok": True, **list_scenario_templates(
            level=level,
            capability_id=capability_id,
            object_id=object_id,
            product_visible_only=True,
            include_compatibility=include_compatibility,
            include_explicit=include_explicit,
        )}

    @app.post("/scenario-templates/{template_id}/instantiate")
    def instantiate_template(template_id: str, body: ScenarioTemplateInstantiateBody) -> dict[str, Any]:
        try:
            spec = instantiate_scenario_template(template_id, task_id=body.task_id, name=body.name)
            plan = plan_task_spec(spec)
            return {"ok": True, "template_id": template_id, "task_spec": spec, "planning": plan.to_dict()}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail={"reason_code": "SCENARIO_TEMPLATE_NOT_FOUND"}) from exc
        except Exception as exc:
            raise HTTPException(status_code=422, detail={"reason_code": "SCENARIO_TEMPLATE_INVALID", "message": str(exc)}) from exc

    def goal_snapshot_payload(goal_id: str) -> dict[str, Any]:
        snapshot = goal_run_store.snapshot(goal_id)
        enriched = []
        for link in snapshot["experiments"]:
            item = dict(link)
            record = experiment_store.get(str(item["experiment_id"]))
            item["experiment"] = record.to_dict(include_task_spec=False) if record is not None else None
            if item.get("launch_operation_id"):
                item["execution"] = agent_launch_snapshot(
                    str(item["experiment_id"]),
                    str(item["launch_operation_id"]),
                )
            enriched.append(item)
        snapshot["experiments"] = enriched
        return snapshot

    def goal_experiments_all_terminal(goal_id: str) -> bool:
        links = goal_run_store.experiments(goal_id)
        if not links:
            return False
        for link in links:
            experiment_id = str(link.get("experiment_id") or "")
            operation_id = str(link.get("launch_operation_id") or "")
            if not experiment_id or not operation_id:
                return False
            execution = agent_launch_snapshot(experiment_id, operation_id)
            if not execution.get("all_terminal"):
                return False
        return True

    def goal_error(exc: GoalRunError, *, status_code: int = 422) -> HTTPException:
        return HTTPException(status_code=status_code, detail=exc.to_dict())

    @app.get("/agent/tools")
    def agent_tools() -> dict[str, Any]:
        payload = agent_tool_surface()
        payload["experiment_tools"] = agent_experiment_tool_surface(
            max_create_variants=agent_experiment_tools.max_create_variants,
            max_launch_runs=agent_max_launch_runs,
            max_execution_attempts=agent_max_execution_attempts,
        )
        return payload

    @app.post("/agent/experiments/plan")
    def agent_experiment_plan(body: ExperimentPlanBody) -> dict[str, Any]:
        try:
            return agent_experiment_tools.preview(
                base_task_spec=body.base_task_spec,
                experiment_type=body.experiment_type,
                sweep=body.sweep,
                sampling_plan=body.sampling_plan,
                assertions=body.assertions,
                preview_limit=body.preview_limit,
            )
        except Exception as exc:
            raise HTTPException(
                status_code=422,
                detail={"reason_code": "AGENT_EXPERIMENT_PLAN_INVALID", "message": str(exc)},
            ) from exc

    @app.get("/agent/operations/{operation_id}")
    def agent_operation_status(operation_id: str) -> dict[str, Any]:
        try:
            payload = agent_operation_store.get(operation_id)
        except AgentToolError as exc:
            raise HTTPException(status_code=422, detail=exc.to_dict()) from exc
        if payload is None:
            raise HTTPException(
                status_code=404,
                detail={"reason_code": "AGENT_OPERATION_NOT_FOUND", "message": "operation not found"},
            )
        response = {"ok": True, **payload}
        request = payload.get("request") if isinstance(payload.get("request"), dict) else {}
        if payload.get("operation_kind") == "launch_experiment" and request.get("experiment_id"):
            response["reconciliation"] = agent_launch_snapshot(
                str(request["experiment_id"]),
                operation_id,
            )
        return response

    @app.post("/agent/operations/{operation_id}/reconcile")
    def reconcile_agent_operation(operation_id: str) -> dict[str, Any]:
        try:
            payload = agent_operation_store.get(operation_id)
        except AgentToolError as exc:
            raise HTTPException(status_code=422, detail=exc.to_dict()) from exc
        if payload is None:
            raise HTTPException(
                status_code=404,
                detail={"reason_code": "AGENT_OPERATION_NOT_FOUND", "message": "operation not found"},
            )
        if payload.get("operation_state") == "SUCCEEDED":
            return {"ok": True, **payload, "replayed": True}
        if payload.get("operation_kind") != "launch_experiment":
            raise HTTPException(
                status_code=422,
                detail={
                    "reason_code": "AGENT_OPERATION_NOT_RECONCILABLE",
                    "message": "only launch_experiment operations support active reconciliation",
                },
            )
        request = payload.get("request") if isinstance(payload.get("request"), dict) else {}
        experiment_id = str(request.get("experiment_id") or "")
        if not experiment_id:
            raise HTTPException(
                status_code=409,
                detail={
                    "reason_code": "AGENT_OPERATION_REQUEST_MISSING",
                    "message": "persisted launch request is missing experiment_id",
                },
            )
        if payload.get("operation_state") == "PENDING":
            if not agent_operation_store.claim_reconciliation(operation_id):
                return JSONResponse(
                    status_code=409,
                    content={
                        "detail": {
                            "reason_code": "AGENT_OPERATION_STILL_ACTIVE",
                            "message": "operation lease has not expired; query status and do not retry yet",
                            "operation_id": operation_id,
                            "lease_expires_at": payload.get("lease_expires_at"),
                        },
                        "reconciliation": agent_launch_snapshot(experiment_id, operation_id),
                    },
                )
        return launch_agent_experiment(
            operation_id=operation_id,
            experiment_id=experiment_id,
            max_attempts=int(request.get("max_attempts") or 1),
            hard_timeout=bool(request.get("hard_timeout", True)),
            max_run_count=int(request.get("max_run_count") or 1),
            max_execution_attempts=int(request.get("max_execution_attempts") or 1),
        )

    @app.post("/agent/experiments/{experiment_id}/launch")
    def agent_launch_experiment(experiment_id: str, body: AgentExperimentLaunchBody) -> dict[str, Any]:
        try:
            return launch_agent_experiment(
                operation_id=body.operation_id,
                experiment_id=experiment_id,
                max_attempts=body.max_attempts,
                hard_timeout=body.hard_timeout,
                max_run_count=body.max_run_count,
                max_execution_attempts=body.max_execution_attempts,
            )
        except AgentToolError as exc:
            status_code = 409 if exc.reason_code in {
                "OPERATION_ID_CONFLICT",
                "AGENT_PREPARED_RUN_CONFLICT",
            } else 422
            raise HTTPException(status_code=status_code, detail=exc.to_dict()) from exc
        except Exception as exc:
            raise HTTPException(
                status_code=500,
                detail={
                    "reason_code": "AGENT_LAUNCH_RECONCILIATION_REQUIRED",
                    "message": str(exc),
                    "operation_id": body.operation_id,
                },
            ) from exc

    @app.get("/agent/experiments/{experiment_id}/result")
    def agent_experiment_result(
        experiment_id: str,
        metrics: str | None = Query(default=None),
    ) -> dict[str, Any]:
        snapshot = agent_launch_snapshot(experiment_id)
        selected = [item.strip() for item in (metrics or "").split(",") if item.strip()]
        terminal_run_ids = [
            str(item["run_id"])
            for item in snapshot["members"]
            if item.get("run_id") and str(item.get("execution_state")) in TERMINAL_STATES
        ]
        comparison = comparison_payload(terminal_run_ids, selected) if terminal_run_ids else None
        return {
            "ok": True,
            "schema_version": "agent-experiment-result.v1",
            "experiment_id": experiment_id,
            "execution": snapshot,
            "comparison": comparison,
            "complete": bool(snapshot["all_terminal"]),
        }
    @app.get("/agent/experiments/{experiment_id}/evidence")
    def agent_experiment_evidence(
        experiment_id: str,
        metrics: str | None = Query(default=None),
    ) -> dict[str, Any]:
        record = experiment_store.get(experiment_id)
        if record is None:
            raise HTTPException(
                status_code=404,
                detail={"reason_code": "EXPERIMENT_NOT_FOUND", "message": "experiment not found"},
            )
        members = reconcile_experiment(experiment_id)
        selected = [item.strip() for item in (metrics or "").split(",") if item.strip()]
        evidence = build_experiment_evidence(
            experiment_id=experiment_id,
            members=members,
            runs_root=run_root,
            requested_metrics=selected,
            integrity_checker=verify_run_bundle,
        )
        return {
            "ok": True,
            "experiment": record.to_dict(include_task_spec=False),
            "evidence": evidence,
        }

    def interpret_experiment_payload(
        experiment_id: str,
        body: AgentEvidenceInterpretBody,
    ) -> dict[str, Any]:
        record = experiment_store.get(experiment_id)
        if record is None:
            raise HTTPException(
                status_code=404,
                detail={"reason_code": "EXPERIMENT_NOT_FOUND", "message": "experiment not found"},
            )
        members = reconcile_experiment(experiment_id)
        evidence = build_experiment_evidence(
            experiment_id=experiment_id,
            members=members,
            runs_root=run_root,
            requested_metrics=body.metrics,
            integrity_checker=verify_run_bundle,
        )
        options = experiment_design_options(record.base_task_spec)
        parameter_options = [
            dict(item)
            for item in (options.get("sweep_options") or [])
            if isinstance(item, Mapping) and item.get("path")
        ]
        allowed_paths = [str(item["path"]) for item in parameter_options]
        config = None
        selected_provider = None
        if body.mode == "model":
            if not body.provider_id:
                raise HTTPException(
                    status_code=422,
                    detail={
                        "reason_code": "INTERPRETATION_PROVIDER_REQUIRED",
                        "message": "model mode requires provider_id from the configured provider registry",
                    },
                )
            try:
                profile = provider_registry().get(body.provider_id)
            except KeyError as exc:
                raise HTTPException(
                    status_code=404,
                    detail={"reason_code": "MODEL_PROVIDER_NOT_FOUND", "message": str(exc)},
                ) from exc
            readiness = provider_registry().readiness(body.provider_id, live_probe=False)
            if not readiness.ready or profile.backend in {"template", "deterministic"}:
                raise HTTPException(
                    status_code=422,
                    detail={
                        "reason_code": "INTERPRETATION_PROVIDER_NOT_READY",
                        "message": readiness.reason,
                        "provider_id": body.provider_id,
                    },
                )
            selected_provider = profile.to_dict()
            config = LLMCallConfig(
                backend=profile.backend,
                command=profile.command,
                model=profile.model,
                base_url=profile.base_url,
                api_key_env=profile.api_key_env or "OPENAI_API_KEY",
                timeout_s=profile.timeout_s,
                temperature=profile.temperature,
                max_output_tokens=profile.max_output_tokens,
                structured_output="json_schema",
                response_schema=interpretation_response_schema(),
            )
        try:
            result = interpret_evidence(
                question=body.question,
                evidence=evidence,
                allowed_parameter_paths=allowed_paths,
                parameter_options=parameter_options,
                config=config,
            )
        except InterpretationValidationError as exc:
            raise HTTPException(status_code=422, detail=exc.to_dict()) from exc
        except Exception as exc:
            raise HTTPException(
                status_code=502 if body.mode == "model" else 422,
                detail={"reason_code": "INTERPRETATION_FAILED", "message": str(exc)},
            ) from exc
        return {
            "ok": True,
            "experiment": record.to_dict(include_task_spec=False),
            "evidence": evidence,
            "analysis": result,
            "selected_provider": selected_provider,
            "next_experiments_are_proposals_only": True,
        }

    @app.post("/agent/experiments/{experiment_id}/interpret")
    def agent_interpret_experiment(
        experiment_id: str,
        body: AgentEvidenceInterpretBody,
    ) -> dict[str, Any]:
        return interpret_experiment_payload(experiment_id, body)


    @app.post("/agent/experiments")
    def agent_create_experiment(body: AgentExperimentCreateBody) -> dict[str, Any]:
        try:
            return agent_experiment_tools.create_experiment(
                operation_id=body.operation_id,
                name=body.name,
                base_task_spec=body.base_task_spec,
                sweep=body.sweep,
                assertions=body.assertions,
                experiment_type=body.experiment_type,
                sampling_plan=body.sampling_plan,
            )
        except AgentToolError as exc:
            status_code = 409 if exc.reason_code == "OPERATION_ID_CONFLICT" else 422
            raise HTTPException(status_code=status_code, detail=exc.to_dict()) from exc
        except Exception as exc:
            raise HTTPException(
                status_code=422,
                detail={"reason_code": "AGENT_EXPERIMENT_CREATE_FAILED", "message": str(exc)},
            ) from exc

    @app.get("/agent/goals")
    def list_agent_goals(limit: int = Query(default=100, ge=1, le=500)) -> dict[str, Any]:
        rows = goal_run_store.list(limit=limit)
        return {
            "ok": True,
            "schema_version": "agent-goal-run.v1",
            "count": len(rows),
            "goals": [item.to_dict(include_task_spec=False) for item in rows],
        }

    @app.post("/agent/goals")
    def create_agent_goal(body: AgentGoalCreateBody) -> dict[str, Any]:
        try:
            source_spec = (
                parse_canonical_transport(body.base_task_spec, body.base_task_spec_json)
                if body.base_task_spec_json is not None
                else body.base_task_spec
            )
            canonical = canonicalize_task_spec(source_spec)
            options = experiment_design_options(canonical)
            registered = {
                str(item.get("path"))
                for item in (options.get("sweep_options") or [])
                if isinstance(item, Mapping) and item.get("path")
            }
            requested = list(dict.fromkeys(str(path) for path in body.allowed_parameter_paths if str(path).strip()))
            unknown = [path for path in requested if path not in registered]
            if unknown:
                raise GoalRunError(
                    "GOAL_PARAMETER_NOT_REGISTERED",
                    "goal allows unregistered parameter path(s): " + ", ".join(unknown),
                )
            allowed = requested or sorted(registered)
            goal, replayed = goal_run_store.create_idempotent(
                operation_id=body.operation_id,
                objective=body.objective,
                base_task_spec=canonical,
                allowed_parameter_paths=allowed,
                success_criteria=body.success_criteria,
                budget=body.budget,
                activate=body.activate,
            )
            if body.activate and goal.status == "DRAFT":
                goal = goal_run_store.transition(goal.goal_id, "READY")
            decisions = goal_run_store.decisions(goal.goal_id)
            creation_decision_exists = any(
                item.get("decision_kind") == "GOAL_CREATED"
                and (item.get("action") or {}).get("operation_id") == body.operation_id
                for item in decisions
            )
            if not creation_decision_exists:
                goal_run_store.record_decision(
                    goal.goal_id,
                    decision_kind="GOAL_CREATED",
                    summary="目标已建立并冻结基础任务与预算。",
                    evidence={"task_id": canonical.get("task", {}).get("id")},
                    action={"status": goal.status, "operation_id": body.operation_id},
                )
            return {"ok": True, "replayed": replayed, **goal_snapshot_payload(goal.goal_id)}
        except GoalRunError as exc:
            status_code = 409 if exc.reason_code in {
                "GOAL_CREATE_OPERATION_CONFLICT",
                "GOAL_ID_CONFLICT",
            } else 422
            raise goal_error(exc, status_code=status_code) from exc
        except Exception as exc:
            raise HTTPException(
                status_code=422,
                detail={"reason_code": "GOAL_CREATE_FAILED", "message": str(exc)},
            ) from exc

    @app.get("/agent/goals/{goal_id}")
    def get_agent_goal(goal_id: str) -> dict[str, Any]:
        try:
            return {"ok": True, **goal_snapshot_payload(goal_id)}
        except GoalRunError as exc:
            raise goal_error(exc, status_code=404 if exc.reason_code == "GOAL_NOT_FOUND" else 422) from exc

    @app.post("/agent/goals/{goal_id}/activate")
    def activate_agent_goal(goal_id: str) -> dict[str, Any]:
        try:
            goal = goal_run_store.get(goal_id)
            if goal is None:
                raise GoalRunError("GOAL_NOT_FOUND", f"goal not found: {goal_id}")
            if goal.status == "DRAFT":
                goal_run_store.transition(goal_id, "READY")
                goal_run_store.record_decision(
                    goal_id,
                    decision_kind="GOAL_ACTIVATED",
                    summary="目标已激活，可以创建受预算约束的实验。",
                    action={"status": "READY"},
                )
            elif goal.status != "READY":
                raise GoalRunError("GOAL_ACTIVATION_CONFLICT", f"goal cannot be activated from {goal.status}")
            return {"ok": True, **goal_snapshot_payload(goal_id)}
        except GoalRunError as exc:
            raise goal_error(exc, status_code=404 if exc.reason_code == "GOAL_NOT_FOUND" else 422) from exc

    @app.post("/agent/goals/{goal_id}/cancel")
    def cancel_agent_goal(goal_id: str, body: AgentGoalCancelBody) -> dict[str, Any]:
        try:
            goal = goal_run_store.get(goal_id)
            if goal is None:
                raise GoalRunError("GOAL_NOT_FOUND", f"goal not found: {goal_id}")
            if goal.status not in TERMINAL_GOAL_STATES:
                goal_run_store.transition(goal_id, "CANCELLED", stop_reason=body.reason)
                goal_run_store.record_decision(
                    goal_id,
                    decision_kind="GOAL_CANCELLED",
                    summary="目标已取消，后续不得继续消耗预算。",
                    action={"status": "CANCELLED", "reason": body.reason},
                )
            return {"ok": True, **goal_snapshot_payload(goal_id)}
        except GoalRunError as exc:
            raise goal_error(exc, status_code=404 if exc.reason_code == "GOAL_NOT_FOUND" else 422) from exc


    @app.post("/agent/goals/{goal_id}/resolve")
    def resolve_agent_goal(goal_id: str, body: AgentGoalResolveBody) -> dict[str, Any]:
        try:
            goal = goal_run_store.get(goal_id)
            if goal is None:
                raise GoalRunError("GOAL_NOT_FOUND", f"goal not found: {goal_id}")

            decisions = goal_run_store.decisions(goal_id)
            for decision in decisions:
                action = decision.get("action") if isinstance(decision.get("action"), Mapping) else {}
                if str(action.get("operation_id") or "") != body.operation_id:
                    continue
                if action.get("status") == body.status and action.get("reason") == body.reason:
                    return {"ok": True, "replayed": True, **goal_snapshot_payload(goal_id)}
                raise GoalRunError(
                    "GOAL_RESOLUTION_OPERATION_CONFLICT",
                    "resolution operation_id was already used with different input",
                )

            resolution_kinds = {"GOAL_COMPLETED", "GOAL_PARTIALLY_COMPLETED"}
            prior_terminal_resolution = next(
                (
                    item for item in reversed(decisions)
                    if item.get("decision_kind") in resolution_kinds
                ),
                None,
            )
            if goal.status in TERMINAL_GOAL_STATES:
                if goal.status != body.status:
                    raise GoalRunError("GOAL_ALREADY_RESOLVED", f"goal is already terminal: {goal.status}")
                if prior_terminal_resolution is not None:
                    prior_action = prior_terminal_resolution.get("action") or {}
                    if prior_action.get("status") == body.status and prior_action.get("reason") == body.reason:
                        return {"ok": True, "replayed": True, **goal_snapshot_payload(goal_id)}
                    raise GoalRunError("GOAL_ALREADY_RESOLVED", "goal already has a different terminal resolution")
            elif goal.status not in {"ANALYZING", "NEEDS_REVISION"}:
                raise GoalRunError(
                    "GOAL_NOT_READY_FOR_RESOLUTION",
                    f"goal cannot be resolved from {goal.status}",
                )

            links = goal_run_store.experiments(goal_id)
            if not links:
                raise GoalRunError("GOAL_EVIDENCE_REQUIRED", "create and complete at least one experiment before resolving the goal")

            evidence_summaries: list[dict[str, Any]] = []
            all_evidence_ready = True
            any_success_criteria_passed = False
            criteria_configured = bool(goal.success_criteria)
            for link in links:
                experiment_id = str(link.get("experiment_id") or "")
                if not experiment_id or experiment_store.get(experiment_id) is None:
                    raise GoalRunError(
                        "GOAL_EXPERIMENT_NOT_FOUND",
                        f"linked experiment is unavailable: {experiment_id or 'unknown'}",
                    )
                members = reconcile_experiment(experiment_id)
                evidence = build_experiment_evidence(
                    experiment_id=experiment_id,
                    members=members,
                    runs_root=run_root,
                    integrity_checker=verify_run_bundle,
                )
                if not bool(evidence.get("complete")):
                    raise GoalRunError(
                        "GOAL_EVIDENCE_INCOMPLETE",
                        f"experiment evidence is not terminal and complete: {experiment_id}",
                    )
                runs = evidence.get("runs") if isinstance(evidence.get("runs"), list) else []
                record = experiment_store.get(experiment_id)
                criteria_configured = criteria_configured or bool(record and record.assertions)
                assertion_statuses = [
                    str(item.get("assertion_status") or "NOT_EVALUATED").upper()
                    for item in runs
                    if isinstance(item, Mapping)
                ]
                verified_success_run_ids = []
                for item in runs:
                    if not isinstance(item, Mapping):
                        continue
                    integrity = item.get("integrity")
                    integrity_ok = isinstance(integrity, Mapping) and integrity.get("ok") is True
                    if (
                        str(item.get("execution_state") or "").upper() == "SUCCEEDED"
                        and str(item.get("validation_result") or "").upper() == "PASS"
                        and str(item.get("assertion_status") or "").upper() == "PASS"
                        and bool(item.get("terminal"))
                        and bool(item.get("sealed"))
                        and integrity_ok
                    ):
                        if item.get("run_id"):
                            verified_success_run_ids.append(str(item["run_id"]))
                any_success_criteria_passed = any_success_criteria_passed or bool(verified_success_run_ids)
                evidence_ready = bool(evidence.get("evidence_ready"))
                all_evidence_ready = all_evidence_ready and evidence_ready
                evidence_summaries.append({
                    "experiment_id": experiment_id,
                    "variant_count": int(evidence.get("variant_count") or len(runs)),
                    "terminal_count": int(evidence.get("terminal_count") or 0),
                    "evidence_ready": evidence_ready,
                    "run_ids": [
                        str(item.get("run_id"))
                        for item in runs
                        if isinstance(item, Mapping) and item.get("run_id")
                    ],
                    "assertion_statuses": assertion_statuses,
                    "verified_success_run_ids": verified_success_run_ids,
                })

            if body.status == "COMPLETED":
                if not all_evidence_ready:
                    raise GoalRunError(
                        "GOAL_EVIDENCE_NOT_READY",
                        "completion requires sealed, integrity-verified Run Bundle evidence and metrics for every variant",
                    )
                if criteria_configured and not any_success_criteria_passed:
                    raise GoalRunError(
                        "GOAL_SUCCESS_CRITERIA_NOT_MET",
                        "no candidate simultaneously has SUCCEEDED execution, PASS validation, PASS assertions, a sealed Run Bundle, and verified integrity.",
                    )

            goal_run_store.transition(
                goal_id,
                body.status,
                stop_reason=body.reason if body.status in TERMINAL_GOAL_STATES else None,
            )
            decision_kind = {
                "COMPLETED": "GOAL_COMPLETED",
                "PARTIAL": "GOAL_PARTIALLY_COMPLETED",
                "NEEDS_REVISION": "GOAL_NEEDS_REVISION",
            }[body.status]
            summary = {
                "COMPLETED": "目标通过证据与成功条件核验，并由用户确认完成。",
                "PARTIAL": "目标以部分完成状态结束。",
                "NEEDS_REVISION": "当前实验轮次已收敛，目标进入下一轮调整。",
            }[body.status]
            goal_run_store.record_decision(
                goal_id,
                decision_kind=decision_kind,
                summary=summary,
                evidence={
                    "experiments": evidence_summaries,
                    "success_criteria": goal.success_criteria,
                },
                action={
                    "operation_id": body.operation_id,
                    "status": body.status,
                    "reason": body.reason,
                },
            )
            return {"ok": True, "replayed": False, **goal_snapshot_payload(goal_id)}
        except GoalRunError as exc:
            conflict_codes = {
                "GOAL_RESOLUTION_OPERATION_CONFLICT",
                "GOAL_ALREADY_RESOLVED",
                "GOAL_NOT_READY_FOR_RESOLUTION",
                "GOAL_EVIDENCE_REQUIRED",
                "GOAL_EVIDENCE_INCOMPLETE",
                "GOAL_EVIDENCE_NOT_READY",
                "GOAL_SUCCESS_CRITERIA_NOT_MET",
            }
            status_code = 404 if exc.reason_code in {"GOAL_NOT_FOUND", "GOAL_EXPERIMENT_NOT_FOUND"} else (
                409 if exc.reason_code in conflict_codes else 422
            )
            raise goal_error(exc, status_code=status_code) from exc

    @app.post("/agent/goals/{goal_id}/experiments")
    def create_goal_experiment(goal_id: str, body: AgentGoalExperimentCreateBody) -> dict[str, Any]:
        reservation = None
        try:
            goal = goal_run_store.get(goal_id)
            if goal is None:
                raise GoalRunError("GOAL_NOT_FOUND", f"goal not found: {goal_id}")
            if goal.status in TERMINAL_GOAL_STATES:
                raise GoalRunError("GOAL_TERMINAL", f"goal is terminal: {goal.status}")
            if goal.status == "DRAFT":
                raise GoalRunError("GOAL_NOT_READY", "activate the goal before creating experiments")
            unknown = [path for path in body.sweep if path not in set(goal.allowed_parameter_paths)]
            if unknown:
                raise GoalRunError(
                    "GOAL_PARAMETER_OUT_OF_SCOPE",
                    "experiment changes parameter outside goal scope: " + ", ".join(unknown),
                )
            frozen_assertions = normalize_assertions(goal.success_criteria)
            requested_assertions = normalize_assertions(body.assertions)
            assertions = frozen_assertions + [
                item for item in requested_assertions if item not in frozen_assertions
            ]
            preview = agent_experiment_tools.preview(
                base_task_spec=goal.base_task_spec,
                experiment_type=body.experiment_type,
                sweep=body.sweep,
                sampling_plan=body.sampling_plan,
                assertions=assertions,
                preview_limit=0,
            )
            reservation = goal_run_store.reserve_budget(
                goal_id,
                operation_id=body.operation_id,
                amounts={"experiments": 1},
            )
            result = agent_experiment_tools.create_experiment(
                operation_id=body.operation_id,
                name=body.name,
                base_task_spec=goal.base_task_spec,
                experiment_type=body.experiment_type,
                sweep=body.sweep,
                sampling_plan=body.sampling_plan,
                assertions=assertions,
            )
            if not result.get("ok"):
                if (
                    result.get("operation_state") == "FAILED"
                    and reservation is not None
                    and reservation.get("state") == "RESERVED"
                ):
                    # Recover the crash window between the operation ledger recording
                    # FAILED and the goal-level budget reservation being released.
                    goal_run_store.release_reservation(goal_id, reservation["reservation_id"])
                return {
                    "ok": False,
                    "goal": goal_run_store.snapshot(goal_id),
                    "experiment_operation": result,
                }
            goal_run_store.commit_reservation(goal_id, reservation["reservation_id"])
            link = goal_run_store.link_experiment(
                goal_id,
                str(result["experiment_id"]),
                plan_revision=body.plan_revision,
                purpose=body.purpose,
                create_operation_id=body.operation_id,
            )
            if not link.get("replayed"):
                goal_run_store.record_decision(
                    goal_id,
                    decision_kind="EXPERIMENT_CREATED",
                    summary="已在目标预算内创建受控实验。",
                    evidence={"variant_count": preview["variant_count"]},
                    action={"experiment_id": result["experiment_id"], "operation_id": body.operation_id},
                )
            return {
                "ok": True,
                "experiment_operation": result,
                "link": link,
                **goal_snapshot_payload(goal_id),
            }
        except (GoalRunError, AgentToolError) as exc:
            if reservation is not None and not reservation.get("replayed"):
                try:
                    goal_run_store.release_reservation(goal_id, reservation["reservation_id"])
                except Exception:
                    pass
            if isinstance(exc, GoalRunError):
                raise goal_error(exc, status_code=404 if exc.reason_code == "GOAL_NOT_FOUND" else 422) from exc
            status_code = 409 if exc.reason_code == "OPERATION_ID_CONFLICT" else 422
            raise HTTPException(status_code=status_code, detail=exc.to_dict()) from exc

    @app.post("/agent/goals/{goal_id}/experiments/{experiment_id}/launch")
    def launch_goal_experiment(goal_id: str, experiment_id: str, body: AgentGoalLaunchBody) -> dict[str, Any]:
        reservation = None
        try:
            goal = goal_run_store.get(goal_id)
            if goal is None:
                raise GoalRunError("GOAL_NOT_FOUND", f"goal not found: {goal_id}")
            links = {str(item["experiment_id"]): item for item in goal_run_store.experiments(goal_id)}
            if experiment_id not in links:
                raise GoalRunError("GOAL_EXPERIMENT_NOT_FOUND", "experiment is not linked to goal")
            existing_launch = str(links[experiment_id].get("launch_operation_id") or "")
            if existing_launch and existing_launch != body.operation_id:
                raise GoalRunError(
                    "GOAL_EXPERIMENT_ALREADY_LAUNCHED",
                    f"experiment is already bound to launch operation {existing_launch}",
                )
            members = experiment_store.members(experiment_id)
            run_count = len(members)
            attempt_count = run_count * int(body.max_attempts)
            reservation = goal_run_store.reserve_budget(
                goal_id,
                operation_id=body.operation_id,
                amounts={"runs": run_count, "execution_attempts": attempt_count},
            )
            goal_run_store.bind_launch_operation(goal_id, experiment_id, body.operation_id)
            result = launch_agent_experiment(
                operation_id=body.operation_id,
                experiment_id=experiment_id,
                max_attempts=body.max_attempts,
                hard_timeout=body.hard_timeout,
                max_run_count=body.max_run_count,
                max_execution_attempts=body.max_execution_attempts,
            )
            if str(result.get("operation_state") or "").upper() == "FAILED":
                reconciliation = agent_launch_snapshot(experiment_id, body.operation_id)
                no_run_side_effects = (
                    int(reconciliation.get("observed_count") or 0) == 0
                    and int(reconciliation.get("assigned_count") or 0) == 0
                )
                budget_released = False
                safely_unbound = no_run_side_effects and reservation.get("state") in {"RESERVED", "RELEASED"}
                if safely_unbound:
                    if reservation.get("state") == "RESERVED":
                        goal_run_store.release_reservation(goal_id, reservation["reservation_id"])
                        budget_released = True
                    goal_run_store.unbind_launch_operation(goal_id, experiment_id, body.operation_id)
                    goal_run_store.record_decision(
                        goal_id,
                        decision_kind="EXPERIMENT_LAUNCH_FAILED",
                        summary="启动操作明确失败且没有观察到运行副作用；已释放预算并解除启动绑定。",
                        evidence={"experiment_id": experiment_id, "reconciliation": reconciliation},
                        action={"operation_id": body.operation_id, "budget_released": budget_released},
                    )
                return {
                    "ok": False,
                    "budget_released": budget_released,
                    "reconciliation_required": not safely_unbound,
                    "launch_operation": result,
                    "reconciliation": reconciliation,
                    **goal_snapshot_payload(goal_id),
                }
            if result.get("ok") and result.get("operation_state") == "SUCCEEDED":
                goal_run_store.commit_reservation(goal_id, reservation["reservation_id"])
                if goal.status in {"READY", "ANALYZING", "NEEDS_REVISION"}:
                    goal_run_store.transition(goal_id, "RUNNING")
                if not reservation.get("replayed"):
                    goal_run_store.record_decision(
                        goal_id,
                        decision_kind="EXPERIMENT_LAUNCHED",
                        summary="已在目标总预算内提交实验运行。",
                        evidence={
                            "reserved_runs": run_count,
                            "reserved_attempts": attempt_count,
                        },
                        action={"experiment_id": experiment_id, "operation_id": body.operation_id},
                    )
            return {
                "ok": bool(result.get("ok")),
                "launch_operation": result,
                **goal_snapshot_payload(goal_id),
            }
        except GoalRunError as exc:
            if (
                reservation is not None
                and exc.reason_code == "GOAL_EXPERIMENT_ALREADY_LAUNCHED"
                and not reservation.get("replayed")
            ):
                try:
                    goal_run_store.release_reservation(goal_id, reservation["reservation_id"])
                except Exception:
                    pass
            raise goal_error(
                exc,
                status_code=404 if exc.reason_code in {"GOAL_NOT_FOUND", "GOAL_EXPERIMENT_NOT_FOUND"} else 422,
            ) from exc
        except AgentToolError as exc:
            safe_release = {
                "OPERATION_ID_CONFLICT",
                "EXPERIMENT_NOT_FOUND",
                "AGENT_RUN_BUDGET_EXCEEDED",
                "AGENT_GLOBAL_RUN_BUDGET_EXCEEDED",
                "AGENT_ATTEMPT_BUDGET_EXCEEDED",
                "AGENT_GLOBAL_ATTEMPT_BUDGET_EXCEEDED",
            }
            if reservation is not None and exc.reason_code in safe_release and not reservation.get("replayed"):
                try:
                    goal_run_store.release_reservation(goal_id, reservation["reservation_id"])
                except Exception:
                    pass
            status_code = 409 if exc.reason_code == "OPERATION_ID_CONFLICT" else 422
            raise HTTPException(status_code=status_code, detail=exc.to_dict()) from exc
        except Exception as exc:
            raise HTTPException(
                status_code=500,
                detail={
                    "reason_code": "GOAL_LAUNCH_RECONCILIATION_REQUIRED",
                    "message": str(exc),
                    "operation_id": body.operation_id,
                },
            ) from exc

    @app.post("/agent/goals/{goal_id}/experiments/{experiment_id}/interpret")
    def interpret_goal_experiment(
        goal_id: str,
        experiment_id: str,
        body: AgentGoalInterpretBody,
    ) -> dict[str, Any]:
        reservation = None
        try:
            goal = goal_run_store.get(goal_id)
            if goal is None:
                raise GoalRunError("GOAL_NOT_FOUND", f"goal not found: {goal_id}")
            links = {str(item["experiment_id"]): item for item in goal_run_store.experiments(goal_id)}
            if experiment_id not in links:
                raise GoalRunError("GOAL_EXPERIMENT_NOT_FOUND", "experiment is not linked to goal")
            if goal.status in TERMINAL_GOAL_STATES:
                raise GoalRunError("GOAL_TERMINAL", f"goal is terminal: {goal.status}")

            if body.mode == "model":
                if not body.provider_id:
                    raise HTTPException(
                        status_code=422,
                        detail={
                            "reason_code": "INTERPRETATION_PROVIDER_REQUIRED",
                            "message": "model mode requires provider_id",
                        },
                    )
                try:
                    profile = provider_registry().get(body.provider_id)
                except KeyError as exc:
                    raise HTTPException(
                        status_code=404,
                        detail={"reason_code": "MODEL_PROVIDER_NOT_FOUND", "message": str(exc)},
                    ) from exc
                readiness = provider_registry().readiness(body.provider_id, live_probe=False)
                if not readiness.ready or profile.backend in {"template", "deterministic"}:
                    raise HTTPException(
                        status_code=422,
                        detail={
                            "reason_code": "INTERPRETATION_PROVIDER_NOT_READY",
                            "message": readiness.reason,
                            "provider_id": body.provider_id,
                        },
                    )

            reservation = goal_run_store.reserve_budget(
                goal_id,
                operation_id=body.operation_id,
                amounts={"model_calls": 1 if body.mode == "model" else 0},
            )
            request_payload = {
                "schema_version": "goal-interpretation-operation.v1",
                "goal_id": goal_id,
                "experiment_id": experiment_id,
                "question": body.question,
                "mode": body.mode,
                "provider_id": body.provider_id,
                "metrics": list(body.metrics),
            }
            operation, _ = agent_operation_store.reserve_payload(
                operation_id=body.operation_id,
                operation_kind="interpret_evidence",
                request_payload=request_payload,
            )
            if operation.state == "REPLAY":
                goal_run_store.commit_reservation(goal_id, reservation["reservation_id"])
                replay = dict(operation.result or {})
                replay["replayed"] = True
                return {
                    "ok": True,
                    "analysis_operation": replay,
                    **goal_snapshot_payload(goal_id),
                }
            if operation.state == "IN_PROGRESS":
                return {
                    "ok": False,
                    "analysis_operation": {
                        "operation_id": body.operation_id,
                        "operation_state": "IN_PROGRESS",
                        "replayed": True,
                    },
                    **goal_snapshot_payload(goal_id),
                }
            if operation.state == "FAILED":
                goal_run_store.commit_reservation(goal_id, reservation["reservation_id"])
                return {
                    "ok": False,
                    "analysis_operation": {
                        "operation_id": body.operation_id,
                        "operation_state": "FAILED",
                        "error": dict(operation.error or {}),
                        "replayed": True,
                    },
                    **goal_snapshot_payload(goal_id),
                }

            interpretation_body = AgentEvidenceInterpretBody(
                question=body.question,
                mode=body.mode,
                provider_id=body.provider_id,
                metrics=body.metrics,
            )
            try:
                result = interpret_experiment_payload(experiment_id, interpretation_body)
            except Exception as exc:
                detail = getattr(exc, "detail", None)
                if isinstance(detail, Mapping):
                    reason_code = str(
                        detail.get("reason_code")
                        or getattr(exc, "reason_code", "GOAL_INTERPRETATION_FAILED")
                    )
                    message = str(detail.get("message") or str(exc))
                else:
                    reason_code = str(getattr(exc, "reason_code", "GOAL_INTERPRETATION_FAILED"))
                    message = str(exc)
                error = {
                    "reason_code": reason_code,
                    "message": message,
                }
                agent_operation_store.fail(body.operation_id, error)
                if body.mode == "model":
                    goal_run_store.commit_reservation(goal_id, reservation["reservation_id"])
                else:
                    goal_run_store.release_reservation(goal_id, reservation["reservation_id"])
                raise

            agent_operation_store.complete(body.operation_id, result)
            goal_run_store.commit_reservation(goal_id, reservation["reservation_id"])
            if not reservation.get("replayed"):
                goal_run_store.record_decision(
                    goal_id,
                    decision_kind="EVIDENCE_INTERPRETED",
                    summary="已基于受约束证据生成分析结果。",
                    evidence={
                        "experiment_id": experiment_id,
                        "evidence_ready": bool((result.get("evidence") or {}).get("evidence_ready")),
                    },
                    action={
                        "operation_id": body.operation_id,
                        "mode": body.mode,
                        "proposal_count": len(
                            ((result.get("analysis") or {}).get("interpretation") or {}).get("next_experiments") or []
                        ),
                    },
                )
            current = goal_run_store.get(goal_id)
            evidence_complete = bool((result.get("evidence") or {}).get("complete"))
            if (
                current
                and current.status == "RUNNING"
                and evidence_complete
                and goal_experiments_all_terminal(goal_id)
            ):
                goal_run_store.transition(goal_id, "ANALYZING")
            return {
                "ok": True,
                "analysis_operation": {
                    "operation_id": body.operation_id,
                    "operation_state": "SUCCEEDED",
                    "result": result,
                    "replayed": False,
                },
                **goal_snapshot_payload(goal_id),
            }
        except GoalRunError as exc:
            raise goal_error(exc, status_code=404 if exc.reason_code in {"GOAL_NOT_FOUND", "GOAL_EXPERIMENT_NOT_FOUND"} else 422) from exc

    @app.post("/agent/goals/{goal_id}/sync")
    def sync_agent_goal(goal_id: str) -> dict[str, Any]:
        try:
            goal = goal_run_store.get(goal_id)
            if goal is None:
                raise GoalRunError("GOAL_NOT_FOUND", f"goal not found: {goal_id}")
            links = goal_run_store.experiments(goal_id)
            all_terminal = bool(links)
            for link in links:
                experiment_id = str(link["experiment_id"])
                operation_id = str(link.get("launch_operation_id") or "")
                if not operation_id:
                    all_terminal = False
                    continue

                operation = agent_operation_store.get(operation_id)
                reservation = goal_run_store.reservation_for_operation(goal_id, operation_id)
                execution = agent_launch_snapshot(experiment_id, operation_id)

                if operation and operation.get("operation_state") == "FAILED":
                    no_run_side_effects = (
                        int(execution.get("observed_count") or 0) == 0
                        and int(execution.get("assigned_count") or 0) == 0
                    )
                    if no_run_side_effects:
                        if reservation is None or reservation.get("state") in {"RESERVED", "RELEASED"}:
                            if reservation and reservation.get("state") == "RESERVED":
                                goal_run_store.release_reservation(goal_id, str(reservation["reservation_id"]))
                            # Also recover the crash window after RELEASED but before unbinding.
                            goal_run_store.unbind_launch_operation(goal_id, experiment_id, operation_id)
                            goal_run_store.record_decision(
                                goal_id,
                                decision_kind="EXPERIMENT_LAUNCH_FAILED",
                                summary="启动操作明确失败且没有观察到运行副作用；同步时已释放预算并解除启动绑定。",
                                evidence={"experiment_id": experiment_id, "reconciliation": execution},
                                action={"operation_id": operation_id, "budget_released": bool(reservation)},
                            )
                        else:
                            all_terminal = False
                            continue
                        all_terminal = False
                        continue

                if (
                    reservation
                    and reservation.get("state") == "RESERVED"
                    and execution.get("all_assigned")
                    and execution.get("all_terminal")
                ):
                    # All variant side effects are now visible and terminal, even if
                    # the launcher lost its final operation-ledger acknowledgement.
                    goal_run_store.commit_reservation(goal_id, str(reservation["reservation_id"]))

                if not execution.get("all_assigned") or not execution.get("all_terminal"):
                    all_terminal = False

            current = goal_run_store.get(goal_id)
            if current and all_terminal and current.status in {"READY", "NEEDS_REVISION"}:
                current = goal_run_store.transition(goal_id, "RUNNING")
            if current and current.status == "RUNNING" and all_terminal:
                goal_run_store.transition(goal_id, "ANALYZING")
            return {"ok": True, **goal_snapshot_payload(goal_id)}
        except GoalRunError as exc:
            raise goal_error(exc, status_code=404 if exc.reason_code == "GOAL_NOT_FOUND" else 422) from exc

    @app.get("/fault-environment/catalog")
    def fault_environment_catalog(
        capability_id: str | None = Query(default=None),
        category: str | None = Query(default=None),
    ) -> dict[str, Any]:
        return list_workbench_fault_models(capability_id=capability_id, category=category)

    @app.post("/experiments/options")
    def experiment_options(body: ExperimentOptionsBody) -> dict[str, Any]:
        try:
            return experiment_design_options(body.base_task_spec)
        except Exception as exc:
            raise HTTPException(status_code=422, detail={"reason_code": "EXPERIMENT_OPTIONS_FAILED", "message": str(exc)}) from exc

    @app.post("/experiments/plan")
    def experiment_plan(body: ExperimentPlanBody) -> dict[str, Any]:
        try:
            return preview_experiment_plan(
                base_task_spec=body.base_task_spec,
                experiment_type=body.experiment_type,
                sweep=body.sweep,
                sampling_plan=body.sampling_plan,
                assertions=body.assertions,
                preview_limit=body.preview_limit,
            )
        except Exception as exc:
            raise HTTPException(status_code=422, detail={"reason_code": "EXPERIMENT_PLAN_INVALID", "message": str(exc)}) from exc

    @app.post("/experiments/dispersion-options")
    def experiment_dispersion_options(body: dict[str, Any]) -> dict[str, Any]:
        try:
            base_task_spec = body.get("base_task_spec") if isinstance(body, dict) else None
            base_task_spec = (
                parse_canonical_transport(base_task_spec, body["base_task_spec_json"])
                if "base_task_spec_json" in body else parse_canonical_transport(base_task_spec)
            )
            options = dispersion_parameter_options(base_task_spec)
            return {"ok": True, "schema_version": "scenario.experiment-center.v2", "count": len(options), "options": options}
        except Exception as exc:
            raise HTTPException(status_code=422, detail={"reason_code": "DISPERSION_OPTIONS_FAILED", "message": str(exc)}) from exc

    @app.get("/experiments")
    def experiments(limit: int = Query(default=100, ge=1, le=500)) -> dict[str, Any]:
        rows = experiment_store.list(limit=limit)
        return {"ok": True, "schema_version": "scenario.experiment-center.v1", "count": len(rows), "experiments": [item.to_dict(include_task_spec=False) for item in rows]}

    @app.post("/experiments")
    def create_experiment(body: ExperimentCreateBody) -> dict[str, Any]:
        try:
            record = experiment_store.create(
                name=body.name,
                base_task_spec=body.base_task_spec,
                sweep=body.sweep,
                assertions=body.assertions,
                experiment_type=body.experiment_type,
                sampling_plan=body.sampling_plan,
            )
            return {"ok": True, "experiment": record.to_dict(), "members": experiment_store.members(record.experiment_id)}
        except Exception as exc:
            raise HTTPException(status_code=422, detail={"reason_code": "EXPERIMENT_CREATE_FAILED", "message": str(exc)}) from exc

    @app.get("/experiments/{experiment_id}")
    def get_experiment(experiment_id: str) -> dict[str, Any]:
        record = experiment_store.get(experiment_id)
        if record is None:
            raise HTTPException(status_code=404, detail="experiment not found")
        members = reconcile_experiment(experiment_id)
        record = experiment_store.get(experiment_id) or record
        return {"ok": True, "experiment": record.to_dict(), "members": members}

    @app.post("/experiments/{experiment_id}/launch")
    def launch_experiment(experiment_id: str, body: ExperimentLaunchBody) -> dict[str, Any]:
        record = experiment_store.get(experiment_id)
        if record is None:
            raise HTTPException(status_code=404, detail="experiment not found")
        launched = []
        for member in experiment_store.members(experiment_id):
            if member.get("run_id"):
                continue
            spec = canonicalize_task_spec(member["task_spec"])
            run_id = f"{experiment_id}_v{int(member['variant_index']) + 1:03d}"
            prepared = prepare_run(spec, output_root=run_root, run_id=run_id)
            state = submit_execution(prepared.run_id, prepared.bundle_root, prepared.execution_plan_sha256, body.max_attempts, body.hard_timeout)
            experiment_store.assign_run(experiment_id, int(member["variant_index"]), prepared.run_id, state=str(state.get("state") or "QUEUED"))
            launched.append({"variant_index": member["variant_index"], "run_id": prepared.run_id, "execution_state": state})
        return {"ok": True, "experiment_id": experiment_id, "launched_count": len(launched), "launched": launched}

    @app.post("/experiments/{experiment_id}/execute-basilisk-controller")
    def execute_experiment_with_basilisk_controller(experiment_id: str) -> dict[str, Any]:
        """Explicit synchronous native batch path using Basilisk's official Controller.

        The regular launch endpoint remains queue/Run-Bundle based.  This route is
        restricted to small, eligible native batches and never silently routes a
        bridge capability through the official Controller.
        """
        record = experiment_store.get(experiment_id)
        if record is None:
            raise HTTPException(status_code=404, detail="experiment not found")
        if record.experiment_type != "monte_carlo":
            raise HTTPException(status_code=422, detail={"reason_code": "NOT_MONTE_CARLO_EXPERIMENT"})
        members = experiment_store.members(experiment_id)
        if len(members) > 32:
            raise HTTPException(status_code=422, detail={"reason_code": "NATIVE_CONTROLLER_SYNC_LIMIT", "message": "synchronous native Controller execution is limited to 32 cases"})
        try:
            from .experiments.basilisk_mc_adapter import build_basilisk_mc_plan, execute_basilisk_controller_variants
            plan = build_basilisk_mc_plan(
                record.base_task_spec,
                (record.sampling_plan or {}).get("dispersions") or {},
                sample_count=len(members),
                seed=int((record.sampling_plan or {}).get("seed") or 1),
            )
            if not plan.eligible:
                raise ValueError(f"official Controller is not eligible: {plan.to_dict()}")
            archive = artifact_root / "experiments" / experiment_id / "basilisk_controller"
            report = execute_basilisk_controller_variants(
                record.base_task_spec,
                members,
                archive_dir=archive,
                thread_count=1,
            )
            public_report = dict(report)
            public_report["runs"] = [
                {key: value for key, value in run.items() if key != "trace_rows"}
                for run in report.get("runs", [])
            ]
            return {"ok": True, "experiment_id": experiment_id, "controller_plan": plan.to_dict(), "report": public_report}
        except ValueError as exc:
            raise HTTPException(status_code=422, detail={"reason_code": "BASILISK_CONTROLLER_NOT_ELIGIBLE", "message": str(exc)}) from exc
        except Exception as exc:
            raise HTTPException(status_code=500, detail={"reason_code": "BASILISK_CONTROLLER_EXECUTION_FAILED", "message": str(exc)}) from exc

    @app.get("/experiments/{experiment_id}/comparison")
    def experiment_comparison(experiment_id: str, metrics: str | None = Query(default=None)) -> dict[str, Any]:
        record = experiment_store.get(experiment_id)
        if record is None:
            raise HTTPException(status_code=404, detail="experiment not found")
        members = reconcile_experiment(experiment_id)
        run_ids = [str(item["run_id"]) for item in members if item.get("run_id") and str(item.get("state")) in TERMINAL_STATES]
        selected = [item.strip() for item in (metrics or "").split(",") if item.strip()]
        return {"ok": True, "experiment_id": experiment_id, "comparison": comparison_payload(run_ids, selected)}

    @app.delete("/experiments/{experiment_id}")
    def delete_experiment(experiment_id: str) -> dict[str, Any]:
        deleted = experiment_store.delete(experiment_id)
        if not deleted:
            raise HTTPException(status_code=404, detail="experiment not found")
        return {"ok": True, "deleted": True, "experiment_id": experiment_id}

    @app.post("/runs/compare")
    def compare_runs(body: RunComparisonBody) -> dict[str, Any]:
        return {"ok": True, "comparison": comparison_payload(body.run_ids, body.metrics)}

    @app.get("/forms/capabilities")
    def form_catalog(
        include_compatibility: bool = Query(default=False),
        include_explicit: bool = Query(default=False),
    ) -> dict[str, Any]:
        return {"ok": True, "catalog": capability_form_catalog(
            include_compatibility=include_compatibility,
            include_explicit=include_explicit,
        )}

    @app.get("/forms/capabilities/{capability_id}")
    def form_schema(capability_id: str, physics_backend: str | None = Query(default=None)) -> dict[str, Any]:
        try:
            return {"ok": True, "form_schema": capability_form_schema(capability_id, physics_backend=physics_backend)}
        except Exception as exc:
            raise HTTPException(status_code=404, detail={"reason_code": "CAPABILITY_FORM_NOT_FOUND", "message": str(exc)}) from exc

    @app.post("/forms/capabilities/{capability_id}/project")
    def project_form(capability_id: str, body: FormProjectionBody) -> dict[str, Any]:
        try:
            return {"ok": True, "projection": task_spec_to_form_data(capability_id, body.task_spec)}
        except Exception as exc:
            raise HTTPException(
                status_code=422,
                detail={"reason_code": "TASKSPEC_FORM_PROJECTION_FAILED", "message": str(exc)},
            ) from exc

    @app.get("/policy/tools")
    def tool_policy() -> dict[str, Any]:
        return {"ok": True, "tool_policy": agent_tool_policy_payload()}

    @app.post("/tasks/parse")
    def parse_task(body: TaskCreateBody) -> dict[str, Any]:
        request_id = uuid4().hex
        try:
            result = run_unified_agent(UnifiedAgentRequest(
                input_kind=body.input_kind,
                request_text=body.request_text,
                form_data=body.form_data,
                task_spec=body.task_spec,
                base_task_spec=body.base_task_spec,
                patch=body.patch,
                output_dir=artifact_root / "tasks" / request_id,
                backend=body.backend,
                local_backend=body.local_backend,
                remote_backend=body.remote_backend,
                model_name=body.model_name,
                model_base_url=body.model_base_url,
                model_api_key_env=body.model_api_key_env,
                model_timeout_s=body.model_timeout_s,
                model_temperature=body.model_temperature,
                model_max_output_tokens=body.model_max_output_tokens,
                model_structured_output=body.model_structured_output,
                provider_id=body.provider_id,
                provider_config_path=provider_config_path if provider_config_path.exists() else None,
                routing_mode=body.routing_mode,
                compile_if_valid=body.compile_if_valid,
                experience_reuse_enabled=body.experience_reuse_enabled,
                experience_store_root=experience_store.root,
                experience_tenant_id=body.experience_tenant_id,
                experience_project_id=body.experience_project_id,
            ))
            return {"ok": result.ok, "request_id": request_id, "result": result.to_dict()}
        except Exception as exc:
            raise HTTPException(status_code=422, detail={"reason_code": "TASK_PARSE_FAILED", "message": str(exc)}) from exc

    @app.post("/tasks/compile-graph")
    def compile_visual_task(body: GraphCompileBody) -> dict[str, Any]:
        """Validate typed visual topology, then compile through the existing TaskSpec path.

        The visual graph is orchestration metadata only.  It cannot introduce
        arbitrary Python or bypass Capability/TaskSpec validation.
        """
        request_id = uuid4().hex
        form_capability_id = str(
            body.form_data.get("capability_id")
            or ((body.form_data.get("model") or {}).get("capability_id"))
            or ""
        ).strip()
        graph_validation = validate_visual_graph(
            body.graph,
            expected_capability_id=form_capability_id or None,
            require_code=body.require_code,
            require_run=body.require_run,
        )
        if not graph_validation.ok:
            return {
                "ok": False,
                "request_id": request_id,
                "graph_validation": graph_validation.to_dict(),
                "result": None,
            }
        try:
            result = run_unified_agent(UnifiedAgentRequest(
                input_kind="form",
                form_data=body.form_data,
                output_dir=artifact_root / "tasks" / request_id,
                compile_if_valid=True,
            ))
            return {
                "ok": result.ok,
                "request_id": request_id,
                "graph_validation": graph_validation.to_dict(),
                "result": result.to_dict(),
            }
        except Exception as exc:
            raise HTTPException(
                status_code=422,
                detail={"reason_code": "GRAPH_TASK_COMPILE_FAILED", "message": str(exc)},
            ) from exc

    @app.post("/tasks/compile-assembly")
    def compile_assembly_task(body: AssemblyCompileBody) -> dict[str, Any]:
        """Validate a registered multi-module assembly, then compile its parent TaskSpec.

        Signal edges may only reproduce bindings declared by the parent Capability
        contract. V7 permits only allow-listed, interface-compatible dependency
        substitutions or parent-managed internal insertions; the registered parent
        adapter remains the runtime owner and arbitrary module/class substitution is
        rejected.
        """
        request_id = uuid4().hex
        form_capability_id = str(
            body.form_data.get("capability_id")
            or ((body.form_data.get("model") or {}).get("capability_id"))
            or ""
        ).strip()
        validation = validate_assembly_graph(
            body.assembly_graph,
            expected_parent_capability_id=form_capability_id or None,
            require_all_bindings=body.require_all_bindings,
        )
        if not validation.ok:
            return {
                "ok": False,
                "request_id": request_id,
                "assembly_validation": validation.to_dict(),
                "result": None,
            }
        try:
            bound_form = copy.deepcopy(dict(body.form_data))
            metadata = dict(bound_form.get("metadata") or {})
            metadata["visual_assembly"] = assembly_runtime_metadata(body.assembly_graph, validation)
            bound_form["metadata"] = metadata
            result = run_unified_agent(UnifiedAgentRequest(
                input_kind="form",
                form_data=bound_form,
                output_dir=artifact_root / "tasks" / request_id,
                compile_if_valid=True,
            ))
            return {
                "ok": result.ok,
                "request_id": request_id,
                "assembly_validation": validation.to_dict(),
                "result": result.to_dict(),
            }
        except Exception as exc:
            raise HTTPException(
                status_code=422,
                detail={"reason_code": "ASSEMBLY_TASK_COMPILE_FAILED", "message": str(exc)},
            ) from exc

    @app.post("/tasks/validate")
    def validate_task(body: TaskBody) -> dict[str, Any]:
        try:
            canonical = canonicalize_task_spec(body.task_spec)
            validation = validate_task_spec(canonical)
            guards = evaluate_agent_guards(canonical)
            return {
                "ok": validation.ok and guards.ok,
                "task_spec": canonical,
                "validation": validation.to_dict(),
                "guards": guards.to_dict(),
            }
        except Exception as exc:
            raise HTTPException(status_code=422, detail={"reason_code": "TASK_VALIDATION_FAILED", "message": str(exc)}) from exc

    @app.post("/tasks/export-assembly-script")
    def export_assembly_script(body: AssemblyScriptExportBody) -> dict[str, Any]:
        """Export executable Python with the validated assembly graph embedded.

        The generated script re-validates the registered assembly before using
        the same trusted TaskSpec compiler/executor as ordinary capability code.
        """
        try:
            canonical = canonicalize_task_spec(body.task_spec)
            validation = validate_task_spec(canonical)
            guards = evaluate_agent_guards(canonical)
            if not validation.ok or not guards.ok:
                raise HTTPException(
                    status_code=422,
                    detail={
                        "reason_code": "ASSEMBLY_SCRIPT_TASKSPEC_INVALID",
                        "message": "TaskSpec must pass validation and guard checks before assembly script export.",
                        "validation": validation.to_dict(),
                        "guards": guards.to_dict(),
                    },
                )
            capability_id = str(
                canonical.get("capability_id")
                or ((canonical.get("model") or {}).get("capability_id"))
                or ""
            ).strip()
            assembly_validation = validate_assembly_graph(
                body.assembly_graph,
                expected_parent_capability_id=capability_id or None,
                require_all_bindings=body.require_all_bindings,
            )
            if not assembly_validation.ok:
                return {
                    "ok": False,
                    "assembly_validation": assembly_validation.to_dict(),
                    "assembly_task_binding": None,
                    "code": None,
                }
            task_binding = validate_assembly_task_spec_binding(canonical, body.assembly_graph, validation=assembly_validation)
            if not task_binding.get("ok"):
                return {
                    "ok": False,
                    "assembly_validation": assembly_validation.to_dict(),
                    "assembly_task_binding": task_binding,
                    "code": None,
                }

            from .script_exporter import export_assembly_python_runner

            request_id = uuid4().hex
            export_dir = artifact_root / "codegen" / request_id
            export_dir.mkdir(parents=True, exist_ok=True)
            spec_path = export_dir / "task_spec.json"
            assembly_path = export_dir / "assembly_graph.json"
            raw_task_id = str((canonical.get("task") or {}).get("id") or "assembly")
            safe_task_id = "".join(ch if (ch.isalnum() or ch in "-_.") else "_" for ch in raw_task_id).strip("._") or "assembly"
            safe_task_id = safe_task_id[:120]
            script_path = export_dir / f"{safe_task_id}_assembly.py"
            spec_path.write_text(json.dumps(canonical, indent=2, ensure_ascii=False), encoding="utf-8")
            assembly_path.write_text(json.dumps(body.assembly_graph, indent=2, ensure_ascii=False), encoding="utf-8")
            exported = export_assembly_python_runner(spec_path, script_path, assembly_graph=body.assembly_graph)
            code = exported.output_path.read_text(encoding="utf-8")
            return {
                "ok": True,
                "kind": "assembly-python",
                "filename": exported.output_path.name,
                "code": code,
                "assembly_validation": assembly_validation.to_dict(),
                "assembly_task_binding": task_binding,
                "provenance": {
                    "generator": "sat_sim.script_exporter",
                    "assembly_validator": "sat_sim.assembly_graph.validate_assembly_graph",
                    "simulation_port_schema": "sat-sim.simulation-ports.v1",
                    "port_contract_source": assembly_validation.port_contract_source,
                    "port_contract_fingerprint": assembly_validation.port_contract_fingerprint,
                    "solver_policies": list(assembly_validation.solver_policies),
                    "timing_policies": list(assembly_validation.timing_policies),
                    "module_replacement_schema": "sat-sim.module-replacements.v1",
                    "module_contract_fingerprint": assembly_validation.module_contract_fingerprint,
                    "replacement_count": assembly_validation.replacement_count,
                    "selected_modules": dict(assembly_validation.selected_modules or {}),
                    "arbitrary_python_accepted": False,
                    "arbitrary_module_substitution": False,
                    "constrained_module_substitution": True,
                    "runtime_owner": capability_id,
                },
            }
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(
                status_code=422,
                detail={"reason_code": "ASSEMBLY_SCRIPT_EXPORT_FAILED", "message": str(exc)},
            ) from exc

    @app.post("/tasks/export-script")
    def export_task_script(body: ScriptExportBody) -> dict[str, Any]:
        """Export deterministic, executable capability Python for a validated TaskSpec.

        The returned source is generated by the trusted script exporter.  This
        endpoint never accepts arbitrary Python source from the client.
        """
        try:
            canonical = canonicalize_task_spec(body.task_spec)
            validation = validate_task_spec(canonical)
            guards = evaluate_agent_guards(canonical)
            if not validation.ok or not guards.ok:
                raise HTTPException(
                    status_code=422,
                    detail={
                        "reason_code": "TASK_SCRIPT_EXPORT_VALIDATION_FAILED",
                        "message": "TaskSpec must pass validation and guard checks before script export.",
                        "validation": validation.to_dict(),
                        "guards": guards.to_dict(),
                    },
                )

            from .script_exporter import export_runner_script

            request_id = uuid4().hex
            export_dir = artifact_root / "codegen" / request_id
            export_dir.mkdir(parents=True, exist_ok=True)
            spec_path = export_dir / "task_spec.json"
            raw_task_id = str((canonical.get("task") or {}).get("id") or "simulation")
            safe_task_id = "".join(ch if (ch.isalnum() or ch in "-_.") else "_" for ch in raw_task_id).strip("._") or "simulation"
            safe_task_id = safe_task_id[:120]
            script_path = export_dir / f"{safe_task_id}.py"
            spec_path.write_text(json.dumps(canonical, indent=2, ensure_ascii=False), encoding="utf-8")
            exported = export_runner_script(spec_path, script_path, kind="capability-python")
            code = exported.output_path.read_text(encoding="utf-8")
            return {
                "ok": True,
                "request_id": request_id,
                "kind": exported.kind,
                "filename": exported.output_path.name,
                "code": code,
                "provenance": {
                    "generator": "sat_sim.script_exporter",
                    "arbitrary_python_accepted": False,
                    "task_spec_validated": True,
                },
            }
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(
                status_code=422,
                detail={"reason_code": "TASK_SCRIPT_EXPORT_FAILED", "message": str(exc)},
            ) from exc

    @app.post("/tasks/export-program")
    def export_visual_program(body: ProgramExportBody):
        """Export a runnable Visual Composer project bundle.

        The bundle contains only deterministic generated runner code plus the
        validated TaskSpec/assembly data and small launch helpers. It never
        accepts arbitrary Python source or unregistered module construction.
        The generated program expects the matching ``sat_sim`` runtime to be
        installed (normally the source environment that produced the bundle).
        """
        try:
            canonical = canonicalize_task_spec(body.task_spec)
            validation = validate_task_spec(canonical)
            guards = evaluate_agent_guards(canonical)
            if not validation.ok or not guards.ok:
                raise HTTPException(
                    status_code=422,
                    detail={
                        "reason_code": "PROGRAM_EXPORT_TASKSPEC_INVALID",
                        "message": "TaskSpec must pass validation and guard checks before program export.",
                        "validation": validation.to_dict(),
                        "guards": guards.to_dict(),
                    },
                )

            capability_id = str(
                canonical.get("capability_id")
                or ((canonical.get("model") or {}).get("capability_id"))
                or ""
            ).strip()
            if body.visual_graph is not None and body.assembly_graph is not None:
                raise HTTPException(
                    status_code=422,
                    detail={
                        "reason_code": "PROGRAM_EXPORT_MULTIPLE_GRAPH_SOURCES",
                        "message": "A program bundle may contain either visual_graph or assembly_graph, not both.",
                    },
                )
            visual_graph_validation = None
            if body.visual_graph is not None:
                visual_graph_validation = validate_visual_graph(
                    body.visual_graph,
                    expected_capability_id=capability_id or None,
                    require_code=True,
                    require_run=True,
                )
                if not visual_graph_validation.ok:
                    raise HTTPException(
                        status_code=422,
                        detail={
                            "reason_code": "PROGRAM_EXPORT_VISUAL_GRAPH_INVALID",
                            "message": "Visual graph must pass typed-port and topology validation before program export.",
                            "graph_validation": visual_graph_validation.to_dict(),
                        },
                    )

            assembly_validation = None
            assembly_task_binding = None
            if body.assembly_graph is not None:
                assembly_validation = validate_assembly_graph(
                    body.assembly_graph,
                    expected_parent_capability_id=capability_id or None,
                    require_all_bindings=body.require_all_bindings,
                )
                if not assembly_validation.ok:
                    raise HTTPException(
                        status_code=422,
                        detail={
                            "reason_code": "PROGRAM_EXPORT_ASSEMBLY_INVALID",
                            "message": "Assembly graph must pass validation before program export.",
                            "assembly_validation": assembly_validation.to_dict(),
                        },
                    )
                assembly_task_binding = validate_assembly_task_spec_binding(
                    canonical,
                    body.assembly_graph,
                    validation=assembly_validation,
                )
                if not assembly_task_binding.get("ok"):
                    raise HTTPException(
                        status_code=422,
                        detail={
                            "reason_code": "PROGRAM_EXPORT_ASSEMBLY_TASK_MISMATCH",
                            "message": "Assembly graph and TaskSpec module selections do not match.",
                            "assembly_task_binding": assembly_task_binding,
                        },
                    )

            from .script_exporter import export_assembly_python_runner, export_runner_script

            request_id = uuid4().hex
            export_dir = artifact_root / "programs" / request_id
            export_dir.mkdir(parents=True, exist_ok=True)
            raw_task_id = str((canonical.get("task") or {}).get("id") or "simulation")
            safe_task_id = "".join(ch if (ch.isalnum() or ch in "-_.") else "_" for ch in raw_task_id).strip("._") or "simulation"
            safe_task_id = safe_task_id[:96]
            bundle_name = f"{safe_task_id}_visual_program"
            bundle_root = export_dir / bundle_name
            bundle_root.mkdir(parents=True, exist_ok=True)

            spec_path = bundle_root / "task_spec.json"
            spec_path.write_text(json.dumps(canonical, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            if body.visual_graph is not None:
                (bundle_root / "visual_graph.json").write_text(
                    json.dumps(body.visual_graph, indent=2, ensure_ascii=False) + "\n",
                    encoding="utf-8",
                )
            runner_path = bundle_root / "run_simulation.py"
            if body.assembly_graph is not None:
                assembly_path = bundle_root / "assembly_graph.json"
                assembly_path.write_text(json.dumps(body.assembly_graph, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
                exported = export_assembly_python_runner(
                    spec_path,
                    runner_path,
                    assembly_graph=body.assembly_graph,
                )
                program_kind = "assembly-program"
            else:
                exported = export_runner_script(spec_path, runner_path, kind="capability-python")
                program_kind = "visual-flow-program" if body.visual_graph is not None else "capability-program"

            manifest = {
                "schema_version": "sat-sim.visual-program.v1",
                "kind": program_kind,
                "task_id": str((canonical.get("task") or {}).get("id") or ""),
                "capability_id": capability_id,
                "runner": exported.output_path.name,
                "task_spec": "task_spec.json",
                "visual_graph": "visual_graph.json" if body.visual_graph is not None else None,
                "assembly_graph": "assembly_graph.json" if body.assembly_graph is not None else None,
                "runtime_requirement": "matching satellite-simulation-platform / sat_sim environment",
                "arbitrary_python_accepted": False,
                "arbitrary_module_substitution": False,
            }
            if visual_graph_validation is not None:
                manifest["visual_graph_schema_version"] = str(body.visual_graph.get("schema_version") or "")
                manifest["visual_graph_node_count"] = visual_graph_validation.node_count
                manifest["visual_graph_edge_count"] = visual_graph_validation.edge_count
            if assembly_validation is not None:
                manifest["port_contract_fingerprint"] = assembly_validation.port_contract_fingerprint
                manifest["module_contract_fingerprint"] = assembly_validation.module_contract_fingerprint
                manifest["replacement_count"] = assembly_validation.replacement_count
                manifest["selected_modules"] = dict(assembly_validation.selected_modules or {})
                scopes = body.assembly_graph.get("scopes") if isinstance(body.assembly_graph, dict) else None
                scope_rows = [row for row in scopes if isinstance(row, dict)] if isinstance(scopes, list) else []
                observer_kinds = {"scope": 0, "display": 0, "workspace": 0}
                for observer in scope_rows:
                    kind = str(observer.get("kind") or "scope").lower()
                    if kind not in observer_kinds:
                        kind = "scope"
                    observer_kinds[kind] += 1
                manifest["observer_count"] = len(scope_rows)
                manifest["observer_scope_count"] = observer_kinds["scope"]
                manifest["observer_display_count"] = observer_kinds["display"]
                manifest["observer_workspace_count"] = observer_kinds["workspace"]
                manifest["observer_probe_count"] = sum(
                    len(scope.get("probes") or [])
                    for scope in scope_rows
                    if isinstance(scope.get("probes") or [], list)
                )
                manifest["observer_runtime_effect"] = "none"
            (bundle_root / "program_manifest.json").write_text(
                json.dumps(manifest, indent=2, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )

            readme = f"""# Visual Composer 可运行程序包

该目录由卫星仿真工作台确定性生成，入口为 `{exported.output_path.name}`。

## 运行

前提：当前 Python 环境已安装与导出端一致的 `sat_sim` / satellite-simulation-platform 运行时及其依赖。

Linux / macOS：

```bash
bash run.sh
```

Windows：

```bat
run.bat
```

或直接：

```bash
python {exported.output_path.name}
```

可以把运行参数直接透传给生成脚本，例如：

```bash
python {exported.output_path.name} --duration-s 600 --sample-s 10 --show-task-spec
```

## 文件

- `{exported.output_path.name}`：确定性生成的可执行 Python 入口；
- `task_spec.json`：生成时已校验的 Canonical TaskSpec；
- `program_manifest.json`：程序包来源、Capability 与合同指纹；
- `visual_graph.json`：任务流程模式程序包包含，保留类型化节点/连线工程源；
- `assembly_graph.json`：仅多模块装配程序包包含，保存物理装配以及 Scope / Display / To Workspace 等只读工程观察信息；运行前只对物理装配和模块选择执行可信校验；
- `run.sh` / `run.bat`：快捷启动脚本。

Scope / Display / To Workspace 等 observer 不会进入生成的物理 runner，也不会改变 TaskSpec、求解器或模块选择；它们只在工作台读取 Run Bundle telemetry。程序包不会包含用户提供的任意 Python，也不会允许绕过注册 Capability / module contract 动态导入任意类。
"""
            (bundle_root / "README.md").write_text(readme, encoding="utf-8")
            run_sh = bundle_root / "run.sh"
            run_sh.write_text(
                '#!/usr/bin/env bash\nset -euo pipefail\ncd "$(dirname "$0")"\nexec python3 run_simulation.py "$@"\n',
                encoding="utf-8",
            )
            try:
                run_sh.chmod(run_sh.stat().st_mode | 0o111)
            except OSError:
                pass
            (bundle_root / "run.bat").write_text(
                "@echo off\r\ncd /d %~dp0\r\npython run_simulation.py %*\r\n",
                encoding="utf-8",
            )

            archive_path = export_dir / f"{bundle_name}.zip"
            with zipfile.ZipFile(archive_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                for path in sorted(bundle_root.rglob("*")):
                    if path.is_file():
                        archive.write(path, arcname=str(Path(bundle_name) / path.relative_to(bundle_root)))
            return FileResponse(
                archive_path,
                filename=archive_path.name,
                media_type="application/zip",
                headers={
                    "X-Sat-Sim-Program-Kind": program_kind,
                    "X-Sat-Sim-Capability-Id": capability_id,
                },
            )
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(
                status_code=422,
                detail={"reason_code": "PROGRAM_EXPORT_FAILED", "message": str(exc)},
            ) from exc

    @app.post("/tasks/resolve")
    def resolve_task(body: TaskBody) -> dict[str, Any]:
        planning = plan_task_spec(body.task_spec)
        return {"ok": planning.ok, "planning": planning.to_dict()}

    @app.post("/tasks/plan")
    def plan_task(body: TaskBody) -> dict[str, Any]:
        planning = plan_task_spec(body.task_spec)
        return {"ok": planning.ok, "planning": planning.to_dict()}

    @app.get("/task-center/health")
    def task_center_health() -> dict[str, Any]:
        return {"ok": True, "task_center": task_center.health()}

    @app.get("/task-center/tasks")
    def task_center_tasks(
        limit: int = Query(default=100, ge=1, le=500),
        offset: int = Query(default=0, ge=0),
        status: str | None = Query(default=None),
        q: str | None = Query(default=None),
    ) -> dict[str, Any]:
        payload = task_center.list(limit=limit, offset=offset, status=status, query=q)
        for item in payload.get("tasks", []):
            run_id = item.get("last_run_id")
            if run_id:
                execution_snapshot(str(run_id))
        payload = task_center.list(limit=limit, offset=offset, status=status, query=q)
        return {"ok": True, **payload}

    @app.post("/task-center/tasks")
    def save_task_center_task(body: TaskCenterSaveBody) -> dict[str, Any]:
        try:
            canonical = canonicalize_task_spec(body.task_spec)
            if body.task_id and canonical["task"]["id"] != body.task_id:
                canonical["task"]["id"] = body.task_id
                canonical.setdefault("provenance", {}).setdefault("fields", {})["task.id"] = {
                    "source": "resolver_derived", "evidence": "Task center copy identity from the explicit task_id request parameter",
                }
            validation = validate_task_spec(canonical)
            record = task_center.save(
                canonical,
                task_id=body.task_id,
                name=body.name,
                status=body.status if not validation.ok else ("READY" if body.status.upper() == "DRAFT" else body.status),
                source=body.source,
                notes=body.notes,
                change_summary=body.change_summary,
                force_new_version=body.force_new_version,
            )
            return {"ok": True, "task": record.to_dict(), "validation": validation.to_dict()}
        except Exception as exc:
            raise HTTPException(status_code=422, detail={"reason_code": "TASK_CENTER_SAVE_FAILED", "message": str(exc)}) from exc

    @app.get("/task-center/tasks/{task_id}")
    def get_task_center_task(task_id: str) -> dict[str, Any]:
        record = task_center.get(task_id)
        if record is None:
            raise HTTPException(status_code=404, detail={"reason_code": "TASK_CENTER_TASK_NOT_FOUND"})
        if record.last_run_id:
            execution_snapshot(record.last_run_id)
            record = task_center.get(task_id) or record
        return {"ok": True, "task": record.to_dict()}

    @app.put("/task-center/tasks/{task_id}")
    def update_task_center_task(task_id: str, body: TaskCenterSaveBody) -> dict[str, Any]:
        try:
            canonical = canonicalize_task_spec(body.task_spec)
            validation = validate_task_spec(canonical)
            record = task_center.save(
                canonical,
                task_id=task_id,
                name=body.name,
                status=body.status if not validation.ok else ("READY" if body.status.upper() == "DRAFT" else body.status),
                source=body.source,
                notes=body.notes,
                change_summary=body.change_summary,
                force_new_version=body.force_new_version,
            )
            return {"ok": True, "task": record.to_dict(), "validation": validation.to_dict()}
        except Exception as exc:
            raise HTTPException(status_code=422, detail={"reason_code": "TASK_CENTER_UPDATE_FAILED", "message": str(exc)}) from exc

    @app.get("/task-center/tasks/{task_id}/versions")
    def task_center_versions(task_id: str, include_task_spec: bool = Query(default=False)) -> dict[str, Any]:
        if task_center.get(task_id) is None:
            raise HTTPException(status_code=404, detail={"reason_code": "TASK_CENTER_TASK_NOT_FOUND"})
        versions = task_center.list_versions(task_id, include_task_spec=include_task_spec)
        return {
            "ok": True,
            "task_id": task_id,
            "count": len(versions),
            "versions": [item.to_dict(include_task_spec=include_task_spec) for item in versions],
        }

    @app.get("/task-center/tasks/{task_id}/versions/{version}")
    def task_center_version(task_id: str, version: int) -> dict[str, Any]:
        item = task_center.get_version(task_id, version)
        if item is None:
            raise HTTPException(status_code=404, detail={"reason_code": "TASK_CENTER_VERSION_NOT_FOUND"})
        return {"ok": True, "version": item.to_dict()}

    @app.post("/task-center/tasks/{task_id}/versions/{version}/restore")
    def restore_task_center_version(task_id: str, version: int, body: TaskCenterVersionActionBody) -> dict[str, Any]:
        record = task_center.restore_version(task_id, version, change_summary=body.change_summary)
        if record is None:
            raise HTTPException(status_code=404, detail={"reason_code": "TASK_CENTER_VERSION_NOT_FOUND"})
        return {"ok": True, "task": record.to_dict()}

    @app.post("/task-center/tasks/{task_id}/versions/{version}/baseline")
    def baseline_task_center_version(task_id: str, version: int) -> dict[str, Any]:
        record = task_center.set_baseline(task_id, version)
        if record is None:
            raise HTTPException(status_code=404, detail={"reason_code": "TASK_CENTER_VERSION_NOT_FOUND"})
        return {"ok": True, "task": record.to_dict()}

    @app.get("/task-center/tasks/{task_id}/runs")
    def task_center_runs(task_id: str, limit: int = Query(default=100, ge=1, le=500)) -> dict[str, Any]:
        if task_center.get(task_id) is None:
            raise HTTPException(status_code=404, detail={"reason_code": "TASK_CENTER_TASK_NOT_FOUND"})
        rows = task_center.list_runs(task_id, limit=limit)
        for item in rows:
            execution_snapshot(item.run_id)
        rows = task_center.list_runs(task_id, limit=limit)
        return {"ok": True, "task_id": task_id, "count": len(rows), "runs": [item.to_dict() for item in rows]}

    @app.post("/task-center/tasks/{task_id}/clone")
    def clone_task_center_task(task_id: str, body: TaskCenterCloneBody) -> dict[str, Any]:
        record = task_center.clone(task_id, name=body.name)
        if record is None:
            raise HTTPException(status_code=404, detail={"reason_code": "TASK_CENTER_TASK_NOT_FOUND"})
        return {"ok": True, "task": record.to_dict()}

    @app.delete("/task-center/tasks/{task_id}")
    def delete_task_center_task(task_id: str) -> dict[str, Any]:
        deleted = task_center.delete(task_id)
        if not deleted:
            raise HTTPException(status_code=404, detail={"reason_code": "TASK_CENTER_TASK_NOT_FOUND"})
        return {"ok": True, "deleted": True, "task_id": task_id}

    @app.post("/task-center/tasks/{task_id}/run")
    def run_task_center_task(task_id: str, body: TaskCenterRunBody) -> dict[str, Any]:
        record = task_center.get(task_id)
        if record is None:
            raise HTTPException(status_code=404, detail={"reason_code": "TASK_CENTER_TASK_NOT_FOUND"})
        try:
            prepared = prepare_run(record.task_spec, output_root=run_root)
            state = submit_execution(
                prepared.run_id,
                prepared.bundle_root,
                prepared.execution_plan_sha256,
                body.max_attempts,
                body.hard_timeout,
            )
            task_center.mark_run(task_id, run_id=prepared.run_id, run_status=str(state.get("state") or "QUEUED"))
            return {"ok": True, "prepared_run": prepared.model_dump(mode="json"), "execution_state": state}
        except Exception as exc:
            raise HTTPException(status_code=422, detail={"reason_code": "TASK_CENTER_RUN_FAILED", "message": str(exc)}) from exc

    @app.get("/queue/health")
    def queue_health() -> dict[str, Any]:
        return {"ok": True, "queue": execution_queue.health(), "workers": execution_queue.list_workers()}

    @app.get("/workers")
    def workers() -> dict[str, Any]:
        return {"ok": True, "workers": execution_queue.list_workers(), "protocol_version": REMOTE_WORKER_PROTOCOL_VERSION}

    @app.get("/queue/jobs")
    def queue_jobs(
        limit: int = Query(default=100, ge=1, le=500),
        offset: int = Query(default=0, ge=0),
        state: str | None = Query(default=None),
    ) -> dict[str, Any]:
        states = [item.strip() for item in state.split(",")] if state else None
        payload = execution_queue.list_jobs(limit=limit, offset=offset, states=states)
        payload["jobs"] = [_public_queue_job(item) for item in payload.get("jobs", [])]
        return {"ok": True, **payload}

    @app.get("/queue/jobs/{job_id}")
    def queue_job(job_id: str) -> dict[str, Any]:
        job = execution_queue.get(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail={"reason_code": "QUEUE_JOB_NOT_FOUND"})
        return {"ok": True, "job": _public_queue_job(job.to_dict()), "events": execution_queue.events(job_id)}

    def _bound_remote_job(request: Request, worker_id: str, job_id: str):
        try:
            _assert_remote_worker_binding(request, worker_id)
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail={"reason_code": "REMOTE_WORKER_BINDING_DENIED", "message": str(exc)}) from exc
        job = execution_queue.get(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail={"reason_code": "QUEUE_JOB_NOT_FOUND"})
        if job.worker_id != worker_id:
            raise HTTPException(status_code=409, detail={"reason_code": "REMOTE_WORKER_LEASE_NOT_OWNED"})
        return job

    @app.post("/remote-workers/{worker_id}/register")
    def remote_worker_register(worker_id: str, body: RemoteWorkerRegisterBody, request: Request) -> dict[str, Any]:
        try:
            _assert_remote_worker_binding(request, worker_id)
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail={"reason_code": "REMOTE_WORKER_BINDING_DENIED", "message": str(exc)}) from exc
        capabilities = dict(body.capabilities)
        capabilities["remote"] = True
        capabilities["protocol_version"] = REMOTE_WORKER_PROTOCOL_VERSION
        execution_queue.register_worker(worker_id, capabilities=capabilities, worker_host=body.worker_host)
        return {"ok": True, "worker_id": worker_id, "protocol_version": REMOTE_WORKER_PROTOCOL_VERSION}

    @app.post("/remote-workers/{worker_id}/claim")
    def remote_worker_claim(worker_id: str, body: RemoteWorkerClaimBody, request: Request) -> dict[str, Any]:
        try:
            _assert_remote_worker_binding(request, worker_id)
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail={"reason_code": "REMOTE_WORKER_BINDING_DENIED", "message": str(exc)}) from exc
        workers_by_id = {item["worker_id"]: item for item in execution_queue.list_workers()}
        worker = workers_by_id.get(worker_id)
        if worker is None:
            raise HTTPException(status_code=409, detail={"reason_code": "REMOTE_WORKER_NOT_REGISTERED"})
        job = execution_queue.claim_next(
            worker_id=worker_id,
            worker_host=str(worker.get("worker_host") or "remote"),
            lease_seconds=body.lease_seconds,
        )
        execution_queue.heartbeat_worker(worker_id)
        return {
            "ok": True,
            "claimed": job is not None,
            "job": _public_queue_job(job.to_dict()) if job else None,
            "protocol_version": REMOTE_WORKER_PROTOCOL_VERSION,
        }

    @app.post("/remote-workers/{worker_id}/jobs/{job_id}/start")
    def remote_worker_start(worker_id: str, job_id: str, body: RemoteWorkerStateBody, request: Request) -> dict[str, Any]:
        job = _bound_remote_job(request, worker_id, job_id)
        running = execution_queue.mark_running(
            job.job_id,
            worker_id=worker_id,
            pid=body.pid,
            lease_seconds=body.lease_seconds,
            worker_host=job.worker_host,
        )
        return {"ok": running.state == "RUNNING", "job": _public_queue_job(running.to_dict())}

    @app.post("/remote-workers/{worker_id}/jobs/{job_id}/heartbeat")
    def remote_worker_heartbeat(worker_id: str, job_id: str, body: RemoteWorkerStateBody, request: Request) -> dict[str, Any]:
        job = _bound_remote_job(request, worker_id, job_id)
        owns = execution_queue.heartbeat(
            job.job_id,
            worker_id=worker_id,
            pid=body.pid,
            lease_seconds=body.lease_seconds,
        )
        execution_queue.heartbeat_worker(worker_id)
        current = execution_queue.get(job.job_id)
        return {"ok": owns, "owns_lease": owns, "job": _public_queue_job(current.to_dict()) if current else None}

    @app.get("/remote-workers/{worker_id}/jobs/{job_id}/bundle")
    def remote_worker_bundle(worker_id: str, job_id: str, request: Request):
        job = _bound_remote_job(request, worker_id, job_id)
        if job.state not in {"CLAIMED", "RUNNING", "CANCEL_REQUESTED"}:
            raise HTTPException(status_code=409, detail={"reason_code": "REMOTE_BUNDLE_STATE_INVALID"})
        exchange = artifact_root / "remote_exchange"
        exchange.mkdir(parents=True, exist_ok=True)
        archive = Path(tempfile.mkstemp(prefix=f"{job.job_id}-", suffix=".zip", dir=exchange)[1])
        try:
            build_bundle_archive(job.bundle_root, archive)
        except Exception:
            archive.unlink(missing_ok=True)
            raise
        return FileResponse(
            archive,
            media_type="application/zip",
            filename=f"{job.run_id}.prepared.zip",
            headers={"X-Sat-Sim-Protocol": REMOTE_WORKER_PROTOCOL_VERSION},
            background=BackgroundTask(archive.unlink, missing_ok=True),
        )

    @app.post("/remote-workers/{worker_id}/jobs/{job_id}/result")
    async def remote_worker_result(worker_id: str, job_id: str, request: Request) -> dict[str, Any]:
        job = _bound_remote_job(request, worker_id, job_id)
        if request.headers.get("X-Sat-Sim-Protocol") != REMOTE_WORKER_PROTOCOL_VERSION:
            raise HTTPException(status_code=409, detail={"reason_code": "REMOTE_WORKER_PROTOCOL_MISMATCH"})
        exchange = artifact_root / "remote_exchange"
        exchange.mkdir(parents=True, exist_ok=True)
        temp_zip = Path(tempfile.mkstemp(prefix=f"{job.job_id}-result-", suffix=".zip", dir=exchange)[1])
        size = 0
        staged_parent: Path | None = None
        try:
            with temp_zip.open("wb") as handle:
                async for chunk in request.stream():
                    size += len(chunk)
                    if size > remote_upload_limit:
                        raise HTTPException(status_code=413, detail={"reason_code": "REMOTE_RESULT_TOO_LARGE"})
                    handle.write(chunk)
            staged_parent = Path(tempfile.mkdtemp(prefix=f".{job.run_id}.remote-stage-", dir=Path(job.bundle_root).parent))
            staged_root = staged_parent / job.run_id
            safe_extract_bundle_archive(temp_zip, staged_root)
            result = validate_remote_result_bundle(
                staged_root,
                expected_run_id=job.run_id,
                expected_plan_sha256=job.execution_plan_sha256,
            )
            installed = install_remote_result_bundle(staged_root, job.bundle_root)
            shutil.rmtree(staged_parent, ignore_errors=True)
            staged_parent = None
            finished = execution_queue.finish(
                job.job_id,
                state=result["state"],
                return_code=result.get("return_code"),
                validation_result=result.get("validation_result"),
                error=None if result["state"] == "SUCCEEDED" else result.get("terminal_reason_code"),
                worker_id=worker_id,
            )
            return {
                "ok": result["state"] == "SUCCEEDED" and result.get("validation_result") == "PASS",
                "job": _public_queue_job(finished.to_dict()),
                "result": result,
                "bundle_ref": installed.name,
            }
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(status_code=422, detail={"reason_code": "REMOTE_RESULT_REJECTED", "message": str(exc)}) from exc
        finally:
            temp_zip.unlink(missing_ok=True)
            if staged_parent is not None:
                shutil.rmtree(staged_parent, ignore_errors=True)

    @app.get("/logs")
    def workbench_logs(
        offset: int = Query(default=0, ge=0),
        limit: int = Query(default=200, ge=1, le=2000),
        level: str | None = Query(default=None),
        category: str | None = Query(default=None),
        search: str | None = Query(default=None),
    ) -> dict[str, Any]:
        return {"ok": True, "logs": workbench_log.query(offset=offset, limit=limit, level=level, category=category, search=search)}

    @app.get("/logs/download")
    def download_workbench_logs():
        if not workbench_log.path.is_file():
            workbench_log.append(category="system", event="log_initialized", message="Workbench log initialized")
        return FileResponse(workbench_log.path, filename="sat_sim_workbench.jsonl", media_type="application/x-ndjson")

    @app.get("/diagnostics/pipelines")
    def diagnostic_pipelines() -> dict[str, Any]:
        bundle = build_astrograph_diagnostic_mapping_bundle()
        return {
            "ok": True,
            "runtime_contract": bundle.get("runtime_contract"),
            "pipelines": [item.to_dict() for item in list_diagnostic_pipelines()],
            "mappings": bundle.get("mappings"),
        }

    @app.get("/diagnostics/pipelines/{fault_id}")
    def diagnostic_pipeline(fault_id: str) -> dict[str, Any]:
        try:
            return {"ok": True, "mapping": get_astrograph_diagnostic_mapping(fault_id)}
        except KeyError as exc:
            raise HTTPException(status_code=404, detail={"reason_code": "DIAGNOSTIC_PIPELINE_NOT_FOUND", "message": str(exc)}) from exc

    @app.post("/diagnostics/pipelines/{fault_id}/execute")
    def execute_diagnostic_pipeline(fault_id: str, body: DiagnosticPipelineExecuteBody) -> dict[str, Any]:
        try:
            fault_root = _safe_diagnostic_case(diagnostic_root, body.fault_case_id)
            nominal_root = _safe_diagnostic_case(diagnostic_root, body.nominal_case_id)
            runtime = DiagnosticPipelineExecutor().execute(
                fault_root=fault_root,
                nominal_root=nominal_root,
                fault_id=fault_id,
                external_stage_outputs=body.external_stage_outputs,
                persist=body.persist,
            )
            return {
                "ok": runtime.get("execution_status") not in {"BLOCKED_PIPELINE_STATUS", "REJECTED_LOCAL_EVIDENCE"},
                "runtime": runtime,
            }
        except KeyError as exc:
            raise HTTPException(status_code=404, detail={"reason_code": "DIAGNOSTIC_PIPELINE_NOT_FOUND", "message": str(exc)}) from exc
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail={"reason_code": "DIAGNOSTIC_CASE_NOT_FOUND", "message": str(exc)}) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail={"reason_code": "DIAGNOSTIC_PIPELINE_REQUEST_INVALID", "message": str(exc)}) from exc

    @app.get("/diagnostics/summary")
    def diagnostics_summary() -> dict[str, Any]:
        doctor = run_environment_doctor(
            runs_root=run_root, artifacts_root=artifact_root, strict_assets=False, require_api=True, smoke=True,
        )
        return {
            "ok": doctor.ok,
            "schema_version": "release.diagnostic-summary.v1",
            "doctor": doctor.model_dump(mode="json"),
            "queue": execution_queue.health(),
            "task_center": task_center.health(),
            "experiments": experiment_store.health(),
            "providers": provider_registry().catalog(live_probe=False),
            "logs": workbench_log.query(limit=50),
        }

    @app.get("/diagnostics/bundle")
    def diagnostic_bundle(run_id: str | None = Query(default=None)):
        run_path = None
        if run_id:
            try:
                run_path = _safe_bundle(run_root, run_id)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            if not run_path.exists():
                raise HTTPException(status_code=404, detail="run not found")
        output = artifact_root / "diagnostics" / f"sat_sim_diagnostic_{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}_{uuid4().hex[:8]}.zip"
        path = create_diagnostic_bundle(
            output,
            release=release_manifest(),
            health=health(),
            provider_catalog=provider_registry().catalog(live_probe=False),
            task_center_health=task_center.health(),
            experiment_health=experiment_store.health(),
            queue_health=execution_queue.health(),
            log_text=workbench_log.tail_text(max_lines=500),
            audit_log_path=audit_logger.path,
            run_root=run_path,
        )
        workbench_log.append(category="diagnostic", event="bundle_created", message="Diagnostic bundle created", details={"run_id": run_id, "file_name": path.name})
        return FileResponse(path, filename=path.name, media_type="application/zip")

    @app.post("/experience-lessons/compile")
    def compile_experience_lesson(
        body: ExperienceLessonCompileBody,
        request: Request,
    ) -> dict[str, Any]:
        try:
            lesson, created = experience_lessons.compile(
                body.experience_ids,
                scope=ExperienceScope(
                    tenant_id=body.tenant_id,
                    project_id=body.project_id,
                ),
                actor=request_actor(request),
            )
            return {
                "ok": True,
                "created": created,
                "lesson": lesson.model_dump(mode="json"),
            }
        except (KeyError, ValueError) as exc:
            raise HTTPException(
                status_code=422,
                detail={"reason_code": "LESSON_COMPILE_REJECTED", "message": str(exc)},
            ) from exc

    @app.post("/experience-lessons/evaluation-artifacts")
    def store_experience_evaluation_artifact(
        body: ExperienceEvaluationArtifactBody,
    ) -> dict[str, Any]:
        encoded = json.dumps(
            body.payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        if len(encoded) > 2 * 1024 * 1024:
            raise HTTPException(
                status_code=413,
                detail={
                    "reason_code": "EVALUATION_ARTIFACT_TOO_LARGE",
                    "message": "evaluation artifact JSON exceeds 2 MiB",
                },
            )
        digest = experience_lessons.store_evaluation_artifact(body.payload)
        return {
            "ok": True,
            "schema_version": "sat-sim.evaluation-artifact.v1",
            "sha256": digest,
            "size_bytes": len(encoded),
            "content_type": "application/json",
        }

    @app.post("/experience-lessons/{lesson_id}/evaluate")
    def evaluate_experience_lesson(
        lesson_id: str,
        body: ExperienceLessonEvaluateBody,
        request: Request,
    ) -> dict[str, Any]:
        try:
            evaluation = experience_lessons.evaluate(
                lesson_id,
                scope=ExperienceScope(
                    tenant_id=body.tenant_id,
                    project_id=body.project_id,
                ),
                evaluator=request_actor(request),
                held_out_case_ids=body.held_out_case_ids,
                baseline_metrics=body.baseline_metrics,
                candidate_metrics=body.candidate_metrics,
                evaluation_evidence=body.evaluation_evidence,
                require_evidence_objects=body.require_evidence_objects,
            )
            return {"ok": True, "evaluation": evaluation}
        except KeyError as exc:
            raise HTTPException(
                status_code=404,
                detail={"reason_code": "LESSON_NOT_FOUND"},
            ) from exc
        except ValueError as exc:
            raise HTTPException(
                status_code=422,
                detail={"reason_code": "LESSON_EVALUATION_REJECTED", "message": str(exc)},
            ) from exc

    @app.post("/experience-lessons/{lesson_id}/review")
    def review_experience_lesson(
        lesson_id: str,
        body: ExperienceLessonReviewBody,
        request: Request,
    ) -> dict[str, Any]:
        try:
            lesson = experience_lessons.review(
                lesson_id,
                scope=ExperienceScope(
                    tenant_id=body.tenant_id,
                    project_id=body.project_id,
                ),
                reviewer=request_actor(request),
                decision=body.decision,
                reason=body.reason,
            )
            return {"ok": True, "lesson": lesson.model_dump(mode="json")}
        except KeyError as exc:
            raise HTTPException(
                status_code=404,
                detail={"reason_code": "LESSON_NOT_FOUND"},
            ) from exc
        except (ValueError, sqlite3.IntegrityError) as exc:
            raise HTTPException(
                status_code=422,
                detail={"reason_code": "LESSON_REVIEW_REJECTED", "message": str(exc)},
            ) from exc

    @app.post("/experience-lessons/{lesson_id}/revoke")
    def revoke_experience_lesson(
        lesson_id: str,
        body: ExperienceRevokeBody,
        request: Request,
    ) -> dict[str, Any]:
        try:
            lesson = experience_lessons.revoke(
                lesson_id,
                scope=ExperienceScope(
                    tenant_id=body.tenant_id,
                    project_id=body.project_id,
                ),
                actor=request_actor(request),
                reason=body.reason,
            )
            return {"ok": True, "lesson": lesson.model_dump(mode="json")}
        except KeyError as exc:
            raise HTTPException(
                status_code=404,
                detail={"reason_code": "LESSON_NOT_FOUND"},
            ) from exc
        except ValueError as exc:
            raise HTTPException(
                status_code=422,
                detail={"reason_code": "LESSON_REVOKE_REJECTED", "message": str(exc)},
            ) from exc

    @app.get("/experience-lessons/retrieval-events")
    def list_experience_lesson_retrieval_events(
        tenant_id: str = Query(min_length=1, max_length=128),
        project_id: str = Query(min_length=1, max_length=128),
        limit: int = Query(default=100, ge=1, le=10_000),
    ) -> dict[str, Any]:
        events = experience_lessons.list_retrieval_events(
            scope=ExperienceScope(tenant_id=tenant_id, project_id=project_id),
            limit=limit,
        )
        return {"ok": True, "count": len(events), "events": events}

    @app.get("/experience-lessons")
    def retrieve_experience_lessons(
        tenant_id: str = Query(min_length=1, max_length=128),
        project_id: str = Query(min_length=1, max_length=128),
        capability_id: str = Query(min_length=1),
        mode: str | None = Query(default=None),
        effect: str | None = Query(default=None),
        task_spec_version: str = Query(default="1.0.0"),
        limit: int = Query(default=10, ge=1, le=100),
    ) -> dict[str, Any]:
        lessons = experience_lessons.retrieve_approved(
            scope=ExperienceScope(tenant_id=tenant_id, project_id=project_id),
            capability_id=capability_id,
            mode=mode,
            effect=effect,
            task_spec_version=task_spec_version,
            limit=limit,
        )
        return {
            "ok": True,
            "count": len(lessons),
            "lessons": [lesson.model_dump(mode="json") for lesson in lessons],
        }

    @app.post("/experience-lessons/snapshots")
    def create_experience_lesson_snapshot(
        body: ExperienceLessonScopeBody,
        request: Request,
    ) -> dict[str, Any]:
        snapshot = experience_lessons.create_snapshot(
            scope=ExperienceScope(
                tenant_id=body.tenant_id,
                project_id=body.project_id,
            ),
            actor=request_actor(request),
        )
        return {"ok": True, "snapshot": snapshot}

    @app.post("/experience-lessons/reuse")
    def configure_experience_lesson_reuse(
        body: ExperienceLessonReuseBody,
        request: Request,
    ) -> dict[str, Any]:
        experience_lessons.set_reuse_enabled(
            scope=ExperienceScope(
                tenant_id=body.tenant_id,
                project_id=body.project_id,
            ),
            enabled=body.enabled,
            actor=request_actor(request),
        )
        return {"ok": True, "enabled": body.enabled}

    @app.post("/experience-lessons/rollback")
    def rollback_experience_lesson_snapshot(
        body: ExperienceLessonRollbackBody,
        request: Request,
    ) -> dict[str, Any]:
        try:
            experience_lessons.rollback_snapshot(
                body.snapshot_id,
                scope=ExperienceScope(
                    tenant_id=body.tenant_id,
                    project_id=body.project_id,
                ),
                actor=request_actor(request),
            )
            return {"ok": True, "active_snapshot_id": body.snapshot_id}
        except KeyError as exc:
            raise HTTPException(
                status_code=404,
                detail={"reason_code": "LESSON_SNAPSHOT_NOT_FOUND"},
            ) from exc

    @app.get("/experiences")
    def search_experiences(
        request: Request,
        tenant_id: str = Query(min_length=1, max_length=128),
        project_id: str = Query(min_length=1, max_length=128),
        capability_id: str | None = Query(default=None),
        mode: str | None = Query(default=None),
        effect: str | None = Query(default=None),
        error_code: str | None = Query(default=None),
        validation_result: str | None = Query(default=None),
        trust_level: Literal["raw", "verified", "approved", "revoked"] | None = Query(default=None),
        include_revoked: bool = Query(default=False),
        limit: int = Query(default=100, ge=1, le=10_000),
    ) -> dict[str, Any]:
        scope = ExperienceScope(tenant_id=tenant_id, project_id=project_id)
        records = experience_store.search(
            scope=scope,
            capability_id=capability_id,
            mode=mode,
            effect=effect,
            error_code=error_code,
            validation_result=validation_result,
            trust_level=trust_level,
            include_revoked=include_revoked,
            limit=limit,
            actor=request_actor(request),
        )
        return {"ok": True, "count": len(records), "experiences": records}

    @app.post("/experiences/capture-run")
    def capture_run_experience(body: ExperienceCaptureBody, request: Request) -> dict[str, Any]:
        try:
            bundle = _safe_bundle(run_root, body.run_id)
            if not bundle.is_dir():
                raise FileNotFoundError(body.run_id)
            record, created = experience_store.capture_run_bundle(
                bundle,
                request_text=body.request_text,
                scope=ExperienceScope(
                    tenant_id=body.tenant_id,
                    project_id=body.project_id,
                ),
                actor=request_actor(request),
                model_identity=body.model_identity,
                feedback=body.feedback,
                environment_tags=body.environment_tags,
            )
            return {
                "ok": True,
                "created": created,
                "experience": record.model_dump(mode="json"),
            }
        except FileNotFoundError as exc:
            raise HTTPException(
                status_code=404,
                detail={"reason_code": "RUN_NOT_FOUND", "message": str(exc)},
            ) from exc
        except (ValueError, KeyError) as exc:
            raise HTTPException(
                status_code=422,
                detail={"reason_code": "EXPERIENCE_CAPTURE_REJECTED", "message": str(exc)},
            ) from exc

    @app.get("/experiences/{experience_id}/verify")
    def verify_experience(
        experience_id: str,
        request: Request,
        tenant_id: str = Query(min_length=1, max_length=128),
        project_id: str = Query(min_length=1, max_length=128),
    ) -> dict[str, Any]:
        try:
            result = experience_store.verify(
                experience_id,
                scope=ExperienceScope(tenant_id=tenant_id, project_id=project_id),
                actor=request_actor(request),
            )
            return {"ok": bool(result["ok"]), "verification": result}
        except KeyError as exc:
            raise HTTPException(
                status_code=404,
                detail={"reason_code": "EXPERIENCE_NOT_FOUND"},
            ) from exc

    @app.get("/experiences/{experience_id}")
    def get_experience(
        experience_id: str,
        request: Request,
        tenant_id: str = Query(min_length=1, max_length=128),
        project_id: str = Query(min_length=1, max_length=128),
    ) -> dict[str, Any]:
        try:
            record = experience_store.get(
                experience_id,
                scope=ExperienceScope(tenant_id=tenant_id, project_id=project_id),
                actor=request_actor(request),
            )
            return {"ok": True, "experience": record.model_dump(mode="json")}
        except KeyError as exc:
            raise HTTPException(
                status_code=404,
                detail={"reason_code": "EXPERIENCE_NOT_FOUND"},
            ) from exc

    @app.post("/experiences/{experience_id}/revoke")
    def revoke_experience(
        experience_id: str,
        body: ExperienceRevokeBody,
        request: Request,
    ) -> dict[str, Any]:
        try:
            experience_store.revoke(
                experience_id,
                scope=ExperienceScope(
                    tenant_id=body.tenant_id,
                    project_id=body.project_id,
                ),
                actor=request_actor(request),
                reason=body.reason,
            )
            return {"ok": True, "experience_id": experience_id, "revoked": True}
        except KeyError as exc:
            raise HTTPException(
                status_code=404,
                detail={"reason_code": "EXPERIENCE_NOT_FOUND"},
            ) from exc

    @app.get("/runs")
    def list_runs(
        limit: int = Query(default=30, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
        status: str | None = Query(default=None),
    ) -> dict[str, Any]:
        return {"ok": True, **_run_list_payload(run_root, limit=limit, offset=offset, status=status)}

    @app.post("/runs")
    def create_run(body: RunCreateBody) -> dict[str, Any]:
        try:
            canonical = canonicalize_task_spec(body.task_spec)
            source = validate_task_source(artifact_root, body.source_request_id, canonical) if body.source_request_id is not None else None
            task_record = task_center.save(
                canonical,
                status="QUEUED" if body.execute else "READY",
                source="run_submission",
            )
            prepared = prepare_run(
                canonical,
                output_root=run_root,
                run_id=body.run_id,
                supersedes_run_id=body.supersedes_run_id,
                source_request_id=source["request_id"] if source else None,
            )
            payload: dict[str, Any] = {
                "ok": True,
                "prepared_run": prepared.model_dump(mode="json"),
                "task_center_task": task_record.to_dict(include_task_spec=False),
            }
            if body.execute and body.execution_mode == "async":
                payload["execution_state"] = submit_execution(
                    prepared.run_id,
                    prepared.bundle_root,
                    prepared.execution_plan_sha256,
                    body.max_attempts,
                    body.hard_timeout,
                )
                task_center.mark_run(
                    task_record.task_id,
                    run_id=prepared.run_id,
                    run_status=str(payload["execution_state"].get("state") or "QUEUED"),
                )
            elif body.execute:
                executed = execute_prepared_run(
                    prepared.bundle_root,
                    expected_plan_sha256=prepared.execution_plan_sha256,
                    max_attempts=body.max_attempts,
                    hard_timeout=body.hard_timeout,
                )
                payload["execution"] = executed.model_dump(mode="json")
                payload["ok"] = executed.run_record.status.value == "SUCCEEDED" and executed.validation.result.value == "PASS"
                task_center.mark_run(
                    task_record.task_id,
                    run_id=prepared.run_id,
                    run_status=executed.run_record.status.value,
                    validation_result=executed.validation.result.value,
                )
            return payload
        except TaskSourceValidationError as exc:
            raise HTTPException(status_code=409, detail={"reason_code": exc.reason_code, "message": str(exc)}) from exc
        except Exception as exc:
            raise HTTPException(status_code=422, detail={"reason_code": "RUN_CREATE_FAILED", "message": str(exc)}) from exc

    @app.post("/runs/{run_id}/execute")
    def execute_run(run_id: str, body: RunExecuteBody) -> dict[str, Any]:
        try:
            root = _safe_bundle(run_root, run_id)
            if not root.exists():
                raise HTTPException(status_code=404, detail="run not found")
            executed = execute_prepared_run(
                root,
                expected_plan_sha256=body.execution_plan_sha256,
                max_attempts=body.max_attempts,
                hard_timeout=body.hard_timeout,
            )
            ok = executed.run_record.status.value == "SUCCEEDED" and executed.validation.result.value == "PASS"
            return {"ok": ok, "execution": executed.model_dump(mode="json")}
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(status_code=422, detail={"reason_code": "RUN_EXECUTION_FAILED", "message": str(exc)}) from exc

    @app.post("/runs/{run_id}/execute-async")
    def execute_run_async(run_id: str, body: RunExecuteBody) -> dict[str, Any]:
        try:
            root = _safe_bundle(run_root, run_id)
            if not root.exists():
                raise HTTPException(status_code=404, detail="run not found")
            state = submit_execution(
                run_id,
                str(root),
                body.execution_plan_sha256,
                body.max_attempts,
                body.hard_timeout,
            )
            return {"ok": True, "execution_state": state}
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(
                status_code=422,
                detail={"reason_code": "RUN_ASYNC_SUBMIT_FAILED", "message": str(exc)},
            ) from exc

    @app.get("/runs/{run_id}/execution")
    def get_execution_state(run_id: str) -> dict[str, Any]:
        state = execution_snapshot(run_id)
        if state["state"] == "NOT_FOUND":
            raise HTTPException(status_code=404, detail="run not found")
        return {"ok": True, "execution_state": state}

    @app.post("/runs/{run_id}/cancel")
    def cancel_run(run_id: str, body: CancelBody) -> dict[str, Any]:
        try:
            root = _safe_bundle(run_root, run_id)
            if not root.exists():
                raise HTTPException(status_code=404, detail="run not found")
            path = request_cancel(root, reason=body.reason)
            job, cancelled_before_start = execution_queue.request_cancel(run_id=run_id, reason=body.reason)
            state = _public_queue_job(job.to_dict()) if job is not None else {
                "run_id": run_id,
                "state": "CANCEL_REQUESTED",
                "cancel_requested_at": now_iso(),
                "cancel_reason": body.reason,
                "persistent": True,
            }
            return {
                "ok": True,
                "cancel_request": str(path.relative_to(root)),
                "cancelled_before_start": cancelled_before_start,
                "execution_state": state,
            }
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(status_code=422, detail={"reason_code": "RUN_CANCEL_FAILED", "message": str(exc)}) from exc

    @app.get("/runs/{run_id}")
    def get_run(run_id: str) -> dict[str, Any]:
        try:
            root = _safe_bundle(run_root, run_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if not root.exists():
            raise HTTPException(status_code=404, detail="run not found")
        return {"ok": True, "run": _run_payload(root)}

    def _evaluation_principal_id(request: Request) -> str:
        principal = getattr(request.state, "principal", None)
        principal_id = getattr(principal, "principal_id", None)
        if not isinstance(principal_id, str) or not principal_id:
            raise HTTPException(status_code=401, detail={"reason_code": "AUTHENTICATION_REQUIRED"})
        return principal_id

    def _evaluation_tree() -> dict[str, Any]:
        from .workbench_catalog import workbench_presentation_catalog
        from .workbench_scene_catalog import build_scene_catalog
        from .workbench_object_tree import build_object_tree

        if interactive_manager is None:
            policy = {"enabled": False, "creation": []}
        else:
            from .interactive.runtime_factory import runtime_capability_catalog
            policy = runtime_capability_catalog()
            policy["enabled"] = True
        scene = build_scene_catalog(workbench_presentation_catalog(), policy)
        schemas = {
            item["execution_capability_id"]: capability_form_schema(item["execution_capability_id"])
            for item in scene["objects"] if item.get("execution_capability_id")
        }
        return build_object_tree(scene, schemas)

    def _evaluation_run(run_id: str) -> dict[str, Any]:
        from .evaluation_service import inspect_evaluation_run
        try:
            root = _safe_bundle(run_root, run_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail={"reason_code": "INVALID_RUN_ID"}) from exc
        try:
            return inspect_evaluation_run(root, run_id)
        except ValueError as exc:
            reason = getattr(exc, "reason_code", str(exc))
            status = int(getattr(exc, "status_code", 409))
            raise HTTPException(status_code=status, detail={"reason_code": reason}) from exc

    @app.get("/runs/{run_id}/evaluation-sources")
    def get_evaluation_sources(run_id: str) -> dict[str, Any]:
        from .evaluation_service import evaluation_source_definitions, inspect_recorded_sources

        run = _evaluation_run(run_id)
        definitions = evaluation_source_definitions(_evaluation_tree(), run["capability_id"])
        sources = inspect_recorded_sources(run, definitions)
        time_range = next((row["time_range_s"] for row in sources if row.get("time_range_s")), None)
        return {
            "ok": True, "schema_version": "evaluation-sources.v1", "run_id": run_id,
            "run_status": run["run_status"], "validation_result": run["validation_result"],
            "sealed": True, "time_range_s": time_range, "sources": sources,
        }

    @app.post("/runs/{run_id}/evaluations")
    def create_run_evaluation(run_id: str, body: EvaluationPlanBody, request: Request):
        from .evaluation_service import (
            EvaluationRunError, build_recorded_evaluation,
            evaluation_source_definitions, inspect_recorded_sources,
        )
        from .evaluation_store import EvaluationStoreConflict

        principal_id = _evaluation_principal_id(request)
        run = _evaluation_run(run_id)
        definitions = evaluation_source_definitions(_evaluation_tree(), run["capability_id"])
        sources = inspect_recorded_sources(run, definitions)
        try:
            report, resolved_plan = build_recorded_evaluation(run, sources, body.model_dump(mode="json"))
            stored, created = evaluation_store.save(
                principal_id=principal_id, report=report, plan=resolved_plan,
            )
        except EvaluationRunError as exc:
            raise HTTPException(status_code=exc.status_code, detail={"reason_code": exc.reason_code}) from exc
        except EvaluationStoreConflict as exc:
            raise HTTPException(status_code=409, detail={"reason_code": str(exc)}) from exc
        audit_logger.log({
            "event": "evaluation_report_created" if created else "evaluation_report_reused",
            "principal_id": principal_id, "run_id": run_id,
            "report_id": stored["report"]["report_id"],
            "metric_count": len(stored["report"].get("metrics", [])),
        })
        return CanonicalJSONResponse(
            content={"ok": True, "created": created, "report": stored["report"],
                     "created_at": stored["created_at"]},
            status_code=201 if created else 200,
        )

    @app.get("/runs/{run_id}/evaluations")
    def list_run_evaluations(run_id: str, request: Request) -> dict[str, Any]:
        principal_id = _evaluation_principal_id(request)
        try:
            root = _safe_bundle(run_root, run_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail={"reason_code": "INVALID_RUN_ID"}) from exc
        if not root.is_dir():
            raise HTTPException(status_code=404, detail={"reason_code": "EVALUATION_RUN_NOT_FOUND"})
        rows = evaluation_store.list_for_run(principal_id=principal_id, run_id=run_id)
        return {"ok": True, "run_id": run_id, "reports": [
            {"report": row["report"], "created_at": row["created_at"]} for row in rows
        ]}

    @app.get("/evaluations/{report_id}")
    def get_evaluation_report(report_id: str, request: Request) -> dict[str, Any]:
        principal_id = _evaluation_principal_id(request)
        row = evaluation_store.get(principal_id=principal_id, report_id=report_id)
        if row is None:
            raise HTTPException(status_code=404, detail={"reason_code": "EVALUATION_REPORT_NOT_FOUND"})
        return {"ok": True, "report": row["report"], "plan": row["plan"],
                "created_at": row["created_at"]}

    @app.post("/evaluations/{report_id}/configuration-draft")
    def create_evaluation_configuration_draft(
        report_id: str, body: EvaluationDraftBody, request: Request,
    ) -> dict[str, Any]:
        principal_id = _evaluation_principal_id(request)
        stored = evaluation_store.get(principal_id=principal_id, report_id=report_id)
        if stored is None:
            raise HTTPException(status_code=404, detail={"reason_code": "EVALUATION_REPORT_NOT_FOUND"})
        report = stored["report"]
        run_id = str(report.get("source_run_id") or "")
        try:
            root = _safe_bundle(run_root, run_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail={"reason_code": "INVALID_RUN_ID"}) from exc
        if not root.is_dir():
            raise HTTPException(status_code=404, detail={"reason_code": "EVALUATION_SOURCE_RUN_NOT_FOUND"})
        if not (root / "SEALED.json").is_file():
            raise HTTPException(status_code=409, detail={"reason_code": "EVALUATION_SOURCE_RUN_NOT_SEALED"})
        source_spec = _json(root / "input" / "task_spec.json")
        if not isinstance(source_spec, dict):
            raise HTTPException(status_code=409, detail={"reason_code": "EVALUATION_SOURCE_TASK_SPEC_MISSING"})
        try:
            canonical = canonicalize_task_spec(source_spec)
            validation = validate_task_spec(canonical)
        except Exception as exc:
            raise HTTPException(status_code=422, detail={"reason_code": "EVALUATION_SOURCE_TASK_SPEC_INVALID"}) from exc
        original_task = canonical.get("task") if isinstance(canonical.get("task"), dict) else {}
        new_task_id = f"task_eval_{uuid4().hex[:12]}"
        draft_name = body.name or f"{original_task.get('name') or run_id}（评估调整草稿）"
        canonical["task"] = {**original_task, "id": new_task_id, "name": draft_name}
        metadata = canonical.setdefault("metadata", {})
        metadata["evaluation_feedback"] = {
            "source_run_id": run_id, "report_id": report_id,
            "plan_id": report.get("plan_id"), "plan_version": report.get("plan_version"),
            "source_digest": report.get("source_digest"), "created_from": "evaluation_report",
            "requires_user_review": True,
        }
        provenance = canonical.setdefault("provenance", {})
        fields = provenance.setdefault("fields", {})
        fields["task.id"] = {
            "source": "resolver_derived",
            "evidence": f"New configuration draft copied from evaluation report {report_id}; source run {run_id}.",
        }
        record = task_center.save(
            canonical, task_id=new_task_id, name=draft_name, status="DRAFT",
            source="evaluation_feedback",
            notes=f"由仿真运行 {run_id} 的效能评估报告 {report_id} 创建；需人工检查和确认。",
            change_summary=f"基于评估报告 {report_id} 创建新配置草稿",
        )
        audit_logger.log({
            "event": "evaluation_configuration_draft_created",
            "principal_id": principal_id, "run_id": run_id,
            "report_id": report_id, "task_id": record.task_id,
            "validation_ok": validation.ok,
        })
        return {
            "ok": True, "task": record.to_dict(),
            "task_spec": canonical,
            "source": {"run_id": run_id, "report_id": report_id},
            "validation": validation.to_dict(),
            "requires_user_review": True, "execution_started": False,
        }

    @app.get("/runs/{run_id}/metrics")
    def get_metrics(run_id: str) -> dict[str, Any]:
        root = _safe_bundle(run_root, run_id)
        payload = _json(root / "results" / "metrics.json")
        if payload is None:
            raise HTTPException(status_code=404, detail="metrics not found")
        metric_metadata, requested_qoi = _metric_presentation_payload(root, payload)
        return {
            "ok": True,
            "run_id": run_id,
            "metrics": payload,
            "metric_metadata": metric_metadata,
            "requested_qoi": requested_qoi,
        }

    @app.get("/runs/{run_id}/events")
    def get_events(run_id: str) -> dict[str, Any]:
        root = _safe_bundle(run_root, run_id)
        payload = _json(root / "results" / "events.json")
        if payload is None:
            raise HTTPException(status_code=404, detail="events not found")
        return {"ok": True, "run_id": run_id, "events": payload}

    @app.get("/runs/{run_id}/assertions")
    def get_assertions(run_id: str) -> dict[str, Any]:
        root = _safe_bundle(run_root, run_id)
        payload = _json(root / "results" / "assertions.json")
        if payload is None:
            raise HTTPException(status_code=404, detail="assertions not found")
        return {"ok": True, "run_id": run_id, "assertions": payload}

    @app.get("/runs/{run_id}/plots")
    def get_plots(run_id: str) -> dict[str, Any]:
        root = _safe_bundle(run_root, run_id)
        payload = _json(root / "results" / "plot_manifest.json")
        if payload is None:
            raise HTTPException(status_code=404, detail="plot manifest not found")
        return {"ok": True, "run_id": run_id, "plot_manifest": payload}

    @app.get("/runs/{run_id}/telemetry")
    def get_telemetry(
        run_id: str,
        offset: int = Query(default=0, ge=0),
        limit: int = Query(default=1000, ge=1, le=_MAX_TELEMETRY_ROWS),
    ) -> dict[str, Any]:
        root = _safe_bundle(run_root, run_id)
        if not root.exists():
            raise HTTPException(status_code=404, detail="run not found")
        task_spec = _json(root / "input" / "task_spec.json") or {}
        capability_id = (task_spec.get("model") or {}).get("capability_id") or task_spec.get("capability_id")
        parameters = task_spec.get("parameters") or {}
        values = parameters.get("values", parameters) if isinstance(parameters, dict) else {}
        physics_backend = values.get("physics_backend") if isinstance(values, dict) else None
        identifiers = {key: values[key] for key in ("name", "data_name")
                       if isinstance(values, dict) and isinstance(values.get(key), str)}
        summary = (_json(root / "results" / "summary.json") or {}) if offset == 0 else {}
        runtime_settings = {}
        for path in (
            "downlink_configuration.carrier_frequency_hz",
            "downlink_configuration.atmospheric_attenuation",
            "downlink_configuration.frequency_loss",
            "downlink_configuration.packet_size_bits",
            "downlink_configuration.max_retransmissions",
            "wheel_diagnostic_contract.wheel_inertia_kg_m2",
            "resource_feedback_bridge_health.adcs.directional_violation_count",
        ):
            reading = summary
            for part in path.split("."):
                reading = reading.get(part) if isinstance(reading, dict) else None
            if isinstance(reading, (bool, int, float)):
                runtime_settings[path] = reading
        events = task_spec.get("events")
        event_labels = {}
        if isinstance(events, dict):
            for group in ("faults", "degradations", "constraints"):
                items = events.get(group)
                if not isinstance(items, list):
                    continue
                for event in items:
                    if isinstance(event, dict) and isinstance(event.get("id"), str):
                        label, _ = event_display(str(event.get("effect")), str(event.get("target")), ("", ""))
                        if label:
                            event_labels[event["id"]] = label
        return {"ok": True, "run_id": run_id, "capability_id": capability_id, "physics_backend": physics_backend,
                "event_labels": event_labels,
                "runtime_settings": runtime_settings,
                "waveform_observation": summary.get("waveform_observation"),
                "identifiers": identifiers,
                **_read_telemetry(root, offset=offset, limit=limit)}

    @app.get("/runs/{run_id}/telemetry/overview")
    def get_telemetry_overview(
        run_id: str,
        max_points: int = Query(default=3000, ge=100, le=10000),
        fields: str = Query(default="", max_length=2300),
        start_s: float | None = Query(default=None, ge=0),
        end_s: float | None = Query(default=None, ge=0),
    ) -> dict[str, Any]:
        """Bounded full-horizon plot; does not modify original telemetry or Run Bundle."""
        from .telemetry_overview import read_telemetry_overview

        root = _safe_bundle(run_root, run_id)
        if not root.exists():
            raise HTTPException(status_code=404, detail="run not found")
        names = tuple(dict.fromkeys(item.strip() for item in fields.split(",") if item.strip()))
        if len(names) > 32:
            raise HTTPException(422, detail={"reason_code": "TELEMETRY_OVERVIEW_FIELD_LIMIT"})
        try:
            result = read_telemetry_overview(
                root, max_points=max_points, fields=names,
                start_s=start_s, end_s=end_s,
            )
        except ValueError as exc:
            raise HTTPException(422, detail={"reason_code": str(exc)}) from exc
        return {"ok": True, "run_id": run_id, **result}

    @app.get("/runs/{run_id}/telemetry-streams")
    def get_telemetry_streams(run_id: str) -> dict[str, Any]:
        root = _safe_bundle(run_root, run_id)
        payload = _json(root / "results" / "dataset" / "telemetry" / "multi_rate_manifest.json")
        if payload is None:
            raise HTTPException(status_code=404, detail="multi-rate telemetry manifest not found")
        return {"ok": True, "run_id": run_id, "multi_rate_telemetry": payload}

    @app.get("/runs/{run_id}/telemetry-streams/{stream_id}")
    def get_telemetry_stream(
        run_id: str,
        stream_id: str,
        offset: int = Query(default=0, ge=0),
        limit: int = Query(default=1000, ge=1, le=_MAX_TELEMETRY_ROWS),
        start_s: float | None = Query(default=None, ge=0),
        end_s: float | None = Query(default=None, ge=0),
    ) -> dict[str, Any]:
        root = _safe_bundle(run_root, run_id)
        if start_s is not None and end_s is not None and end_s < start_s:
            raise HTTPException(status_code=422, detail="end_s must be >= start_s")
        try:
            payload = _read_dataset_stream(
                root, stream_id, offset=offset, limit=limit, start_s=start_s, end_s=end_s
            )
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=f"telemetry stream not found: {stream_id}") from exc
        return {"ok": True, "run_id": run_id, **payload}

    def _filtered_fmea_payload(
        run_id: str,
        *,
        category: str | None = None,
        evidence_status: str | None = None,
        rating_status: str | None = None,
        physical_effect_verified: bool | None = None,
        min_rpn: int | None = None,
        max_rpn: int | None = None,
        search: str | None = None,
    ) -> dict[str, Any]:
        root = _safe_bundle(run_root, run_id)
        manifest = _json(root / "results" / "dataset" / "fmea" / "fmea_manifest.json")
        table = _json(root / "results" / "dataset" / "fmea" / "fmea.json")
        traceability = _json(root / "results" / "dataset" / "traceability" / "fault_traceability.json")
        if manifest is None:
            raise HTTPException(status_code=404, detail="FMEA output not found")
        source_rows = list(table.get("rows") or []) if isinstance(table, dict) else []
        query = str(search or "").strip().lower()

        def accepted(row: dict[str, Any]) -> bool:
            if category and str(row.get("category") or "") != category:
                return False
            if evidence_status and str(row.get("evidence_status") or "") != evidence_status:
                return False
            if rating_status and str(row.get("rating_status") or "") != rating_status:
                return False
            if physical_effect_verified is not None and bool(row.get("physical_effect_verified")) is not physical_effect_verified:
                return False
            rpn = row.get("rpn")
            if min_rpn is not None and (rpn is None or int(rpn) < min_rpn):
                return False
            if max_rpn is not None and (rpn is None or int(rpn) > max_rpn):
                return False
            if query:
                haystack = " ".join(str(row.get(key) or "") for key in (
                    "event_id", "failure_mode", "target", "local_effect", "system_effect",
                    "detection_method", "expected_observables", "telemetry_stream_ids",
                )).lower()
                if query not in haystack:
                    return False
            return True

        rows = [row for row in source_rows if isinstance(row, dict) and accepted(row)]
        filtered_table = dict(table or {})
        filtered_table["row_count"] = len(rows)
        filtered_table["source_row_count"] = len(source_rows)
        filtered_table["rows"] = rows
        filters = {
            "category": category,
            "evidence_status": evidence_status,
            "rating_status": rating_status,
            "physical_effect_verified": physical_effect_verified,
            "min_rpn": min_rpn,
            "max_rpn": max_rpn,
            "search": search,
        }
        return {
            "ok": True,
            "run_id": run_id,
            "manifest": manifest,
            "table": filtered_table,
            "filters": filters,
            "filtered_row_count": len(rows),
            "source_row_count": len(source_rows),
            "traceability_summary": {
                key: traceability.get(key)
                for key in (
                    "schema_version", "link_count", "episode_linked_count",
                    "telemetry_covered_count", "physical_effect_verified_count", "validation_result",
                )
            } if isinstance(traceability, dict) else None,
        }

    @app.get("/runs/{run_id}/fmea")
    def get_fmea(
        run_id: str,
        category: str | None = Query(default=None),
        evidence_status: str | None = Query(default=None),
        rating_status: str | None = Query(default=None),
        physical_effect_verified: bool | None = Query(default=None),
        min_rpn: int | None = Query(default=None, ge=1),
        max_rpn: int | None = Query(default=None, ge=1),
        search: str | None = Query(default=None, max_length=256),
    ) -> dict[str, Any]:
        if min_rpn is not None and max_rpn is not None and max_rpn < min_rpn:
            raise HTTPException(status_code=422, detail="max_rpn must be >= min_rpn")
        return _filtered_fmea_payload(
            run_id,
            category=category,
            evidence_status=evidence_status,
            rating_status=rating_status,
            physical_effect_verified=physical_effect_verified,
            min_rpn=min_rpn,
            max_rpn=max_rpn,
            search=search,
        )

    @app.get("/runs/{run_id}/fmea/download")
    def download_fmea(
        run_id: str,
        format: Literal["csv", "json"] = Query(default="csv"),
        category: str | None = Query(default=None),
        evidence_status: str | None = Query(default=None),
        rating_status: str | None = Query(default=None),
        physical_effect_verified: bool | None = Query(default=None),
        min_rpn: int | None = Query(default=None, ge=1),
        max_rpn: int | None = Query(default=None, ge=1),
        search: str | None = Query(default=None, max_length=256),
    ):
        if min_rpn is not None and max_rpn is not None and max_rpn < min_rpn:
            raise HTTPException(status_code=422, detail="max_rpn must be >= min_rpn")
        payload = _filtered_fmea_payload(
            run_id,
            category=category,
            evidence_status=evidence_status,
            rating_status=rating_status,
            physical_effect_verified=physical_effect_verified,
            min_rpn=min_rpn,
            max_rpn=max_rpn,
            search=search,
        )
        suffix = ".json" if format == "json" else ".csv"
        handle, temp_name = tempfile.mkstemp(prefix=f"fmea_{run_id}_", suffix=suffix)
        os.close(handle)
        path = Path(temp_name)
        if format == "json":
            path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            media_type = "application/json"
        else:
            rows = list((payload.get("table") or {}).get("rows") or [])
            fieldnames: list[str] = []
            for row in rows:
                for key in row:
                    if key not in fieldnames:
                        fieldnames.append(key)
            with path.open("w", newline="", encoding="utf-8-sig") as stream:
                writer = csv.DictWriter(stream, fieldnames=fieldnames or ["event_id"])
                writer.writeheader()
                for row in rows:
                    writer.writerow(row)
            media_type = "text/csv"
        return FileResponse(
            path,
            filename=f"{run_id}_fmea_filtered{suffix}",
            media_type=media_type,
            background=BackgroundTask(path.unlink, missing_ok=True),
        )

    @app.get("/runs/{run_id}/fault-traceability")
    def get_fault_traceability(run_id: str) -> dict[str, Any]:
        root = _safe_bundle(run_root, run_id)
        payload = _json(root / "results" / "dataset" / "traceability" / "fault_traceability.json")
        if payload is None:
            raise HTTPException(status_code=404, detail="fault traceability output not found")
        return {"ok": True, "run_id": run_id, "traceability": payload}

    @app.get("/runs/{run_id}/fault-traceability/{event_id}")
    def get_fault_traceability_event(run_id: str, event_id: str) -> dict[str, Any]:
        root = _safe_bundle(run_root, run_id)
        payload = _json(root / "results" / "dataset" / "traceability" / "fault_traceability.json")
        if payload is None:
            raise HTTPException(status_code=404, detail="fault traceability output not found")
        link = next(
            (item for item in payload.get("links", []) if isinstance(item, dict) and str(item.get("event_id")) == event_id),
            None,
        )
        if link is None:
            raise HTTPException(status_code=404, detail=f"traceability event not found: {event_id}")
        return {"ok": True, "run_id": run_id, "link": link}

    @app.get("/runs/{run_id}/fault-traceability/{event_id}/evidence-window")
    def get_fault_traceability_evidence_window(
        run_id: str,
        event_id: str,
        limit_per_stream: int = Query(default=500, ge=1, le=_MAX_TELEMETRY_ROWS),
    ) -> dict[str, Any]:
        root = _safe_bundle(run_root, run_id)
        payload = _json(root / "results" / "dataset" / "traceability" / "fault_traceability.json")
        if payload is None:
            raise HTTPException(status_code=404, detail="fault traceability output not found")
        link = next(
            (item for item in payload.get("links", []) if isinstance(item, dict) and str(item.get("event_id")) == event_id),
            None,
        )
        if link is None:
            raise HTTPException(status_code=404, detail=f"traceability event not found: {event_id}")
        windows: list[dict[str, Any]] = []
        for ref in link.get("telemetry_evidence") or []:
            if not isinstance(ref, dict):
                continue
            windows.append(_read_dataset_stream(
                root,
                str(ref.get("stream_id")),
                offset=0,
                limit=limit_per_stream,
                start_s=float(ref.get("window_start_s")),
                end_s=float(ref.get("window_end_s")),
            ))
        return {"ok": True, "run_id": run_id, "link": link, "windows": windows}

    @app.get("/runs/{run_id}/artifacts")
    def get_artifacts(run_id: str) -> dict[str, Any]:
        try:
            root = _safe_bundle(run_root, run_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if not root.exists():
            raise HTTPException(status_code=404, detail="run not found")
        return {"ok": True, "run_id": run_id, "artifacts": _artifact_inventory(root)}

    @app.get("/runs/{run_id}/dataset")
    def get_dataset_export(run_id: str) -> dict[str, Any]:
        """Describe the dataset emitted by the same execution path as ``sat-agent run``."""

        try:
            root = _safe_bundle(run_root, run_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if not root.exists():
            raise HTTPException(status_code=404, detail="run not found")
        dataset_root = root / "results" / "dataset"
        files = _dataset_inventory(dataset_root)
        if not files:
            raise HTTPException(
                status_code=404,
                detail={"reason_code": "DATASET_NOT_FOUND", "message": "该运行尚未生成可导出的数据集"},
            )
        manifest = _json(dataset_root / "manifest.json")
        return {
            "ok": True,
            "run_id": run_id,
            "dataset": {
                "available": True,
                "file_count": len(files),
                "size_bytes": sum(int(item["size_bytes"]) for item in files),
                "formats": sorted({Path(str(item["path"])).suffix.lstrip(".").lower() for item in files if Path(str(item["path"])).suffix}),
                "manifest": manifest,
                "files": files,
                "download_url": f"/runs/{run_id}/dataset/download",
            },
        }

    @app.get("/runs/{run_id}/dataset/download")
    def download_dataset_export(run_id: str):
        """Package an existing immutable Run Bundle dataset as a disposable ZIP."""

        try:
            root = _safe_bundle(run_root, run_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if not root.exists():
            raise HTTPException(status_code=404, detail="run not found")
        dataset_root = root / "results" / "dataset"
        files = _dataset_inventory(dataset_root)
        if not files:
            raise HTTPException(
                status_code=404,
                detail={"reason_code": "DATASET_NOT_FOUND", "message": "该运行尚未生成可导出的数据集"},
            )
        handle, temp_name = tempfile.mkstemp(prefix=f"dataset_{run_id}_", suffix=".zip")
        os.close(handle)
        archive_path = Path(temp_name)
        try:
            with zipfile.ZipFile(archive_path, "w", compression=zipfile.ZIP_DEFLATED, allowZip64=True) as archive:
                for item in files:
                    relative = Path(str(item["path"]))
                    archive.write(dataset_root / relative, arcname=(Path("dataset") / relative).as_posix())
        except Exception:
            archive_path.unlink(missing_ok=True)
            raise
        return FileResponse(
            archive_path,
            filename=f"{run_id}_dataset.zip",
            media_type="application/zip",
            background=BackgroundTask(archive_path.unlink, missing_ok=True),
        )

    @app.get("/runs/{run_id}/bundle/download")
    def download_run_bundle(run_id: str):
        """Download the exact sealed Run Bundle after verifying every manifest hash."""

        if (
            not run_id
            or run_id in {".", ".."}
            or any(character in run_id for character in ("/", "\\", ":"))
            or any(ord(character) < 32 for character in run_id)
            or run_id.endswith((".", " "))
        ):
            raise HTTPException(
                status_code=400,
                detail={"reason_code": "RUN_BUNDLE_ID_INVALID", "message": "Run ID must be one portable path segment."},
            )
        try:
            root = _safe_bundle(run_root, run_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if not root.is_dir():
            raise HTTPException(status_code=404, detail="run not found")

        integrity = verify_run_bundle(root)
        if not isinstance(integrity, dict) or integrity.get("ok") is not True:
            raise HTTPException(
                status_code=409,
                detail={"reason_code": "RUN_BUNDLE_NOT_VERIFIED", "integrity": integrity},
            )

        manifest_path = root / "bundle_manifest.json"
        seal_path = root / "SEALED.json"
        try:
            if manifest_path.is_symlink() or seal_path.is_symlink():
                raise ValueError("manifest and seal must be regular files")
            manifest_bytes = manifest_path.read_bytes()
            seal_bytes = seal_path.read_bytes()
            manifest = json.loads(manifest_bytes)
            seal = json.loads(seal_bytes)
        except (OSError, ValueError, TypeError) as exc:
            raise HTTPException(
                status_code=409,
                detail={"reason_code": "RUN_BUNDLE_NOT_VERIFIED", "message": "Bundle manifest or seal cannot be read."},
            ) from exc

        files = manifest.get("files") if isinstance(manifest, dict) else None
        manifest_sha256 = hashlib.sha256(manifest_bytes).hexdigest()
        if (
            not isinstance(manifest, dict)
            or manifest.get("run_id") != run_id
            or not isinstance(files, dict)
            or not files
            or not isinstance(seal, dict)
            or seal.get("run_id") != run_id
            or seal.get("bundle_manifest_sha256") != manifest_sha256
        ):
            raise HTTPException(
                status_code=409,
                detail={"reason_code": "RUN_BUNDLE_IDENTITY_MISMATCH", "run_id": run_id},
            )

        handle, temp_name = tempfile.mkstemp(prefix="sat_sim_run_bundle_", suffix=".zip")
        os.close(handle)
        archive_path = Path(temp_name)
        try:
            with zipfile.ZipFile(
                archive_path,
                "w",
                compression=zipfile.ZIP_DEFLATED,
                compresslevel=6,
                allowZip64=True,
            ) as archive:
                prefix = f"{run_id}/"
                archive.writestr(f"{prefix}bundle_manifest.json", manifest_bytes)
                archive.writestr(f"{prefix}SEALED.json", seal_bytes)
                for relative, expected in sorted(files.items()):
                    if relative in {"bundle_manifest.json", "SEALED.json", "runtime/execution.lock"}:
                        raise HTTPException(
                            status_code=409,
                            detail={"reason_code": "RUN_BUNDLE_MANIFEST_ENTRY_INVALID", "path": relative},
                        )
                    raw_path = root / relative
                    if raw_path.is_symlink():
                        raise HTTPException(
                            status_code=409,
                            detail={"reason_code": "RUN_BUNDLE_ARTIFACT_SYMLINK", "path": relative},
                        )
                    try:
                        source = _safe_artifact(root, relative)
                    except (ValueError, FileNotFoundError) as exc:
                        raise HTTPException(
                            status_code=409,
                            detail={"reason_code": "RUN_BUNDLE_ARTIFACT_UNAVAILABLE", "path": relative},
                        ) from exc
                    digest = hashlib.sha256()
                    with source.open("rb") as source_stream, archive.open(f"{prefix}{relative}", "w") as target:
                        while True:
                            chunk = source_stream.read(1024 * 1024)
                            if not chunk:
                                break
                            digest.update(chunk)
                            target.write(chunk)
                    if digest.hexdigest() != str(expected.get("sha256", "")).lower():
                        raise HTTPException(
                            status_code=409,
                            detail={"reason_code": "RUN_BUNDLE_CHANGED_DURING_EXPORT", "path": relative},
                        )
        except Exception:
            archive_path.unlink(missing_ok=True)
            raise

        return FileResponse(
            archive_path,
            filename=f"{run_id}_run_bundle.zip",
            media_type="application/zip",
            headers={
                "Cache-Control": "no-store",
                "X-Sat-Sim-Run-ID": run_id,
                "X-Sat-Sim-Run-Bundle-Manifest-SHA256": manifest_sha256,
            },
            background=BackgroundTask(archive_path.unlink, missing_ok=True),
        )

    @app.get("/runs/{run_id}/artifacts/{artifact_path:path}")
    def download_artifact(run_id: str, artifact_path: str):
        try:
            root = _safe_bundle(run_root, run_id)
            path = _safe_artifact(root, artifact_path)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail="artifact not found") from exc
        return FileResponse(path, filename=path.name)

    @app.get("/runs/{run_id}/report.html")
    def get_report_html(run_id: str):
        try:
            root = _safe_bundle(run_root, run_id)
            path = _safe_artifact(root, "results/report.html")
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail="report not found") from exc
        return FileResponse(path, media_type="text/html", headers={"Cache-Control": "no-store"})

    @app.get("/runs/{run_id}/report")
    def get_report(run_id: str) -> dict[str, Any]:
        try:
            root = _safe_bundle(run_root, run_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if not root.exists():
            raise HTTPException(status_code=404, detail="run not found")
        run = _run_payload(root)
        return {
            "ok": True,
            "run_id": run_id,
            "status": (run.get("run_record") or {}).get("status"),
            "validation": run.get("validation_outcome"),
            "claim_report": run.get("claim_report"),
            "model_scope": run["model_scope"],
            "summary": run.get("summary"),
            "metrics": run.get("metrics"),
            "events": run.get("events"),
            "assertions": run.get("assertions"),
            "plot_manifest": run.get("plot_manifest"),
            "integrity": run.get("integrity"),
        }

    return app


__all__ = ["API_VERSION", "WEB_WORKBENCH_VERSION", "create_app"]

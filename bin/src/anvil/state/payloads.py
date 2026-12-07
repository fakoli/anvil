"""Per-action Pydantic v2 payload models for _apply_mutation dispatch.

Each model corresponds to exactly one event action.  ``extra='forbid'`` is set
on every model so that unknown keys raise ``ValidationError`` at the point of
dispatch — before any handler body executes.  This centralises payload validation
that was previously scattered across 17 handler bodies as ad-hoc ``payload.get``
lookups.

Handlers receive the validated typed model instead of the raw ``dict[str, Any]``.
They access fields via attribute access (``payload.project_id``) rather than
``payload.get("project_id")``.

The ``Any`` type is kept for list-of-dict fields (e.g. ``requirements``,
``subtasks``) because those sub-dicts are themselves validated by Pydantic models
inside the handler bodies (``Requirement.model_validate``, ``Task.model_validate``).
Constraining them here would duplicate that validation.
"""

from __future__ import annotations

import datetime
import hashlib
import unicodedata
from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    StrictStr,
    field_validator,
    model_validator,
)

from anvil.state.hashing import canonical_json_bytes
from anvil.state.models import (
    DEFAULT_PRD_ID,
    MAX_CLAIM_COMMAND_PROOF_ARTIFACT_BYTES,
    MAX_CLAIM_COMMAND_PROOF_BATCH_BYTES,
    MAX_CLAIM_COMMAND_PROOF_BATCH_ITEMS,
    MAX_PRD_ASSUMPTIONS,
    BundleCheckpoint,
    BundleReviewPolicy,
    BundleReviewVerdict,
    BundleStatus,
    BundleThroughputBudget,
    ClaimAttestationContext,
    ClaimCommandProof,
    ClaimGitMetadata,
    DelegatedAgentObservation,
    EvidenceCategory,
    PRDAssumption,
    PrdProfileBindings,
    ProofArtifact,
    ReviewDecision,
    RootSetClaimBinding,
    TaskClosure,
    TaskPriority,
    TaskRejectionProvenance,
    TaskStatus,
)
from anvil.timing_receipts import CommandTimingReceipt


class ProjectCreatedPayload(BaseModel):
    """Payload for 'project.created' — maps directly to the Project model."""

    model_config = ConfigDict(extra="forbid")

    id: str
    name: str
    description: str
    created_at: str
    updated_at: str


class StateInitializedPayload(BaseModel):
    """Payload for 'state.initialized' — no required fields (audit-only seed event)."""

    model_config = ConfigDict(extra="forbid")


_MAX_PRD_SOURCE_BYTES_V1 = 2_097_152
_PRD_PAYLOAD_CONFIG = ConfigDict(extra="forbid", hide_input_in_errors=True)


class _PrdSourcePayload(BaseModel):
    """Backward-compatible exact-source binding shared by PRD content events."""

    model_config = _PRD_PAYLOAD_CONFIG

    # Stored in the content event, not reconstructed from current runner files.
    # None identifies historical absence; {} explicitly freezes no profiles.
    profile_bindings: PrdProfileBindings | None = None

    source_text: StrictStr | None = None
    source_sha256: StrictStr | None = Field(
        default=None, pattern=r"^[0-9a-f]{64}$"
    )
    material_sha256: StrictStr | None = Field(
        default=None, pattern=r"^[0-9a-f]{64}$"
    )
    source_size_bytes: StrictInt | None = Field(
        default=None,
        ge=0,
        le=_MAX_PRD_SOURCE_BYTES_V1,
    )
    source_encoding: Literal["utf-8"] | None = None
    source_revision: StrictInt | None = Field(default=None, ge=1)
    provenance_state: Literal["available", "legacy_unbound"] = "legacy_unbound"
    content_available: StrictBool = False

    @model_validator(mode="after")
    def _validate_source_binding(self) -> _PrdSourcePayload:
        source_fields = (
            self.source_text,
            self.source_sha256,
            self.source_size_bytes,
            self.source_encoding,
            self.source_revision,
        )
        if self.provenance_state == "legacy_unbound":
            if (
                self.content_available
                or self.profile_bindings is not None
                or any(value is not None for value in source_fields)
            ):
                raise ValueError(
                    "legacy-unbound provenance cannot fabricate source metadata"
                )
            return self

        if not self.content_available or any(
            value is None for value in source_fields
        ):
            raise ValueError(
                "available provenance requires exact source, digest, size, "
                "encoding, revision, and content availability"
            )

        if self.source_text is None:
            raise ValueError("available provenance requires exact source text")
        # Every UTF-8 code point occupies at least one byte.  Reject obviously
        # oversized input before allocating a second multi-megabyte buffer.
        if len(self.source_text) > _MAX_PRD_SOURCE_BYTES_V1:
            raise ValueError("available source exceeds the Version 1 byte ceiling")
        try:
            source_bytes = self.source_text.encode("utf-8", errors="strict")
        except UnicodeEncodeError:
            raise ValueError("available source must be valid UTF-8") from None
        if len(source_bytes) > _MAX_PRD_SOURCE_BYTES_V1:
            raise ValueError("available source exceeds the Version 1 byte ceiling")
        if self.source_size_bytes != len(source_bytes):
            raise ValueError("source byte size does not match exact source bytes")
        if self.source_sha256 != hashlib.sha256(source_bytes).hexdigest():
            raise ValueError("source digest does not match exact source bytes")
        return self


class PrdParsedPayload(_PrdSourcePayload):
    """Payload for 'prd.parsed'.

    ``prd_id`` defaults to ``DEFAULT_PRD_ID`` ('default') so a PRE-v7
    ``prd.parsed`` event (which never carried a ``prd_id`` key) deserialises
    into the default PRD partition — preserving replay equivalence. The
    identity/release fields (title/target_version/target_tag/is_default) also
    default so old payloads validate unchanged. Current first-parse producers
    set ``expected_absent=True``. The nullable default is intentional: old
    ``prd.parsed`` events were destructive refreshes and must retain their
    historical replay meaning.
    """

    model_config = _PRD_PAYLOAD_CONFIG

    project_id: str
    prd_id: str = DEFAULT_PRD_ID
    expected_absent: Literal[True] | None = None
    title: str = ""
    target_version: str | None = None
    target_tag: str | None = None
    is_default: bool = True
    status: str = "draft"
    summary: str = ""
    goals: list[Any] = []
    non_goals: list[Any] = []
    requirements: list[Any] = []
    acceptance_criteria: list[Any] = []
    risks: list[Any] = []
    open_questions: list[Any] = []
    # Added in schema v16.  The default preserves the meaning of every older
    # event log, which simply did not have a typed assumptions section.
    assumptions: list[PRDAssumption] = Field(
        default_factory=list,
        max_length=MAX_PRD_ASSUMPTIONS,
    )

    @model_validator(mode="after")
    def _validate_source_revision_binding(self) -> PrdParsedPayload:
        if self.provenance_state == "available" and self.source_revision != 1:
            raise ValueError("prd.parsed source provenance must bind revision 1")
        return self


class PrdRevisedPayload(_PrdSourcePayload):
    """Payload for 'prd.revised' (v0.3 multi-PRD, Phase 6).

    Emitted when an existing ``prd_id`` is re-parsed. Carries the new
    ``revision`` number, the scalar PRD fields (mirroring
    :class:`PrdParsedPayload` so the revised PRD row is fully described), and a
    self-describing requirement diff:

    - ``requirements_added`` — requirements new in this revision.
    - ``requirements_superseded`` — requirements removed/replaced by this
      revision (the handler marks ``revision_superseded`` on the prior rows).
    - ``requirements_unchanged`` — requirements carried forward verbatim.

    The diff plus the typed assumptions are the source of truth for the
    status-demotion rule: a revision that supersedes/removes any requirement or
    changes an assumption demotes an approved PRD back to ``draft``. A
    pure-additive revision with unchanged assumptions keeps the current status.

    Current producers also carry ``expected_status`` as an optimistic
    lifecycle precondition. It defaults to ``None`` solely so historical event
    logs that predate the field remain valid and replay identically.

    ``extra='forbid'`` rejects unknown keys at dispatch. The ``list[Any]``
    requirement-diff fields hold raw requirement dicts that the handler
    validates via ``Requirement.model_validate`` (mirroring
    :class:`PrdParsedPayload.requirements`).
    """

    model_config = _PRD_PAYLOAD_CONFIG

    project_id: str
    prd_id: str = DEFAULT_PRD_ID
    revision: StrictInt = Field(ge=1)
    # Optimistic lifecycle CAS for newly authored revision events. Historical
    # events predate this field, so None preserves their replay semantics; the
    # current CLI/MCP always populate the status they observed while building
    # the revision. The backend checks it transactionally before writing so a
    # concurrent review/approval cannot be overwritten by stale parse state.
    expected_status: Literal["draft", "reviewed", "approved"] | None = None
    lineage_version: Literal[1] | None = None
    parent_revision: StrictInt | None = Field(default=None, ge=1)
    parent_source_sha256: StrictStr | None = Field(
        default=None, pattern=r"^[0-9a-f]{64}$"
    )
    parent_material_sha256: StrictStr | None = Field(
        default=None, pattern=r"^[0-9a-f]{64}$"
    )
    parent_content_event_id: StrictStr | None = None
    expected_lifecycle_revision: StrictInt | None = Field(default=None, ge=1)
    expected_lifecycle_source_sha256: StrictStr | None = Field(
        default=None, pattern=r"^[0-9a-f]{64}$"
    )
    expected_lifecycle_material_sha256: StrictStr | None = Field(
        default=None, pattern=r"^[0-9a-f]{64}$"
    )
    expected_lifecycle_content_event_id: StrictStr | None = None
    # Scalar PRD fields (mirror PrdParsedPayload) — describe the revised PRD row.
    title: str = ""
    target_version: str | None = None
    target_tag: str | None = None
    # Unlike PrdParsedPayload (where 'first parse of the default PRD' justifies
    # is_default=True), a 'revise' event always targets an EXISTING prd_id. For
    # any non-default named PRD that is is_default=False, so the safe default
    # here is False: a Phase 6 prd.revised handler that trusts this value must
    # not flip a named PRD's is_default 0→1 (that would create two is_default=1
    # rows, violating the ux_prds_default single-default invariant and the v7
    # identity preservation _write_prd_parsed protects). The default PRD's
    # revision carries is_default=True explicitly.
    is_default: bool = False
    status: str = "draft"
    summary: str = ""
    goals: list[Any] = []
    non_goals: list[Any] = []
    acceptance_criteria: list[Any] = []
    risks: list[Any] = []
    open_questions: list[Any] = []
    assumptions: list[PRDAssumption] = Field(
        default_factory=list,
        max_length=MAX_PRD_ASSUMPTIONS,
    )
    # Self-describing requirement diff (raw dicts; handler validates each).
    requirements_added: list[Any] = []
    requirements_superseded: list[Any] = []
    requirements_unchanged: list[Any] = []

    @model_validator(mode="after")
    def _validate_source_revision_binding(self) -> PrdRevisedPayload:
        if (
            self.provenance_state == "available"
            and self.source_revision != self.revision
        ):
            raise ValueError(
                "prd.revised source provenance must bind the event revision"
            )
        return self

    @model_validator(mode="after")
    def _validate_causal_lineage_binding(self) -> PrdRevisedPayload:
        if self.lineage_version is None:
            return self
        parent = (
            self.parent_revision,
            self.parent_source_sha256,
            self.parent_material_sha256,
            self.parent_content_event_id,
        )
        if any(value is None for value in parent):
            raise ValueError("v1 PRD revision lineage requires the exact parent binding")
        lifecycle = (
            self.expected_lifecycle_revision,
            self.expected_lifecycle_source_sha256,
            self.expected_lifecycle_material_sha256,
            self.expected_lifecycle_content_event_id,
        )
        if any(value is not None for value in lifecycle) and any(
            value is None for value in lifecycle
        ):
            raise ValueError("PRD lifecycle lineage must be complete or absent")
        if self.material_sha256 is None:
            raise ValueError("v1 PRD revision lineage requires a material digest")
        return self

    @model_validator(mode="after")
    def _validate_requirement_diff_partition(self) -> PrdRevisedPayload:
        """Require requirement ids to form one unambiguous diff partition."""
        owners: dict[str, list[str]] = {}
        duplicate_ids: dict[str, set[str]] = {}
        for field_name in (
            "requirements_added",
            "requirements_superseded",
            "requirements_unchanged",
        ):
            seen: set[str] = set()
            for raw_requirement in getattr(self, field_name):
                if isinstance(raw_requirement, dict):
                    requirement_id = raw_requirement.get("id")
                else:
                    requirement_id = getattr(raw_requirement, "id", None)
                # Requirement shape validation remains centralized in the
                # handler. This validator owns only partition ambiguity.
                if not isinstance(requirement_id, str):
                    continue
                if requirement_id in seen:
                    duplicate_ids.setdefault(field_name, set()).add(requirement_id)
                    continue
                seen.add(requirement_id)
                owners.setdefault(requirement_id, []).append(field_name)

        overlaps = {
            requirement_id: field_names
            for requirement_id, field_names in owners.items()
            if len(field_names) > 1
        }
        if not duplicate_ids and not overlaps:
            return self

        details: list[str] = []
        for field_name, requirement_ids in sorted(duplicate_ids.items()):
            details.append(
                f"{field_name} repeats {', '.join(sorted(requirement_ids))}"
            )
        for requirement_id, field_names in sorted(overlaps.items()):
            details.append(f"{requirement_id} appears in {', '.join(field_names)}")
        raise ValueError(
            "requirement diff ids must be unique and disjoint: " + "; ".join(details)
        )


class PrdReviewedPayload(BaseModel):
    """Payload for 'prd.reviewed'.

    ``prd_id`` defaults to ``DEFAULT_PRD_ID`` so pre-v7 events (which scoped the
    status change to the singleton via ``project_id`` only) replay into the
    default PRD partition.
    """

    model_config = ConfigDict(extra="forbid")

    project_id: str
    prd_id: str = DEFAULT_PRD_ID
    # Current producers bind lifecycle facts to the content revision they
    # reviewed.  Git replay also verifies the event's parent chain reaches the
    # winning content lineage.  None preserves pre-field logs exactly.
    expected_revision: int | None = Field(default=None, ge=1)
    # Current producers also bind the lifecycle status observed alongside the
    # revision. Review/approval do not increment revision, so revision alone
    # cannot detect a same-revision transition. None preserves old event logs.
    expected_status: Literal["draft"] | None = None
    binding_version: Literal[1] | None = None
    source_sha256: StrictStr | None = Field(
        default=None, pattern=r"^[0-9a-f]{64}$"
    )
    material_sha256: StrictStr | None = Field(
        default=None, pattern=r"^[0-9a-f]{64}$"
    )
    content_event_id: StrictStr | None = None
    reviewer: str
    notes: str | None = None

    @model_validator(mode="after")
    def _validate_lifecycle_binding(self) -> PrdReviewedPayload:
        if self.binding_version == 1 and any(
            value is None
            for value in (
                self.expected_revision,
                self.expected_status,
                self.source_sha256,
                self.material_sha256,
                self.content_event_id,
            )
        ):
            raise ValueError("v1 PRD review requires the exact content binding")
        return self


class PrdApprovedPayload(BaseModel):
    """Payload for 'prd.approved'.

    ``prd_id`` defaults to ``DEFAULT_PRD_ID`` for pre-v7 replay equivalence
    (see :class:`PrdReviewedPayload`).
    """

    model_config = ConfigDict(extra="forbid")

    project_id: str
    prd_id: str = DEFAULT_PRD_ID
    expected_revision: int | None = Field(default=None, ge=1)
    expected_status: Literal["reviewed"] | None = None
    binding_version: Literal[1] | None = None
    source_sha256: StrictStr | None = Field(
        default=None, pattern=r"^[0-9a-f]{64}$"
    )
    material_sha256: StrictStr | None = Field(
        default=None, pattern=r"^[0-9a-f]{64}$"
    )
    content_event_id: StrictStr | None = None
    review_event_id: StrictStr | None = None
    approver: str

    @model_validator(mode="after")
    def _validate_lifecycle_binding(self) -> PrdApprovedPayload:
        if self.binding_version == 1 and any(
            value is None
            for value in (
                self.expected_revision,
                self.expected_status,
                self.source_sha256,
                self.material_sha256,
                self.content_event_id,
                self.review_event_id,
            )
        ):
            raise ValueError("v1 PRD approval requires the exact reviewed binding")
        return self


class PrdDecisionResolvedPayload(BaseModel):
    """Payload for 'prd.decision_resolved' (T018 — decision back-propagation).

    Audit-only: the event row IS the record of a decision being answered and
    written back into ``prd.md``. No SQLite table is mutated — the PRD is
    refreshed by a later ``prd parse`` — so replay treats this as a no-op.
    The ``before``/``after`` fields capture the exact span the back-propagation
    rewrote, so the log is a self-describing audit trail of what changed.
    """

    model_config = ConfigDict(extra="forbid")

    project_id: str
    # T013 selected-partition binding. Historical decision events predate
    # multi-PRD scoping and therefore replay as the default partition.
    prd_id: str = DEFAULT_PRD_ID
    decision_id: str
    decision_kind: str
    prd_ref: str
    resolution: str
    resolved_by: str
    section: str = ""
    before: str = ""
    after: str = ""


class FeatureCreatedPayload(BaseModel):
    """Payload for 'feature.created' — forwarded to Feature.model_validate."""

    model_config = ConfigDict(extra="forbid")

    id: str
    prd_id: str = DEFAULT_PRD_ID
    title: str
    description: str = ""
    status: str = "proposed"
    requirements: list[Any] = []
    tasks: list[Any] = []


class TaskCreatedPayload(BaseModel):
    """Payload for 'task.created' — forwarded to Task.model_validate.

    Sub-field validation (scores, verification, etc.) is delegated to
    Task.model_validate inside the handler.
    """

    model_config = ConfigDict(extra="forbid")

    id: str
    feature_id: str
    prd_id: str = DEFAULT_PRD_ID
    title: str
    description: str = ""
    status: str = "proposed"
    priority: str = "medium"
    # Replanning may carry an existing audited closure back through the task
    # upsert. The engine accepts only the exact already-persisted disposition;
    # this field never authorizes creating a closed task.
    closure: TaskClosure | None = None
    # T015: defaults to 'feature' so a payload that predates non-feature task
    # types (or any minimal hand-rolled caller) deserialises unchanged.
    task_type: str = "feature"
    dependencies: list[Any] = []
    conflict_groups: list[Any] = []
    scores: dict[str, Any] | None = None
    acceptance_criteria: list[Any] = []
    implementation_notes: list[Any] = []
    verification: dict[str, Any] | None = None
    likely_files: list[Any] = []
    # Evidence contracts (issue #153) — optional so pre-existing JSONL rows
    # (no ``claims`` key) replay unchanged; sub-validation is delegated to
    # Task.model_validate like scores/verification.
    claims: list[Any] | None = None
    parent_task_id: str | None = None
    # Accepted on re-upserts from Task.model_dump() when revision >= 2;
    # _check_task_created refuses revision > 1 for brand-new tasks.
    revision: StrictInt | None = Field(default=None, ge=1, le=(2**63) - 1)
    created_at: str = ""
    updated_at: str = ""


_PLANNING_BATCH_ACTIONS = Literal[
    "prd.parsed",
    "prd.revised",
    "prd.reviewed",
    "prd.approved",
    "feature.created",
    "feature.deleted",
    "task.created",
    "task.deleted",
    "task.scored",
    "task.status_changed",
    "conflict_group.upserted",
]
_MAX_PLANNING_BATCH_OPERATIONS = 10_000
_MAX_PLANNING_BATCH_BYTES = 16 * 1024 * 1024


class PlanningBatchOperationPayload(BaseModel):
    """One ordered mutation embedded in an atomic planning event."""

    model_config = ConfigDict(extra="forbid")

    action: _PLANNING_BATCH_ACTIONS
    target_kind: StrictStr = Field(min_length=1, max_length=64)
    target_id: StrictStr = Field(min_length=1, max_length=512)
    payload_json: dict[str, Any]


class PlanningBatchAppliedPayload(BaseModel):
    """A complete parse/plan/seed graph transition persisted as one event."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[1]
    prd_id: StrictStr = Field(min_length=1, max_length=512)
    # Graph-only batches are derived from one already-persisted PRD revision.
    # Combined parse/seed batches instead carry the content mutation inside the
    # same atomic event and therefore use ``None``.
    expected_prd_revision: StrictInt | None
    expected_prd_source_sha256: StrictStr | None = Field(
        pattern=r"^[0-9a-f]{64}$"
    )
    operations: list[PlanningBatchOperationPayload] = Field(
        min_length=1,
        max_length=_MAX_PLANNING_BATCH_OPERATIONS,
    )

    @model_validator(mode="after")
    def _validate_batch_size(self) -> PlanningBatchAppliedPayload:
        content_operations = [
            operation
            for operation in self.operations
            if operation.action in {"prd.parsed", "prd.revised"}
        ]
        if len(content_operations) > 1:
            raise ValueError("planning batch may contain at most one PRD content event")
        if content_operations:
            if (
                self.expected_prd_revision is not None
                or self.expected_prd_source_sha256 is not None
            ):
                raise ValueError(
                    "planning batch with PRD content must not bind prior content"
                )
            nested_prd_id = content_operations[0].payload_json.get(
                "prd_id", DEFAULT_PRD_ID
            )
            if nested_prd_id != self.prd_id:
                raise ValueError("planning batch PRD content owner mismatch")
        elif (
            self.expected_prd_revision is None
            or isinstance(self.expected_prd_revision, bool)
            or self.expected_prd_revision < 1
        ):
            raise ValueError(
                "graph-only planning batch requires a positive expected PRD revision"
            )
        material = self.model_dump(mode="json")
        canonical_json_bytes(material, max_bytes=_MAX_PLANNING_BATCH_BYTES)
        return self


_MAX_DEPENDENCY_BATCH_ENTRIES = 10_000


class TaskDependencyEditPayload(BaseModel):
    """One exact before/after dependency-set replacement in a batch."""

    model_config = ConfigDict(extra="forbid")

    task_id: StrictStr = Field(min_length=1, max_length=512)
    feature_id: StrictStr = Field(min_length=1, max_length=512)
    expected_dependencies: list[StrictStr] = Field(
        max_length=_MAX_DEPENDENCY_BATCH_ENTRIES
    )
    dependencies: list[StrictStr] = Field(max_length=_MAX_DEPENDENCY_BATCH_ENTRIES)

    @field_validator("expected_dependencies", "dependencies")
    @classmethod
    def _validate_dependency_ids(cls, values: list[str]) -> list[str]:
        if any(not value or len(value) > 512 for value in values):
            raise ValueError("dependency ids must be non-empty and at most 512 characters")
        return values

    @model_validator(mode="after")
    def _validate_final_dependencies(self) -> TaskDependencyEditPayload:
        if self.task_id in self.dependencies:
            raise ValueError("self-dependencies are not allowed")
        if len(self.dependencies) != len(set(self.dependencies)):
            raise ValueError("duplicate final dependencies are not allowed")
        return self


class TaskDependenciesBatchEditedPayload(BaseModel):
    """Atomic dependency-graph edit scoped to one explicit PRD owner."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[1]
    prd_id: StrictStr = Field(min_length=1, max_length=512)
    edits: list[TaskDependencyEditPayload] = Field(
        min_length=1,
        max_length=_MAX_DEPENDENCY_BATCH_ENTRIES,
    )

    @model_validator(mode="after")
    def _validate_batch(self) -> TaskDependenciesBatchEditedPayload:
        task_ids = [edit.task_id for edit in self.edits]
        if len(task_ids) != len(set(task_ids)):
            raise ValueError("dependency batch task ids must be unique")
        references = sum(
            len(edit.expected_dependencies) + len(edit.dependencies)
            for edit in self.edits
        )
        if references > _MAX_DEPENDENCY_BATCH_ENTRIES:
            raise ValueError("dependency batch exceeds the bounded reference limit")
        return self


class TaskScoredPayload(BaseModel):
    """Payload for 'task.scored'."""

    model_config = ConfigDict(extra="forbid")

    task_id: str
    scores: dict[str, Any]
    explanation: str | None = None


class TaskExpandedPayload(BaseModel):
    """Payload for 'task.expanded'."""

    model_config = ConfigDict(extra="forbid")

    parent_task_id: str
    subtasks: list[Any]


class TaskStatusChangedPayload(BaseModel):
    """Payload for 'task.status_changed'.

    The JSON keys ``from`` and ``to`` are Python keywords so they are mapped
    via ``Field(alias=...)`` to ``from_status`` and ``to_status``.
    ``populate_by_name=True`` lets callers also use the Python names directly
    (useful in tests).
    """

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    task_id: str
    from_status: str = Field(alias="from")
    to_status: str = Field(alias="to")
    reason: str | None = None


class TaskTransitionedPayload(BaseModel):
    """Bounded board transition with transaction-time stale-state protection."""

    model_config = ConfigDict(extra="forbid")

    task_id: str
    action: Literal["ready", "backlog", "start", "block", "resume"]
    expected_status: str
    expected_updated_at: datetime.datetime
    reason: str | None = Field(default=None, max_length=4096)


class TaskClosedPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task_id: str
    expected_status: str
    expected_updated_at: datetime.datetime
    closure: TaskClosure


_WIRE_INT64_MAX = (2**63) - 1
_ALLOWED_FORMAT_CHARS = frozenset({"\u200c", "\u200d"})
_ALLOWED_MULTILINE_CONTROLS = frozenset({"\n", "\r", "\t"})


def _validate_revision_text(
    value: str,
    *,
    field_name: str,
    max_utf8_bytes: int,
    multiline: bool,
    require_non_blank: bool,
) -> None:
    """Validate bounded UTF-8 text and reject control/bidi/surrogate chars."""
    if require_non_blank and not value.strip():
        raise ValueError(f"{field_name} must be non-empty")
    if len(value) > max_utf8_bytes:
        raise ValueError(f"{field_name} exceeds {max_utf8_bytes} UTF-8 bytes")
    for ch in value:
        cat = unicodedata.category(ch)
        if cat in {"Cs", "Zl", "Zp"}:
            raise ValueError(f"{field_name} contains forbidden Unicode control/surrogate")
        if cat == "Cf" and ch not in _ALLOWED_FORMAT_CHARS:
            raise ValueError(f"{field_name} contains forbidden format character")
        if cat == "Cc" and (not multiline or ch not in _ALLOWED_MULTILINE_CONTROLS):
            raise ValueError(f"{field_name} contains forbidden control character")
    encoded = value.encode("utf-8")
    if len(encoded) > max_utf8_bytes:
        raise ValueError(f"{field_name} exceeds {max_utf8_bytes} UTF-8 bytes")


class TaskRevisedPayload(BaseModel):
    """Append-only CAS task specification revision (v28+)."""

    model_config = ConfigDict(extra="forbid")

    task_id: StrictStr = Field(min_length=1, max_length=256)
    expected_revision: StrictInt = Field(ge=1, le=_WIRE_INT64_MAX)
    expected_status: TaskStatus
    expected_updated_at: datetime.datetime
    revision: StrictInt = Field(ge=2, le=_WIRE_INT64_MAX)
    title: StrictStr | None = Field(default=None, min_length=1, max_length=512)
    description: StrictStr | None = Field(default=None, max_length=65_536)
    priority: TaskPriority | None = None
    acceptance_criteria: list[StrictStr] | None = Field(default=None, max_length=256)
    verification_commands: list[StrictStr] | None = Field(default=None, max_length=64)
    likely_files: list[StrictStr] | None = Field(default=None, max_length=256)
    note: StrictStr | None = Field(default=None, max_length=4096)

    @field_validator("expected_updated_at", mode="after")
    @classmethod
    def _normalize_expected_updated_at(
        cls, value: datetime.datetime
    ) -> datetime.datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("expected_updated_at must be timezone-aware UTC")
        return value.astimezone(datetime.UTC)

    @model_validator(mode="after")
    def _validate_revision_fields(self) -> TaskRevisedPayload:
        if self.revision != self.expected_revision + 1:
            raise ValueError("revision must equal expected_revision + 1")
        if all(
            value is None
            for value in (
                self.title,
                self.description,
                self.priority,
                self.acceptance_criteria,
                self.verification_commands,
                self.likely_files,
            )
        ):
            raise ValueError("task.revised must modify at least one task field")
        _validate_revision_text(
            self.task_id,
            field_name="task_id",
            max_utf8_bytes=256,
            multiline=False,
            require_non_blank=True,
        )
        if self.title is not None:
            _validate_revision_text(
                self.title,
                field_name="title",
                max_utf8_bytes=512,
                multiline=False,
                require_non_blank=True,
            )
        if self.description is not None:
            _validate_revision_text(
                self.description,
                field_name="description",
                max_utf8_bytes=65_536,
                multiline=True,
                require_non_blank=False,
            )
        if self.note is not None:
            _validate_revision_text(
                self.note,
                field_name="note",
                max_utf8_bytes=4096,
                multiline=True,
                require_non_blank=False,
            )
        if self.acceptance_criteria is not None:
            total_criteria_bytes = 0
            for item in self.acceptance_criteria:
                _validate_revision_text(
                    item,
                    field_name="acceptance_criteria",
                    max_utf8_bytes=4096,
                    multiline=True,
                    require_non_blank=True,
                )
                total_criteria_bytes += len(item.encode("utf-8"))
            if total_criteria_bytes > 65_536:
                raise ValueError("acceptance_criteria total exceeds 65536 UTF-8 bytes")
        if self.verification_commands is not None:
            if len(set(self.verification_commands)) != len(self.verification_commands):
                raise ValueError("verification_commands must not contain duplicate entries")
            for item in self.verification_commands:
                _validate_revision_text(
                    item,
                    field_name="verification_commands",
                    max_utf8_bytes=4000,
                    multiline=False,
                    require_non_blank=True,
                )
        if self.likely_files is not None:
            for item in self.likely_files:
                _validate_revision_text(
                    item,
                    field_name="likely_files",
                    max_utf8_bytes=4096,
                    multiline=False,
                    require_non_blank=True,
                )
        return self


class TaskDeletedPayload(BaseModel):
    """Payload for 'task.deleted' — orphan cleanup on re-parse (v1.15.0).

    Emitted by ``anvil plan`` when a task that existed in state.db
    is no longer present in the re-parsed PRD. The handler in sqlite.py
    deletes the task row + related subtask/dependency entries.

    Safety: by default the handler refuses to delete a task in a non-safe
    status (claimed / in_progress / needs_review / accepted / rejected /
    done / blocked) — those carry claim or evidence history that should
    not silently vanish. The ``force`` flag bypasses the check and is
    the explicit mechanism behind the CLI's ``--prune-force`` flag.
    """

    model_config = ConfigDict(extra="forbid")

    task_id: str
    force: bool = False
    reason: str = ""


class FeatureDeletedPayload(BaseModel):
    """Payload for 'feature.deleted' — orphan cleanup on re-parse (v1.15.0).

    Emitted alongside ``task.deleted`` events when a feature is removed
    from the PRD. The handler refuses to delete a feature that still has
    referencing tasks in state.db — task deletions must land first.
    The schema's ``tasks.feature_id ... ON DELETE RESTRICT`` foreign key
    enforces the same guarantee at the SQL layer as a belt-and-braces
    backstop.
    """

    model_config = ConfigDict(extra="forbid")

    feature_id: str
    force: bool = False
    reason: str = ""


class ConflictGroupUpsertedPayload(BaseModel):
    """Payload for 'conflict_group.upserted' (CL-4).

    Persists a ConflictGroup computed during planning/inference into the
    ``conflict_groups`` table so the file-overlap groupings round-trip across
    process boundaries. Forwarded to ``ConflictGroup.model_validate`` in the
    handler.
    """

    model_config = ConfigDict(extra="forbid")

    id: str
    name: str
    task_ids: list[Any] = []
    reason: str = ""


class BundleCreatedPayload(BaseModel):
    """Complete canonical fact for ``bundle.created`` replay."""

    model_config = ConfigDict(extra="forbid")

    id: str
    schema_version: int | None = None
    prd_id: str
    task_ids: list[str]
    coordinator: str
    # Exact pre-normalization input for the live atomic collision check. Older
    # events omit it; replay persists coordinator bytes unchanged.
    coordinator_input: str | None = None
    status: BundleStatus = BundleStatus.planned
    branch: str | None = None
    worktree_path: str | None = None
    review_policy: BundleReviewPolicy = Field(default_factory=BundleReviewPolicy)
    throughput_budget: BundleThroughputBudget = Field(
        default_factory=BundleThroughputBudget
    )
    delegated_agents: list[DelegatedAgentObservation] = Field(default_factory=list)
    checkpoint: BundleCheckpoint | None = None
    created_at: datetime.datetime
    updated_at: datetime.datetime

    @field_validator("created_at", "updated_at", mode="after")
    @classmethod
    def _validate_utc(cls, value: datetime.datetime) -> datetime.datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("bundle timestamps must be timezone-aware")
        return value.astimezone(datetime.UTC)

    @field_validator("task_ids")
    @classmethod
    def _validate_members(cls, value: list[str]) -> list[str]:
        if not value:
            raise ValueError("bundle requires at least one task")
        if len(value) != len(set(value)):
            raise ValueError("bundle task_ids must be unique")
        return value


class BundleStatusChangedPayload(BaseModel):
    """Payload for an explicit coordinator-level lifecycle transition."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    bundle_id: str
    schema_version: int | None = None
    creation_event_id: str
    bundle_claim_id: str | None = None
    # Old status events intentionally default false so replay preserves their
    # original projection. New terminal transitions opt in to atomic release.
    release_claim: bool = False
    from_status: BundleStatus = Field(alias="from")
    to_status: BundleStatus = Field(alias="to")
    changed_at: datetime.datetime
    reason: str | None = None

    @field_validator("changed_at", mode="after")
    @classmethod
    def _validate_changed_at(cls, value: datetime.datetime) -> datetime.datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("changed_at must be timezone-aware")
        return value.astimezone(datetime.UTC)


class BundleAgentObservedPayload(BaseModel):
    """Payload for optional delegated-agent metadata; never a lifecycle gate."""

    model_config = ConfigDict(extra="forbid")

    bundle_id: str
    creation_event_id: str
    observation: DelegatedAgentObservation
    # V12 events omitted this marker and advanced bundle.updated_at. Modern
    # metadata-only events set it true so observations cannot gate lifecycle.
    metadata_only: bool = False


class BundleReviewRecordedPayload(BaseModel):
    """Canonical adversarial verdict recorded against one bundle generation."""

    model_config = ConfigDict(extra="forbid")

    id: str
    bundle_id: str
    creation_event_id: str
    # Absent only in canonical v12 logs. Live v13+ appends reject None; replay
    # maps it to the history-preserving ``legacy-unbound`` lineage.
    disposition_event_id: str | None = None
    review_round: int = Field(ge=1)
    angle: str
    reviewed_by: str
    decision: ReviewDecision
    notes: str | None = None
    created_at: datetime.datetime

    @field_validator(
        "id",
        "bundle_id",
        "creation_event_id",
        "angle",
        "reviewed_by",
    )
    @classmethod
    def _validate_review_identity(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("bundle review identity fields must not be blank")
        return value

    @field_validator("disposition_event_id")
    @classmethod
    def _validate_optional_disposition(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("bundle review disposition identity must not be blank")
        return value

    @field_validator("created_at", mode="after")
    @classmethod
    def _validate_review_time(cls, value: datetime.datetime) -> datetime.datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("bundle review timestamp must be timezone-aware")
        return value.astimezone(datetime.UTC)

    def to_model(self) -> BundleReviewVerdict:
        data = self.model_dump(mode="json")
        data["disposition_event_id"] = (
            self.disposition_event_id or "legacy-unbound"
        )
        return BundleReviewVerdict.model_validate(data)


class BundlePlanAcknowledgedPayload(BaseModel):
    """Audited operator acceptance of an oversized proposed execution wave."""

    model_config = ConfigDict(extra="forbid")

    prd_id: str
    breaches: list[str] = Field(min_length=1)
    acknowledged_by: str
    created_at: datetime.datetime

    @field_validator("prd_id", "acknowledged_by")
    @classmethod
    def _validate_ack_identity(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("bundle plan acknowledgement identity must not be blank")
        return value

    @field_validator("created_at", mode="after")
    @classmethod
    def _validate_ack_time(cls, value: datetime.datetime) -> datetime.datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("bundle plan acknowledgement time must be timezone-aware")
        return value.astimezone(datetime.UTC)


class BundleCheckpointRecordedPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    bundle_id: str
    creation_event_id: str
    checkpoint: BundleCheckpoint


class BundleSupersededPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    bundle_id: str
    creation_event_id: str
    replacement_bundle_id: str
    superseded_by_actor: str
    superseded_at: datetime.datetime

    @field_validator(
        "bundle_id",
        "creation_event_id",
        "replacement_bundle_id",
        "superseded_by_actor",
    )
    @classmethod
    def _validate_supersession_identity(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("bundle supersession identity must not be blank")
        return value

    @field_validator("superseded_at", mode="after")
    @classmethod
    def _validate_superseded_at(cls, value: datetime.datetime) -> datetime.datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("superseded_at must be timezone-aware")
        return value.astimezone(datetime.UTC)


class BundleWithdrawnPayload(BaseModel):
    """Irreversibly withdraw an unclaimed, unevidenced planned bundle."""

    model_config = ConfigDict(extra="forbid")

    bundle_id: str
    creation_event_id: str
    withdrawn_by_actor: str
    reason: str
    withdrawn_at: datetime.datetime

    @field_validator("bundle_id", "creation_event_id", "withdrawn_by_actor")
    @classmethod
    def _validate_withdrawal_identity(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("bundle withdrawal fields must not be blank")
        return value

    @field_validator("reason")
    @classmethod
    def _validate_withdrawal_reason(cls, value: str) -> str:
        if (
            not value.strip()
            or len(value.encode("utf-8")) > 4096
            or any(ord(char) < 32 or ord(char) == 127 for char in value)
        ):
            raise ValueError(
                "bundle withdrawal reason must be non-empty printable UTF-8 up to 4096 bytes"
            )
        return value

    @field_validator("withdrawn_at", mode="after")
    @classmethod
    def _validate_withdrawn_at(cls, value: datetime.datetime) -> datetime.datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("withdrawn_at must be timezone-aware")
        return value.astimezone(datetime.UTC)


class BundleMemberClaimPayload(BaseModel):
    """One internal task authorization under a public bundle claim."""

    model_config = ConfigDict(extra="forbid")

    id: str
    task_id: str
    generation: StrictInt | None = Field(default=None, ge=1)
    attestation_context: ClaimAttestationContext | None = None

    @model_validator(mode="after")
    def _context_requires_generation(self) -> BundleMemberClaimPayload:
        if self.attestation_context is not None and self.generation is None:
            raise ValueError("bundle member attestation requires an explicit generation")
        return self


class BundleClaimedPayload(BaseModel):
    """Atomic coordinator claim plus all member evidence authorizations."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1)
    bundle_id: str = Field(min_length=1)
    creation_event_id: str = Field(min_length=1)
    expected_scope_digest: StrictStr | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    claimed_by: str = Field(min_length=1)
    branch: str | None = None
    worktree_path: str | None = None
    git_metadata: ClaimGitMetadata | None = None
    session_id: str | None = None
    expected_files: list[str] = Field(default_factory=list)
    member_claims: list[BundleMemberClaimPayload]
    created_at: datetime.datetime
    lease_expires_at: datetime.datetime
    last_heartbeat_at: datetime.datetime

    @field_validator("id", "bundle_id", "creation_event_id", "claimed_by")
    @classmethod
    def _validate_nonblank_identity(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("bundle claim identity fields must not be blank")
        return value

    @field_validator("created_at", "lease_expires_at", "last_heartbeat_at")
    @classmethod
    def _validate_timestamps(cls, value: datetime.datetime) -> datetime.datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("bundle claim timestamps must be timezone-aware")
        return value.astimezone(datetime.UTC)

    @model_validator(mode="after")
    def _validate_member_claims(self) -> BundleClaimedPayload:
        if not self.member_claims:
            raise ValueError("bundle claim requires member claims")
        ids = [member.id for member in self.member_claims]
        tasks = [member.task_id for member in self.member_claims]
        if len(ids) != len(set(ids)) or len(tasks) != len(set(tasks)):
            raise ValueError("bundle member claim ids and task ids must be unique")
        pairs = zip(ids, tasks, strict=True)
        if not all(member_id.strip() and task_id.strip() for member_id, task_id in pairs):
            raise ValueError("bundle member claim ids and task ids must not be blank")
        if not (
            self.created_at <= self.last_heartbeat_at <= self.lease_expires_at
        ):
            raise ValueError(
                "bundle claim timestamps require created_at <= heartbeat <= expiry"
            )
        if self.git_metadata is not None:
            if self.branch != self.git_metadata.branch:
                raise ValueError("bundle branch must match Git metadata")
            if self.worktree_path != self.git_metadata.worktree_path:
                raise ValueError("bundle worktree must match Git metadata")
        return self


class BundleProgressNotedPayload(BaseModel):
    """Audit-only coordinator progress for an active bundle claim."""

    model_config = ConfigDict(extra="forbid")

    bundle_id: str
    creation_event_id: str
    bundle_claim_id: str
    actor: str = Field(min_length=1)
    phase: str = Field(min_length=1)
    detail: str | None = None
    member_task_ids: list[str] = Field(default_factory=list)
    noted_at: datetime.datetime

    @field_validator(
        "bundle_id", "creation_event_id", "bundle_claim_id", "actor", "phase"
    )
    @classmethod
    def _validate_nonblank_progress(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("bundle progress identity and phase must not be blank")
        return value

    @field_validator("noted_at")
    @classmethod
    def _validate_noted_at(cls, value: datetime.datetime) -> datetime.datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("noted_at must be timezone-aware")
        return value.astimezone(datetime.UTC)

    @field_validator("member_task_ids")
    @classmethod
    def _validate_members_unique(cls, value: list[str]) -> list[str]:
        if len(value) != len(set(value)):
            raise ValueError("member_task_ids must be unique")
        return value


class BundleClaimRenewedPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    bundle_claim_id: str = Field(min_length=1)
    bundle_id: str = Field(min_length=1)
    renewed_by: str = Field(min_length=1)
    lease_expires_at: datetime.datetime
    last_heartbeat_at: datetime.datetime

    @field_validator("bundle_claim_id", "bundle_id", "renewed_by")
    @classmethod
    def _validate_nonblank_renewal(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("bundle renewal identity must not be blank")
        return value

    @field_validator("lease_expires_at", "last_heartbeat_at")
    @classmethod
    def _validate_renewed_times(cls, value: datetime.datetime) -> datetime.datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("bundle renewal timestamps must be timezone-aware")
        return value.astimezone(datetime.UTC)


class BundleClaimReleasedPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    bundle_claim_id: str = Field(min_length=1)
    bundle_id: str = Field(min_length=1)
    released_by: str = Field(min_length=1)
    release_reason: str | None = None
    force: bool = False

    @field_validator("bundle_claim_id", "bundle_id", "released_by")
    @classmethod
    def _validate_nonblank_release(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("bundle release identity must not be blank")
        return value


class BundleClaimStalePayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    bundle_claim_id: str = Field(min_length=1)
    bundle_id: str = Field(min_length=1)
    detected_at: datetime.datetime
    actor: str = Field(min_length=1)

    @field_validator("bundle_claim_id", "bundle_id", "actor")
    @classmethod
    def _validate_nonblank_stale(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("bundle stale identity must not be blank")
        return value

    @field_validator("detected_at")
    @classmethod
    def _validate_detected_at(cls, value: datetime.datetime) -> datetime.datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("detected_at must be timezone-aware")
        return value.astimezone(datetime.UTC)


class ClaimCreatedPayload(BaseModel):
    """Payload for 'claim.created'."""

    model_config = ConfigDict(extra="forbid")

    id: str
    task_id: str
    bundle_claim_id: str | None = None
    claimed_by: str
    # Exact pre-normalization input for the live atomic collision check. Older
    # events omit it and replay never canonicalizes claimed_by.
    actor_input: str | None = None
    claim_type: str
    status: str
    created_at: str
    lease_expires_at: str
    last_heartbeat_at: str
    branch: str | None = None
    worktree_path: str | None = None
    git_metadata: ClaimGitMetadata | None = None
    root_set: RootSetClaimBinding | None = None
    session_id: str | None = None
    expected_files: list[Any] = []
    # v17 lifecycle binding.  Legacy events omit both fields; replay assigns a
    # deterministic generation and leaves the context NULL (not attestable).
    generation: StrictInt | None = Field(default=None, ge=1)
    attestation_context: ClaimAttestationContext | None = None
    # Optional terminal-state fields — present when reading back a Claim
    # model that has already been released/staled (e.g. in replay scenarios
    # where the full Claim dict is passed as the event payload).
    released_at: str | None = None
    release_reason: str | None = None
    # TOCTOU fix — whether this claim was made with --force. Threaded through
    # so the in-transaction expected_files overlap re-check (the source of
    # truth, run inside BEGIN IMMEDIATE) can be overridden exactly like the
    # pre-claim CLI check. Defaults to False so events written before this
    # field existed (and replayed events) still validate and behave as a
    # non-forced claim.
    force: bool = False

    @model_validator(mode="after")
    def _validate_git_metadata(self) -> ClaimCreatedPayload:
        if self.git_metadata is None:
            return self
        if self.branch != self.git_metadata.branch:
            raise ValueError("claim branch must match Git metadata")
        if self.worktree_path != self.git_metadata.worktree_path:
            raise ValueError("claim worktree must match Git metadata")
        if (
            self.attestation_context is not None
            and self.attestation_context.claim_start_sha
            != self.git_metadata.claim_start_sha
        ):
            raise ValueError("claim attestation start must match Git metadata")
        return self


class ClaimReleasedPayload(BaseModel):
    """Payload for 'claim.released'."""

    model_config = ConfigDict(extra="forbid")

    claim_id: str
    released_by: str
    release_reason: str | None = None
    force: bool = False
    # Audit timestamp emitted by ClaimManager.release()
    released_at: str | None = None


class ClaimRenewedPayload(BaseModel):
    """Payload for 'claim.renewed'."""

    model_config = ConfigDict(extra="forbid")

    claim_id: str
    lease_expires_at: str
    last_heartbeat_at: str
    # Audit field emitted by ClaimManager.renew()
    renewed_by: str | None = None
    # Present together only when this renewal consumes a previously persisted
    # external progress attestation.  Absence preserves legacy/file-event renewals.
    attestation_digest: StrictStr | None = Field(
        default=None, pattern=r"^[0-9a-f]{64}$"
    )
    attestation_generation: StrictInt | None = Field(default=None, ge=1)
    attestation_trust_mode: Literal[
        "claim_owner_self_attested", "configured_issuer_verified"
    ] | None = None

    @model_validator(mode="after")
    def _validate_attestation_consumption(self) -> ClaimRenewedPayload:
        values = (
            self.attestation_digest,
            self.attestation_generation,
            self.attestation_trust_mode,
        )
        if any(value is not None for value in values) and any(
            value is None for value in values
        ):
            raise ValueError(
                "attestation digest, generation, and trust mode must be supplied together"
            )
        return self


class ClaimStalePayload(BaseModel):
    """Payload for 'claim.stale'.

    All fields sent by stale.py (the stale detector) are listed here.
    """

    model_config = ConfigDict(extra="forbid")

    claim_id: str
    detected_at: str
    reason: str
    # Additional fields sent by the stale detector (stale.py)
    task_id: str | None = None
    expired_at: str | None = None
    actor: str | None = None


class EvidenceSubmittedPayload(BaseModel):
    """Payload for 'evidence.submitted'."""

    model_config = ConfigDict(extra="forbid")

    task_id: str
    claim_id: str
    submitted_by: str
    evidence_id: str
    commands_run: list[StrictStr] = []
    files_changed: list[StrictStr] = []
    output_excerpt: str | None = None
    pr_url: str | None = None
    commit_sha: str | None = None
    screenshots: list[StrictStr] = []
    known_limitations: str | None = None
    # SL-3 / B48: typed proofs, validated at write time (a malformed proof
    # raises here, not silently at replay). Defaults to [] so pre-SL-3 logs
    # (no ``proofs`` key) stay replayable.
    proofs: list[ProofArtifact] = Field(default_factory=list)
    # Evidence contracts (issue #153) — optional evidence role; absent key
    # (every pre-existing row) means completion, the historical meaning.
    # Typed as the enum (review finding): an out-of-range category must be
    # rejected at WRITE time, not poison every later evidence read.
    category: EvidenceCategory | None = None
    # Owner-coordinated root-set submissions retain their independently
    # addressable per-root review material in the immutable event.  It stays
    # optional so historical and ordinary single-root evidence keep their
    # existing representation.
    root_set_evidence: dict[str, Any] | None = None
    # Issue #299 — changed files observed from git at submission (omitted/None
    # when git observation was skipped or predates schema v27).
    observed_files: list[StrictStr] | None = None

    @model_validator(mode="after")
    def _validate_claim_command_proof_batch(self) -> EvidenceSubmittedPayload:
        if self.root_set_evidence is not None:
            evidence = self.root_set_evidence
            if set(evidence) != {
                "schema", "submission_id", "serving_manifest_digest",
                "owner_manifest_digest", "roots",
            } or evidence.get("schema") != "anvil.root-set-evidence/v1":
                raise ValueError("root-set evidence has an unsupported schema")
            for field in ("submission_id",):
                value = evidence.get(field)
                if not isinstance(value, str) or not value or len(value) > 128:
                    raise ValueError("root-set evidence identity is invalid")
            for field in ("serving_manifest_digest", "owner_manifest_digest"):
                value = evidence.get(field)
                if (
                    not isinstance(value, str)
                    or len(value) != 64
                    or any(c not in "0123456789abcdef" for c in value)
                ):
                    raise ValueError("root-set evidence digest is invalid")
            roots = evidence.get("roots")
            if not isinstance(roots, list) or not 1 <= len(roots) <= 16:
                raise ValueError("root-set evidence roots are invalid")
            seen: set[str] = set()
            for root in roots:
                if not isinstance(root, dict) or set(root) != {
                    "root_id", "baseline_sha", "artifact_digest",
                    "verification_digest", "commands", "files",
                }:
                    raise ValueError("root-set evidence root is invalid")
                root_id = root.get("root_id")
                if (
                    not isinstance(root_id, str)
                    or not root_id
                    or len(root_id) > 128
                    or root_id in seen
                ):
                    raise ValueError("root-set evidence root is invalid")
                seen.add(root_id)
                for field in ("baseline_sha", "artifact_digest", "verification_digest"):
                    value = root.get(field)
                    allowed = {40, 64} if field == "baseline_sha" else {64}
                    if (
                        not isinstance(value, str)
                        or len(value) not in allowed
                        or any(c not in "0123456789abcdef" for c in value)
                    ):
                        raise ValueError("root-set evidence digest is invalid")
                commands = root.get("commands")
                files = root.get("files")
                invalid_commands = (
                    not isinstance(commands, list)
                    or not commands
                    or len(commands) > 32
                    or any(
                        not isinstance(value, str)
                        or not value
                        or len(value) > 1024
                        or any(ord(c) < 32 for c in value)
                        for value in commands
                    )
                )
                invalid_files = (
                    not isinstance(files, list)
                    or len(files) > 256
                    or any(
                        not isinstance(value, str)
                        or not value
                        or len(value) > 512
                        or value.startswith("/")
                        or ".." in value.split("/")
                        or any(ord(c) < 32 for c in value)
                        for value in files
                    )
                )
                if invalid_commands or invalid_files:
                    raise ValueError("root-set evidence material is invalid")
                if not files and root["artifact_digest"] != hashlib.sha256(b"").hexdigest():
                    raise ValueError("unchanged root evidence must retain the empty patch digest")
        imported = [proof for proof in self.proofs if isinstance(proof, ClaimCommandProof)]
        if len(imported) > MAX_CLAIM_COMMAND_PROOF_BATCH_ITEMS:
            raise ValueError("too many claim-bound command proofs in one submission")
        artifact_sizes = [
            len(
                canonical_json_bytes(
                    proof.model_dump(mode="json"),
                    max_bytes=MAX_CLAIM_COMMAND_PROOF_ARTIFACT_BYTES,
                    max_string_bytes=MAX_CLAIM_COMMAND_PROOF_ARTIFACT_BYTES,
                )
            )
            for proof in imported
        ]
        total_bytes = sum(artifact_sizes)
        if total_bytes > MAX_CLAIM_COMMAND_PROOF_BATCH_BYTES:
            raise ValueError("claim-bound command proof batch exceeds its byte limit")
        digests = [proof.semantic_digest for proof in imported]
        if len(digests) != len(set(digests)):
            raise ValueError("claim-bound command proof batch contains a duplicate digest")
        remaining_commands = [
            value for value in self.commands_run if isinstance(value, str)
        ]
        for proof in imported:
            if proof.exit_code != 0:
                raise ValueError("claim-bound command proof requires exit_code 0")
            try:
                remaining_commands.remove(proof.command)
            except ValueError:
                raise ValueError(
                    "each claim-bound command proof command must have one exact "
                    "commands_run entry"
                ) from None
        return self


class AcceptedAttemptInvalidation(BaseModel):
    """Explicit prospective invalidation; the accepted historical event survives."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    accepted_event_id: StrictStr = Field(min_length=1, max_length=255)
    binding_digest: StrictStr = Field(pattern=r"^[0-9a-f]{64}$")
    decision_id: StrictStr = Field(min_length=1, max_length=255)
    reason: StrictStr = Field(min_length=1, max_length=4096)
    evidence_gap_reference: StrictStr = Field(min_length=1, max_length=4096)
    evidence_gap_sha256: StrictStr = Field(pattern=r"^[0-9a-f]{64}$")
    evidence_gap_reviewed_by: StrictStr = Field(min_length=1, max_length=4096)
    confirmed: StrictBool

    @model_validator(mode="after")
    def _require_confirmation(self) -> AcceptedAttemptInvalidation:
        if not self.confirmed:
            raise ValueError("invalidation requires explicit confirmation")
        return self

    @field_validator("decision_id", "reason", "evidence_gap_reference", "evidence_gap_reviewed_by")
    @classmethod
    def _nonblank(cls, value: str) -> str:
        if not value.strip() or any(ord(ch) < 32 for ch in value):
            raise ValueError("invalidation identities and review references must be nonblank")
        return value


class TaskAppliedPayload(BaseModel):
    """Payload for 'task.applied'."""

    model_config = ConfigDict(extra="forbid")

    task_id: str
    reviewer: str
    decision: Literal["accepted", "rejected"]
    notes: str | None = None
    # Present on every new live event. Historical events omit it; replay uses
    # that distinction to preserve legacy unbound reviews without letting a
    # single removed/null provenance field downgrade a v1 event.
    schema_version: Literal[1] | None = None
    # New accepted events bind the exact finalized evidence attempt. Historical
    # events omit this field and replay to the legacy unbound review shape.
    review_attempt_id: str | None = None
    # Additive for replay: historical rejected events omit provenance and are
    # projected as quality by the writer. New live rejections must carry the
    # exact engine-derived object validated under the append lock.
    rejection: TaskRejectionProvenance | None = None
    invalidation: AcceptedAttemptInvalidation | None = None
    expected_evidence_id: str | None = None
    expected_task_updated_at: datetime.datetime | None = None
    # Scoped grants require this version and finalized bundle review live and
    # on replay. Historical unscoped grants retain their original semantics.
    bundle_review_guard_version: StrictInt | None = Field(default=None, ge=1, le=1)

    @model_validator(mode="after")
    def _validate_rejection_shape(self) -> TaskAppliedPayload:
        if self.bundle_review_guard_version is not None and self.decision != "accepted":
            raise ValueError("bundle review guard applies only to acceptance")
        if (self.expected_evidence_id is None) != (self.expected_task_updated_at is None):
            raise ValueError("review preconditions require both evidence and task version")
        if self.invalidation is not None and (
            self.decision != "rejected" or self.schema_version != 1
            or self.notes != self.invalidation.reason
        ):
            raise ValueError("invalidation requires a versioned rejected review and exact reason")
        if self.decision != "rejected" and self.rejection is not None:
            raise ValueError("only a rejected task review may carry provenance")
        if self.decision == "rejected" and self.review_attempt_id is not None:
            raise ValueError("rejected review attempt is carried by provenance")
        if self.schema_version == 1:
            if self.decision == "accepted" and self.review_attempt_id is None:
                raise ValueError("v1 accepted review requires review_attempt_id")
            if self.decision == "rejected" and self.rejection is None:
                raise ValueError("v1 rejected review requires provenance")
        return self


class FileChangedPayload(BaseModel):
    """Payload for 'file_changed' — audit-trail-only event.

    The handler is a no-op.  This model exists to make the dispatch table
    uniform and to validate that the payload shape is known.

    Known fields come from both the CLI hook (hooks.py) and the bash hook
    (hooks/record-file-change.sh).  All fields are optional because older
    JSONL records may omit some of them.
    """

    model_config = ConfigDict(extra="forbid")

    file: str | None = None
    tool: str | None = None
    actor: str | None = None
    changed_at: str | None = None
    # Bash hook uses these keys instead of the CLI hook convention:
    entity_type: str | None = None
    entity_id: str | None = None
    source: str | None = None


class ProgressNotedPayload(BaseModel):
    """Payload for 'progress.noted' — audit-trail-only event emitted by the MCP
    submit_progress tool (Phase 6).

    The handler is a no-op: the JSONL row is the audit record.  No SQLite
    mutation is performed — task status does not change.  This model exists to
    keep the dispatch table uniform and to enforce the known field schema via
    extra='forbid'.
    """

    model_config = ConfigDict(extra="forbid")

    task_id: str
    actor: str
    notes: str
    noted_at: str
    # retro-opps T010 — optional structured phase for the heartbeat bus.
    # Optional so every pre-T010 JSONL row still replays; extra='forbid'
    # still rejects unknown keys.
    phase: str | None = None
    detail: str | None = None
    timing: CommandTimingReceipt | None = None


class ProgressEvidenceCorePayload(BaseModel):
    """Stable semantic identity of one externally verified progress fact."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[1]
    kind: Literal["commit", "file"]
    project_id: StrictStr = Field(min_length=1, max_length=255)
    claim_id: StrictStr = Field(min_length=1, max_length=255)
    generation: StrictInt = Field(ge=1)
    task_id: StrictStr = Field(min_length=1, max_length=255)
    task_revision: StrictStr = Field(pattern=r"^[0-9a-f]{64}$")
    prd_id: StrictStr = Field(min_length=1, max_length=255)
    prd_revision: StrictInt = Field(ge=1)
    claimed_by: StrictStr = Field(min_length=1, max_length=4096)
    repository_id: StrictStr = Field(pattern=r"^[0-9a-f]{64}$")
    claim_start_sha: StrictStr = Field(pattern=r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
    commit_sha: StrictStr = Field(pattern=r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
    path: StrictStr = Field(min_length=1, max_length=4096)
    prior_sha256: StrictStr | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    file_sha256: StrictStr = Field(pattern=r"^[0-9a-f]{64}$")

    @field_validator("schema_version", mode="before")
    @classmethod
    def _strict_schema_version(cls, value: Any) -> Any:
        if type(value) is not int:
            raise ValueError("schema_version must be an integer")
        return value


class ProgressSignedPayload(ProgressEvidenceCorePayload):
    """Exact Ed25519 signature preimage, including issuance time."""

    issued_at: StrictStr

    @field_validator("issued_at")
    @classmethod
    def _validate_issued_at(cls, value: str) -> str:
        try:
            parsed = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            raise ValueError("issued_at must be ISO 8601") from None
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            raise ValueError("issued_at must be timezone-aware")
        return value


class ProgressIssuerPayload(BaseModel):
    """Durable issuer material required to re-verify a detached signature."""

    model_config = ConfigDict(extra="forbid")

    algorithm: Literal["ed25519"]
    signer_id: StrictStr = Field(pattern=r"^[0-9a-f]{16}$")
    public_key: StrictStr = Field(pattern=r"^[0-9a-f]{64}$")
    signature: StrictStr = Field(pattern=r"^[0-9a-f]{128}$")


class ProgressAttestedPayload(BaseModel):
    """Payload for ``progress.attested`` durable claim-bound evidence."""

    model_config = ConfigDict(extra="forbid")

    semantic_digest: StrictStr = Field(pattern=r"^[0-9a-f]{64}$")
    envelope_id: StrictStr | None = Field(default=None, max_length=255)
    claim_id: StrictStr = Field(min_length=1)
    task_id: StrictStr = Field(min_length=1)
    claimed_by: StrictStr = Field(min_length=1)
    generation: StrictInt = Field(ge=1)
    repository_id: StrictStr = Field(min_length=1, max_length=512)
    claim_start_sha: StrictStr = Field(pattern=r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
    prd_id: StrictStr = Field(min_length=1, max_length=255)
    prd_revision: StrictInt = Field(ge=1)
    task_revision: StrictStr = Field(min_length=1, max_length=255)
    kind: Literal["commit", "file"]
    commit_sha: StrictStr | None = Field(
        default=None, pattern=r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$"
    )
    changed_paths: list[StrictStr] = Field(default_factory=list)
    path: StrictStr | None = Field(default=None, min_length=1, max_length=4096)
    file_sha256: StrictStr | None = Field(
        default=None, pattern=r"^[0-9a-f]{64}$"
    )
    attested_at: str
    recorded_at: str
    trust_mode: Literal[
        "claim_owner_self_attested", "configured_issuer_verified"
    ]
    issuer_id: StrictStr | None = Field(default=None, max_length=255)
    evidence_core: ProgressEvidenceCorePayload
    signed_payload: ProgressSignedPayload
    issuer: ProgressIssuerPayload | None = None

    @field_validator("attested_at", "recorded_at")
    @classmethod
    def _validate_attestation_time(cls, value: str) -> str:
        try:
            parsed = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            raise ValueError("attestation timestamps must be ISO 8601") from None
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            raise ValueError("attestation timestamps must be timezone-aware")
        return value

    @model_validator(mode="after")
    def _validate_kind_and_issuer(self) -> ProgressAttestedPayload:
        if self.kind == "commit":
            if self.commit_sha is None or not self.changed_paths:
                raise ValueError("commit attestation requires commit_sha and changed_paths")
            if self.path is not None or self.file_sha256 is not None:
                raise ValueError("commit attestation cannot carry file-only fields")
        else:
            if self.commit_sha is not None or self.changed_paths:
                raise ValueError("file attestation cannot carry commit-only fields")
            if self.path is None or self.file_sha256 is None:
                raise ValueError("file attestation requires path and file_sha256")
        if self.trust_mode == "configured_issuer_verified":
            if (
                self.issuer_id is None
                or not self.issuer_id.strip()
                or self.issuer is None
            ):
                raise ValueError("issuer-verified attestation requires issuer_id")
        elif self.issuer_id is not None or self.issuer is not None:
            raise ValueError("self-attested progress cannot declare issuer material")
        signed = self.signed_payload.model_dump(mode="json")
        issued_at = signed.pop("issued_at")
        if signed != self.evidence_core.model_dump(mode="json"):
            raise ValueError("signed payload must contain exactly the evidence core")
        if issued_at != self.attested_at:
            raise ValueError("signed payload issuance must match attested_at")
        return self


class SyncMappingUpsertedPayload(BaseModel):
    """Payload for 'sync_mapping.upserted' — Phase 8 external-system sync.

    Mirrors the SyncMapping model (state/models.py). The handler INSERTs a new
    row or, on (task_id, external_system) conflict, UPDATEs the existing row.

    Field-by-field mirror of :class:`anvil.state.models.SyncMapping`.
    When a new field is added to ``SyncMapping`` it MUST be added here too —
    ``apply_sync_mapping`` constructs this payload from the canonical model
    and any mismatch surfaces at the call site (extra='forbid' on this model).
    """

    model_config = ConfigDict(extra="forbid")

    task_id: str | None = None
    external_system: str
    external_id: str
    external_url: str | None = None
    last_synced_at: str
    sync_state: str = "in_sync"
    conflict_resolution_strategy: str = "prompt"
    provider_metadata: dict[str, Any] = Field(default_factory=dict)
    # v0.3 multi-PRD partition (T026). Both default so a PRE-change
    # ``sync_mapping.upserted`` event (which never carried these keys)
    # deserialises with ``entity_kind='task'`` and ``prd_id='default'`` — the
    # same shape the in-place v6->v7 migration backfills (every legacy mapping
    # is owned by the default PRD), so replay reconstructs the migrated table.
    prd_id: str = DEFAULT_PRD_ID
    entity_kind: Literal["task", "prd"] = "task"


class SyncMappingDeletedPayload(BaseModel):
    """Payload for 'sync_mapping.deleted' — Phase 8 external-system sync.

    Composite-key delete: removes all sync_mappings rows for ``task_id``
    (across every external_system). If you need per-system deletion supply
    ``external_system`` as well; when None, every mapping for the task is
    removed.
    """

    model_config = ConfigDict(extra="forbid")

    task_id: str
    external_system: str | None = None


class TaskSyncedFromRemotePayload(BaseModel):
    """Payload for 'task.synced_from_remote' — Phase 8 pull-applies-remote.

    Emitted by the sync CLI's pull path when the remote payload has
    legitimately moved ahead of local state (``remote_moved AND NOT
    local_moved``) — i.e. a non-conflict update. The handler overwrites
    the local Task's ``title``, ``description``, and ``status`` fields
    with the remote values, then bumps ``updated_at``.

    Why a dedicated action (rather than re-using ``task.status_changed``
    or ``task.created``)?
    * ``task.status_changed`` only carries status, so title/description
      updates would silently drop.
    * ``task.created`` with INSERT OR REPLACE semantics would risk losing
      Task fields not present in the remote payload (scores, dependencies,
      verification, …).

    The forbid-extras schema means callers cannot accidentally smuggle
    other Task fields through the pull path — anything the remote knows
    must be explicitly added to this model first.

    Fields
    ------
    task_id:
        Local task id (``T001``) to mutate.
    title, description, status:
        New values pulled from the remote. ``status`` is the local
        :class:`anvil.state.models.TaskStatus` value (already
        translated by the provider, e.g. via ``LABEL_TO_STATUS``).
    actor:
        Audit string for who/what triggered this pull (e.g.
        ``"sync.github_issues"``).
    """

    model_config = ConfigDict(extra="forbid")

    task_id: str
    title: str
    description: str
    status: str
    actor: str | None = None


# ---------------------------------------------------------------------------
# Phase 8 Wave 3 — sync.* audit events (Task 6 / cli/sync.py)
# Phase 9 T3 — discriminated union (one concrete subclass per `sync.*` action)
# ---------------------------------------------------------------------------
#
# Every push / pull / conflict / batch operation emits a `sync.*` action
# whose handler is an audit-only no-op (like ``file_changed`` and
# ``progress.noted``).  The JSONL row IS the audit record; no SQLite mutation
# is performed by these events themselves.  The actual mapping persistence
# happens via the existing ``sync_mapping.upserted`` event, kept separate so
# replay-from-empty can reconstruct mappings without depending on ``sync.*``.
#
# Phase 8 used a SINGLE all-optional ``SyncAuditPayload`` model — every field
# was ``str | None = None``.  That accepted ``strategy="foo"`` on a
# ``sync.batch.completed`` event without complaint, and missed the chance to
# enforce that ``sync.push.failed`` actually carries an
# ``exception_message``.  Phase 9 T3 replaces it with a Pydantic v2
# discriminated union: each action has its own subclass with only the fields
# that action actually carries, ``extra="forbid"`` rejects unknown keys, and
# the discriminator dispatches O(1) on the ``action`` literal.
#
# Backwards compatibility:
# * ``SyncAuditPayload`` is preserved as a module-level type-form —
#   ``Annotated[Union[...], Field(discriminator="action")]`` — so existing
#   imports still resolve.  This is NOT a ``typing.TypeAlias`` (no
#   ``: TypeAlias =`` annotation) and NOT a ``BaseModel`` subclass; it is a
#   Pydantic discriminated-union *type form*.  Callers that used to write
#   ``SyncAuditPayload.model_validate(d)`` directly MUST migrate to
#   ``TypeAdapter(SyncAuditPayload).validate_python(d)`` OR look up the
#   concrete subclass from ``ACTION_TO_PAYLOAD``.
# * ``ACTION_TO_PAYLOAD`` maps each ``sync.*`` action string to its concrete
#   subclass for direct dispatcher lookup
#   (``state/sqlite.py:_apply_mutation`` is the obvious consumer).
#
# Action coverage — the T3 plan enumerates 10 action strings (push.{started,
# completed, deferred, failed}, pull.{started, completed, deferred, failed},
# reconciliation.{started, completed}).  ``cli/sync.py`` ALSO emits
# ``sync.batch.{started, completed}`` and ``sync.conflict_detected`` today,
# and ``state/sqlite.py``'s dispatch table registers all of them against
# ``SyncAuditPayload``.  Omitting them from the union would break the
# dispatcher the moment T3 lands.  We therefore include subclasses for the
# emitted-today set as well; the T3-listed reconciliation events are
# included for forward-compat (no emitter today; T5+ may add them).


class _SyncAuditBase(BaseModel):
    """Private base for every ``sync.*`` audit payload.

    Carries the fields that EVERY ``sync.*`` event populates: the registry
    ``provider_id`` of the provider in play.  ``extra="forbid"`` is set here
    so every subclass inherits strict-mode validation without restating it.

    The ``action`` discriminator field is declared on each concrete subclass
    as a ``Literal[...]`` with a default value, so the union dispatches O(1)
    on ``action`` AND construction without the kwarg still works
    (``SyncPushStartedPayload(provider_id="github_issues")``).
    """

    model_config = ConfigDict(extra="forbid")

    # provider_id is the closest thing to a universally-present field.
    # ``sync.batch.*`` and ``sync.push.*`` / ``sync.pull.*`` all carry it.
    # The forward-compat reconciliation events leave it optional because a
    # bare reconciliation scan spans every provider.
    provider_id: str | None = None


class SyncBatchStartedPayload(_SyncAuditBase):
    """Payload for ``sync.batch.started`` — entry to ``_run_sync_once``.

    Emitted before any per-task work happens; pairs with a terminal
    ``sync.batch.completed``.
    """

    action: Literal["sync.batch.started"] = "sync.batch.started"
    direction: str | None = None  # "push" / "pull" / "both"
    audit_note: str | None = None  # e.g. "task=T001" when --task is scoped


class SyncBatchCompletedPayload(_SyncAuditBase):
    """Payload for ``sync.batch.completed`` — terminal of ``_run_sync_once``.

    The ``audit_note`` carries the per-iteration totals string
    (``"pushed=N pulled=M failed_push=… failed_pull=… manual_merge_pending=…"``)
    OR the literal ``"no tasks"`` when ``_select_tasks_for_sync`` returned
    empty.  Treat it as descriptive, not as a structured field.
    """

    action: Literal["sync.batch.completed"] = "sync.batch.completed"
    audit_note: str | None = None


class SyncPushStartedPayload(_SyncAuditBase):
    """Payload for ``sync.push.started`` — entry to ``_push_one_task``."""

    action: Literal["sync.push.started"] = "sync.push.started"
    task_id: str
    external_id: str | None = None  # None on first-push (no remote id yet)
    direction: Literal["push"] = "push"


class SyncPushCompletedPayload(_SyncAuditBase):
    """Payload for ``sync.push.completed`` — successful provider push + mapping upsert.

    ``external_id`` is required here (unlike on ``*.started``) because by
    definition the provider has returned an ``ExternalRef`` whose id we
    persisted into the SyncMapping.
    """

    action: Literal["sync.push.completed"] = "sync.push.completed"
    task_id: str
    external_id: str
    direction: Literal["push"] = "push"


class SyncPushDeferredPayload(_SyncAuditBase):
    """Payload for ``sync.push.deferred`` — push intent recorded but not executed.

    Reserved for the T5 ``local_moved``-only path (see Phase 9 T1/T5 plan).
    The local Task has moved ahead of the mapping's ``last_synced_at`` but
    no remote push has yet caught it up; the mapping is bumped to
    ``SyncState.local_ahead`` and this event records the deferral so
    operators monitoring the audit stream can tell ``deferred`` apart from
    ``completed`` or ``failed``.

    ``resolution`` carries a short machine-readable token describing WHY
    the push was deferred (e.g. ``"local_moved_no_push"``).  Free-form
    string at this layer — T5 will define the controlled vocabulary.
    """

    action: Literal["sync.push.deferred"] = "sync.push.deferred"
    task_id: str
    external_id: str | None = None
    direction: Literal["push"] = "push"
    resolution: str | None = None
    audit_note: str | None = None


class SyncPushFailedPayload(_SyncAuditBase):
    """Payload for ``sync.push.failed`` — ``provider.push_task(...)`` raised.

    ``exception_type`` and ``exception_message`` are required: the whole
    point of the ``failed`` event is to capture WHY the push failed.  A
    failed event without an exception message is a contract violation we
    want Pydantic to catch at validate time.
    """

    action: Literal["sync.push.failed"] = "sync.push.failed"
    task_id: str
    exception_type: str
    exception_message: str
    direction: Literal["push"] = "push"


class SyncPullStartedPayload(_SyncAuditBase):
    """Payload for ``sync.pull.started`` — entry to ``_pull_one_task`` after
    ``existing`` SyncMapping is resolved.

    ``external_id`` is required here because the pull is fetched by the
    remote id (``provider.fetch_task(external_id=existing.external_id)``);
    a pull with no remote id to fetch by would have early-returned as
    ``skipped`` before this event fires.
    """

    action: Literal["sync.pull.started"] = "sync.pull.started"
    task_id: str
    external_id: str
    direction: Literal["pull"] = "pull"


class SyncPullCompletedPayload(_SyncAuditBase):
    """Payload for ``sync.pull.completed`` — pull terminal when the pull
    itself was honest (fetch succeeded, mapping bumped to a truthful
    state), even if no local Task row was mutated this iteration.

    Phase 9 T5 splits the old over-broad terminal into two events:
    * ``sync.pull.completed`` — fires when:

      1. A clean pull mutated the local Task (``_apply_remote_to_local``
         ran), OR
      2. The mapping was flipped to ``SyncState.external_deleted``
         (tombstone branch — ``audit_note="external_deleted"``), OR
      3. No divergence existed and the mapping was bumped to
         ``SyncState.in_sync``, OR
      4. The ``local_moved``-only branch — fetch succeeded, no remote
         movement observed, mapping bumped to ``SyncState.local_ahead``.
         The push hint is what's deferred (a paired
         ``sync.push.deferred`` event with
         ``resolution="local_moved_no_push"`` fires), NOT the pull
         terminal itself.  T5 chose this over emitting
         ``sync.pull.deferred`` because the pull WAS honest — only the
         follow-up push needs operator attention.

    * ``sync.pull.deferred`` — fires when the conflict-resolution
      recorded an intent without mutating local state (see
      :class:`SyncPullDeferredPayload`).

    ``audit_note`` carries optional context — today the tombstone branch
    sets it to ``"external_deleted"``.  ``resolution`` is OPTIONAL here:
    a clean pull has no resolution; an immediate-apply conflict branch
    will set ``resolution="remote_wins_applied"`` (T5 deferred to a
    future phase per ``docs/plans/agent-welder-honesty-status.md``).
    """

    action: Literal["sync.pull.completed"] = "sync.pull.completed"
    task_id: str
    external_id: str
    direction: Literal["pull"] = "pull"
    audit_note: str | None = None
    resolution: str | None = None


class SyncPullDeferredPayload(_SyncAuditBase):
    """Payload for ``sync.pull.deferred`` — pull terminal when no local Task
    mutation happened this iteration.

    Two emission paths today (Phase 9 T1 audit):
    * ``manual_merge`` strategy — the merge file was written; the operator
      must act before the pull can complete.  ``audit_note`` is set to
      ``"manual_merge_pending"``.
    * (T5) the five deferred conflict-resolution branches (``local_wins``,
      ``remote_wins``, ``prompt_defaulted_to_local``, ``prompt_chose_local``,
      ``prompt_chose_remote``, plus the catch-all ``prompt_skipped``).
      ``resolution`` carries the branch identifier so the JSONL is
      self-describing.

    ``resolution`` is intentionally a free-form ``str`` and NOT a
    ``Literal[...]`` of known tokens at this layer.  The T5 work in
    ``cli/sync.py`` is what defines the controlled vocabulary
    (``local_wins`` vs ``local_wins_deferred`` is still being debated —
    see status file).  Pinning the literal set here would force a
    payloads.py edit every time T5 adds a new resolution branch.
    """

    action: Literal["sync.pull.deferred"] = "sync.pull.deferred"
    task_id: str
    external_id: str
    direction: Literal["pull"] = "pull"
    resolution: str | None = None
    audit_note: str | None = None


class SyncPullFailedPayload(_SyncAuditBase):
    """Payload for ``sync.pull.failed`` — ``provider.fetch_task(...)`` raised.

    Symmetric with :class:`SyncPushFailedPayload`: ``exception_type`` and
    ``exception_message`` are required.
    """

    action: Literal["sync.pull.failed"] = "sync.pull.failed"
    task_id: str
    external_id: str
    exception_type: str
    exception_message: str
    direction: Literal["pull"] = "pull"


class SyncConflictDetectedPayload(_SyncAuditBase):
    """Payload for ``sync.conflict_detected`` — emitted by ``_resolve_conflict``.

    Every conflict-resolution branch fires this event (manual_merge,
    local_wins, remote_wins, prompt_*).  ``strategy`` is the
    :class:`anvil.state.models.ConflictResolutionStrategy` value as
    a string; ``resolution`` is the short token describing which branch
    handled it (today: ``"local_wins_deferred"``, ``"remote_wins_deferred"``,
    ``"prompt_defaulted_to_local"``, ``"prompt_chose_local"``,
    ``"prompt_chose_remote"``, ``"prompt_skipped"``,
    ``"manual_merge_file_written"``, or
    ``"unknown_strategy:<value>"`` for the defensive ``else``).

    ``audit_note`` carries the merge file path on the ``manual_merge``
    branch; absent otherwise.

    NOT listed in the T3 plan's 10-action enumeration, but emitted today
    by ``cli/sync.py`` and registered in ``state/sqlite.py``'s dispatch
    table against ``SyncAuditPayload`` — omitting it would break dispatch
    the moment T3 lands.
    """

    action: Literal["sync.conflict_detected"] = "sync.conflict_detected"
    task_id: str
    external_id: str
    strategy: str
    resolution: str
    audit_note: str | None = None


class SyncReconciliationStartedPayload(_SyncAuditBase):
    """Payload for ``sync.reconciliation.started``.

    NO emitter today — included per the Phase 9 T3 plan for forward
    compatibility.  When ``ReconciliationEngine.scan()`` is wired to emit
    audit events (planned for a later phase) this is the start marker.

    ``provider_id`` is optional because a bare-reconciliation pass spans
    EVERY configured provider, not a single one.  When the
    reconciliation is scoped to a single provider, set it.
    """

    action: Literal["sync.reconciliation.started"] = "sync.reconciliation.started"
    audit_note: str | None = None


class SyncReconciliationCompletedPayload(_SyncAuditBase):
    """Payload for ``sync.reconciliation.completed``.

    NO emitter today — included per the Phase 9 T3 plan for forward
    compatibility.  Symmetric with
    :class:`SyncReconciliationStartedPayload`.  ``audit_note`` should
    carry the discrepancy summary in a single descriptive string
    (e.g. ``"orphaned_mappings=2 drift_sync_state=0"``).
    """

    action: Literal["sync.reconciliation.completed"] = "sync.reconciliation.completed"
    audit_note: str | None = None


# Discriminated union — Pydantic v2 dispatches O(1) on ``action``.
# Order is informational only; the discriminator field is what selects
# the concrete subclass at ``model_validate`` time.
SyncAuditPayload = Annotated[
    SyncBatchStartedPayload
    | SyncBatchCompletedPayload
    | SyncPushStartedPayload
    | SyncPushCompletedPayload
    | SyncPushDeferredPayload
    | SyncPushFailedPayload
    | SyncPullStartedPayload
    | SyncPullCompletedPayload
    | SyncPullDeferredPayload
    | SyncPullFailedPayload
    | SyncConflictDetectedPayload
    | SyncReconciliationStartedPayload
    | SyncReconciliationCompletedPayload,
    Field(discriminator="action"),
]
"""Backwards-compatible alias.

After Phase 9 T3 this is an ``Annotated[Union[...], Field(discriminator="action")]``
type form, NOT a ``BaseModel`` subclass.  Callers that need a callable
should use ``pydantic.TypeAdapter(SyncAuditPayload).validate_python(d)``
or look up the concrete subclass via :data:`ACTION_TO_PAYLOAD`.
"""


# Direct dispatcher lookup: ``action`` string → concrete subclass.
# ``state/sqlite.py:_apply_mutation`` should use this to map each
# ``sync.*`` event to its specific payload class; calling
# ``SubclassPayload.model_validate(payload_dict)`` works correctly even
# when the dict has no ``action`` key (the Literal default supplies it).
ACTION_TO_PAYLOAD: dict[str, type[BaseModel]] = {
    "sync.batch.started": SyncBatchStartedPayload,
    "sync.batch.completed": SyncBatchCompletedPayload,
    "sync.push.started": SyncPushStartedPayload,
    "sync.push.completed": SyncPushCompletedPayload,
    "sync.push.deferred": SyncPushDeferredPayload,
    "sync.push.failed": SyncPushFailedPayload,
    "sync.pull.started": SyncPullStartedPayload,
    "sync.pull.completed": SyncPullCompletedPayload,
    "sync.pull.deferred": SyncPullDeferredPayload,
    "sync.pull.failed": SyncPullFailedPayload,
    "sync.conflict_detected": SyncConflictDetectedPayload,
    "sync.reconciliation.started": SyncReconciliationStartedPayload,
    "sync.reconciliation.completed": SyncReconciliationCompletedPayload,
}


__all__ = [
    "ACTION_TO_PAYLOAD",
    "BundleAgentObservedPayload",
    "BundleClaimedPayload",
    "BundleClaimReleasedPayload",
    "BundleClaimRenewedPayload",
    "BundleClaimStalePayload",
    "BundleCreatedPayload",
    "BundleMemberClaimPayload",
    "BundleProgressNotedPayload",
    "BundlePlanAcknowledgedPayload",
    "BundleCheckpointRecordedPayload",
    "BundleSupersededPayload",
    "BundleWithdrawnPayload",
    "BundleReviewRecordedPayload",
    "BundleStatusChangedPayload",
    "ClaimCreatedPayload",
    "ClaimReleasedPayload",
    "ClaimRenewedPayload",
    "ClaimStalePayload",
    "ConflictGroupUpsertedPayload",
    "EvidenceSubmittedPayload",
    "FeatureCreatedPayload",
    "FileChangedPayload",
    "PrdApprovedPayload",
    "PrdDecisionResolvedPayload",
    "PrdParsedPayload",
    "PrdReviewedPayload",
    "PrdRevisedPayload",
    "PlanningBatchAppliedPayload",
    "PlanningBatchOperationPayload",
    "ProgressNotedPayload",
    "ProgressAttestedPayload",
    "ProjectCreatedPayload",
    "StateInitializedPayload",
    "SyncAuditPayload",
    "SyncBatchCompletedPayload",
    "SyncBatchStartedPayload",
    "SyncConflictDetectedPayload",
    "SyncMappingDeletedPayload",
    "SyncMappingUpsertedPayload",
    "SyncPullCompletedPayload",
    "SyncPullDeferredPayload",
    "SyncPullFailedPayload",
    "SyncPullStartedPayload",
    "SyncPushCompletedPayload",
    "SyncPushDeferredPayload",
    "SyncPushFailedPayload",
    "SyncPushStartedPayload",
    "SyncReconciliationCompletedPayload",
    "SyncReconciliationStartedPayload",
    "TaskAppliedPayload",
    "TaskCreatedPayload",
    "TaskDependenciesBatchEditedPayload",
    "TaskDependencyEditPayload",
    "TaskDeletedPayload",
    "TaskExpandedPayload",
    "TaskRevisedPayload",
    "TaskScoredPayload",
    "TaskStatusChangedPayload",
    "TaskSyncedFromRemotePayload",
    "FeatureDeletedPayload",
]

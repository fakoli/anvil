"""HTTP POST routing, validation, and preview-confirm guards for Anvil API v2."""

from __future__ import annotations

import json
import os
import re
import secrets
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any, Literal, cast
from urllib.parse import unquote, urlparse

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from anvil.actors import ActorIdentityError, canonicalize_new_actor
from anvil.cli._helpers import (
    PrdSourceIngestError,
    resolve_enrolled_state_dir,
    validate_prd_id,
)
from anvil.config import _ExactDumper, parse_bounded_yaml
from anvil.execution import sync_directory
from anvil.redaction import redact_secrets
from anvil.state.schema import get_schema_version
from anvil.web import (
    MAX_OUTPUT_BYTES,
    MAX_REVISION_BYTES,
    PREVIEW_LIFETIME_SECONDS,
    ActionConfirmation,
    ExecutionConfirmation,
    ExecutionPreviewRequest,
    MetadataPreviewRequest,
    Repository,
    WebError,
    _native_writer,
    load_runtime_config,
    remove_web_workspace,
    upsert_web_workspace,
    workspace_sources,
)

from .models import (
    ApiV2Error,
    BundleCheckpointOutcomeV2,
    BundleCreateOutcomeV2,
    ClaimRenewOutcomeV2,
    LlmProviderNameV2,
    LlmReasoningEffortV2,
    LlmTierNameV2,
    PlanOutcomeV2,
    RepositoryCloseResponseV2,
    RepositoryOpenRequestV2,
    RepositoryOpenResponseV2,
    ReviewTasksOutcomeV2,
    SettingsPreviewResponseV2,
    SettingsUpdateOutcomeV2,
)
from .reads import (
    _MAX_GLOBAL_CONFIG_BYTES,
    _read_global_config_state,
    _redact_nested,
    _repository_summary,
    _sanitize_error_message,
    build_global_settings,
    build_prd_document,
    build_task_inspection,
    validate_identifier,
)
from .server import _send_json, _send_v2_error

_TASK_REVISE_RE = re.compile(
    r"^/api/v2/repositories/([0-9a-f]{24})/tasks/([^/]+)/([^/]+)/revise$"
)
_PRD_REVISE_RE = re.compile(r"^/api/v2/repositories/([0-9a-f]{24})/prds/([^/]+)/revise$")
_TASK_ACTION_RE = re.compile(
    r"^/api/v2/repositories/([0-9a-f]{24})/tasks/([^/]+)/([^/]+)/(preview|confirm)$"
)
_CLAIM_RENEW_RE = re.compile(
    r"^/api/v2/repositories/([0-9a-f]{24})/tasks/([^/]+)/([^/]+)/claim/renew/(preview|confirm)$"
)
_PRD_CREATE_RE = re.compile(
    r"^/api/v2/repositories/([0-9a-f]{24})/prds/create/(preview|confirm)$"
)
_PRD_ACTION_RE = re.compile(
    r"^/api/v2/repositories/([0-9a-f]{24})/prds/([^/]+)/actions/(preview|confirm)$"
)
_SCORE_ACTION_RE = re.compile(
    r"^/api/v2/repositories/([0-9a-f]{24})/score/(preview|confirm)$"
)
_PLAN_ACTION_RE = re.compile(
    r"^/api/v2/repositories/([0-9a-f]{24})/plan/(preview|confirm)$"
)
_REVIEW_TASKS_ACTION_RE = re.compile(
    r"^/api/v2/repositories/([0-9a-f]{24})/review-tasks/(preview|confirm)$"
)
_BUNDLE_CREATE_RE = re.compile(
    r"^/api/v2/repositories/([0-9a-f]{24})/bundles/create/(preview|confirm)$"
)
_BUNDLE_CHECKPOINT_RE = re.compile(
    r"^/api/v2/repositories/([0-9a-f]{24})/bundles/([^/]+)/checkpoint/(preview|confirm)$"
)
_BUNDLE_CLAIM_RE = re.compile(
    r"^/api/v2/repositories/([0-9a-f]{24})/bundles/([^/]+)/claim/(preview|confirm)$"
)
_EXECUTION_RE = re.compile(
    r"^/api/v2/repositories/([0-9a-f]{24})/execution/(preview|confirm)$"
)
_EXECUTION_META_RE = re.compile(
    r"^/api/v2/repositories/([0-9a-f]{24})/execution/metadata/(preview|confirm)$"
)
_SETTINGS_ACTION_RE = re.compile(r"^/api/v2/settings/(preview|confirm)$")
_REPO_CLOSE_RE = re.compile(r"^/api/v2/repositories/([0-9a-f]{24})/close$")

_SAFE_BUNDLE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]*$")
_ENV_VAR_NAME_RE = re.compile(r"^[A-Z_][A-Z0-9_]{0,127}$")
_AWS_KEY_ID_RE = re.compile(r"(?:AKIA|ASIA|AROA|AIDA)[A-Z0-9]{16}")
_FORBIDDEN_MODEL_PREFIXES = (
    "gemini-api:",
    "blade:",
    "evergreen:",
    "beyond-api:",
    "http:",
    "https:",
)
_SETTINGS_WRITE_LOCK = threading.Lock()


def _reject_secret_literal(value: str, field_name: str) -> None:
    if (
        redact_secrets(value) != value
        or "PRIVATE KEY-----" in value
        or _AWS_KEY_ID_RE.search(value) is not None
    ):
        raise ValueError(f"{field_name} cannot contain a secret or credential value.")

_NOT_FOUND_CODES = frozenset(
    {
        "repository_not_found",
        "task_not_found",
        "prd_not_found",
        "bundle_not_found",
        "decision_not_found",
        "job_not_found",
        "not_found",
    }
)
_BAD_REQUEST_CODES = frozenset(
    {
        "invalid_request",
        "invalid_identifier",
        "parse_error",
        "reason_required",
        "invalid_action",
    }
)


class TaskReviseRequestV2(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    expected_revision: int = Field(ge=1)
    expected_status: str = Field(min_length=1, max_length=64)
    expected_updated_at: str = Field(min_length=1, max_length=128)
    title: str | None = Field(default=None, min_length=1, max_length=512)
    description: str | None = Field(default=None, max_length=65_536)
    priority: Literal["critical", "high", "medium", "low"] | None = None
    acceptance_criteria: list[str] | None = Field(default=None, max_length=256)
    verification_commands: list[str] | None = Field(default=None, max_length=64)
    likely_files: list[str] | None = Field(default=None, max_length=256)
    note: str | None = Field(default=None, max_length=4096)

    @model_validator(mode="after")
    def require_at_least_one_field(self) -> TaskReviseRequestV2:
        editable = (
            self.title,
            self.description,
            self.priority,
            self.acceptance_criteria,
            self.verification_commands,
            self.likely_files,
        )
        if all(value is None for value in editable):
            raise ValueError("Task revision must include at least one updated task field")
        return self


class PrdReviseRequestV2(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    expected_revision: int = Field(ge=1)
    expected_source_digest: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    markdown: str = Field(min_length=1, max_length=MAX_REVISION_BYTES)

    @field_validator("markdown")
    @classmethod
    def reject_nul_bytes(cls, value: str) -> str:
        if "\x00" in value:
            raise ValueError("PRD markdown cannot contain NUL bytes")
        return value


class TaskActionPreviewRequestV2(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    action: Literal[
        "ready",
        "backlog",
        "start",
        "block",
        "resume",
        "approve",
        "reject",
        "close",
        "claim",
        "release",
    ]
    task_version: str = Field(pattern=r"^[0-9a-f]{64}$")
    snapshot_digest: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")


class PrdActionPreviewRequestV2(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    action: Literal["review", "approve", "resolve_decision"]
    expected_revision: int = Field(ge=1)
    expected_status: Literal["draft", "reviewed", "approved"] | None = None
    decision_id: str | None = Field(default=None, min_length=1, max_length=128)
    resolution: str | None = Field(default=None, min_length=1, max_length=8192)
    notes: str | None = Field(default=None, max_length=4096)

    @model_validator(mode="after")
    def validate_action_fields(self) -> PrdActionPreviewRequestV2:
        if self.action == "resolve_decision":
            if not self.decision_id:
                raise ValueError("decision_id is required when resolving a PRD decision")
            if self.notes is not None:
                raise ValueError("notes cannot be supplied when resolving a PRD decision")
        else:
            if self.decision_id is not None or self.resolution is not None:
                raise ValueError("decision_id and resolution apply only to resolve_decision")
        return self


class PrdActionConfirmRequestV2(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    preview_id: str = Field(min_length=32, max_length=128)
    confirmed: Literal[True]
    notes: str | None = Field(default=None, max_length=4096)
    resolution: str | None = Field(default=None, min_length=1, max_length=8192)

    @field_validator("confirmed", mode="before")
    @classmethod
    def require_confirmed_true(cls, value: Any) -> Any:
        if value is not True:
            raise ValueError("Explicit confirmation is required")
        return value


ClearableSettingFieldV2 = Literal[
    "llm_provider",
    "llm_model",
    "llm_tier",
    "score_ceiling",
    "default_actor",
    "bedrock_region",
    "bedrock_profile",
    "custom_base_url",
    "custom_api_key_env",
]


def _check_no_control_chars(value: str, field_name: str) -> str:
    if "\x00" in value or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value):
        raise ValueError(f"{field_name} cannot contain control characters.")
    return value


def _validate_model_id_value(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    if (
        not cleaned
        or cleaned.startswith("-")
        or "://" in cleaned
        or cleaned.lower().startswith(_FORBIDDEN_MODEL_PREFIXES)
        or any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in cleaned)
    ):
        raise ValueError("Invalid llm_model identifier.")
    _reject_secret_literal(cleaned, "llm_model")
    return cleaned


class SettingsUpdatePreviewRequestV2(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    llm_provider: LlmProviderNameV2 | None = None
    llm_allow_api: bool | None = None
    llm_model: str | None = Field(default=None, min_length=1, max_length=256)
    llm_tier: LlmTierNameV2 | None = None
    llm_reasoning_effort: LlmReasoningEffortV2 | None = None
    auto_expand: bool | None = None
    auto_expand_threshold: int | None = Field(default=None, ge=1, le=5)
    score_ceiling: int | None = Field(default=None, ge=1, le=5)
    default_actor: str | None = Field(default=None, min_length=1, max_length=128)
    bedrock_region: str | None = Field(default=None, min_length=1, max_length=128)
    bedrock_profile: str | None = Field(default=None, min_length=1, max_length=128)
    custom_base_url: str | None = Field(default=None, min_length=1, max_length=512)
    custom_api_key_env: str | None = Field(default=None, min_length=1, max_length=128)
    clear_fields: list[ClearableSettingFieldV2] = Field(default_factory=list, max_length=16)
    expected_config_digest: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")

    @field_validator("llm_model")
    @classmethod
    def validate_llm_model(cls, value: str | None) -> str | None:
        return _validate_model_id_value(value)

    @field_validator("custom_api_key_env")
    @classmethod
    def validate_custom_api_key_env(cls, value: str | None) -> str | None:
        if value is None:
            return None
        _check_no_control_chars(value, "custom_api_key_env")
        if _ENV_VAR_NAME_RE.fullmatch(value) is None:
            raise ValueError("custom_api_key_env must be an uppercase environment variable name.")
        _reject_secret_literal(value, "custom_api_key_env")
        return value

    @field_validator("custom_base_url")
    @classmethod
    def validate_custom_base_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        _check_no_control_chars(value, "custom_base_url")
        if any(ch.isspace() for ch in value):
            raise ValueError("custom_base_url cannot contain whitespace.")
        _reject_secret_literal(value, "custom_base_url")
        parsed = urlparse(value)
        if parsed.username or parsed.password or "@" in parsed.netloc:
            raise ValueError("custom_base_url cannot include userinfo credentials.")
        if parsed.query or parsed.fragment:
            raise ValueError("custom_base_url cannot include query parameters or fragments.")
        if parsed.scheme == "https" and parsed.hostname:
            return value
        if parsed.scheme == "http" and parsed.hostname == "127.0.0.1":
            return value
        raise ValueError("custom_base_url must use https:// or http://127.0.0.1.")

    @field_validator("default_actor")
    @classmethod
    def validate_default_actor(cls, value: str | None) -> str | None:
        if value is None:
            return None
        try:
            canonical = canonicalize_new_actor(value)
        except ActorIdentityError as exc:
            raise ValueError(str(exc)) from exc
        _reject_secret_literal(canonical, "default_actor")
        return canonical

    @field_validator("bedrock_region", "bedrock_profile")
    @classmethod
    def validate_safe_token(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = _check_no_control_chars(value, "bedrock field").strip()
        if not cleaned or any(ch.isspace() for ch in cleaned):
            raise ValueError("Bedrock setting cannot be blank or contain whitespace.")
        _reject_secret_literal(cleaned, "bedrock field")
        return cleaned

    @model_validator(mode="after")
    def validate_non_empty_and_disjoint(self) -> SettingsUpdatePreviewRequestV2:
        updates = self.model_dump(
            exclude_none=True,
            exclude={"clear_fields", "expected_config_digest"},
        )
        if not updates and not self.clear_fields:
            raise ValueError("At least one setting update or cleared field is required.")
        overlap = set(updates).intersection(self.clear_fields)
        if overlap:
            raise ValueError("Cannot both set and clear the same field.")
        return self


class SettingsConfirmRequestV2(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    preview_id: str = Field(min_length=32, max_length=128)
    confirmed: Literal[True]

    @field_validator("confirmed", mode="before")
    @classmethod
    def require_confirmed_true(cls, value: Any) -> Any:
        if value is not True:
            raise ValueError("Explicit confirmation is required")
        return value


class BundleClaimPreviewRequestV2(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    bundle_id: str | None = Field(
        default=None,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]*$",
        max_length=128,
    )


class BundleClaimConfirmRequestV2(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    preview_id: str = Field(min_length=32, max_length=128)
    confirmed: Literal[True]

    @field_validator("confirmed", mode="before")
    @classmethod
    def require_confirmed_true(cls, value: Any) -> Any:
        if value is not True:
            raise ValueError("Explicit confirmation is required")
        return value


class ClaimRenewPreviewRequestV2(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    claim_id: str | None = Field(default=None, min_length=1, max_length=128)
    lease_minutes: float | None = Field(default=None, gt=0, le=1440, allow_inf_nan=False)

    @field_validator("claim_id")
    @classmethod
    def validate_claim_id(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = _check_no_control_chars(value, "claim_id").strip()
        if not cleaned or any(ch.isspace() for ch in cleaned):
            raise ValueError("claim_id cannot be blank or contain whitespace.")
        return cleaned


class ClaimRenewConfirmRequestV2(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    preview_id: str = Field(min_length=32, max_length=128)
    confirmed: Literal[True]

    @field_validator("confirmed", mode="before")
    @classmethod
    def require_confirmed_true(cls, value: Any) -> Any:
        if value is not True:
            raise ValueError("Explicit confirmation is required")
        return value


class PrdCreatePreviewRequestV2(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    prd_id: str = Field(min_length=1, max_length=128)
    title: str | None = Field(default=None, min_length=1, max_length=256)
    summary: str | None = Field(default=None, max_length=8192)
    markdown: str | None = Field(default=None, min_length=1, max_length=MAX_REVISION_BYTES)

    @field_validator("prd_id")
    @classmethod
    def validate_new_prd_id(cls, value: str) -> str:
        if ":" in value or ".." in value or "/" in value or "\\" in value:
            raise ValueError("Invalid prd_id identifier.")
        try:
            validated = validate_prd_id(value)
        except PrdSourceIngestError as exc:
            raise ValueError("Invalid prd_id identifier.") from exc
        if validated in {"prd", "create"}:
            raise ValueError("Reserved prd_id identifier; use 'default' or a campaign slug.")
        return validated

    @field_validator("title")
    @classmethod
    def validate_title(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = _check_no_control_chars(value, "title").strip()
        if not cleaned:
            raise ValueError("PRD title cannot be blank.")
        return cleaned

    @field_validator("summary")
    @classmethod
    def validate_summary(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if "\x00" in value or any(
            ord(ch) < 0x20 and ch not in {"\n", "\r", "\t"} or ord(ch) == 0x7F
            for ch in value
        ):
            raise ValueError("PRD summary contains disallowed control characters.")
        return value

    @field_validator("markdown")
    @classmethod
    def reject_nul_bytes(cls, value: str | None) -> str | None:
        if value is not None and "\x00" in value:
            raise ValueError("PRD markdown cannot contain NUL bytes.")
        return value

    @model_validator(mode="after")
    def require_title_or_markdown(self) -> PrdCreatePreviewRequestV2:
        if self.markdown is None and not self.title:
            raise ValueError("title is required when markdown is omitted.")
        return self


class PrdCreateConfirmRequestV2(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    preview_id: str = Field(min_length=32, max_length=128)
    confirmed: Literal[True]

    @field_validator("confirmed", mode="before")
    @classmethod
    def require_confirmed_true(cls, value: Any) -> Any:
        if value is not True:
            raise ValueError("Explicit confirmation is required")
        return value


def _validate_safe_scope_prd_id(value: str | None) -> str | None:
    if value is None:
        return None
    _check_no_control_chars(value, "prd_id")
    if ":" in value or ".." in value or "/" in value or "\\" in value:
        raise ValueError("Invalid prd_id identifier.")
    try:
        return validate_prd_id(value)
    except PrdSourceIngestError as exc:
        raise ValueError("Invalid prd_id identifier.") from exc


def _validate_safe_task_ref(value: str | None) -> str | None:
    if value is None:
        return None
    _check_no_control_chars(value, "task_id")
    cleaned = value.strip()
    if (
        not cleaned
        or any(ch.isspace() for ch in cleaned)
        or ".." in cleaned
        or "/" in cleaned
        or "\\" in cleaned
    ):
        raise ValueError("Invalid task_id identifier.")
    return cleaned


class ScorePreviewRequestV2(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    prd_id: str | None = Field(default=None, min_length=1, max_length=128)
    all_prds: bool = False
    task_id: str | None = Field(default=None, min_length=1, max_length=256)
    rescore: bool = False
    use_llm: bool = False
    provider: LlmProviderNameV2 | None = None
    model: str | None = Field(default=None, min_length=1, max_length=256)
    reasoning_effort: LlmReasoningEffortV2 | None = None

    @field_validator("prd_id")
    @classmethod
    def validate_prd_id_field(cls, value: str | None) -> str | None:
        return _validate_safe_scope_prd_id(value)

    @field_validator("task_id")
    @classmethod
    def validate_task_id_field(cls, value: str | None) -> str | None:
        return _validate_safe_task_ref(value)

    @field_validator("model")
    @classmethod
    def validate_model_field(cls, value: str | None) -> str | None:
        return _validate_model_id_value(value)

    @model_validator(mode="after")
    def validate_score_options(self) -> ScorePreviewRequestV2:
        if self.all_prds and self.prd_id is not None:
            raise ValueError("prd_id and all_prds are mutually exclusive.")
        if self.all_prds and self.task_id is not None:
            raise ValueError("task_id cannot be combined with all_prds.")
        if not self.use_llm and any(
            v is not None for v in (self.provider, self.model, self.reasoning_effort)
        ):
            raise ValueError("provider, model, and reasoning_effort require use_llm=True.")
        return self


class ScoreConfirmRequestV2(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    preview_id: str = Field(min_length=32, max_length=128)
    confirmed: Literal[True]

    @field_validator("confirmed", mode="before")
    @classmethod
    def require_confirmed_true(cls, value: Any) -> Any:
        if value is not True:
            raise ValueError("Explicit confirmation is required")
        return value


class PlanPreviewRequestV2(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    prd_id: str | None = Field(default=None, min_length=1, max_length=128)
    expected_prd_revision: int | None = Field(default=None, ge=1)
    expected_source_digest: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    use_llm: bool = False
    no_llm: bool = True
    provider: LlmProviderNameV2 | None = None
    model: str | None = Field(default=None, min_length=1, max_length=256)
    reasoning_effort: LlmReasoningEffortV2 | None = None
    prune_force: bool = False
    propose_bundles: bool = False
    acknowledge_bundle_limits: bool = False

    @field_validator("prd_id")
    @classmethod
    def validate_prd_id_field(cls, value: str | None) -> str | None:
        return _validate_safe_scope_prd_id(value)

    @field_validator("model")
    @classmethod
    def validate_model_field(cls, value: str | None) -> str | None:
        return _validate_model_id_value(value)

    @model_validator(mode="after")
    def validate_plan_options(self) -> PlanPreviewRequestV2:
        if self.use_llm and "no_llm" not in self.model_fields_set:
            self.no_llm = False
        if self.use_llm and self.no_llm:
            raise ValueError("use_llm and no_llm are mutually exclusive.")
        if self.acknowledge_bundle_limits and not self.propose_bundles:
            raise ValueError("acknowledge_bundle_limits requires propose_bundles=True.")
        if (
            not self.use_llm
            and self.no_llm
            and any(v is not None for v in (self.provider, self.model, self.reasoning_effort))
        ):
            raise ValueError(
                "provider, model, and reasoning_effort require use_llm=True or no_llm=False."
            )
        return self


class PlanConfirmRequestV2(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    preview_id: str = Field(min_length=32, max_length=128)
    confirmed: Literal[True]

    @field_validator("confirmed", mode="before")
    @classmethod
    def require_confirmed_true(cls, value: Any) -> Any:
        if value is not True:
            raise ValueError("Explicit confirmation is required")
        return value


class ReviewTasksPreviewRequestV2(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    prd_id: str | None = Field(default=None, min_length=1, max_length=128)
    all_prds: bool = False
    task_ids: list[str] | None = Field(default=None, min_length=1, max_length=500)

    @field_validator("prd_id")
    @classmethod
    def validate_prd_id_field(cls, value: str | None) -> str | None:
        return _validate_safe_scope_prd_id(value)

    @field_validator("task_ids")
    @classmethod
    def validate_task_ids_field(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        cleaned: list[str] = []
        for item in value:
            validated = _validate_safe_task_ref(item)
            assert validated is not None
            cleaned.append(validated)
        return cleaned

    @model_validator(mode="after")
    def validate_review_scope(self) -> ReviewTasksPreviewRequestV2:
        if self.all_prds and self.prd_id is not None:
            raise ValueError("prd_id and all_prds are mutually exclusive.")
        return self


class ReviewTasksConfirmRequestV2(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    preview_id: str = Field(min_length=32, max_length=128)
    confirmed: Literal[True]

    @field_validator("confirmed", mode="before")
    @classmethod
    def require_confirmed_true(cls, value: Any) -> Any:
        if value is not True:
            raise ValueError("Explicit confirmation is required")
        return value


class BundleCreatePreviewRequestV2(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    bundle_id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]*$", min_length=1, max_length=128)
    prd_id: str = Field(default="default", min_length=1, max_length=128)
    task_ids: list[str] = Field(min_length=1, max_length=500)
    coordinator: str | None = Field(default=None, min_length=1, max_length=256)
    max_tasks: int = Field(default=12, ge=1, le=500)
    max_serial_stages: int = Field(default=6, ge=1, le=500)
    max_reviews: int = Field(default=3, ge=1, le=20)
    max_rereviews: int = Field(default=1, ge=0, le=20)
    required_angles: list[str] = Field(default_factory=list, max_length=20)

    @field_validator("bundle_id")
    @classmethod
    def validate_bundle_id_field(cls, value: str) -> str:
        if ".." in value:
            raise ValueError("Invalid bundle_id identifier.")
        return value

    @field_validator("prd_id")
    @classmethod
    def validate_prd_id_field(cls, value: str) -> str:
        validated = _validate_safe_scope_prd_id(value)
        assert validated is not None
        return validated

    @field_validator("task_ids")
    @classmethod
    def validate_task_ids_field(cls, value: list[str]) -> list[str]:
        cleaned: list[str] = []
        for item in value:
            validated = _validate_safe_task_ref(item)
            assert validated is not None
            cleaned.append(validated)
        if len(set(cleaned)) != len(cleaned):
            raise ValueError("task_ids cannot contain duplicates.")
        return cleaned

    @field_validator("coordinator")
    @classmethod
    def validate_coordinator_field(cls, value: str | None) -> str | None:
        if value is None:
            return None
        try:
            canonical = canonicalize_new_actor(value)
        except ActorIdentityError as exc:
            raise ValueError(str(exc)) from exc
        _reject_secret_literal(canonical, "coordinator")
        return canonical

    @field_validator("required_angles")
    @classmethod
    def validate_angles_field(cls, value: list[str]) -> list[str]:
        cleaned: list[str] = []
        for item in value:
            _check_no_control_chars(item, "required_angles")
            stripped = item.strip()
            if not stripped or len(stripped) > 128:
                raise ValueError("Invalid required_angles entry.")
            _reject_secret_literal(stripped, "required_angles")
            cleaned.append(stripped)
        return cleaned


class BundleCreateConfirmRequestV2(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    preview_id: str = Field(min_length=32, max_length=128)
    confirmed: Literal[True]

    @field_validator("confirmed", mode="before")
    @classmethod
    def require_confirmed_true(cls, value: Any) -> Any:
        if value is not True:
            raise ValueError("Explicit confirmation is required")
        return value


class BundleCheckpointPreviewRequestV2(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    bundle_id: str | None = Field(default=None, min_length=1, max_length=128)
    commit_sha: str | None = Field(default=None, min_length=1, max_length=128)
    pr_url: str | None = Field(default=None, min_length=1, max_length=2048)

    @field_validator("commit_sha")
    @classmethod
    def validate_commit_sha(cls, value: str | None) -> str | None:
        if value is None:
            return None
        _check_no_control_chars(value, "commit_sha")
        cleaned = value.strip()
        if not cleaned or any(ch.isspace() for ch in cleaned):
            raise ValueError("Invalid commit_sha.")
        _reject_secret_literal(cleaned, "commit_sha")
        return cleaned

    @field_validator("pr_url")
    @classmethod
    def validate_pr_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        _check_no_control_chars(value, "pr_url")
        cleaned = value.strip()
        if not cleaned or any(ch.isspace() for ch in cleaned):
            raise ValueError("Invalid pr_url.")
        _reject_secret_literal(cleaned, "pr_url")
        parsed = urlparse(cleaned)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or "@" in parsed.netloc
        ):
            raise ValueError("pr_url must be an http:// or https:// URL without credentials.")
        return cleaned

    @model_validator(mode="after")
    def require_delivery_ref(self) -> BundleCheckpointPreviewRequestV2:
        if not self.commit_sha and not self.pr_url:
            raise ValueError("commit_sha or pr_url is required.")
        return self


class BundleCheckpointConfirmRequestV2(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    preview_id: str = Field(min_length=32, max_length=128)
    confirmed: Literal[True]

    @field_validator("confirmed", mode="before")
    @classmethod
    def require_confirmed_true(cls, value: Any) -> Any:
        if value is not True:
            raise ValueError("Explicit confirmation is required")
        return value


def _status_for_web_error(code: str) -> int:
    if code == "busy":
        return 503
    if code == "read_only_repository":
        return 403
    if code in _NOT_FOUND_CODES:
        return 404
    if code in _BAD_REQUEST_CODES:
        return 400
    return 409


def _validate_prd_task(prd_id: str, task_id: str) -> tuple[str, str, str]:
    prd_id = validate_identifier(unquote(prd_id), field="prd_id")
    if ":" in prd_id:
        raise ApiV2Error("invalid_identifier", "Invalid prd_id identifier.", status_code=400)
    task_id = validate_identifier(unquote(task_id), field="task_id")
    if ":" in task_id:
        raise ApiV2Error("invalid_identifier", "Invalid task_id identifier.", status_code=400)
    stored_id = task_id if prd_id == "default" else f"{prd_id}:{task_id}"
    return prd_id, task_id, stored_id


def _validate_bundle_id(bundle_id: str) -> str:
    decoded = unquote(bundle_id)
    if (
        not decoded
        or len(decoded) > 128
        or _SAFE_BUNDLE_ID_RE.fullmatch(decoded) is None
        or ".." in decoded
    ):
        raise ApiV2Error("invalid_identifier", "Invalid bundle_id identifier.", status_code=400)
    return decoded


def _store_preview(
    *,
    previews: dict[str, tuple[float, Repository | None, dict[str, Any]]],
    preview_lock: threading.Lock,
    repository: Repository | None,
    binding: dict[str, Any],
) -> str:
    preview_id = secrets.token_urlsafe(32)
    with preview_lock:
        now = time.monotonic()
        for key, (expires, _, __) in list(previews.items()):
            if expires <= now:
                del previews[key]
        if len(previews) >= 128:
            raise WebError("busy", "Too many pending previews. Try again shortly.")
        previews[preview_id] = (now + PREVIEW_LIFETIME_SECONDS, repository, binding)
    return preview_id


def _pop_preview(
    *,
    previews: dict[str, tuple[float, Repository | None, dict[str, Any]]],
    preview_lock: threading.Lock,
    preview_id: str,
    repository: Repository | None,
    expected_kinds: set[str],
    mark_attempted: bool = False,
) -> dict[str, Any]:
    with preview_lock:
        pending = previews.pop(preview_id, None)
        if pending is None or pending[0] <= time.monotonic():
            raise WebError(
                "preview_expired",
                "This preview expired or was already used. Preview the action again.",
            )
        if pending[1] != repository:
            raise WebError(
                "repository_changed",
                "Repository configuration changed. Preview the action again.",
            )
        binding = pending[2]
        if binding.get("kind") not in expected_kinds:
            raise WebError("preview_kind_mismatch", "Preview does not match this action.")
        if mark_attempted:
            binding["confirmation_attempted"] = True
        return binding


def dispatch_api_v2_post(
    *,
    handler: BaseHTTPRequestHandler,
    request_path: str,
    query: str,
    raw_body: bytes,
    config_path: Path,
    actor: str,
    action_worker: Callable[[Repository, str, str, Any], dict[str, Any]],
    previews: dict[str, tuple[float, Repository | None, dict[str, Any]]],
    preview_lock: threading.Lock,
    retain_inspection: Callable[[Repository, dict[str, Any]], str],
    inspection_binding: Callable[[Repository, str], dict[str, Any]],
    score_jobs: Any = None,
    score_worker: Callable[[Repository, str, dict[str, Any]], dict[str, Any]] | None = None,
    read_index: Any = None,
) -> None:
    """Handle one authenticated, CSRF-verified POST request targeting /api/v2/..."""
    forbidden_paths: tuple[str, ...] = ()
    mutated_repo_id: str | None = None
    try:
        if query:
            raise ApiV2Error(
                "invalid_request",
                "API v2 mutation endpoints do not accept query parameters.",
                status_code=400,
            )

        def lookup_writable_repo(repository_id: str) -> Repository:
            nonlocal forbidden_paths, mutated_repo_id
            repo = next(
                (
                    item
                    for item in load_runtime_config(config_path).repositories
                    if item.id == repository_id
                ),
                None,
            )
            if repo is None:
                raise ApiV2Error(
                    "repository_not_found",
                    "Repository is not enrolled.",
                    status_code=404,
                )
            forbidden_paths = (repo.root,)
            mutated_repo_id = repo.id
            if not _native_writer(repo):
                raise WebError(
                    "read_only_repository",
                    "A separate reader cannot be used to change this repository.",
                )
            return repo

        status_code = 200
        response_bytes: bytes

        if request_path == "/api/v2/repositories/open":
            open_req = RepositoryOpenRequestV2.model_validate_json(raw_body)
            raw_root = open_req.root.strip()
            if not raw_root or "\0" in raw_root:
                raise ApiV2Error("invalid_path", "Workspace path is invalid.", status_code=400)
            expanded_root = Path(raw_root).expanduser()
            if not expanded_root.is_absolute():
                raise ApiV2Error(
                    "invalid_path",
                    "Workspace path must be absolute.",
                    status_code=400,
                )
            try:
                resolved_root = expanded_root.resolve()
            except OSError as exc:
                raise ApiV2Error(
                    "path_not_found",
                    f"Unable to resolve directory: {exc}",
                    status_code=404,
                ) from exc
            if not resolved_root.exists():
                raise ApiV2Error(
                    "path_not_found",
                    f"Directory does not exist: {resolved_root}",
                    status_code=404,
                )
            if not resolved_root.is_dir():
                raise ApiV2Error(
                    "not_a_directory",
                    f"Path is not a directory: {resolved_root}",
                    status_code=400,
                )

            try:
                state_dir = resolve_enrolled_state_dir(resolved_root)
            except Exception as exc:
                raise ApiV2Error(
                    "not_an_anvil_workspace",
                    "Directory does not belong to an initialized Anvil workspace.",
                    status_code=400,
                ) from exc
            db_path = state_dir / "state.db"
            events_path = state_dir / "events.jsonl"
            if not db_path.is_file() or not events_path.is_file():
                raise ApiV2Error(
                    "not_an_anvil_workspace",
                    "Directory is not an initialized Anvil workspace "
                    "(missing .anvil/state.db or events.jsonl).",
                    status_code=400,
                )
            conn: sqlite3.Connection | None = None
            try:
                conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=0.5)
                row = conn.execute("SELECT id, name FROM projects LIMIT 1").fetchone()
                ver_row = conn.execute("PRAGMA user_version").fetchone()
            except sqlite3.Error as exc:
                raise ApiV2Error(
                    "not_an_anvil_workspace",
                    f"Unable to read Anvil state database: {exc}",
                    status_code=400,
                ) from exc
            finally:
                if conn is not None:
                    conn.close()
            if row is None or not row[0]:
                raise ApiV2Error(
                    "not_an_anvil_workspace",
                    "Anvil state database has no initialized project row.",
                    status_code=400,
                )
            proj_id = str(row[0])
            proj_name = str(row[1]) if row[1] else proj_id
            observed_schema = int(ver_row[0]) if ver_row and ver_row[0] else 0
            expected_schema = int(get_schema_version())
            if observed_schema != expected_schema:
                raise ApiV2Error(
                    "schema_mismatch",
                    f"Workspace schema version {observed_schema} does not match "
                    f"server schema {expected_schema}; run anvil migrate state first.",
                    status_code=409,
                )
            repo, open_action = upsert_web_workspace(
                config_path,
                root=resolved_root,
                project_id=proj_id,
                label=open_req.label or proj_name,
                schema_version=observed_schema,
                source="web_ui",
            )
            repo_source = workspace_sources(config_path).get(repo.id, "web_ui")
            mutated_repo_id = repo.id
            summary = _repository_summary(repo, allow_writes=True, source=repo_source)
            response_bytes = (
                RepositoryOpenResponseV2(action=open_action, repository=summary)
                .model_dump_json()
                .encode("utf-8")
            )
        elif (match := _REPO_CLOSE_RE.fullmatch(request_path)) is not None:
            if raw_body.strip() and raw_body.strip() != b"{}":
                raise ApiV2Error(
                    "invalid_request",
                    "Repository close endpoint does not accept payload fields.",
                    status_code=400,
                )
            target_repo_id = match[1]
            mutated_repo_id = target_repo_id
            outcome = remove_web_workspace(config_path, target_repo_id)
            if outcome == "config_managed":
                raise ApiV2Error(
                    "config_managed_repository",
                    "Repositories defined in web config.json must be removed via anvil web remove.",
                    status_code=409,
                )
            if outcome == "not_found":
                raise ApiV2Error(
                    "repository_not_found",
                    "Workspace was not found in web-opened workspaces.",
                    status_code=404,
                )
            response_bytes = (
                RepositoryCloseResponseV2(repository_id=target_repo_id)
                .model_dump_json()
                .encode("utf-8")
            )
        elif _SETTINGS_ACTION_RE.fullmatch(request_path) is not None:
            phase = request_path.rsplit("/", 1)[-1]
            if phase == "preview":
                settings_req = SettingsUpdatePreviewRequestV2.model_validate_json(raw_body)
                with _SETTINGS_WRITE_LOCK:
                    _, _, _, current_digest, _ = _read_global_config_state()
                if (
                    settings_req.expected_config_digest is not None
                    and settings_req.expected_config_digest != current_digest
                ):
                    raise ApiV2Error(
                        "settings_conflict",
                        "Global settings changed on disk. Refresh and preview again.",
                        status_code=409,
                    )
                updates = settings_req.model_dump(
                    exclude_none=True,
                    exclude={"clear_fields", "expected_config_digest"},
                )
                clear_list = list(dict.fromkeys(settings_req.clear_fields))
                diff_keys = sorted([*updates.keys(), *clear_list])
                binding = {
                    "kind": "global_settings_update",
                    "updates": updates,
                    "clear_fields": clear_list,
                    "expected_config_digest": current_digest,
                }
                preview_id = _store_preview(
                    previews=previews,
                    preview_lock=preview_lock,
                    repository=None,
                    binding=binding,
                )
                expires_at = (
                    datetime.now(UTC) + timedelta(seconds=PREVIEW_LIFETIME_SECONDS)
                ).strftime("%Y-%m-%dT%H:%M:%SZ")
                response_bytes = (
                    SettingsPreviewResponseV2(
                        preview_id=preview_id,
                        expires_at=expires_at,
                        actor=actor,
                        summary=(
                            f"Update {len(diff_keys)} global setting(s): "
                            + ", ".join(diff_keys)
                        ),
                        diff_keys=diff_keys,
                        expected_config_digest=current_digest,
                    )
                    .model_dump_json()
                    .encode("utf-8")
                )
            else:
                conf = SettingsConfirmRequestV2.model_validate_json(raw_body)
                binding = _pop_preview(
                    previews=previews,
                    preview_lock=preview_lock,
                    preview_id=conf.preview_id,
                    repository=None,
                    expected_kinds={"global_settings_update"},
                )
                updates = dict(cast(dict[str, Any], binding["updates"]))
                clear_fields = list(cast(list[str], binding["clear_fields"]))
                expected_digest = str(binding["expected_config_digest"])
                with _SETTINGS_WRITE_LOCK:
                    cfg_path, _, _, current_digest, existing = _read_global_config_state()
                    if current_digest != expected_digest:
                        raise ApiV2Error(
                            "settings_conflict",
                            "Global settings changed before confirmation. Preview again.",
                            status_code=409,
                        )
                    next_mapping = dict(existing)
                    for key, value in updates.items():
                        next_mapping[key] = value
                    for key in clear_fields:
                        next_mapping.pop(key, None)
                    try:
                        rendered = yaml.dump(
                            next_mapping,
                            Dumper=_ExactDumper,
                            sort_keys=False,
                            allow_unicode=False,
                        )
                    except (yaml.YAMLError, ValueError) as exc:
                        raise ApiV2Error(
                            "config_write_error",
                            "Could not serialize global configuration.",
                            status_code=502,
                        ) from exc
                    encoded = rendered.encode("utf-8")
                    if len(encoded) > _MAX_GLOBAL_CONFIG_BYTES:
                        raise ApiV2Error(
                            "config_too_large",
                            "Updated global configuration exceeds size limit.",
                            status_code=400,
                        )
                    try:
                        reparsed = parse_bounded_yaml(
                            rendered, read_limit=_MAX_GLOBAL_CONFIG_BYTES
                        )
                    except (yaml.YAMLError, ValueError) as exc:
                        raise ApiV2Error(
                            "config_write_error",
                            "Refused invalid serialized global configuration.",
                            status_code=502,
                        ) from exc
                    if reparsed is None:
                        reparsed = {}
                    if not isinstance(reparsed, dict):
                        raise ApiV2Error(
                            "config_write_error",
                            "Refused non-mapping global configuration output.",
                            status_code=502,
                        )
                    tmp_path = cfg_path.with_name(f".{cfg_path.name}.{uuid.uuid4().hex}.tmp")
                    fd: int | None = None
                    try:
                        if not cfg_path.parent.exists():
                            cfg_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                            if os.name == "posix":
                                os.chmod(cfg_path.parent, 0o700)
                        fd = os.open(
                            tmp_path,
                            os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
                            0o600,
                        )
                        view = memoryview(encoded)
                        written = 0
                        while written < len(encoded):
                            chunk = os.write(fd, view[written:])
                            if chunk <= 0:
                                raise OSError("Short write to global config temporary file")
                            written += chunk
                        if hasattr(os, "fchmod"):
                            os.fchmod(fd, 0o600)
                        else:
                            os.chmod(tmp_path, 0o600)
                        os.fsync(fd)
                        os.close(fd)
                        fd = None
                        os.replace(tmp_path, cfg_path)
                        sync_directory(cfg_path.parent)
                    except OSError as exc:
                        if fd is not None:
                            try:
                                os.close(fd)
                            except OSError:
                                pass
                        tmp_path.unlink(missing_ok=True)
                        raise ApiV2Error(
                            "config_write_error",
                            "Could not persist global configuration.",
                            status_code=502,
                        ) from exc
                    updated_settings = build_global_settings(allow_writes=True)
                updated_keys = sorted([*updates.keys(), *clear_fields])
                response_bytes = (
                    SettingsUpdateOutcomeV2(
                        updated_keys=updated_keys,
                        settings=updated_settings,
                    )
                    .model_dump_json()
                    .encode("utf-8")
                )
        elif (match := _TASK_REVISE_RE.fullmatch(request_path)) is not None:
            repository = lookup_writable_repo(match[1])
            prd_id, task_id, _ = _validate_prd_task(match[2], match[3])
            req = TaskReviseRequestV2.model_validate_json(raw_body)
            action_worker(
                repository,
                actor,
                "task_revise",
                {"prd_id": prd_id, "task_id": task_id, **req.model_dump(exclude_none=True)},
            )
            try:
                response_bytes = (
                    build_task_inspection(
                        repository, prd_id, task_id, allow_writes=True, actor=actor
                    )
                    .model_dump_json()
                    .encode("utf-8")
                )
            except (ApiV2Error, WebError) as exc:
                raise WebError(
                    "outcome_unknown",
                    "Revision was dispatched, but the updated view could not be confirmed. "
                    "Refresh before retrying.",
                ) from exc
        elif (match := _PRD_REVISE_RE.fullmatch(request_path)) is not None:
            repository = lookup_writable_repo(match[1])
            prd_id = validate_identifier(unquote(match[2]), field="prd_id")
            if ":" in prd_id:
                raise ApiV2Error(
                    "invalid_identifier", "Invalid prd_id identifier.", status_code=400
                )
            prd_req = PrdReviseRequestV2.model_validate_json(raw_body)
            action_worker(
                repository,
                actor,
                "prd_revise",
                {"prd_id": prd_id, **prd_req.model_dump(exclude_none=True)},
            )
            try:
                response_bytes = (
                    build_prd_document(repository, prd_id).model_dump_json().encode("utf-8")
                )
            except (ApiV2Error, WebError) as exc:
                raise WebError(
                    "outcome_unknown",
                    "PRD revision was dispatched, but the updated document could not be confirmed. "
                    "Refresh before retrying.",
                ) from exc
        elif (match := _TASK_ACTION_RE.fullmatch(request_path)) is not None:
            repository = lookup_writable_repo(match[1])
            prd_id, task_id, stored_id = _validate_prd_task(match[2], match[3])
            phase = match[4]
            if phase == "preview":
                task_prev = TaskActionPreviewRequestV2.model_validate_json(raw_body)
                if task_prev.action in {"claim", "release"}:
                    result = action_worker(
                        repository,
                        actor,
                        "task_lock_preview",
                        {
                            "prd_id": prd_id,
                            "task_id": task_id,
                            "action": task_prev.action,
                            "task_version": task_prev.task_version,
                        },
                    )
                else:
                    result = action_worker(
                        repository,
                        actor,
                        "preview",
                        {
                            "prd_id": prd_id,
                            "task_id": task_id,
                            "action": task_prev.action,
                            "task_version": task_prev.task_version,
                            "snapshot_digest": task_prev.snapshot_digest or ("0" * 64),
                        },
                    )
                binding = result.pop("binding")
                result["preview_id"] = _store_preview(
                    previews=previews,
                    preview_lock=preview_lock,
                    repository=repository,
                    binding=binding,
                )
                response_bytes = json.dumps(result).encode("utf-8")
            else:
                task_conf = ActionConfirmation.model_validate_json(raw_body)
                binding = _pop_preview(
                    previews=previews,
                    preview_lock=preview_lock,
                    preview_id=task_conf.preview_id,
                    repository=repository,
                    expected_kinds={"task_transition", "task_lock"},
                )
                if binding.get("prd_id") != prd_id or binding.get("task_id") != stored_id:
                    raise WebError(
                        "preview_kind_mismatch",
                        "Preview does not match this task.",
                    )
                if binding.get("kind") == "task_lock":
                    if task_conf.resolution is not None or task_conf.duplicate_of is not None:
                        raise WebError(
                            "invalid_request",
                            "Task locks do not accept closure resolution fields.",
                        )
                    if binding.get("action") == "claim" and task_conf.reason is not None:
                        raise WebError(
                            "invalid_request",
                            "Task claims do not accept a release reason.",
                        )
                    payload: dict[str, Any] = {"binding": binding}
                    if task_conf.reason is not None:
                        payload["reason"] = task_conf.reason
                    result = action_worker(repository, actor, "task_lock_execute", payload)
                else:
                    result = action_worker(
                        repository,
                        actor,
                        "execute",
                        {
                            **task_conf.model_dump(
                                exclude={"preview_id", "confirmed"}, exclude_none=True
                            ),
                            "binding": binding,
                        },
                    )
                response_bytes = json.dumps(result).encode("utf-8")
        elif (match := _CLAIM_RENEW_RE.fullmatch(request_path)) is not None:
            repository = lookup_writable_repo(match[1])
            prd_id, task_id, stored_id = _validate_prd_task(match[2], match[3])
            phase = match[4]
            if phase == "preview":
                renew_prev = ClaimRenewPreviewRequestV2.model_validate_json(raw_body)
                result = action_worker(
                    repository,
                    actor,
                    "claim_renew_preview",
                    {
                        "prd_id": prd_id,
                        "task_id": task_id,
                        **renew_prev.model_dump(exclude_none=True),
                    },
                )
                binding = result.pop("binding")
                result["preview_id"] = _store_preview(
                    previews=previews,
                    preview_lock=preview_lock,
                    repository=repository,
                    binding=binding,
                )
                response_bytes = json.dumps(result).encode("utf-8")
            else:
                renew_conf = ClaimRenewConfirmRequestV2.model_validate_json(raw_body)
                binding = _pop_preview(
                    previews=previews,
                    preview_lock=preview_lock,
                    preview_id=renew_conf.preview_id,
                    repository=repository,
                    expected_kinds={"claim_renew"},
                )
                if binding.get("prd_id") != prd_id or binding.get("task_id") != stored_id:
                    raise WebError(
                        "preview_kind_mismatch",
                        "Preview does not match this task.",
                    )
                result = action_worker(
                    repository,
                    actor,
                    "claim_renew_execute",
                    {"binding": binding},
                )
                response_bytes = (
                    ClaimRenewOutcomeV2.model_validate(result)
                    .model_dump_json()
                    .encode("utf-8")
                )
        elif (match := _PRD_CREATE_RE.fullmatch(request_path)) is not None:
            repository = lookup_writable_repo(match[1])
            phase = match[2]
            if phase == "preview":
                create_prev = PrdCreatePreviewRequestV2.model_validate_json(raw_body)
                result = action_worker(
                    repository,
                    actor,
                    "prd_create_preview",
                    create_prev.model_dump(exclude_none=True),
                )
                binding = result.pop("binding")
                result["preview_id"] = _store_preview(
                    previews=previews,
                    preview_lock=preview_lock,
                    repository=repository,
                    binding=binding,
                )
                response_bytes = json.dumps(result).encode("utf-8")
            else:
                create_conf = PrdCreateConfirmRequestV2.model_validate_json(raw_body)
                binding = _pop_preview(
                    previews=previews,
                    preview_lock=preview_lock,
                    preview_id=create_conf.preview_id,
                    repository=repository,
                    expected_kinds={"prd_create"},
                )
                action_worker(
                    repository,
                    actor,
                    "prd_create_execute",
                    {"binding": binding},
                )
                created_prd_id = str(binding["prd_id"])
                try:
                    response_bytes = (
                        build_prd_document(repository, created_prd_id)
                        .model_dump_json()
                        .encode("utf-8")
                    )
                except (ApiV2Error, WebError) as exc:
                    raise WebError(
                        "outcome_unknown",
                        "PRD creation was dispatched, but the created document could not be "
                        "confirmed. Refresh before retrying.",
                    ) from exc
        elif (match := _PRD_ACTION_RE.fullmatch(request_path)) is not None:
            repository = lookup_writable_repo(match[1])
            prd_id = validate_identifier(unquote(match[2]), field="prd_id")
            if ":" in prd_id:
                raise ApiV2Error(
                    "invalid_identifier", "Invalid prd_id identifier.", status_code=400
                )
            phase = match[3]
            if phase == "preview":
                prd_prev = PrdActionPreviewRequestV2.model_validate_json(raw_body)
                result = action_worker(
                    repository,
                    actor,
                    "prd_action_preview",
                    {"prd_id": prd_id, **prd_prev.model_dump(exclude_none=True)},
                )
                binding = result.pop("binding")
                result["preview_id"] = _store_preview(
                    previews=previews,
                    preview_lock=preview_lock,
                    repository=repository,
                    binding=binding,
                )
                response_bytes = json.dumps(result).encode("utf-8")
            else:
                prd_conf = PrdActionConfirmRequestV2.model_validate_json(raw_body)
                binding = _pop_preview(
                    previews=previews,
                    preview_lock=preview_lock,
                    preview_id=prd_conf.preview_id,
                    repository=repository,
                    expected_kinds={"prd_action"},
                )
                if binding.get("prd_id") != prd_id:
                    raise WebError("preview_kind_mismatch", "Preview does not match this campaign.")
                if binding.get("action") == "resolve_decision" and prd_conf.notes is not None:
                    raise WebError(
                        "invalid_request",
                        "Decision confirmation does not accept review notes.",
                    )
                if binding.get("action") != "resolve_decision" and prd_conf.resolution is not None:
                    raise WebError(
                        "invalid_request",
                        "PRD review confirmation does not accept resolution text.",
                    )
                action_worker(
                    repository,
                    actor,
                    "prd_action_execute",
                    {
                        **prd_conf.model_dump(
                            exclude={"preview_id", "confirmed"}, exclude_none=True
                        ),
                        "binding": binding,
                    },
                )
                try:
                    response_bytes = (
                        build_prd_document(repository, prd_id).model_dump_json().encode("utf-8")
                    )
                except (ApiV2Error, WebError) as exc:
                    raise WebError(
                        "outcome_unknown",
                        "PRD action was dispatched, but the updated document could not be "
                        "confirmed. Refresh before retrying.",
                    ) from exc
        elif (match := _SCORE_ACTION_RE.fullmatch(request_path)) is not None:
            repository = lookup_writable_repo(match[1])
            phase = match[2]
            if phase == "preview":
                score_prev = ScorePreviewRequestV2.model_validate_json(raw_body)
                result = action_worker(
                    repository,
                    actor,
                    "score_preview",
                    score_prev.model_dump(exclude_none=True),
                )
                binding = result.pop("binding")
                result["preview_id"] = _store_preview(
                    previews=previews,
                    preview_lock=preview_lock,
                    repository=repository,
                    binding=binding,
                )
                response_bytes = json.dumps(result).encode("utf-8")
            else:
                score_conf = ScoreConfirmRequestV2.model_validate_json(raw_body)
                binding = _pop_preview(
                    previews=previews,
                    preview_lock=preview_lock,
                    preview_id=score_conf.preview_id,
                    repository=repository,
                    expected_kinds={"score"},
                )
                if score_jobs is None:
                    raise WebError("busy", "Background score dispatcher is unavailable.")
                runner = score_worker or (
                    lambda repo, op_actor, req: action_worker(repo, op_actor, "score_execute", req)
                )
                job_status = score_jobs.submit(
                    repository=repository,
                    actor=actor,
                    binding=binding,
                    runner=lambda repo, op_actor, b: runner(repo, op_actor, {"binding": b}),
                )
                response_bytes = job_status.model_dump_json().encode("utf-8")
                status_code = 202
        elif (match := _PLAN_ACTION_RE.fullmatch(request_path)) is not None:
            repository = lookup_writable_repo(match[1])
            phase = match[2]
            if phase == "preview":
                plan_prev = PlanPreviewRequestV2.model_validate_json(raw_body)
                result = action_worker(
                    repository,
                    actor,
                    "plan_preview",
                    plan_prev.model_dump(exclude_none=True),
                )
                binding = result.pop("binding")
                result["preview_id"] = _store_preview(
                    previews=previews,
                    preview_lock=preview_lock,
                    repository=repository,
                    binding=binding,
                )
                response_bytes = json.dumps(result).encode("utf-8")
            else:
                plan_conf = PlanConfirmRequestV2.model_validate_json(raw_body)
                binding = _pop_preview(
                    previews=previews,
                    preview_lock=preview_lock,
                    preview_id=plan_conf.preview_id,
                    repository=repository,
                    expected_kinds={"plan"},
                )
                result = _redact_nested(
                    action_worker(
                        repository,
                        actor,
                        "plan_execute",
                        {"binding": binding},
                    ),
                    forbidden_paths=(repository.root,),
                )
                response_bytes = (
                    PlanOutcomeV2.model_validate(result).model_dump_json().encode("utf-8")
                )
        elif (match := _REVIEW_TASKS_ACTION_RE.fullmatch(request_path)) is not None:
            repository = lookup_writable_repo(match[1])
            phase = match[2]
            if phase == "preview":
                rt_prev = ReviewTasksPreviewRequestV2.model_validate_json(raw_body)
                result = action_worker(
                    repository,
                    actor,
                    "review_tasks_preview",
                    rt_prev.model_dump(exclude_none=True),
                )
                binding = result.pop("binding")
                result["preview_id"] = _store_preview(
                    previews=previews,
                    preview_lock=preview_lock,
                    repository=repository,
                    binding=binding,
                )
                response_bytes = json.dumps(result).encode("utf-8")
            else:
                rt_conf = ReviewTasksConfirmRequestV2.model_validate_json(raw_body)
                binding = _pop_preview(
                    previews=previews,
                    preview_lock=preview_lock,
                    preview_id=rt_conf.preview_id,
                    repository=repository,
                    expected_kinds={"review_tasks"},
                )
                result = _redact_nested(
                    action_worker(
                        repository,
                        actor,
                        "review_tasks_execute",
                        {"binding": binding},
                    ),
                    forbidden_paths=(repository.root,),
                )
                response_bytes = (
                    ReviewTasksOutcomeV2.model_validate(result)
                    .model_dump_json()
                    .encode("utf-8")
                )
        elif (match := _BUNDLE_CREATE_RE.fullmatch(request_path)) is not None:
            repository = lookup_writable_repo(match[1])
            phase = match[2]
            if phase == "preview":
                bc_prev = BundleCreatePreviewRequestV2.model_validate_json(raw_body)
                result = action_worker(
                    repository,
                    actor,
                    "bundle_create_preview",
                    bc_prev.model_dump(exclude_none=True),
                )
                binding = result.pop("binding")
                result["preview_id"] = _store_preview(
                    previews=previews,
                    preview_lock=preview_lock,
                    repository=repository,
                    binding=binding,
                )
                response_bytes = json.dumps(result).encode("utf-8")
            else:
                bc_conf = BundleCreateConfirmRequestV2.model_validate_json(raw_body)
                binding = _pop_preview(
                    previews=previews,
                    preview_lock=preview_lock,
                    preview_id=bc_conf.preview_id,
                    repository=repository,
                    expected_kinds={"bundle_create"},
                )
                result = action_worker(
                    repository,
                    actor,
                    "bundle_create_execute",
                    {"binding": binding},
                )
                result = {
                    **result,
                    "bundle": _redact_nested(
                        result.get("bundle"), forbidden_paths=(repository.root,)
                    ),
                    "execution_plan": _redact_nested(
                        result.get("execution_plan"), forbidden_paths=(repository.root,)
                    ),
                }
                response_bytes = (
                    BundleCreateOutcomeV2.model_validate(result)
                    .model_dump_json()
                    .encode("utf-8")
                )
        elif (match := _BUNDLE_CHECKPOINT_RE.fullmatch(request_path)) is not None:
            repository = lookup_writable_repo(match[1])
            bundle_id = _validate_bundle_id(match[2])
            phase = match[3]
            if phase == "preview":
                cp_prev = BundleCheckpointPreviewRequestV2.model_validate_json(raw_body)
                if cp_prev.bundle_id is not None and cp_prev.bundle_id != bundle_id:
                    raise ApiV2Error(
                        "invalid_request",
                        "Body bundle_id does not match URL bundle_id.",
                        status_code=400,
                    )
                result = action_worker(
                    repository,
                    actor,
                    "bundle_checkpoint_preview",
                    {"bundle_id": bundle_id, **cp_prev.model_dump(exclude_none=True)},
                )
                binding = result.pop("binding")
                result["preview_id"] = _store_preview(
                    previews=previews,
                    preview_lock=preview_lock,
                    repository=repository,
                    binding=binding,
                )
                response_bytes = json.dumps(result).encode("utf-8")
            else:
                cp_conf = BundleCheckpointConfirmRequestV2.model_validate_json(raw_body)
                binding = _pop_preview(
                    previews=previews,
                    preview_lock=preview_lock,
                    preview_id=cp_conf.preview_id,
                    repository=repository,
                    expected_kinds={"bundle_checkpoint"},
                )
                if binding.get("bundle_id") != bundle_id:
                    raise WebError("preview_kind_mismatch", "Preview does not match this bundle.")
                result = action_worker(
                    repository,
                    actor,
                    "bundle_checkpoint_execute",
                    {"binding": binding},
                )
                response_bytes = (
                    BundleCheckpointOutcomeV2.model_validate(result)
                    .model_dump_json()
                    .encode("utf-8")
                )
        elif (match := _BUNDLE_CLAIM_RE.fullmatch(request_path)) is not None:
            repository = lookup_writable_repo(match[1])
            bundle_id = _validate_bundle_id(match[2])
            phase = match[3]
            if phase == "preview":
                bundle_prev = BundleClaimPreviewRequestV2.model_validate_json(raw_body)
                if bundle_prev.bundle_id is not None and bundle_prev.bundle_id != bundle_id:
                    raise ApiV2Error(
                        "invalid_request",
                        "Body bundle_id does not match URL bundle_id.",
                        status_code=400,
                    )
                result = action_worker(
                    repository,
                    actor,
                    "bundle_preview",
                    {"bundle_id": bundle_id},
                )
                binding = result.pop("binding")
                result["preview_id"] = _store_preview(
                    previews=previews,
                    preview_lock=preview_lock,
                    repository=repository,
                    binding=binding,
                )
                response_bytes = json.dumps(result).encode("utf-8")
            else:
                bundle_conf = BundleClaimConfirmRequestV2.model_validate_json(raw_body)
                binding = _pop_preview(
                    previews=previews,
                    preview_lock=preview_lock,
                    preview_id=bundle_conf.preview_id,
                    repository=repository,
                    expected_kinds={"bundle_claim"},
                )
                if binding.get("bundle_id") != bundle_id:
                    raise WebError("preview_kind_mismatch", "Preview does not match this bundle.")
                result = action_worker(
                    repository,
                    actor,
                    "execute",
                    {"binding": binding},
                )
                response_bytes = json.dumps(result).encode("utf-8")
        elif (match := _EXECUTION_RE.fullmatch(request_path)) is not None:
            repository = lookup_writable_repo(match[1])
            phase = match[2]
            if phase == "preview":
                exec_prev = ExecutionPreviewRequest.model_validate_json(raw_body)
                exec_req = exec_prev.model_dump(exclude_none=True)
                if exec_prev.prior_inspection_id is not None:
                    exec_req["prior_binding"] = inspection_binding(
                        repository, exec_prev.prior_inspection_id
                    )
                result = action_worker(repository, actor, "execution_preview", exec_req)
                binding = result.pop("binding")
                inspection_id = retain_inspection(repository, binding)
                binding["inspection_id"] = inspection_id
                preview_id = _store_preview(
                    previews=previews,
                    preview_lock=preview_lock,
                    repository=repository,
                    binding=binding,
                )
                result.update(preview_id=preview_id, inspection_id=inspection_id)
                response_bytes = json.dumps(result).encode("utf-8")
            else:
                exec_conf = ExecutionConfirmation.model_validate_json(raw_body)
                binding = _pop_preview(
                    previews=previews,
                    preview_lock=preview_lock,
                    preview_id=exec_conf.preview_id,
                    repository=repository,
                    expected_kinds={"execution_run", "execution_continue"},
                    mark_attempted=True,
                )
                result = action_worker(
                    repository, actor, "execution_confirm", {"binding": binding}
                )
                with preview_lock:
                    binding["run_id"] = result["run_id"]
                result["inspection_id"] = binding["inspection_id"]
                response_bytes = json.dumps(result).encode("utf-8")
                status_code = 202
        elif (match := _EXECUTION_META_RE.fullmatch(request_path)) is not None:
            repository = lookup_writable_repo(match[1])
            phase = match[2]
            if phase == "preview":
                meta_prev = MetadataPreviewRequest.model_validate_json(raw_body)
                result = action_worker(
                    repository,
                    actor,
                    "metadata_preview",
                    meta_prev.model_dump(exclude_none=True),
                )
                binding = result.pop("binding")
                inspection_id = retain_inspection(repository, binding)
                binding["inspection_id"] = inspection_id
                preview_id = _store_preview(
                    previews=previews,
                    preview_lock=preview_lock,
                    repository=repository,
                    binding=binding,
                )
                result.update(preview_id=preview_id, inspection_id=inspection_id)
                response_bytes = json.dumps(result).encode("utf-8")
            else:
                meta_conf = ExecutionConfirmation.model_validate_json(raw_body)
                binding = _pop_preview(
                    previews=previews,
                    preview_lock=preview_lock,
                    preview_id=meta_conf.preview_id,
                    repository=repository,
                    expected_kinds={"execution_metadata"},
                    mark_attempted=True,
                )
                result = action_worker(
                    repository, actor, "metadata_confirm", {"binding": binding}
                )
                with preview_lock:
                    binding["run_id"] = result["run_id"]
                result["inspection_id"] = binding["inspection_id"]
                response_bytes = json.dumps(result).encode("utf-8")
                status_code = 202
        else:
            _send_v2_error(
                handler,
                code="not_found",
                message="API v2 endpoint not found.",
                status=404,
            )
            return

        if len(response_bytes) > MAX_OUTPUT_BYTES:
            raise ApiV2Error(
                "response_limit",
                "API v2 response exceeds its bounded budget.",
                status_code=502,
            )
        if read_index is not None and mutated_repo_id is not None:
            read_index.invalidate_repo(mutated_repo_id)
        _send_json(handler, response_bytes, status=status_code)
    except ValidationError:
        _send_v2_error(
            handler,
            code="invalid_request",
            message="Invalid request body.",
            status=400,
        )
    except ApiV2Error as exc:
        _send_v2_error(
            handler,
            code=exc.code,
            message=_sanitize_error_message(
                str(exc),
                fallback="API v2 request refused.",
                forbidden_paths=forbidden_paths,
            ),
            status=exc.status_code,
        )
    except WebError as error:
        _send_v2_error(
            handler,
            code=error.code,
            message=_sanitize_error_message(
                str(error),
                fallback="Mutation refused.",
                forbidden_paths=forbidden_paths,
            ),
            status=_status_for_web_error(error.code),
        )

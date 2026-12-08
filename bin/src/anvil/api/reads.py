"""Read-only API v2 projection builders over canonical Anvil readers."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import signal
import sqlite3
import stat as stat_mod
import subprocess
import threading
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, ValidationError

from anvil import __version__ as ANVIL_VERSION
from anvil.attempt_view import read_attempt_and_preflight
from anvil.bundles.execution import build_bundle_execution_plan
from anvil.cli._helpers import PrdSourceIngestError, prd_source_path, resolve_enrolled_state_dir
from anvil.cli.merge_check import (
    _branch_for_task,
    _probe_siblings,
    _sibling_branches,
)
from anvil.clock import SystemClock
from anvil.config import (
    _GLOBAL_CONFIG_ENV,
    _GLOBAL_CONFIG_SUBPATH,
    _XDG_CONFIG_HOME_ENV,
    _expand_home_path,
    _home_dir,
    _normalize_config_aliases,
    parse_bounded_yaml,
)
from anvil.git_ops.freshness import check_freshness, resolve_base
from anvil.planning.decisions import find_unresolved_decisions
from anvil.planning.template import parse_prd
from anvil.prd_content import (
    PrdContentRefusal,
    PrdContentResponseV1,
    read_prd_content,
    read_prd_contents_in_transaction,
)
from anvil.project_snapshot import (
    ProjectSnapshotError,
    _local_entity_id,
    captured_snapshot_transaction,
)
from anvil.redaction import redact_secrets
from anvil.state.backend import SchemaMismatch, SchemaProbeFailed
from anvil.state.models import (
    PRD,
    TERMINAL_TASK_STATUSES,
    Claim,
    ClaimStatus,
    Evidence,
    Task,
    TaskStatus,
)
from anvil.state.schema import SCHEMA_VERSION
from anvil.state.sqlite import SqliteBackend, query_only_transaction
from anvil.task_actions import available_task_actions
from anvil.web import (
    BundleListRequest,
    Repository,
    WebConfig,
    WebError,
    _native_writer,
    _validate_snapshot,
    load_runtime_config,
    machine_identity,
    read_snapshot,
)
from anvil.web_actions import ACTION_LABELS

from .cache import WebReadIndex
from .models import (
    ActiveClaimSummaryV2,
    ApiV2Error,
    BundlesResponseV2,
    CatalogResponseV2,
    CatalogWorkflowV2,
    ClaimTelemetryV2,
    ConflictGroupItemV2,
    ConflictsResponseV2,
    FilesystemBrowseResponseV2,
    FilesystemEntryV2,
    FilesystemRootV2,
    GitDiffFileStatV2,
    GitDiffSummaryV2,
    GlobalSettingsResponseV2,
    HarnessCapabilityV2,
    HarnessesResponseV2,
    HostDiagnosticsResponseV2,
    HostDirectoryResponseV2,
    HostLogEntryV2,
    HostWritePolicyV2,
    InboxDecisionItemV2,
    InboxRepoErrorV2,
    InboxResponseV2,
    InboxSummaryV2,
    InboxTaskItemV2,
    MachineIdentityV2,
    MergeCheckResponseV2,
    MergeCheckSharedSurfaceHitV2,
    MergeCheckSiblingConflictV2,
    MergeCheckSiblingHolderV2,
    MergeCheckSiblingSkippedV2,
    MergeCheckSiblingSurfaceV2,
    MergeCheckSiblingsV2,
    MergeCheckSurfaceSkippedV2,
    PrdDecisionItemV2,
    PrdDocumentResponseV2,
    RemoteHostSummaryV2,
    RepositorySnapshotResponseV2,
    RepositorySummaryV2,
    TaskEditabilityV2,
    TaskInspectionResponseV2,
)

MAX_GIT_DIFF_PATCH_BYTES = 65_536
MAX_GIT_DIFF_FILES = 50
MAX_PRD_FALLBACK_BYTES = 2_097_152
MAX_HOST_EVENT_TAIL_BYTES = 131_072
MAX_HOST_EVENTS_PER_REPO = 40
MAX_HOST_LOG_ENTRIES = 80
_SAFE_IDENTIFIER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_SAFE_GIT_REF_RE = re.compile(r"^[0-9A-Za-z._/@^{}~-]{1,256}$")
_PATH_PREFIX_RE = re.compile(r"(?:[A-Za-z]:\\|/)[^\s\"'`<>|]+")
_HOST_LOG_PATH_RE = re.compile(
    r"(?:(?<=^)|(?<=[\s=(\"'`:,]))"
    r"(?:[A-Za-z]:\\[^\s\"'`<>|]+|/(?!/)"
    r"(?!api(?:/|$)|hosts/[a-z0-9][a-z0-9_-]*/api(?:/|$))[^\s\"'`<>|]+)"
)
_GIT_SUBPROCESS_TIMEOUT_SECONDS = 5.0


def validate_identifier(value: str, *, field: str) -> str:
    """Validate URL-supplied prd_id / task_id strictly before filesystem or DB use."""
    if (
        not _SAFE_IDENTIFIER_RE.fullmatch(value)
        or ".." in value
        or "/" in value
        or "\\" in value
    ):
        raise ApiV2Error(
            "invalid_identifier",
            f"Invalid {field} identifier.",
            status_code=400,
        )
    return value


def _sanitize_error_message(
    message: str,
    *,
    fallback: str = "Operation failed.",
    forbidden_paths: tuple[str, ...] = (),
) -> str:
    cleaned = redact_secrets(message or "")
    for path in forbidden_paths:
        if path:
            cleaned = cleaned.replace(path, "[path]")
    home = str(Path.home())
    if home:
        cleaned = cleaned.replace(home, "[home]")
    cleaned = _PATH_PREFIX_RE.sub("[path]", cleaned).strip()
    if not cleaned:
        return fallback
    return cleaned[:512]


def _redact_nested(
    value: Any,
    *,
    forbidden_paths: tuple[str, ...] = (),
    _home: str | None = None,
) -> Any:
    home = str(Path.home()) if _home is None else _home
    if isinstance(value, str):
        out = redact_secrets(value)
        for path in forbidden_paths:
            if path:
                out = out.replace(path, "[path]")
        if home:
            out = out.replace(home, "[home]")
        return out
    if isinstance(value, list):
        return [
            _redact_nested(item, forbidden_paths=forbidden_paths, _home=home)
            for item in value
        ]
    if isinstance(value, dict):
        return {
            str(k): _redact_nested(v, forbidden_paths=forbidden_paths, _home=home)
            for k, v in value.items()
        }
    return value


def _resolve_validated_state_dir(repository: Repository) -> Path:
    repo_root = Path(repository.root)
    if not repo_root.is_dir():
        raise ApiV2Error(
            "repository_unavailable",
            "Enrolled repository directory is unavailable.",
            status_code=502,
        )
    try:
        state_dir = resolve_enrolled_state_dir(repo_root)
    except (OSError, RuntimeError, ValueError) as exc:
        raise ApiV2Error(
            "state_unavailable",
            "Repository Anvil state cannot be resolved.",
            status_code=502,
        ) from exc
    if not (state_dir / "state.db").is_file() or not (state_dir / "events.jsonl").is_file():
        raise ApiV2Error(
            "state_unavailable",
            "Repository Anvil state is not initialized.",
            status_code=502,
        )
    return state_dir


@contextmanager
def _open_read_backend(
    repository: Repository,
    *,
    snapshot: bool = False,
) -> Iterator[tuple[SqliteBackend, sqlite3.Connection, Any, Path]]:
    state_dir = _resolve_validated_state_dir(repository)
    try:
        transaction = (
            captured_snapshot_transaction(state_dir)
            if snapshot
            else query_only_transaction(state_dir / "state.db", state_dir / "events.jsonl")
        )
        with transaction as (connection, events_file):
            backend = SqliteBackend(
                db_path=str(state_dir / "state.db"),
                events_path=str(state_dir / "events.jsonl"),
                clock=SystemClock(),
                project_root=repository.root,
            )
            backend._conn = connection  # noqa: SLF001
            try:
                project = backend.get_project()
                if project is None or project.id != repository.project_id:
                    raise ApiV2Error(
                        "project_identity_changed",
                        "Configured reader no longer matches the enrolled project.",
                        status_code=502,
                    )
                yield backend, connection, events_file, state_dir
            finally:
                backend._conn = None  # noqa: SLF001
    except ApiV2Error:
        raise
    except SchemaProbeFailed as exc:
        raise ApiV2Error(
            "busy",
            "Repository state is temporarily busy; retry shortly.",
            status_code=503,
        ) from exc
    except SchemaMismatch as exc:
        raise ApiV2Error(
            "schema_mismatch",
            "Repository schema version does not match server schema.",
            status_code=409,
        ) from exc
    except ProjectSnapshotError as exc:
        raise ApiV2Error(
            getattr(exc.error.code, "value", str(exc.error.code))
            if hasattr(exc, "error")
            else "snapshot_refused",
            "Repository state read was refused by integrity validation.",
            status_code=502,
        ) from exc
    except (FileNotFoundError, OSError, sqlite3.Error, ValueError) as exc:
        raise ApiV2Error(
            "state_unavailable",
            _sanitize_error_message(
                str(exc),
                fallback="Repository state is unreadable.",
                forbidden_paths=(repository.root, str(state_dir)),
            ),
            status_code=502,
        ) from exc


def _stored_task_id(prd_id: str, task_id: str) -> str:
    if prd_id == "default":
        return task_id.removeprefix("default:")
    if task_id.startswith(f"{prd_id}:"):
        return task_id
    return f"{prd_id}:{task_id}"


def _task_key(task: Task) -> str:
    return f"{task.prd_id}:{_local_entity_id(task.id, task.prd_id)}"


def _task_editability(
    backend: SqliteBackend,
    task: Task,
) -> tuple[bool, str | None]:
    if task.status in TERMINAL_TASK_STATUSES or task.status in {
        TaskStatus.claimed,
        TaskStatus.in_progress,
        TaskStatus.blocked,
        TaskStatus.needs_review,
    }:
        return (False, "Task cannot be edited while claimed, under review, or terminal.")
    claims, bundle_owned = backend.task_action_context(task.id)
    if bundle_owned:
        return (False, "Task belongs to a non-terminal execution bundle.")
    if any(claim.root_set is not None for claim in claims):
        return (False, "Root-set tasks cannot be edited inline.")
    if any(claim.status == ClaimStatus.active for claim in claims):
        return (False, "Release the active claim before revising task specification.")
    return (True, None)


def _formatted_task_actions(
    backend: SqliteBackend,
    task: Task,
    actor: str,
) -> list[dict[str, Any]]:
    actions = available_task_actions(backend, task, actor)
    if task.status == TaskStatus.needs_review:
        if backend.bundle_member_acceptance_blocker(task.id) is None:
            actions.append("approve")
        actions.append("reject")
    return [
        {
            "id": action,
            "label": ACTION_LABELS[action][0],
            "column": ACTION_LABELS[action][1],
            "requires_reason": action in {"block", "reject", "close"},
        }
        for action in actions
    ]


def _repository_summary(
    repository: Repository,
    *,
    allow_writes: bool,
    source: Literal["config", "web_ui", "auto_prd"] = "config",
) -> RepositorySummaryV2:
    native = _native_writer(repository)
    return RepositorySummaryV2(
        id=repository.id,
        label=repository.label,
        project_id=repository.project_id,
        expected_schema_version=repository.expected_schema_version,
        writable=bool(allow_writes and native),
        native_writer=native,
        source=source,
        removable=source != "config",
    )


def _read_prd_markdown_fallback(state_dir: Path, prd_id: str) -> str | None:
    try:
        candidate = prd_source_path(state_dir, prd_id)
        flags = (
            os.O_RDONLY
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_BINARY", 0)
        )
        fd = os.open(candidate, flags)
    except (OSError, ValueError, PrdSourceIngestError):
        return None
    try:
        with os.fdopen(fd, "rb") as fh:
            st = os.fstat(fh.fileno())
            if not stat_mod.S_ISREG(st.st_mode) or st.st_size > MAX_PRD_FALLBACK_BYTES:
                return None
            raw = fh.read(MAX_PRD_FALLBACK_BYTES + 1)
    except OSError:
        return None
    if len(raw) > MAX_PRD_FALLBACK_BYTES:
        return None
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _collect_prd_projection(
    prd: PRD,
    tasks: list[Task],
    state_dir: Path,
    *,
    repository_id: str,
    raise_on_content_error: bool = True,
    content_result: PrdContentResponseV1 | PrdContentRefusal | None = None,
) -> PrdDocumentResponseV2:
    prd_id = prd.id
    markdown: str | None = None
    content_available = False
    source_digest: str | None = None
    content_digest: str | None = None
    source_size_bytes: int | None = None
    revision = int(getattr(prd, "revision", 1) or 1)
    if content_result is None:
        try:
            content_result = read_prd_content(state_dir, prd_id)
        except PrdContentRefusal as exc:
            content_result = exc
    if isinstance(content_result, PrdContentRefusal):
        code = content_result.error.code.value
        if code == "content_unavailable":
            markdown = _read_prd_markdown_fallback(state_dir, prd_id)
            content_available = markdown is not None
        elif raise_on_content_error:
            raise ApiV2Error(
                code,
                "PRD content is unavailable for reading.",
                status_code=502,
            ) from content_result
    else:
        markdown = content_result.content
        content_available = True
        source_digest = content_result.source_digest
        content_digest = content_result.content_digest
        source_size_bytes = content_result.source_size_bytes
        revision = content_result.prd_revision

    decisions: list[PrdDecisionItemV2] = []
    counts_by_kind = {"needs_decision": 0, "open_question": 0, "missing_field": 0}
    parse_warnings: list[str] = []
    if markdown is not None:
        parsed = parse_prd(markdown, prd_id=prd_id)
        if parsed.errors:
            parse_warnings = [f"{len(parsed.errors)} PRD parse issue(s) prevented full analysis."]
        else:
            unresolved = find_unresolved_decisions(
                markdown,
                prd=parsed.prd,
                tasks=tasks or None,
            )
            decisions = [
                PrdDecisionItemV2(
                    id=item.id,
                    kind=item.kind.value,
                    location=item.location,
                    text=item.text,
                    context_paragraph=item.context_paragraph,
                    suggested_resolution_field=item.suggested_resolution_field,
                    prd_ref=item.prd_ref,
                )
                for item in unresolved
            ]
            counts_by_kind = {
                "needs_decision": sum(1 for d in unresolved if d.kind.value == "needs_decision"),
                "open_question": sum(1 for d in unresolved if d.kind.value == "open_question"),
                "missing_field": sum(1 for d in unresolved if d.kind.value == "missing_field"),
            }

    return PrdDocumentResponseV2(
        repository_id=repository_id,
        prd_id=prd.id,
        title=prd.title,
        status=prd.status.value,
        revision=revision,
        is_default=prd.id == "default" or bool(getattr(prd, "is_default", False)),
        content_available=content_available,
        source_digest=source_digest,
        content_digest=content_digest,
        source_size_bytes=source_size_bytes,
        markdown=markdown,
        decisions=decisions,
        counts_by_kind=counts_by_kind,
        parse_warnings=parse_warnings,
    )


def _is_safe_git_ref(value: str | None) -> bool:
    if not value or value.startswith("-") or ".." in value:
        return False
    return _SAFE_GIT_REF_RE.fullmatch(value) is not None


def _kill_git(process: subprocess.Popen[bytes]) -> None:
    try:
        if os.name == "posix":
            os.killpg(process.pid, signal.SIGKILL)
        else:
            process.kill()
    except ProcessLookupError:
        pass


def _truncate_utf8_bytes(raw: bytes, max_bytes: int) -> tuple[str, bool]:
    if len(raw) <= max_bytes:
        try:
            return raw.decode("utf-8"), False
        except UnicodeDecodeError:
            return raw.decode("utf-8", errors="replace"), False
    clipped = raw[:max_bytes]
    # Trim at most 3 trailing incomplete UTF-8 continuation/leading bytes at the split boundary.
    for trim in range(4):
        candidate = clipped[: len(clipped) - trim] if trim else clipped
        try:
            return candidate.decode("utf-8"), True
        except UnicodeDecodeError as exc:
            if exc.start < len(candidate) - 3:
                break
    while clipped and (clipped[-1] & 0xC0) == 0x80:
        clipped = clipped[:-1]
    if clipped and (clipped[-1] & 0x80):
        clipped = clipped[:-1]
    return clipped.decode("utf-8", errors="replace"), True


def _run_readonly_git(repo_root: Path, argv: list[str]) -> tuple[int, str, bool]:
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": os.environ.get("HOME", "/tmp"),
        "LC_ALL": "C",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_ASKPASS": "",
    }
    try:
        process = subprocess.Popen(
            ["git", "-C", str(repo_root), *argv],
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            start_new_session=os.name == "posix",
            shell=False,
        )
    except OSError:
        return 127, "", False

    output = bytearray()
    truncated = False

    def _read_stdout() -> None:
        nonlocal truncated
        assert process.stdout is not None
        while len(output) <= MAX_GIT_DIFF_PATCH_BYTES:
            chunk = process.stdout.read(
                min(16_384, MAX_GIT_DIFF_PATCH_BYTES + 1 - len(output))
            )
            if not chunk:
                return
            output.extend(chunk)
        truncated = True
        _kill_git(process)

    reader = threading.Thread(target=_read_stdout, daemon=True)
    reader.start()
    try:
        try:
            process.wait(timeout=_GIT_SUBPROCESS_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            _kill_git(process)
            process.wait(timeout=2)
            reader.join(timeout=1)
            return 124, "", False
        reader.join(timeout=1)
        if reader.is_alive():
            _kill_git(process)
            return 124, "", False
        text, clipped = _truncate_utf8_bytes(bytes(output), MAX_GIT_DIFF_PATCH_BYTES)
        return int(process.returncode or 0), text, bool(truncated or clipped)
    finally:
        if process.poll() is None:
            _kill_git(process)
        reader.join(timeout=1)
        if process.stdout is not None:
            process.stdout.close()


def _read_bounded_git_diff(
    repository: Repository,
    claims: list[Claim],
    evidence: Evidence | None,
) -> GitDiffSummaryV2:
    repo_root = Path(repository.root)
    if not repo_root.is_dir():
        return GitDiffSummaryV2(available=False, reason="Repository root unavailable.")

    ordered_claims = sorted(claims, key=lambda c: c.generation, reverse=True)
    base_ref: str | None = None
    candidate_heads: list[str] = []
    for claim in ordered_claims:
        git_meta = claim.git_metadata
        attestation = claim.attestation_context
        start_sha = (
            (git_meta.claim_start_sha if git_meta else None)
            or (attestation.claim_start_sha if attestation else None)
            or (git_meta.selected_default_base_ref if git_meta else None)
        )
        if _is_safe_git_ref(start_sha):
            base_ref = start_sha
            if (
                evidence is not None
                and evidence.claim_id == claim.id
                and _is_safe_git_ref(evidence.commit_sha)
            ):
                candidate_heads.append(str(evidence.commit_sha))
            if _is_safe_git_ref(claim.branch):
                candidate_heads.append(str(claim.branch))
            break

    if base_ref is None or not candidate_heads:
        return GitDiffSummaryV2(
            available=False,
            reason="No claim commit range recorded for this task.",
        )

    base_rc, base_sha_out, _ = _run_readonly_git(
        repo_root, ["rev-parse", "--verify", "--quiet", base_ref]
    )
    resolved_base = base_sha_out.strip()
    if base_rc != 0 or not _is_safe_git_ref(resolved_base):
        return GitDiffSummaryV2(
            available=False,
            base_ref=base_ref,
            reason="Recorded base commit is not present in this repository.",
        )

    resolved_head: str | None = None
    for candidate in candidate_heads:
        code, head_sha_out, _ = _run_readonly_git(
            repo_root, ["rev-parse", "--verify", "--quiet", candidate]
        )
        candidate_sha = head_sha_out.strip()
        if code == 0 and _is_safe_git_ref(candidate_sha):
            resolved_head = candidate_sha
            break
    if resolved_head is None:
        return GitDiffSummaryV2(
            available=False,
            base_ref=resolved_base,
            reason="Recorded claim branch or commit is not present in this repository.",
        )

    rev_range = f"{resolved_base}..{resolved_head}"
    stat_rc, stat_out, stat_truncated = _run_readonly_git(
        repo_root, ["diff", "--numstat", rev_range, "--"]
    )
    if stat_rc not in (0,) and not stat_truncated:
        return GitDiffSummaryV2(
            available=False,
            base_ref=resolved_base,
            head_ref=resolved_head,
            reason="Unable to compute git diff for the recorded claim range.",
        )

    all_files: list[GitDiffFileStatV2] = []
    forbidden = (repository.root,)
    for line in stat_out.splitlines():
        parts = line.split("\t", 2)
        if len(parts) != 3:
            continue
        raw_add, raw_del, raw_path = parts
        is_binary = raw_add == "-" or raw_del == "-"
        if is_binary:
            additions: int | None = None
            deletions: int | None = None
        else:
            try:
                additions = int(raw_add)
                deletions = int(raw_del)
            except ValueError:
                continue
        all_files.append(
            GitDiffFileStatV2(
                path=_sanitize_error_message(
                    raw_path, fallback="file", forbidden_paths=forbidden
                )
                if os.path.isabs(raw_path)
                else redact_secrets(raw_path),
                additions=additions,
                deletions=deletions,
                binary=is_binary,
            )
        )

    files_truncated = stat_truncated or len(all_files) > MAX_GIT_DIFF_FILES
    files = all_files[:MAX_GIT_DIFF_FILES]
    patch_rc, patch_out, patch_truncated = _run_readonly_git(
        repo_root,
        ["diff", "--patch", "--no-ext-diff", "--no-textconv", rev_range, "--"],
    )
    if patch_rc not in (0,) and not patch_truncated:
        return GitDiffSummaryV2(
            available=False,
            base_ref=resolved_base,
            head_ref=resolved_head,
            files_changed_count=len(all_files),
            files=files,
            reason="Unable to compute git diff patch for the recorded claim range.",
        )
    safe_patch = redact_secrets(patch_out)
    for path in forbidden:
        if path:
            safe_patch = safe_patch.replace(path, "[path]")
    home = str(Path.home())
    if home:
        safe_patch = safe_patch.replace(home, "[home]")
    safe_patch, clamp_truncated = _truncate_utf8_bytes(
        safe_patch.encode("utf-8"), MAX_GIT_DIFF_PATCH_BYTES
    )
    return GitDiffSummaryV2(
        available=True,
        base_ref=resolved_base,
        head_ref=resolved_head,
        files_changed_count=len(all_files),
        files=files,
        patch=safe_patch,
        truncated=bool(patch_truncated or files_truncated or clamp_truncated),
        reason=None,
    )


def build_catalog(
    config: WebConfig,
    *,
    allow_writes: bool = False,
    actor: str | None = None,
    csrf_token: str | None = None,
    sources: dict[str, Literal["config", "web_ui", "auto_prd"]] | None = None,
) -> CatalogResponseV2:
    machine = MachineIdentityV2.model_validate(machine_identity())
    return CatalogResponseV2(
        machine=machine,
        repositories=[
            _repository_summary(
                repo,
                allow_writes=allow_writes,
                source=(sources or {}).get(repo.id, "config"),
            )
            for repo in config.repositories
        ],
        workflow=CatalogWorkflowV2(
            enabled=allow_writes,
            actor=actor if allow_writes else None,
            reason=None if allow_writes else "Read-only session.",
        ),
        csrf_token=csrf_token if allow_writes else None,
    )


def build_host_directory(config: WebConfig) -> HostDirectoryResponseV2:
    """Return local identity and safe same-origin proxy paths for configured remote hosts."""
    machine = MachineIdentityV2.model_validate(machine_identity())
    return HostDirectoryResponseV2(
        local=machine,
        remote_hosts=[
            RemoteHostSummaryV2(
                id=host.id,
                label=host.label,
                proxy_path=f"/hosts/{host.id}",
            )
            for host in config.remote_hosts
        ],
    )


class _InboxRepoSliceV2(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    tasks: list[InboxTaskItemV2]
    decisions: list[InboxDecisionItemV2]


class _InboxSliceError(Exception):
    """Carry a transient/unavailable repo inbox error past WebReadIndex caching."""

    def __init__(self, error: InboxRepoErrorV2) -> None:
        super().__init__(error.message)
        self.error = error


def _collect_repo_inbox_slice(
    repo: Repository,
    *,
    actor: str,
    read_index: WebReadIndex | None = None,
    fingerprint: str | None = None,
) -> tuple[_InboxRepoSliceV2 | None, InboxRepoErrorV2 | None]:
    tasks: list[InboxTaskItemV2] = []
    decisions: list[InboxDecisionItemV2] = []
    prd_docs_to_cache: list[tuple[str, bytes]] = []
    try:
        with _open_read_backend(repo, snapshot=True) as (backend, connection, events_fh, state_dir):
            all_tasks = backend.list_tasks()
            tasks_by_prd: dict[str, list[Task]] = {}
            for task in all_tasks:
                tasks_by_prd.setdefault(task.prd_id, []).append(task)
                if task.status != TaskStatus.needs_review:
                    continue
                latest = backend.get_latest_evidence(task.id)
                repo_actions = (
                    _formatted_task_actions(backend, task, actor)
                    if (actor and _native_writer(repo))
                    else []
                )
                tasks.append(
                    InboxTaskItemV2(
                        repository_id=repo.id,
                        repository_label=repo.label,
                        project_id=repo.project_id,
                        prd_id=task.prd_id,
                        task_id=_local_entity_id(task.id, task.prd_id),
                        stored_task_id=task.id,
                        title=task.title,
                        priority=task.priority.value,
                        updated_at=task.updated_at.isoformat(),
                        revision=task.revision,
                        has_evidence=latest is not None,
                        actions=repo_actions,
                    )
                )
            prds = backend.list_prds()
            try:
                content_map = read_prd_contents_in_transaction(
                    connection,
                    events_fh,
                    [prd.id for prd in prds],
                )
            except PrdContentRefusal as exc:
                content_map = {prd.id: exc for prd in prds}
        for prd in prds:
            content_res = content_map.get(prd.id)
            doc = _collect_prd_projection(
                prd,
                tasks_by_prd.get(prd.id, []),
                state_dir,
                repository_id=repo.id,
                raise_on_content_error=False,
                content_result=content_res,
            )
            if (
                read_index is not None
                and fingerprint is not None
                and not (
                    isinstance(content_res, PrdContentRefusal)
                    and content_res.error.code.value != "content_unavailable"
                )
            ):
                prd_docs_to_cache.append((f"prd:{prd.id}", doc.model_dump_json().encode("utf-8")))
            for decision in doc.decisions:
                decisions.append(
                    InboxDecisionItemV2(
                        repository_id=repo.id,
                        repository_label=repo.label,
                        project_id=repo.project_id,
                        prd_id=prd.id,
                        decision_id=decision.id,
                        kind=decision.kind,
                        location=decision.location,
                        text=decision.text,
                        suggested_resolution_field=decision.suggested_resolution_field,
                        prd_ref=decision.prd_ref,
                    )
                )
        repo_slice = _InboxRepoSliceV2(tasks=tasks, decisions=decisions)
        if read_index is not None and fingerprint is not None:
            for prd_key, prd_bytes in prd_docs_to_cache:
                read_index.put_bytes(repo.id, prd_key, fingerprint, prd_bytes)
        return repo_slice, None
    except (ApiV2Error, WebError, ValidationError, OSError, sqlite3.Error, ValueError) as exc:
        code = getattr(exc, "code", "repository_unavailable")
        return None, InboxRepoErrorV2(
            repository_id=repo.id,
            repository_label=repo.label,
            code=str(code)[:128],
            message=_sanitize_error_message(
                str(exc),
                fallback="Repository inspection failed.",
                forbidden_paths=(repo.root,),
            ),
        )


def build_inbox(
    config: WebConfig,
    *,
    actor: str = "",
    read_index: WebReadIndex | None = None,
) -> InboxResponseV2:
    tasks: list[InboxTaskItemV2] = []
    decisions: list[InboxDecisionItemV2] = []
    repo_errors: list[InboxRepoErrorV2] = []
    repos_ok = 0

    entry_key = f"inbox_slice:{actor}"
    cold: list[tuple[Repository, str | None]] = []
    for repo in config.repositories:
        fp = read_index.compute_repo_fingerprint(repo) if read_index is not None else None
        if read_index is not None and fp is not None:
            cached = read_index.get_bytes(repo.id, f"{entry_key}:{int(_native_writer(repo))}", fp)
            if cached is not None:
                try:
                    parsed = _InboxRepoSliceV2.model_validate_json(cached)
                    tasks.extend(parsed.tasks)
                    decisions.extend(parsed.decisions)
                    repos_ok += 1
                    continue
                except (ValidationError, ValueError):
                    pass
        cold.append((repo, fp))

    def _run_cold(
        item: tuple[Repository, str | None],
    ) -> tuple[_InboxRepoSliceV2 | None, InboxRepoErrorV2 | None]:
        repo, fp = item
        if read_index is not None and fp is not None:
            slice_key = f"{entry_key}:{int(_native_writer(repo))}"

            def _compute_slice_bytes() -> bytes:
                live_fp = read_index.compute_repo_fingerprint(repo) or fp
                repo_slice, err = _collect_repo_inbox_slice(
                    repo, actor=actor, read_index=read_index, fingerprint=live_fp
                )
                if err is not None:
                    raise _InboxSliceError(err)
                if repo_slice is None:
                    raise _InboxSliceError(
                        InboxRepoErrorV2(
                            repository_id=repo.id,
                            repository_label=repo.label,
                            code="repository_unavailable",
                            message="Repository inspection failed.",
                        )
                    )
                return repo_slice.model_dump_json().encode("utf-8")

            try:
                raw_slice = read_index.get_or_compute(repo, slice_key, _compute_slice_bytes)
                return _InboxRepoSliceV2.model_validate_json(raw_slice), None
            except _InboxSliceError as exc:
                return None, exc.error
        return _collect_repo_inbox_slice(repo, actor=actor)

    if len(cold) > 1:
        with ThreadPoolExecutor(max_workers=min(4, len(cold))) as pool:
            cold_results = list(pool.map(_run_cold, cold))
    else:
        cold_results = [_run_cold(item) for item in cold]

    for repo_slice, err in cold_results:
        if err is not None:
            repo_errors.append(err)
        elif repo_slice is not None:
            tasks.extend(repo_slice.tasks)
            decisions.extend(repo_slice.decisions)
            repos_ok += 1

    priority_rank = {"critical": 0, "high": 1, "medium": 2, "low": 3}
    tasks.sort(
        key=lambda item: (
            priority_rank.get(item.priority, 4),
            item.updated_at,
            item.repository_id,
            item.prd_id,
            item.task_id,
        )
    )
    decisions.sort(
        key=lambda item: (item.repository_id, item.prd_id, item.decision_id)
    )

    return InboxResponseV2(
        observed_at=datetime.now(UTC).isoformat(),
        tasks=tasks,
        decisions=decisions,
        repository_errors=repo_errors,
        summary=InboxSummaryV2(
            repositories_total=len(config.repositories),
            repositories_ok=repos_ok,
            repositories_failed=len(repo_errors),
            needs_review_count=len(tasks),
            decision_count=len(decisions),
        ),
    )


def _parse_iso_utc(raw: str | None) -> datetime | None:
    if not raw or not isinstance(raw, str):
        return None
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed


def _build_claim_telemetry_map(
    connection: sqlite3.Connection,
    tasks_by_id: dict[str, Task],
    active_claims: list[Claim],
    *,
    forbidden_paths: tuple[str, ...],
) -> dict[str, ClaimTelemetryV2]:
    if not active_claims:
        return {}

    claim_ids = [claim.id for claim in active_claims]
    bundle_claim_ids = sorted(
        {claim.bundle_claim_id for claim in active_claims if claim.bundle_claim_id}
    )
    task_ids = sorted({claim.task_id for claim in active_claims})

    renewal_counts: dict[str, int] = {}
    last_renewed_map: dict[str, str] = {}
    claim_placeholders = ",".join("?" for _ in claim_ids)
    for target_id, ts_str, raw_payload in connection.execute(
        f"SELECT target_id, timestamp, payload_json FROM events "
        f"WHERE target_kind = 'claim' AND action = 'claim.renewed' "
        f"AND target_id IN ({claim_placeholders}) ORDER BY rowid ASC",
        claim_ids,
    ):
        renewal_counts[target_id] = renewal_counts.get(target_id, 0) + 1
        renew_ts: str | None = ts_str if isinstance(ts_str, str) else None
        try:
            payload = json.loads(raw_payload) if isinstance(raw_payload, str) else raw_payload
        except (TypeError, ValueError):
            payload = None
        if isinstance(payload, dict) and isinstance(payload.get("last_heartbeat_at"), str):
            renew_ts = payload["last_heartbeat_at"]
        if renew_ts:
            last_renewed_map[target_id] = renew_ts

    bundle_renewal_counts: dict[str, int] = {}
    bundle_last_renewed: dict[str, str] = {}
    if bundle_claim_ids:
        bundle_placeholders = ",".join("?" for _ in bundle_claim_ids)
        bundle_set = set(bundle_claim_ids)
        for ts_str, raw_payload in connection.execute(
            "SELECT timestamp, payload_json FROM events "
            "WHERE target_kind = 'bundle' AND action = 'bundle.claim_renewed' "
            "AND target_id IN ("
            f"SELECT bundle_id FROM bundle_claims WHERE id IN ({bundle_placeholders})"
            ") ORDER BY rowid ASC",
            bundle_claim_ids,
        ):
            try:
                payload = json.loads(raw_payload) if isinstance(raw_payload, str) else raw_payload
            except (TypeError, ValueError):
                continue
            if not isinstance(payload, dict):
                continue
            bc_id = payload.get("bundle_claim_id")
            if not isinstance(bc_id, str) or bc_id not in bundle_set:
                continue
            bundle_renewal_counts[bc_id] = bundle_renewal_counts.get(bc_id, 0) + 1
            renew_ts = (
                payload["last_heartbeat_at"]
                if isinstance(payload.get("last_heartbeat_at"), str)
                else (ts_str if isinstance(ts_str, str) else None)
            )
            if renew_ts:
                bundle_last_renewed[bc_id] = renew_ts

    progress_by_task: dict[str, list[tuple[datetime, str]]] = {}
    task_placeholders = ",".join("?" for _ in task_ids)
    for target_id, ts_str, raw_payload in connection.execute(
        f"SELECT target_id, timestamp, payload_json FROM events "
        f"WHERE target_kind = 'task' AND action = 'progress.noted' "
        f"AND target_id IN ({task_placeholders}) ORDER BY rowid DESC",
        task_ids,
    ):
        evt_ts = _parse_iso_utc(ts_str if isinstance(ts_str, str) else None)
        if evt_ts is None:
            continue
        try:
            payload = json.loads(raw_payload) if isinstance(raw_payload, str) else raw_payload
        except (TypeError, ValueError):
            continue
        if not isinstance(payload, dict):
            continue
        phase = payload.get("phase")
        if isinstance(phase, str) and phase.strip():
            progress_by_task.setdefault(target_id, []).append((evt_ts, phase.strip()))

    telemetry: dict[str, ClaimTelemetryV2] = {}
    for claim in active_claims:
        task = tasks_by_id.get(claim.task_id)
        if task is None:
            continue
        claim_created = _parse_iso_utc(claim.created_at.isoformat())
        latest_phase: str | None = None
        for evt_ts, phase in progress_by_task.get(claim.task_id, ()):
            if claim_created is None or evt_ts >= claim_created:
                latest_phase = str(
                    _redact_nested(phase, forbidden_paths=forbidden_paths)
                )
                break

        count = renewal_counts.get(claim.id, 0)
        last_renewed: str | None = last_renewed_map.get(claim.id)
        if claim.bundle_claim_id is not None:
            count += bundle_renewal_counts.get(claim.bundle_claim_id, 0)
            bundle_ts = bundle_last_renewed.get(claim.bundle_claim_id)
            if bundle_ts is not None:
                if last_renewed is None:
                    last_renewed = bundle_ts
                else:
                    dt_a = _parse_iso_utc(last_renewed)
                    dt_b = _parse_iso_utc(bundle_ts)
                    if dt_b is not None and (dt_a is None or dt_b > dt_a):
                        last_renewed = bundle_ts

        telemetry[_task_key(task)] = ClaimTelemetryV2(
            claim_id=claim.id,
            claimed_by=str(_redact_nested(claim.claimed_by, forbidden_paths=forbidden_paths)),
            session_id=(
                str(_redact_nested(claim.session_id, forbidden_paths=forbidden_paths))
                if claim.session_id is not None
                else None
            ),
            created_at=claim.created_at.isoformat(),
            lease_expires_at=claim.lease_expires_at.isoformat(),
            last_heartbeat_at=claim.last_heartbeat_at.isoformat(),
            renewal_count=count,
            last_renewed_at=last_renewed,
            latest_progress_phase=latest_phase,
        )
    return telemetry


def build_repository_snapshot(
    repository: Repository,
    *,
    allow_writes: bool = False,
    actor: str | None = None,
    shared_reader: Callable[[Repository, str, dict[str, Any] | None], dict[str, Any]] | None = None,
    source: Literal["config", "web_ui", "auto_prd"] = "config",
) -> RepositorySnapshotResponseV2:
    native = _native_writer(repository)
    try:
        if shared_reader is not None:
            if allow_writes and native:
                inspected = shared_reader(repository, "snapshot", None)
                snapshot = _validate_snapshot(
                    repository, {"ok": True, "data": inspected["snapshot"]}
                )
                workflow = dict(inspected["workflow"])
            else:
                snapshot = shared_reader(repository, "snapshot", None)["snapshot"]
                workflow = {
                    "enabled": False,
                    "actions": {},
                    "versions": {},
                    "closures": {},
                    "reason": (
                        "This repository uses a separate reader; changes need a compatible writer."
                        if allow_writes
                        else "Read-only session."
                    ),
                }
        else:
            snapshot = read_snapshot(repository)
            workflow = {
                "enabled": False,
                "actions": {},
                "versions": {},
                "closures": {},
                "reason": "Read-only session.",
            }
    except WebError as exc:
        status = 503 if exc.code == "busy" else 502
        raise ApiV2Error(
            exc.code,
            _sanitize_error_message(
                str(exc),
                fallback="Repository snapshot failed.",
                forbidden_paths=(repository.root,),
            ),
            status_code=status,
        ) from exc

    task_revisions: dict[str, int] = {}
    task_editability: dict[str, TaskEditabilityV2] = {}
    claim_telemetry: dict[str, ClaimTelemetryV2] = {}
    try:
        with _open_read_backend(repository, snapshot=False) as (backend, connection, __, state_dir):
            tasks = backend.list_tasks()
            tasks_by_id = {task.id: task for task in tasks}
            for task in tasks:
                key = _task_key(task)
                task_revisions[key] = task.revision
                editable, reason = _task_editability(backend, task)
                can_edit = editable and allow_writes and native
                task_editability[key] = TaskEditabilityV2(
                    editable=can_edit,
                    reason=(
                        reason
                        if not editable
                        else (None if can_edit else "Read-only session or external reader.")
                    ),
                )
            claim_telemetry = _build_claim_telemetry_map(
                connection,
                tasks_by_id,
                backend.list_active_claims(),
                forbidden_paths=(repository.root, str(state_dir)),
            )
    except ApiV2Error:
        # Custom non-native readers (or uninitialized mocks) may not have a live local .anvil;
        # extract canonical TaskRecordV1 keys cleanly with default revision=1.
        for item in snapshot.get("payload", {}).get("tasks", []):
            if not isinstance(item, dict):
                continue
            ref = item.get("ref")
            prd_ref = item.get("prd_ref")
            prd_id = (
                item.get("prd_id")
                or (prd_ref.get("prd_id") if isinstance(prd_ref, dict) else None)
                or (ref.get("prd_id") if isinstance(ref, dict) else None)
                or "default"
            )
            tid = (
                item.get("local_id")
                or (ref.get("task_id") if isinstance(ref, dict) else None)
                or item.get("id")
            )
            if isinstance(prd_id, str) and isinstance(tid, str) and ":" not in tid:
                key = f"{prd_id}:{tid}"
                task_revisions.setdefault(key, 1)
                task_editability.setdefault(
                    key,
                    TaskEditabilityV2(editable=False, reason="Read-only reader repository."),
                )

    machine = MachineIdentityV2.model_validate(machine_identity())
    return RepositorySnapshotResponseV2(
        observed_at=datetime.now(UTC).isoformat(),
        machine=machine,
        repository=_repository_summary(repository, allow_writes=allow_writes, source=source),
        snapshot=snapshot,
        task_revisions=task_revisions,
        task_editability=task_editability,
        claim_telemetry=claim_telemetry,
        workflow=workflow,
    )


def build_task_inspection(
    repository: Repository,
    prd_id: str,
    task_id: str,
    *,
    allow_writes: bool = False,
    actor: str | None = None,
) -> TaskInspectionResponseV2:
    prd_id = validate_identifier(prd_id, field="prd_id")
    if ":" in prd_id:
        raise ApiV2Error(
            "invalid_identifier",
            "Invalid prd_id identifier.",
            status_code=400,
        )
    task_id = validate_identifier(task_id, field="task_id")
    stored_id = _stored_task_id(prd_id, task_id)
    try:
        local_id = _local_entity_id(stored_id, prd_id)
    except ProjectSnapshotError as exc:
        raise ApiV2Error(
            "invalid_identifier",
            "Invalid task_id identifier.",
            status_code=400,
        ) from exc
    native = _native_writer(repository)
    effective_actor = actor if allow_writes and actor else "human"

    with _open_read_backend(repository) as (backend, connection, __, state_dir):
        task = backend.get_task(stored_id)
        if task is None or task.prd_id != prd_id:
            raise ApiV2Error(
                "task_not_found",
                "Task does not exist in this campaign.",
                status_code=404,
            )
        claims, _bundle_owned = backend.task_action_context(task.id)
        latest_evidence = backend.get_latest_evidence(task.id)
        sqlite_reviews = [
            review
            for review in backend.list_reviews()
            if review.target_kind == "task" and review.target_id == task.id
        ]
        editable, edit_reason = _task_editability(backend, task)
        actions = (
            _formatted_task_actions(backend, task, effective_actor)
            if (allow_writes and native)
            else []
        )
        active_claims = [c for c in claims if c.status == ClaimStatus.active]
        telemetry_map = _build_claim_telemetry_map(
            connection,
            {task.id: task},
            active_claims,
            forbidden_paths=(repository.root, str(state_dir)),
        )
        claim_telemetry = telemetry_map.get(_task_key(task))
        execution = {
            "run": bool(
                allow_writes
                and native
                and (
                    task.status == TaskStatus.ready
                    or (
                        task.status in {TaskStatus.claimed, TaskStatus.in_progress}
                        and any(
                            c.claimed_by == effective_actor and bool(c.worktree_path)
                            for c in active_claims
                        )
                    )
                )
            )
        }

    forbidden = (repository.root, str(state_dir))
    degraded_reviews: list[dict[str, Any]] | None = None
    try:
        attempt_view, preflight = read_attempt_and_preflight(state_dir, local_id, prd_id=prd_id)
    except ProjectSnapshotError as exc:
        code = (
            getattr(exc.error.code, "value", str(exc.error.code))
            if hasattr(exc, "error")
            else "attempt_view_refused"
        )
        if code != "limit_exceeded":
            raise ApiV2Error(
                code,
                "Unable to assemble task attempt view.",
                status_code=502,
            ) from exc
        attempt_view = {
            "degraded": True,
            "degraded_code": "limit_exceeded",
            "degraded_reason": (
                "Event log exceeds bounded attempt-view replay ceiling; "
                "displaying live SQLite task state."
            ),
        }
        preflight = {
            "degraded": True,
            "degraded_code": "limit_exceeded",
            "problems": ["attempt_view_limit_exceeded"],
        }
        degraded_reviews = [
            _redact_nested(review.model_dump(mode="json"), forbidden_paths=forbidden)
            for review in sqlite_reviews
        ]

    evidence_payload = (
        _redact_nested(latest_evidence.model_dump(mode="json"), forbidden_paths=forbidden)
        if latest_evidence is not None
        else None
    )
    safe_attempt = _redact_nested(attempt_view, forbidden_paths=forbidden)
    safe_preflight = _redact_nested(preflight, forbidden_paths=forbidden)
    if degraded_reviews is not None:
        reviews = degraded_reviews
    else:
        current_reviews = safe_attempt.get("current", {}).get("reviews", [])
        history_reviews = safe_attempt.get("history", {}).get("reviews", [])
        reviews = [*current_reviews, *history_reviews]
    git_diff = _read_bounded_git_diff(repository, claims, latest_evidence)

    return TaskInspectionResponseV2(
        repository_id=repository.id,
        prd_id=prd_id,
        task_id=local_id,
        stored_task_id=stored_id,
        revision=task.revision,
        editable=editable and allow_writes and _native_writer(repository),
        editability_reason=(
            edit_reason
            if not editable
            else (
                None
                if allow_writes and _native_writer(repository)
                else "Read-only session or external reader."
            )
        ),
        task=_redact_nested(task.model_dump(mode="json"), forbidden_paths=forbidden),
        actions=actions,
        execution=execution,
        evidence=evidence_payload,
        attempt_view=safe_attempt,
        evidence_preflight=safe_preflight,
        reviews=reviews,
        git_diff=git_diff,
        claim_telemetry=claim_telemetry,
    )


def build_conflicts(
    repository: Repository,
    *,
    prd_id: str | None = None,
) -> ConflictsResponseV2:
    if prd_id is not None:
        prd_id = validate_identifier(prd_id, field="prd_id")
        if ":" in prd_id:
            raise ApiV2Error(
                "invalid_identifier",
                "Invalid prd_id identifier.",
                status_code=400,
            )

    with _open_read_backend(repository, snapshot=True) as (backend, connection, __, state_dir):
        if prd_id is not None and backend.get_prd(prd_id) is None:
            raise ApiV2Error("prd_not_found", "Campaign does not exist.", status_code=404)
        tasks = backend.list_tasks()
        tasks_by_id = {task.id: task for task in tasks}
        scoped_task_ids = {
            task.id for task in tasks if prd_id is None or task.prd_id == prd_id
        }
        active_claims = backend.list_active_claims()
        active_task_set = {claim.task_id for claim in active_claims}
        forbidden = (repository.root, str(state_dir))
        telemetry_map = _build_claim_telemetry_map(
            connection,
            tasks_by_id,
            active_claims,
            forbidden_paths=forbidden,
        )
        groups = backend.list_conflict_groups()

    if prd_id is not None:
        groups = [
            group
            for group in groups
            if any(tid in scoped_task_ids for tid in group.task_ids)
        ]

    group_items = [
        ConflictGroupItemV2(
            id=str(_redact_nested(group.id, forbidden_paths=forbidden)),
            name=str(_redact_nested(group.name, forbidden_paths=forbidden)),
            task_ids=[
                str(_redact_nested(tid, forbidden_paths=forbidden)) for tid in group.task_ids
            ],
            reason=str(_redact_nested(group.reason, forbidden_paths=forbidden)),
            active_task_ids=[
                str(_redact_nested(tid, forbidden_paths=forbidden))
                for tid in group.task_ids
                if tid in active_task_set
            ],
        )
        for group in groups
    ]

    claim_items: list[ActiveClaimSummaryV2] = []
    for claim in active_claims:
        if claim.task_id not in scoped_task_ids:
            continue
        task = tasks_by_id.get(claim.task_id)
        if task is None:
            continue
        local_id = _local_entity_id(task.id, task.prd_id)
        tel = telemetry_map.get(_task_key(task))
        branch = (
            str(_redact_nested(claim.branch, forbidden_paths=forbidden))
            if claim.branch is not None
            else None
        )
        claim_items.append(
            ActiveClaimSummaryV2(
                claim_id=claim.id,
                task_id=task.id,
                prd_id=task.prd_id,
                local_task_id=local_id,
                claimed_by=tel.claimed_by if tel is not None else claim.claimed_by,
                session_id=tel.session_id if tel is not None else claim.session_id,
                branch=branch,
                created_at=claim.created_at.isoformat(),
                lease_expires_at=claim.lease_expires_at.isoformat(),
                last_heartbeat_at=claim.last_heartbeat_at.isoformat(),
                renewal_count=tel.renewal_count if tel is not None else 0,
                last_renewed_at=tel.last_renewed_at if tel is not None else None,
                latest_progress_phase=tel.latest_progress_phase if tel is not None else None,
            )
        )
    claim_items.sort(key=lambda item: (item.prd_id, item.local_task_id, item.claim_id))

    return ConflictsResponseV2(
        repository_id=repository.id,
        project_id=repository.project_id,
        prd_id=prd_id,
        conflict_groups=group_items,
        count=len(group_items),
        active_claims=claim_items,
    )


def build_merge_check(
    repository: Repository,
    prd_id: str,
    task_id: str,
) -> MergeCheckResponseV2:
    prd_id = validate_identifier(prd_id, field="prd_id")
    if ":" in prd_id:
        raise ApiV2Error(
            "invalid_identifier",
            "Invalid prd_id identifier.",
            status_code=400,
        )
    task_id = validate_identifier(task_id, field="task_id")
    stored_id = _stored_task_id(prd_id, task_id)
    try:
        local_id = _local_entity_id(stored_id, prd_id)
    except ProjectSnapshotError as exc:
        raise ApiV2Error(
            "invalid_identifier",
            "Invalid task_id identifier.",
            status_code=400,
        ) from exc

    repo_root = Path(repository.root)
    sibling_branches: dict[str, list[dict[str, str]]] = {}
    sibling_skips: list[dict[str, object]] = []
    with _open_read_backend(repository) as (backend, _, __, state_dir):
        task = backend.get_task(stored_id)
        if task is None or task.prd_id != prd_id:
            raise ApiV2Error(
                "task_not_found",
                "Task does not exist in this campaign.",
                status_code=404,
            )
        branch = _branch_for_task(backend, stored_id, repo_root)
        if branch is not None:
            sibling_branches, sibling_skips = _sibling_branches(backend, stored_id, branch)

    forbidden = (repository.root, str(state_dir))
    if branch is None:
        return MergeCheckResponseV2(
            repository_id=repository.id,
            prd_id=prd_id,
            task_id=local_id,
            stored_task_id=stored_id,
            available=False,
            ok=False,
            reason="No claim with a recorded branch found for this task.",
        )

    if not _is_safe_git_ref(branch):
        return MergeCheckResponseV2(
            repository_id=repository.id,
            prd_id=prd_id,
            task_id=local_id,
            stored_task_id=stored_id,
            available=False,
            ok=False,
            reason="Recorded claim branch name is invalid.",
        )

    base = resolve_base(repo_root, fetch=False)
    report = check_freshness(branch, cwd=repo_root, base=base)
    siblings_raw = _probe_siblings(
        branch, sibling_branches, sibling_skips, repo_root, report.base.ref
    )
    safe_siblings = _redact_nested(siblings_raw, forbidden_paths=forbidden)

    siblings = MergeCheckSiblingsV2(
        probed=int(safe_siblings.get("probed", 0)),
        truncated=bool(safe_siblings.get("truncated", False)),
        conflicts=[
            MergeCheckSiblingConflictV2(
                branch=str(item["branch"]),
                tasks=[
                    MergeCheckSiblingHolderV2(
                        task_id=str(t["task_id"]),
                        claim_id=str(t["claim_id"]),
                        claimed_by=str(t["claimed_by"]),
                    )
                    for t in item.get("tasks", [])
                ],
                files=[str(f) for f in item.get("files", [])],
            )
            for item in safe_siblings.get("conflicts", [])
        ],
        skipped=[
            MergeCheckSiblingSkippedV2(
                branch=str(item["branch"]) if item.get("branch") is not None else None,
                tasks=[
                    MergeCheckSiblingHolderV2(
                        task_id=str(t["task_id"]),
                        claim_id=str(t["claim_id"]),
                        claimed_by=str(t["claimed_by"]),
                    )
                    for t in item.get("tasks", [])
                ],
                reason=str(item["reason"]),
            )
            for item in safe_siblings.get("skipped", [])
        ],
        shared_surfaces=[
            MergeCheckSiblingSurfaceV2(
                branch=str(item["branch"]),
                tasks=[
                    MergeCheckSiblingHolderV2(
                        task_id=str(t["task_id"]),
                        claim_id=str(t["claim_id"]),
                        claimed_by=str(t["claimed_by"]),
                    )
                    for t in item.get("tasks", [])
                ],
                surfaces=[
                    MergeCheckSharedSurfaceHitV2(
                        surface=str(s["surface"]),
                        files=[str(f) for f in s.get("files", [])],
                        sibling_files=[str(f) for f in s.get("sibling_files", [])],
                    )
                    for s in item.get("surfaces", [])
                ],
            )
            for item in safe_siblings.get("shared_surfaces", [])
        ],
        surface_skipped=[
            MergeCheckSurfaceSkippedV2(
                branch=str(item["branch"]),
                reason=str(item["reason"]),
            )
            for item in safe_siblings.get("surface_skipped", [])
        ],
    )

    stale = bool(report.behind_count)
    conflicted = report.has_conflicts is True
    available = report.base.ref is not None and report.behind_count is not None
    ok = available and not stale and not conflicted

    return MergeCheckResponseV2(
        repository_id=repository.id,
        prd_id=prd_id,
        task_id=local_id,
        stored_task_id=stored_id,
        available=available,
        ok=ok,
        branch=str(_redact_nested(branch, forbidden_paths=forbidden)),
        base_ref=(
            str(_redact_nested(report.base.ref, forbidden_paths=forbidden))
            if report.base.ref is not None
            else None
        ),
        remote_checked=bool(report.base.remote_checked),
        base_reason=(
            _sanitize_error_message(report.base.reason, forbidden_paths=forbidden)
            if report.base.reason is not None
            else None
        ),
        behind_count=report.behind_count,
        has_conflicts=report.has_conflicts,
        conflict_probe=str(_redact_nested(report.conflict_probe, forbidden_paths=forbidden)),
        reason=(
            _sanitize_error_message(report.reason, forbidden_paths=forbidden)
            if report.reason is not None
            else None
        ),
        siblings=siblings,
    )


def build_prd_document(
    repository: Repository,
    prd_id: str,
) -> PrdDocumentResponseV2:
    prd_id = validate_identifier(prd_id, field="prd_id")
    with _open_read_backend(repository) as (backend, _, __, state_dir):
        prd = backend.get_prd(prd_id)
        if prd is None:
            raise ApiV2Error("prd_not_found", "Campaign does not exist.", status_code=404)
        prd_tasks = backend.list_tasks(prd_id=prd_id)
    return _collect_prd_projection(
        prd,
        prd_tasks,
        state_dir,
        repository_id=repository.id,
        raise_on_content_error=True,
    )


def build_bundles(
    repository: Repository,
    *,
    prd_id: str | None = None,
    after_bundle_id: str | None = None,
    actor: str = "viewer",
) -> BundlesResponseV2:
    try:
        selection = BundleListRequest.model_validate(
            {
                k: v
                for k, v in (("prd_id", prd_id), ("after_bundle_id", after_bundle_id))
                if v is not None
            }
        )
    except ValidationError as exc:
        raise ApiV2Error(
            "invalid_batch_query",
            "Invalid execution-batch query parameter.",
            status_code=400,
        ) from exc

    with _open_read_backend(repository, snapshot=True) as (backend, connection, _, __):
        conditions = [
            "status IN ('planned', 'active', 'implemented_unreviewed', "
            "'reviewed_unintegrated', 'integrated', 'replan_required')",
        ]
        parameters: list[Any] = []
        if selection.prd_id is not None:
            if backend.get_prd(selection.prd_id) is None:
                raise ApiV2Error(
                    "invalid_batch_query",
                    "Campaign is not in this repository.",
                    status_code=400,
                )
            conditions.append("prd_id = ?")
            parameters.append(selection.prd_id)
        if selection.after_bundle_id is not None:
            conditions.append("id > ?")
            parameters.append(selection.after_bundle_id)
        rows = connection.execute(
            "SELECT id FROM execution_bundles WHERE "
            + " AND ".join(conditions)
            + " ORDER BY id LIMIT 51",
            parameters,
        ).fetchall()
        plans = [
            _redact_nested(
                build_bundle_execution_plan(backend, row[0]),
                forbidden_paths=(repository.root,),
            )
            for row in rows[:50]
        ]
        return BundlesResponseV2(
            repository_id=repository.id,
            project_id=repository.project_id,
            prd_id=selection.prd_id,
            plans=plans,
            truncated=len(rows) > 50,
            pagination={
                "after_bundle_id": selection.after_bundle_id,
                "next_after_bundle_id": rows[49][0] if len(rows) > 50 else None,
                "page_size": 50,
            },
        )


_MAX_GLOBAL_CONFIG_BYTES = 1024 * 1024
_ENV_VAR_NAME_RE = re.compile(r"^[A-Z_][A-Z0-9_]{0,127}$")
_AWS_KEY_ID_RE = re.compile(r"(?:AKIA|ASIA|AROA|AIDA)[A-Z0-9]{16}")
_VALID_LLM_PROVIDERS_V2 = frozenset(
    {"agent-sdk", "codex", "agy", "harness", "openai", "anthropic", "bedrock", "custom"}
)
_VALID_LLM_TIERS_V2 = frozenset({"opus", "sonnet", "haiku"})
_VALID_EFFORTS_V2 = frozenset({"low", "medium", "high", "xhigh", "max"})


def _resolve_global_config_paths() -> tuple[Path, Path, tuple[Path, ...]]:
    """Return raw, resolved, and owned-ancestor paths without creating files."""
    candidates: list[Path] = []
    home_dir = _home_dir().absolute()
    env_home = os.environ.get("HOME")
    if env_home is not None and env_home.strip() != "":
        env_home_path = Path(env_home.strip()).expanduser()
        if ".." not in env_home_path.parts:
            candidates.append(env_home_path.absolute())

    override = os.environ.get(_GLOBAL_CONFIG_ENV)
    if override is not None and override.strip() != "":
        raw = _expand_home_path(override.strip())
        if ".." in raw.parts:
            raise ApiV2Error(
                "unsafe_config_path",
                "Global configuration path cannot traverse parent directories.",
                status_code=502,
            )
        raw_abs = raw.absolute()
        candidates.extend([raw_abs.parent, raw_abs])
        try:
            rel_home = raw_abs.relative_to(home_dir)
        except ValueError:
            rel_home = None
        if rel_home is not None:
            cur = home_dir
            candidates.append(cur)
            for part in rel_home.parts:
                cur = cur / part
                candidates.append(cur)
    else:
        xdg = os.environ.get(_XDG_CONFIG_HOME_ENV)
        if xdg is not None and xdg.strip() != "":
            xdg_base = _expand_home_path(xdg.strip())
            if ".." in xdg_base.parts:
                raise ApiV2Error(
                    "unsafe_config_path",
                    "Global configuration path cannot traverse parent directories.",
                    status_code=502,
                )
            xdg_abs = xdg_base.absolute()
            raw = xdg_base / _GLOBAL_CONFIG_SUBPATH
            raw_abs = raw.absolute()
            candidates.extend([xdg_abs, xdg_abs / "anvil", raw_abs])
        else:
            raw = home_dir / ".config" / _GLOBAL_CONFIG_SUBPATH
            raw_abs = raw.absolute()
            candidates.extend(
                [home_dir, home_dir / ".config", home_dir / ".config" / "anvil", raw_abs]
            )

    if ".." in raw_abs.parts:
        raise ApiV2Error(
            "unsafe_config_path",
            "Global configuration path cannot traverse parent directories.",
            status_code=502,
        )
    try:
        resolved = raw_abs.resolve()
    except OSError as exc:
        raise ApiV2Error(
            "unsafe_config_path",
            "Global configuration path could not be validated safely.",
            status_code=502,
        ) from exc
    deduped = tuple(dict.fromkeys(candidates))
    return raw_abs, resolved, deduped


def _assert_non_symlink_global_config(check_ancestors: tuple[Path, ...]) -> None:
    try:
        for candidate in check_ancestors:
            if candidate.is_symlink():
                raise ApiV2Error(
                    "unsafe_config_path",
                    "Global configuration cannot use symbolic links.",
                    status_code=502,
                )
    except OSError as exc:
        raise ApiV2Error(
            "unsafe_config_path",
            "Global configuration path could not be validated safely.",
            status_code=502,
        ) from exc


def _read_global_config_state() -> tuple[Path, bool, bytes, str, dict[str, Any]]:
    raw_abs, resolved, check_ancestors = _resolve_global_config_paths()
    _assert_non_symlink_global_config(check_ancestors)
    try:
        exists = raw_abs.exists()
        is_dir = exists and raw_abs.is_dir()
    except OSError as exc:
        raise ApiV2Error(
            "config_read_error",
            "Could not inspect global configuration.",
            status_code=502,
        ) from exc
    if not exists:
        empty_digest = hashlib.sha256(b"").hexdigest()
        return raw_abs, False, b"", empty_digest, {}
    if is_dir:
        raise ApiV2Error(
            "unsafe_config_path",
            "Global configuration path points to a directory.",
            status_code=502,
        )
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(raw_abs, flags)
    except OSError as exc:
        raise ApiV2Error(
            "config_read_error",
            "Could not open global configuration.",
            status_code=502,
        ) from exc
    try:
        st = os.fstat(fd)
        if not stat_mod.S_ISREG(st.st_mode):
            raise ApiV2Error(
                "unsafe_config_path",
                "Global configuration must be a regular file.",
                status_code=502,
            )
        if st.st_size > _MAX_GLOBAL_CONFIG_BYTES:
            raise ApiV2Error(
                "config_too_large",
                "Global configuration exceeds maximum size.",
                status_code=502,
            )
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            total += len(chunk)
            if total > _MAX_GLOBAL_CONFIG_BYTES:
                raise ApiV2Error(
                    "config_too_large",
                    "Global configuration exceeds maximum size.",
                    status_code=502,
                )
            chunks.append(chunk)
        raw_bytes = b"".join(chunks)
    finally:
        os.close(fd)

    digest = hashlib.sha256(raw_bytes).hexdigest()
    try:
        text = raw_bytes.decode("utf-8")
        if text.strip() == "":
            mapping: dict[str, Any] = {}
        else:
            loaded = parse_bounded_yaml(text, read_limit=_MAX_GLOBAL_CONFIG_BYTES)
            if loaded is None:
                mapping = {}
            elif not isinstance(loaded, dict):
                raise ValueError("Global config root must be a mapping.")
            else:
                mapping = _normalize_config_aliases(loaded)
    except Exception as exc:
        raise ApiV2Error(
            "config_parse_error",
            _sanitize_error_message(
                f"Global configuration is invalid YAML: {exc}",
                fallback="Global configuration is invalid.",
                forbidden_paths=(str(raw_abs), str(resolved)),
            ),
            status_code=502,
        ) from exc
    return raw_abs, True, raw_bytes, digest, mapping


def _opt_str(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _opt_safe_str(value: Any) -> str | None:
    text = _opt_str(value)
    if text is None:
        return None
    if (
        redact_secrets(text) != text
        or "PRIVATE KEY-----" in text
        or _AWS_KEY_ID_RE.search(text) is not None
    ):
        return None
    return text


def build_global_settings(*, allow_writes: bool) -> GlobalSettingsResponseV2:
    _, exists, _, digest, mapping = _read_global_config_state()
    raw_provider = _opt_str(mapping.get("llm_provider"))
    llm_provider = raw_provider if raw_provider in _VALID_LLM_PROVIDERS_V2 else None
    raw_tier = _opt_str(mapping.get("llm_tier"))
    llm_tier = raw_tier if raw_tier in _VALID_LLM_TIERS_V2 else None
    raw_effort = _opt_str(mapping.get("llm_reasoning_effort")) or "medium"
    llm_reasoning_effort = raw_effort if raw_effort in _VALID_EFFORTS_V2 else "medium"

    raw_threshold = mapping.get("auto_expand_threshold", 4)
    auto_expand_threshold = (
        raw_threshold
        if type(raw_threshold) is int and 1 <= raw_threshold <= 5
        else 4
    )
    raw_ceiling = mapping.get("score_ceiling")
    score_ceiling = (
        raw_ceiling if type(raw_ceiling) is int and 1 <= raw_ceiling <= 5 else None
    )
    raw_allow_api = mapping.get("llm_allow_api", False)
    llm_allow_api = raw_allow_api if isinstance(raw_allow_api, bool) else False
    raw_auto_expand = mapping.get("auto_expand", True)
    auto_expand = raw_auto_expand if isinstance(raw_auto_expand, bool) else True

    raw_api_key_env = _opt_safe_str(mapping.get("custom_api_key_env"))
    if raw_api_key_env and _ENV_VAR_NAME_RE.fullmatch(raw_api_key_env) is None:
        raw_api_key_env = None

    return GlobalSettingsResponseV2(
        exists=exists,
        writable=allow_writes,
        llm_provider=llm_provider,  # type: ignore[arg-type]
        llm_allow_api=llm_allow_api,
        llm_model=_opt_safe_str(mapping.get("llm_model")),
        llm_tier=llm_tier,  # type: ignore[arg-type]
        llm_reasoning_effort=llm_reasoning_effort,  # type: ignore[arg-type]
        auto_expand=auto_expand,
        auto_expand_threshold=auto_expand_threshold,
        score_ceiling=score_ceiling,
        default_actor=_opt_safe_str(mapping.get("default_actor")),
        bedrock_region=_opt_safe_str(mapping.get("bedrock_region")),
        bedrock_profile=_opt_safe_str(mapping.get("bedrock_profile")),
        custom_base_url=_opt_safe_str(mapping.get("custom_base_url")),
        custom_api_key_env=raw_api_key_env,
        config_digest=digest,
    )


def build_harnesses_response(*, allow_writes: bool = False) -> HarnessesResponseV2:
    del allow_writes
    settings = build_global_settings(allow_writes=False)
    active_provider = settings.llm_provider or "agent-sdk"
    allow_api = settings.llm_allow_api

    def _cli_probe(
        binary: str,
        label: str,
        harness_id: Any,
        *,
        effort: bool,
        tiers: bool,
    ) -> HarnessCapabilityV2:
        found = shutil.which(binary) is not None
        return HarnessCapabilityV2(
            id=harness_id,
            label=label,
            billing_mode="subscription",
            recommended=True,
            available=found,
            configured=found and active_provider == harness_id,
            status_detail=(
                f"{binary} CLI found on PATH (subscription)"
                if found
                else f"Install {binary} CLI and sign in to subscription"
            ),
            supports_reasoning_effort=effort,
            supports_tiers=tiers,
        )

    has_anthropic_key = bool(os.environ.get("ANTHROPIC_API_KEY"))
    has_openai_key = bool(os.environ.get("OPENAI_API_KEY"))
    has_aws_region = bool(
        settings.bedrock_region
        or os.environ.get("AWS_REGION")
        or os.environ.get("AWS_DEFAULT_REGION")
    )
    custom_key_var = settings.custom_api_key_env
    has_custom_url = bool(
        settings.custom_base_url or os.environ.get("CUSTOM_LLM_BASE_URL")
    )
    has_custom_key = bool(
        (custom_key_var and os.environ.get(custom_key_var))
        or os.environ.get("CUSTOM_LLM_API_KEY")
        or os.environ.get("OPENAI_API_KEY")
    )

    harnesses = [
        _cli_probe(
            "claude",
            "Claude Code (Subscription)",
            "agent-sdk",
            effort=False,
            tiers=True,
        ),
        _cli_probe(
            "codex",
            "Codex CLI (Subscription)",
            "codex",
            effort=True,
            tiers=False,
        ),
        _cli_probe(
            "agy",
            "Antigravity CLI (Subscription)",
            "agy",
            effort=True,
            tiers=False,
        ),
        HarnessCapabilityV2(
            id="anthropic",
            label="Anthropic API (Token)",
            billing_mode="api_token",
            recommended=False,
            available=allow_api and has_anthropic_key,
            configured=allow_api and has_anthropic_key and active_provider == "anthropic",
            status_detail=(
                "Requires llm_allow_api=true"
                if not allow_api
                else (
                    "ANTHROPIC_API_KEY present in env"
                    if has_anthropic_key
                    else "ANTHROPIC_API_KEY not set"
                )
            ),
            supports_reasoning_effort=False,
            supports_tiers=True,
        ),
        HarnessCapabilityV2(
            id="openai",
            label="OpenAI API (Token)",
            billing_mode="api_token",
            recommended=False,
            available=allow_api and has_openai_key,
            configured=allow_api and has_openai_key and active_provider == "openai",
            status_detail=(
                "Requires llm_allow_api=true"
                if not allow_api
                else (
                    "OPENAI_API_KEY present in env"
                    if has_openai_key
                    else "OPENAI_API_KEY not set"
                )
            ),
            supports_reasoning_effort=True,
            supports_tiers=False,
        ),
        HarnessCapabilityV2(
            id="bedrock",
            label="AWS Bedrock (Token)",
            billing_mode="api_token",
            recommended=False,
            available=allow_api and has_aws_region,
            configured=allow_api and has_aws_region and active_provider == "bedrock",
            status_detail=(
                "Requires llm_allow_api=true"
                if not allow_api
                else (
                    "Bedrock region configured"
                    if has_aws_region
                    else "Set bedrock_region or AWS_REGION"
                )
            ),
            supports_reasoning_effort=False,
            supports_tiers=True,
        ),
        HarnessCapabilityV2(
            id="custom",
            label="Custom OpenAI-Compatible Endpoint (Token)",
            billing_mode="api_token",
            recommended=False,
            available=allow_api and has_custom_url and has_custom_key,
            configured=(
                allow_api
                and has_custom_url
                and has_custom_key
                and active_provider == "custom"
            ),
            status_detail=(
                "Requires llm_allow_api=true"
                if not allow_api
                else (
                    "Custom base URL and env key configured"
                    if (has_custom_url and has_custom_key)
                    else "Configure custom_base_url and API key env var"
                )
            ),
            supports_reasoning_effort=False,
            supports_tiers=False,
        ),
    ]
    return HarnessesResponseV2(
        active_provider=active_provider,
        llm_allow_api=allow_api,
        harnesses=harnesses,
    )


def _normalize_host_log_level(raw: str) -> Literal["info", "warn", "error"]:
    if raw == "warn":
        return "warn"
    if raw == "error":
        return "error"
    return "info"


def _sanitize_host_log_text(
    text: str,
    *,
    forbidden_paths: tuple[str, ...] = (),
    max_len: int = 1024,
    fallback: str = "",
) -> str:
    cleaned = redact_secrets(text or "")
    for path in forbidden_paths:
        if path:
            cleaned = cleaned.replace(path, "[path]")
    home = str(Path.home())
    if home:
        cleaned = cleaned.replace(home, "[home]")
    cleaned = _HOST_LOG_PATH_RE.sub("[path]", cleaned)
    cleaned = "".join(ch if ord(ch) >= 0x20 and ord(ch) != 0x7F else " " for ch in cleaned).strip()
    if not cleaned:
        return fallback
    return cleaned[:max_len]


def _format_frontier_event_summary(
    record: dict[str, Any],
    *,
    forbidden_paths: tuple[str, ...],
) -> tuple[str, str | None, str]:
    action = _sanitize_host_log_text(
        str(record.get("action") or "event"),
        forbidden_paths=forbidden_paths,
        max_len=128,
        fallback="event",
    )
    target_kind = str(record.get("target_kind") or "").strip()
    target_id = str(record.get("target_id") or "").strip()
    raw_target = f"{target_kind}:{target_id}" if (target_kind and target_id) else target_id
    target = (
        _sanitize_host_log_text(raw_target, forbidden_paths=forbidden_paths, max_len=256)
        if raw_target
        else None
    )
    payload = record.get("payload_json")
    detail_parts: list[str] = []
    if isinstance(payload, dict):
        if action == "task.status_changed":
            src = payload.get("from")
            dst = payload.get("to")
            if isinstance(src, str) and isinstance(dst, str):
                detail_parts.append(f"{src} -> {dst}")
        elif action == "progress.noted" and isinstance(payload.get("phase"), str):
            detail_parts.append(f"phase={payload['phase']}")
        elif isinstance(payload.get("status"), str):
            detail_parts.append(f"status={payload['status']}")
        if isinstance(payload.get("reason"), str) and payload["reason"].strip():
            detail_parts.append(f"reason={payload['reason'].strip()}")
    base = f"{action} ({target})" if target else action
    raw_msg = f"{base}: {'; '.join(detail_parts)}" if detail_parts else base
    message = _sanitize_host_log_text(
        raw_msg,
        forbidden_paths=forbidden_paths,
        max_len=1024,
        fallback=action,
    )
    return action, target, message


def _read_repo_frontier_logs(
    repository: Repository,
    *,
    extra_forbidden: tuple[str, ...],
) -> tuple[list[HostLogEntryV2], bool, tuple[str, ...]]:
    repo_root = Path(repository.root)
    if not repo_root.is_dir():
        return (
            [
                HostLogEntryV2(
                    timestamp=datetime.now(UTC).isoformat(),
                    source="frontier",
                    level="warn",
                    action="frontier.unavailable",
                    repository_id=repository.id,
                    repository_label=repository.label,
                    message="Enrolled repository root is unavailable.",
                )
            ],
            False,
            (repository.root,),
        )
    try:
        state_dir = resolve_enrolled_state_dir(repo_root)
    except (OSError, RuntimeError, ValueError):
        return (
            [
                HostLogEntryV2(
                    timestamp=datetime.now(UTC).isoformat(),
                    source="frontier",
                    level="warn",
                    action="frontier.unavailable",
                    repository_id=repository.id,
                    repository_label=repository.label,
                    message="Repository Anvil state cannot be resolved.",
                )
            ],
            False,
            (repository.root,),
        )

    forbidden = tuple(dict.fromkeys((repository.root, str(state_dir), *extra_forbidden)))
    events_path = state_dir / "events.jsonl"
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(events_path, flags)
    except OSError:
        return (
            [
                HostLogEntryV2(
                    timestamp=datetime.now(UTC).isoformat(),
                    source="frontier",
                    level="warn",
                    action="frontier.unavailable",
                    repository_id=repository.id,
                    repository_label=repository.label,
                    message="Repository event frontier log is unavailable or refused.",
                )
            ],
            False,
            forbidden,
        )

    tail_truncated = False
    try:
        with os.fdopen(fd, "rb") as fh:
            st = os.fstat(fh.fileno())
            if not stat_mod.S_ISREG(st.st_mode):
                return (
                    [
                        HostLogEntryV2(
                            timestamp=datetime.now(UTC).isoformat(),
                            source="frontier",
                            level="warn",
                            action="frontier.unavailable",
                            repository_id=repository.id,
                            repository_label=repository.label,
                            message="Repository event frontier log is not a regular file.",
                        )
                    ],
                    False,
                    forbidden,
                )
            if st.st_size > MAX_HOST_EVENT_TAIL_BYTES:
                tail_truncated = True
                fh.seek(st.st_size - MAX_HOST_EVENT_TAIL_BYTES)
            raw_bytes = fh.read(MAX_HOST_EVENT_TAIL_BYTES + 1)
    except OSError:
        return (
            [
                HostLogEntryV2(
                    timestamp=datetime.now(UTC).isoformat(),
                    source="frontier",
                    level="warn",
                    action="frontier.unavailable",
                    repository_id=repository.id,
                    repository_label=repository.label,
                    message="Could not read repository event frontier log.",
                )
            ],
            False,
            forbidden,
        )

    if tail_truncated:
        _, _, raw_bytes = raw_bytes.partition(b"\n")
    text = raw_bytes.decode("utf-8", errors="replace")
    parsed_lines: list[dict[str, Any]] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
        except ValueError:
            continue
        if isinstance(obj, dict):
            parsed_lines.append(obj)

    if len(parsed_lines) > MAX_HOST_EVENTS_PER_REPO:
        tail_truncated = True
        parsed_lines = parsed_lines[-MAX_HOST_EVENTS_PER_REPO:]

    safe_label = _sanitize_host_log_text(
        repository.label, forbidden_paths=forbidden, max_len=256, fallback=repository.id
    )
    entries: list[HostLogEntryV2] = []
    for record in parsed_lines:
        ts = record.get("timestamp")
        if not isinstance(ts, str) or not ts.strip():
            ts = datetime.now(UTC).isoformat()
        raw_actor = record.get("actor")
        safe_actor = (
            _sanitize_host_log_text(raw_actor, forbidden_paths=forbidden, max_len=256)
            if isinstance(raw_actor, str) and raw_actor.strip()
            else None
        )
        action, target, message = _format_frontier_event_summary(
            record, forbidden_paths=forbidden
        )
        entries.append(
            HostLogEntryV2(
                timestamp=_sanitize_host_log_text(ts, forbidden_paths=forbidden, max_len=128),
                source="frontier",
                level="info",
                action=action,
                repository_id=repository.id,
                repository_label=safe_label,
                actor=safe_actor,
                target=target,
                message=message,
            )
        )
    return entries, tail_truncated, forbidden


def build_host_diagnostics(
    config: WebConfig,
    *,
    allow_writes: bool = False,
    actor: str | None = None,
    controller_logs: list[dict[str, Any]] | None = None,
    score_jobs: Any = None,
    max_logs: int = MAX_HOST_LOG_ENTRIES,
) -> HostDiagnosticsResponseV2:
    """Build local-only host diagnostics and redacted controller/frontier logs."""
    machine = MachineIdentityV2.model_validate(machine_identity())
    writable_count = (
        sum(1 for repo in config.repositories if _native_writer(repo))
        if allow_writes
        else 0
    )
    readonly_count = len(config.repositories) - writable_count
    write_policy = HostWritePolicyV2(
        allow_writes=allow_writes,
        actor=(
            _sanitize_host_log_text(actor, max_len=256)
            if (allow_writes and actor)
            else None
        ),
        mode="read_write" if allow_writes else "read_only",
        writable_repositories=writable_count,
        read_only_repositories=readonly_count,
        allowed_origins_count=len(config.allowed_https_origins),
    )

    repo_labels = {repo.id: repo.label for repo in config.repositories}
    all_forbidden: list[str] = [repo.root for repo in config.repositories]
    collected: list[HostLogEntryV2] = []
    truncated = False

    for repo in config.repositories:
        repo_entries, repo_truncated, repo_forbidden = _read_repo_frontier_logs(
            repo, extra_forbidden=tuple(all_forbidden)
        )
        all_forbidden.extend(repo_forbidden)
        collected.extend(repo_entries)
        if repo_truncated:
            truncated = True

    forbidden_tuple = tuple(dict.fromkeys(all_forbidden))

    if score_jobs is not None and hasattr(score_jobs, "list_all"):
        for job in score_jobs.list_all(limit=32):
            job_ts = job.finished_at or job.started_at or job.queued_at
            repo_label = repo_labels.get(job.repository_id)
            level: Literal["info", "warn", "error"] = "error" if job.state == "failed" else "info"
            if job.state == "failed":
                detail = job.error_message or job.error_code or "scoring failed"
                raw_msg = f"Score job {job.job_id[:8]} failed: {detail}"
            elif job.state == "succeeded":
                raw_msg = f"Score job {job.job_id[:8]} scored {job.scored_count} task(s)"
            else:
                raw_msg = f"Score job {job.job_id[:8]} is {job.state}"
            collected.append(
                HostLogEntryV2(
                    timestamp=job_ts,
                    source="score_job",
                    level=level,
                    action=f"score_job.{job.state}",
                    repository_id=job.repository_id,
                    repository_label=(
                        _sanitize_host_log_text(
                            repo_label, forbidden_paths=forbidden_tuple, max_len=256
                        )
                        if repo_label
                        else None
                    ),
                    actor=None,
                    target=job.task_id or job.prd_id,
                    message=_sanitize_host_log_text(
                        raw_msg,
                        forbidden_paths=forbidden_tuple,
                        max_len=1024,
                        fallback=f"score_job.{job.state}",
                    ),
                )
            )

    raw_controller = list(controller_logs or [])
    if not raw_controller:
        raw_controller = [
            {
                "timestamp": datetime.now(UTC).isoformat(),
                "source": "controller",
                "level": "info",
                "action": "controller.ready",
                "repository_id": None,
                "repository_label": None,
                "actor": write_policy.actor,
                "target": None,
                "message": (
                    f"Host '{machine.label}' serving {len(config.repositories)} "
                    f"repository(ies) in {write_policy.mode} mode."
                ),
            }
        ]
    for item in raw_controller:
        repo_id = item.get("repository_id")
        raw_label = item.get("repository_label") or (
            repo_labels.get(repo_id) if isinstance(repo_id, str) else None
        )
        raw_actor = item.get("actor")
        raw_target = item.get("target")
        raw_action = str(item.get("action") or "controller.event")
        raw_level = str(item.get("level") or "info")
        collected.append(
            HostLogEntryV2(
                timestamp=_sanitize_host_log_text(
                    str(item.get("timestamp") or datetime.now(UTC).isoformat()),
                    forbidden_paths=forbidden_tuple,
                    max_len=128,
                    fallback=datetime.now(UTC).isoformat(),
                ),
                source="controller",
                level=_normalize_host_log_level(raw_level),
                action=_sanitize_host_log_text(
                    raw_action,
                    forbidden_paths=forbidden_tuple,
                    max_len=128,
                    fallback="controller.event",
                ),
                repository_id=repo_id if isinstance(repo_id, str) else None,
                repository_label=(
                    _sanitize_host_log_text(
                        str(raw_label), forbidden_paths=forbidden_tuple, max_len=256
                    )
                    if raw_label
                    else None
                ),
                actor=(
                    _sanitize_host_log_text(
                        str(raw_actor), forbidden_paths=forbidden_tuple, max_len=256
                    )
                    if raw_actor
                    else None
                ),
                target=(
                    _sanitize_host_log_text(
                        str(raw_target), forbidden_paths=forbidden_tuple, max_len=256
                    )
                    if raw_target
                    else None
                ),
                message=_sanitize_host_log_text(
                    str(item.get("message") or raw_action),
                    forbidden_paths=forbidden_tuple,
                    max_len=1024,
                    fallback=raw_action,
                ),
            )
        )

    collected.sort(key=lambda entry: entry.timestamp, reverse=True)
    if len(collected) > max_logs:
        truncated = True
        collected = collected[:max_logs]

    return HostDiagnosticsResponseV2(
        observed_at=datetime.now(UTC).isoformat(),
        machine=machine,
        host_label=machine.label,
        anvil_version=str(ANVIL_VERSION),
        schema_version=int(SCHEMA_VERSION),
        enrolled_repositories=len(config.repositories),
        write_policy=write_policy,
        logs=collected,
        logs_truncated=truncated,
    )


_BROWSE_SKIP_NAMES = frozenset({".git", "node_modules", "__pycache__", ".venv", ".pytest_cache"})
_BROWSE_MAX_ENTRIES = 200


def _fast_probe_workspace_state(dir_path: Path) -> tuple[bool, str | None, str | None]:
    """Check local .anvil or direct hashed home workspace WITHOUT spawning git."""
    from anvil.cli._helpers import _workspace_key

    candidates: list[Path] = []
    local_dir = dir_path / ".anvil"
    candidates.append(local_dir)
    direct = Path.home() / ".anvil" / "workspaces" / _workspace_key(dir_path) / ".anvil"
    if direct != local_dir:
        candidates.append(direct)

    state_dir: Path | None = None
    for candidate in candidates:
        try:
            if (candidate / "state.db").is_file() and (candidate / "events.jsonl").is_file():
                state_dir = candidate
                break
        except OSError:
            continue
    if state_dir is None:
        return False, None, None

    db_path = state_dir / "state.db"
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=0.2)
        row = conn.execute("SELECT id, name FROM projects LIMIT 1").fetchone()
        if row is not None:
            proj_id = str(row[0]) if row[0] else None
            proj_name = str(row[1]) if row[1] else proj_id
            return True, proj_id, proj_name
    except sqlite3.Error:
        pass
    finally:
        if conn is not None:
            conn.close()
    return True, None, None


def _browse_default_path(config: WebConfig) -> Path:
    for repo in config.repositories:
        try:
            parent = Path(repo.root).expanduser().resolve().parent
            if parent.is_dir():
                return parent
        except OSError:
            continue
    return Path.home()


def _browse_roots(config: WebConfig) -> list[FilesystemRootV2]:
    roots: list[FilesystemRootV2] = []
    seen: set[str] = set()

    def _add(label: str, path_obj: Path) -> None:
        try:
            if not path_obj.is_dir():
                return
            key = str(path_obj)
        except OSError:
            return
        if key not in seen:
            seen.add(key)
            roots.append(FilesystemRootV2(label=label, path=key))

    home = Path.home()
    _add("Home", home)
    for repo in config.repositories:
        try:
            parent = Path(repo.root).expanduser().resolve().parent
        except OSError:
            continue
        _add(parent.name or str(parent), parent)
    if os.name == "nt":
        for drive in ("C:\\", "D:\\"):
            _add(drive, Path(drive))
    else:
        _add("/", Path("/"))
    return roots


def build_filesystem_browse(
    config_path: Path,
    raw_path: str | None = None,
    *,
    allow_writes: bool,
) -> FilesystemBrowseResponseV2:
    """List subdirectories and detected Anvil state under raw_path for Web Open Workspace."""
    if not allow_writes:
        raise ApiV2Error(
            "writes_disabled",
            "Directory browsing requires a writable controller session (--allow-writes).",
            status_code=403,
        )
    runtime_cfg = load_runtime_config(config_path)
    open_ids = {repo.id for repo in runtime_cfg.repositories}

    if raw_path is None or not raw_path.strip():
        target = _browse_default_path(runtime_cfg)
    else:
        if "\0" in raw_path:
            raise ApiV2Error("invalid_path", "Directory path contains null bytes.", status_code=400)
        expanded = Path(raw_path.strip()).expanduser()
        if not expanded.is_absolute():
            raise ApiV2Error(
                "invalid_path",
                "Directory path must be absolute.",
                status_code=400,
            )
        target = expanded
    try:
        target = target.resolve()
    except OSError as exc:
        raise ApiV2Error(
            "path_not_found", f"Unable to resolve path: {exc}", status_code=404
        ) from exc
    if not target.exists():
        raise ApiV2Error("path_not_found", f"Directory does not exist: {target}", status_code=404)
    if not target.is_dir():
        raise ApiV2Error("not_a_directory", f"Path is not a directory: {target}", status_code=400)

    current_has_anvil, current_pid, current_pname = _fast_probe_workspace_state(target)
    current_id = hashlib.sha256(str(target).encode()).hexdigest()[:24]

    raw_entries: list[FilesystemEntryV2] = []
    truncated = False
    try:
        with os.scandir(target) as it:
            subdirs: list[os.DirEntry[str]] = []
            for entry in it:
                name = entry.name
                if name in _BROWSE_SKIP_NAMES:
                    continue
                if name.startswith(".") and name != ".anvil":
                    continue
                try:
                    if entry.is_dir(follow_symlinks=True):
                        subdirs.append(entry)
                except OSError:
                    continue
    except PermissionError as exc:
        raise ApiV2Error(
            "permission_denied",
            f"Permission denied listing directory: {target}",
            status_code=403,
        ) from exc
    except OSError as exc:
        raise ApiV2Error(
            "browse_failed", f"Unable to list directory: {exc}", status_code=500
        ) from exc

    subdirs.sort(key=lambda e: e.name.lower())
    for entry in subdirs:
        if len(raw_entries) >= _BROWSE_MAX_ENTRIES:
            truncated = True
            break
        entry_path = Path(entry.path)
        try:
            resolved_entry = entry_path.resolve()
        except OSError:
            resolved_entry = entry_path
        has_anvil, proj_id, proj_name = _fast_probe_workspace_state(resolved_entry)
        is_git = False
        try:
            git_marker = resolved_entry / ".git"
            is_git = git_marker.exists()
        except OSError:
            is_git = False
        entry_repo_id = hashlib.sha256(str(resolved_entry).encode()).hexdigest()[:24]
        raw_entries.append(
            FilesystemEntryV2(
                name=entry.name,
                path=str(resolved_entry),
                has_anvil_state=has_anvil,
                is_git_repo=is_git,
                project_id=proj_id,
                project_name=proj_name,
                already_open=entry_repo_id in open_ids,
            )
        )

    raw_entries.sort(key=lambda item: (not item.has_anvil_state, item.name.lower()))
    parent = str(target.parent) if target.parent != target else None
    return FilesystemBrowseResponseV2(
        current_path=str(target),
        parent_path=parent,
        roots=_browse_roots(runtime_cfg),
        entries=raw_entries,
        entries_truncated=truncated,
        current_has_anvil_state=current_has_anvil,
        current_project_id=current_pid,
        current_project_name=current_pname,
        current_already_open=current_id in open_ids,
    )

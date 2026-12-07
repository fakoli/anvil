"""Read-only API v2 projection builders over canonical Anvil readers."""

from __future__ import annotations

import os
import re
import signal
import sqlite3
import stat as stat_mod
import subprocess
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from anvil.attempt_view import (
    read_attempt_view,
    read_evidence_preflight,
)
from anvil.bundles.execution import build_bundle_execution_plan
from anvil.cli._helpers import PrdSourceIngestError, _resolve_state_dir, prd_source_path
from anvil.clock import SystemClock
from anvil.planning.decisions import find_unresolved_decisions
from anvil.planning.template import parse_prd
from anvil.prd_content import PrdContentRefusal, read_prd_content
from anvil.project_snapshot import (
    ProjectSnapshotError,
    _local_entity_id,
    captured_snapshot_transaction,
)
from anvil.redaction import redact_secrets
from anvil.state.models import (
    PRD,
    TERMINAL_TASK_STATUSES,
    Claim,
    ClaimStatus,
    Evidence,
    Task,
    TaskStatus,
)
from anvil.state.sqlite import SqliteBackend, query_only_transaction
from anvil.task_actions import available_task_actions
from anvil.web import (
    BundleListRequest,
    Repository,
    WebConfig,
    WebError,
    _native_writer,
    _validate_snapshot,
    machine_identity,
    read_snapshot,
)
from anvil.web_actions import ACTION_LABELS

from .models import (
    ApiV2Error,
    BundlesResponseV2,
    CatalogResponseV2,
    CatalogWorkflowV2,
    GitDiffFileStatV2,
    GitDiffSummaryV2,
    InboxDecisionItemV2,
    InboxRepoErrorV2,
    InboxResponseV2,
    InboxSummaryV2,
    InboxTaskItemV2,
    MachineIdentityV2,
    PrdDecisionItemV2,
    PrdDocumentResponseV2,
    RepositorySnapshotResponseV2,
    RepositorySummaryV2,
    TaskEditabilityV2,
    TaskInspectionResponseV2,
)

MAX_GIT_DIFF_PATCH_BYTES = 65_536
MAX_GIT_DIFF_FILES = 50
MAX_PRD_FALLBACK_BYTES = 2_097_152
_SAFE_IDENTIFIER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_SAFE_GIT_REF_RE = re.compile(r"^[0-9A-Za-z._/@^{}~-]{1,256}$")
_PATH_PREFIX_RE = re.compile(r"(?:[A-Za-z]:\\|/)[^\s\"'`<>|]+")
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
        state_dir = _resolve_state_dir(repo_root)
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
) -> RepositorySummaryV2:
    native = _native_writer(repository)
    return RepositorySummaryV2(
        id=repository.id,
        label=repository.label,
        project_id=repository.project_id,
        expected_schema_version=repository.expected_schema_version,
        writable=bool(allow_writes and native),
        native_writer=native,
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
) -> PrdDocumentResponseV2:
    prd_id = prd.id
    markdown: str | None = None
    content_available = False
    source_digest: str | None = None
    content_digest: str | None = None
    source_size_bytes: int | None = None
    revision = int(getattr(prd, "revision", 1) or 1)
    try:
        content_resp = read_prd_content(state_dir, prd_id)
        markdown = content_resp.content
        content_available = True
        source_digest = content_resp.source_digest
        content_digest = content_resp.content_digest
        source_size_bytes = content_resp.source_size_bytes
        revision = content_resp.prd_revision
    except PrdContentRefusal as exc:
        code = exc.error.code.value
        if code == "content_unavailable":
            markdown = _read_prd_markdown_fallback(state_dir, prd_id)
            content_available = markdown is not None
        elif raise_on_content_error:
            raise ApiV2Error(
                code,
                "PRD content is unavailable for reading.",
                status_code=502,
            ) from exc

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
) -> CatalogResponseV2:
    machine = MachineIdentityV2.model_validate(machine_identity())
    return CatalogResponseV2(
        machine=machine,
        repositories=[
            _repository_summary(repo, allow_writes=allow_writes) for repo in config.repositories
        ],
        workflow=CatalogWorkflowV2(
            enabled=allow_writes,
            actor=actor if allow_writes else None,
            reason=None if allow_writes else "Read-only session.",
        ),
        csrf_token=csrf_token if allow_writes else None,
    )


def build_inbox(
    config: WebConfig,
    *,
    actor: str = "",
) -> InboxResponseV2:
    tasks: list[InboxTaskItemV2] = []
    decisions: list[InboxDecisionItemV2] = []
    repo_errors: list[InboxRepoErrorV2] = []
    repos_ok = 0

    for repo in config.repositories:
        try:
            with _open_read_backend(repo) as (backend, _, __, state_dir):
                for task in backend.list_tasks(status=TaskStatus.needs_review):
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
                prd_inputs = [
                    (prd, backend.list_tasks(prd_id=prd.id))
                    for prd in backend.list_prds()
                ]
            for prd, prd_tasks in prd_inputs:
                doc = _collect_prd_projection(
                    prd,
                    prd_tasks,
                    state_dir,
                    repository_id=repo.id,
                    raise_on_content_error=False,
                )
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
            repos_ok += 1
        except (ApiV2Error, WebError, ValidationError, OSError, sqlite3.Error, ValueError) as exc:
            code = getattr(exc, "code", "repository_unavailable")
            repo_errors.append(
                InboxRepoErrorV2(
                    repository_id=repo.id,
                    repository_label=repo.label,
                    code=str(code)[:128],
                    message=_sanitize_error_message(
                        str(exc),
                        fallback="Repository inspection failed.",
                        forbidden_paths=(repo.root,),
                    ),
                )
            )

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


def build_repository_snapshot(
    repository: Repository,
    *,
    allow_writes: bool = False,
    actor: str | None = None,
    shared_reader: Callable[[Repository, str, dict[str, Any] | None], dict[str, Any]] | None = None,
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
    try:
        with _open_read_backend(repository, snapshot=True) as (backend, _, __, ___):
            for task in backend.list_tasks():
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
        repository=_repository_summary(repository, allow_writes=allow_writes),
        snapshot=snapshot,
        task_revisions=task_revisions,
        task_editability=task_editability,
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

    with _open_read_backend(repository) as (backend, _, __, state_dir):
        task = backend.get_task(stored_id)
        if task is None or task.prd_id != prd_id:
            raise ApiV2Error(
                "task_not_found",
                "Task does not exist in this campaign.",
                status_code=404,
            )
        claims, _bundle_owned = backend.task_action_context(task.id)
        latest_evidence = backend.get_latest_evidence(task.id)
        editable, edit_reason = _task_editability(backend, task)
        actions = (
            _formatted_task_actions(backend, task, effective_actor)
            if (allow_writes and native)
            else []
        )
        active_claims = [c for c in claims if c.status == ClaimStatus.active]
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

    try:
        attempt_view = read_attempt_view(state_dir, local_id, prd_id=prd_id)
        preflight = read_evidence_preflight(state_dir, local_id, prd_id=prd_id)
    except ProjectSnapshotError as exc:
        code = (
            getattr(exc.error.code, "value", str(exc.error.code))
            if hasattr(exc, "error")
            else "attempt_view_refused"
        )
        raise ApiV2Error(
            code,
            "Unable to assemble task attempt view.",
            status_code=502,
        ) from exc

    forbidden = (repository.root, str(state_dir))
    evidence_payload = (
        _redact_nested(latest_evidence.model_dump(mode="json"), forbidden_paths=forbidden)
        if latest_evidence is not None
        else None
    )
    safe_attempt = _redact_nested(attempt_view, forbidden_paths=forbidden)
    safe_preflight = _redact_nested(preflight, forbidden_paths=forbidden)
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

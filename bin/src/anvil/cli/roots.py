# ruff: noqa: E501
"""CLI-only owner-root enrollment and coordinated claim surface."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import subprocess
from pathlib import Path
from typing import Any

import typer

from anvil.cli._helpers import (
    _lease_manager_kwargs,
    _load_config_optional,
    _open_backend,
    _require_state_dir,
    _resolve_project_dir,
    _resolve_state_dir,
    resolve_actor,
)
from anvil.cli._json import JSON_OPTION, emit_success, fail
from anvil.roots.registry import (
    RootSetError,
    RootSetRegistry,
    _entry_aliases,
    _entry_has_live_identity,
    _require_id,
    _validate_commands,
    authorize_root_set_claim,
    live_repository_identity,
    request_digest,
)

roots_app = typer.Typer(help="Enroll owner repositories and coordinate immutable root-set claims.")
_COMMAND = "roots"


def _root_fail(command: str, error: RootSetError, json_output: bool) -> None:
    if json_output:
        fail(command, str(error), code=error.code)
    typer.echo(f"Error: {error}", err=True)
    raise typer.Exit(code=1)


def _load_request(request_file: Path) -> dict[str, Any]:
    try:
        descriptor = os.open(
            request_file,
            os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0),
        )
    except OSError as exc:
        raise RootSetError("root_set_request_collision", "root-set request file is unavailable.") from exc
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_size > 65_536:
            raise RootSetError("root_set_request_collision", "root-set request must be a bounded regular file.")
        raw = bytearray()
        while len(raw) <= 65_536:
            chunk = os.read(descriptor, min(65_537 - len(raw), 65_536))
            if not chunk:
                break
            raw.extend(chunk)
    finally:
        os.close(descriptor)
    if len(raw) > 65_536:
        raise RootSetError("root_set_request_collision", "root-set request exceeds 65536 bytes.")
    try:
        value = json.loads(bytes(raw).decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RootSetError("root_set_request_collision", "root-set request must be valid UTF-8 JSON.") from exc
    if not isinstance(value, dict) or set(value) != {"schema", "request_id", "primary_root_id", "roots"} or value.get("schema") != "anvil.root-set-request/v1":
        raise RootSetError("root_set_request_collision", "root-set request has an unsupported schema.")
    try:
        _require_id(value["request_id"], "request id")
        _require_id(value["primary_root_id"], "primary root id")
    except RootSetError as exc:
        raise RootSetError("root_set_request_collision", "root-set request identity is invalid.") from exc
    roots = value["roots"]
    if not isinstance(roots, list) or not 1 <= len(roots) <= 16:
        raise RootSetError("root_set_request_collision", "root-set request must contain 1 through 16 roots.")
    result: list[dict[str, Any]] = []
    ids: set[str] = set()
    repos: set[str] = set()
    for item in roots:
        if not isinstance(item, dict) or set(item) != {"root_id", "repository_id", "path", "expected_files", "verification_commands"}:
            raise RootSetError("root_set_request_collision", "root-set root declaration is invalid.")
        root_id, repository_id = item.get("root_id"), item.get("repository_id")
        try:
            _require_id(root_id, "root id")
            _require_id(repository_id, "repository id")
        except RootSetError as exc:
            raise RootSetError("root_set_request_collision", "root-set root identities must be unique and bounded.") from exc
        if root_id in ids or repository_id in repos:
            raise RootSetError("root_set_request_collision", "root-set root identities must be unique and bounded.")
        if not isinstance(item["path"], str) or not Path(item["path"]).is_absolute() or any(ord(ch) < 32 for ch in item["path"]):
            raise RootSetError("root_set_request_collision", "root-set root path is invalid.")
        files = item["expected_files"]
        if not isinstance(files, list) or len(files) > 256 or any(not isinstance(path, str) or not path or path.startswith("/") or ".." in Path(path).parts or any(ord(ch) < 32 for ch in path) for path in files):
            raise RootSetError("root_set_request_collision", "root-set expected files are invalid.")
        result.append({"root_id": root_id, "repository_id": repository_id, "path": item["path"], "expected_files": files, "verification_commands": _validate_commands(item["verification_commands"])})
        ids.add(root_id)
        repos.add(repository_id)
    if value["primary_root_id"] not in ids:
        raise RootSetError("root_set_request_collision", "primary root must be a declared root.")
    return {"schema": value["schema"], "request_id": value["request_id"], "primary_root_id": value["primary_root_id"], "roots": result}


def _request_authority(request: dict[str, Any], backend, registry: dict[str, Any], project_root: Path) -> list[dict[str, Any]]:
    task = backend.get_task(request["task_id"])
    if task is None:
        raise RootSetError("root_set_authority_lost", "canonical task is unavailable.")
    result = []
    for root in request["roots"]:
        enrollment = registry["repositories"].get(root["repository_id"])
        if not isinstance(enrollment, dict):
            raise RootSetError("root_set_not_enrolled", "every root must be enrolled before it can be claimed.")
        policy = list(task.verification.commands) if root["root_id"] == request["primary_root_id"] else enrollment["verification_commands"]
        if root["verification_commands"] != policy:
            raise RootSetError("root_set_authority_lost", "request verification commands do not match owner policy.")
        result.append(root)
    primary = next(root for root in result if root["root_id"] == request["primary_root_id"])
    if Path(primary["path"]).resolve() != project_root.resolve():
        raise RootSetError("root_set_identity_mismatch", "primary root must be the canonical State checkout.")
    return result


def _prepared_fact_matches(fact: dict[str, Any], registry: dict[str, Any]) -> bool:
    """Verify one retained worktree against its enrolled Git identity."""
    enrollment = registry["repositories"].get(fact.get("repository_id"))
    if not isinstance(enrollment, dict):
        return False
    try:
        live = live_repository_identity(
            fact["claim_worktree"], declared_origin=enrollment["origin"]
        )
        if not any(
            live["common_dir"] == alias.get("common_dir")
            and fact["canonical_root"] == alias.get("path")
            for alias in enrollment.get("aliases", [])
            if isinstance(alias, dict)
        ):
            return False
        branch = subprocess.run(
            ["git", "-C", fact["claim_worktree"], "branch", "--show-current"],
            check=False, capture_output=True, text=True, timeout=5,
        )
        head = subprocess.run(
            ["git", "-C", fact["claim_worktree"], "rev-parse", "HEAD"],
            check=False, capture_output=True, text=True, timeout=5,
        )
        return (
            branch.returncode == 0
            and head.returncode == 0
            and branch.stdout.strip() == fact["branch"]
            and head.stdout.strip() == fact["baseline_sha"]
        )
    except (OSError, subprocess.TimeoutExpired, RootSetError, KeyError, TypeError):
        return False


def _bound_claim_matches(backend, reservation: dict[str, Any], registry: dict[str, Any], state_dir: Path):
    """Return the sole live claim only when its full journal binding matches."""
    if reservation.get("state_identity") != str(state_dir.resolve()):
        raise RootSetError("root_set_reconciliation_required", "root-set reservation belongs to another State identity.")
    claim_id = reservation.get("claim_id")
    claim = backend.get_claim(claim_id) if isinstance(claim_id, str) else None
    from anvil.clock import SystemClock
    if (
        claim is None or claim.root_set is None
        or claim.root_set.request_id != reservation.get("request_id")
        or claim.root_set.request_digest != reservation.get("digest")
        or claim.root_set.reservation_id != reservation.get("reservation_id")
        or claim.status.value != "active" or claim.lease_expires_at <= SystemClock().now()
    ):
        raise RootSetError("root_set_reconciliation_required", "root-set reservation needs canonical State reconciliation.")
    results = reservation.get("root_results")
    if not isinstance(results, list) or len(results) != len(reservation.get("roots", [])):
        raise RootSetError("root_set_reconciliation_required", "root-set Git targets were not durably recorded.")
    expected_pairs = {(root["root_id"], root["repository_id"]) for root in reservation["roots"]}
    actual_pairs = {(item.get("root_id"), item.get("repository_id")) for item in results if isinstance(item, dict)}
    if expected_pairs != actual_pairs or len(actual_pairs) != len(results):
        raise RootSetError("root_set_reconciliation_required", "root-set Git targets do not match the request.")
    if any(item.get("state") != "prepared" or not _prepared_fact_matches(item, registry) for item in results):
        raise RootSetError("root_set_reconciliation_required", "a root-set Git target is unavailable.")
    journal_facts = [{key: item[key] for key in ("root_id", "repository_id", "baseline_sha", "canonical_root", "claim_worktree", "branch", "verification_commands")} for item in results]
    expected_digest = request_digest({"primary_root_id": reservation.get("primary_root_id"), "roots": journal_facts})
    if (
        [fact.model_dump(mode="json") for fact in claim.root_set.root_facts] != journal_facts
        or claim.root_set.primary_root_id != reservation.get("primary_root_id")
        or claim.root_set.root_set_digest != expected_digest
    ):
        raise RootSetError("root_set_reconciliation_required", "canonical root facts do not match the owner journal.")
    return claim


def _replace_verification_policy(repository_id: str, path: Path, origin: str, commands: list[str] | None) -> dict[str, str]:
    """Replace only an idle owner's policy, under the claim coordinator lock."""
    repository_id = _require_id(repository_id, "repository id")
    policy = _validate_commands(commands or [])
    if not policy:
        raise RootSetError("root_set_identity_mismatch", "replacement verification policy must be nonempty.")
    with RootSetRegistry().locked() as registry:
        known = registry["repositories"].get(repository_id)
        if known is None:
            raise RootSetError("root_set_not_enrolled", "replacement requires an enrolled repository.")
        live = live_repository_identity(str(path), declared_origin=origin)
        if known["origin"] != live["origin"] or not _entry_has_live_identity(known, live):
            raise RootSetError("root_set_identity_mismatch", "replacement requires an existing exact repository alias.")
        if any(
            item["state"] in {"pending", "bound", "release_pending"}
            and repository_id in item["repository_ids"]
            for item in registry["reservations"].values()
        ):
            raise RootSetError("root_set_conflict", "verification policy cannot change while the repository is reserved.")
        checked_states: set[Path] = set()
        try:
            for alias in _entry_aliases(known):
                current = live_repository_identity(alias["path"], declared_origin=known["origin"])
                if current != alias:
                    raise RootSetError("root_set_identity_mismatch", "an enrolled alias has changed identity.")
                state_dir = _resolve_state_dir(Path(alias["path"]))
                if state_dir in checked_states:
                    continue
                checked_states.add(state_dir)
                try:
                    state_dir.stat()
                except FileNotFoundError:
                    continue
                backend = _open_backend(state_dir)
                try:
                    if backend.list_active_claims():
                        raise RootSetError("root_set_preexisting_claim", "verification policy cannot change with active claims.")
                finally:
                    backend.close()
        except RootSetError:
            raise
        except Exception:
            raise RootSetError("root_set_authority_lost", "enrolled alias State could not be verified.") from None
        known["verification_commands"] = policy
    return {"repository_id": repository_id, **live}


@roots_app.command("enroll")
def enroll(
    repository_id: str = typer.Option(..., "--repository-id", help="Owner repository id to enroll the checkout under."),  # noqa: B008
    path: Path = typer.Option(..., "--path", help="Absolute path of the live Git checkout to enroll."),  # noqa: B008
    origin: str = typer.Option(..., "--origin", help="Declared origin: a credential-free https or ssh URL matching the checkout's origin remote, or local:ID for a checkout without one."),  # noqa: B008
    verification_command: list[str] | None = typer.Option(None, "--verification-command", help="Verification command in this repository's policy (repeatable; at most 16)."),  # noqa: B008
    replace_verification_policy: bool = typer.Option(False, "--replace-verification-policy", help="Replace an existing exact owner's complete nonempty verification policy only while idle."),  # noqa: B008
    json_output: bool = JSON_OPTION,
) -> None:
    """Enroll one exact live Git checkout under an owner repository identity."""
    try:
        if replace_verification_policy:
            data = _replace_verification_policy(repository_id, path, origin, verification_command)
            if json_output:
                emit_success("roots enroll", {"enrollment": data})
            else:
                typer.echo(f"Replaced verification policy for repository '{data['repository_id']}'.")
            return
        # Do not activate owner-global exclusivity around a checkout that is
        # already carrying a legacy State lease.  The backend is the supported
        # reader; no State files are inspected directly.
        candidate_state = _resolve_state_dir(path)
        if candidate_state.exists():
            backend = _open_backend(candidate_state)
            try:
                if backend.list_active_claims():
                    raise RootSetError(
                        "root_set_preexisting_claim",
                        "cannot enroll a checkout with active legacy claims.",
                    )
            finally:
                backend.close()
        data = RootSetRegistry().enroll(repository_id=repository_id, path=str(path), origin=origin, verification_commands=verification_command)
    except RootSetError as exc:
        _root_fail("roots enroll", exc, json_output)
    if json_output:
        emit_success("roots enroll", {"enrollment": data})
    else:
        typer.echo(f"Enrolled repository '{data['repository_id']}'.")


@roots_app.command("claim")
def claim(
    task_id: str,
    request_file: Path = typer.Option(..., "--request-file", help="Root-set request JSON file (schema anvil.root-set-request/v1)."),  # noqa: B008
    actor: str | None = typer.Option(None, "--actor", help="Claim actor. Precedence: --actor > ANVIL_ACTOR > ANVIL_GATE_ACTOR > derived local identity."),  # noqa: B008
    lease_minutes: float | None = typer.Option(None, "--lease", help="Lease duration in minutes for this claim; overrides default_lease_minutes from config."),  # noqa: B008
    json_output: bool = JSON_OPTION,
    cwd: Path | None = typer.Option(None, "--cwd", help="Project directory. Defaults to ANVIL_ROOT when set, else the current working directory.", hidden=True),  # noqa: B008
) -> None:
    """Acquire one canonical task claim after reserving every enrolled root."""
    command = "roots claim"
    resolved_actor = resolve_actor(actor)
    state_dir = _resolve_state_dir(cwd)
    _require_state_dir(state_dir, command=command, json_output=json_output)
    project_root = _resolve_project_dir(cwd)
    try:
        request, _request_id, digest = _original_request_identity(task_id=task_id, request_file=request_file, actor=resolved_actor, state_dir=state_dir)
        request["task_id"] = task_id
        registry_owner = RootSetRegistry()
        backend = _open_backend(state_dir, project_root=project_root)
        try:
            with registry_owner.locked() as registry:
                roots = _request_authority(request, backend, registry, project_root)
                reservation = registry_owner.reserve(registry, request_id=request["request_id"], digest=digest, actor=resolved_actor, state_identity=str(state_dir.resolve()), roots=roots)
                reservation["primary_root_id"] = request["primary_root_id"]
                registry_owner.checkpoint(registry)
                if reservation["state"] == "bound":
                    claim_model = _bound_claim_matches(backend, reservation, registry, state_dir)
                    response = _claim_response(reservation, claim_model)
                else:
                    response = _provision_and_claim(backend, state_dir, project_root, task_id, resolved_actor, lease_minutes, request, roots, registry_owner, registry, reservation, digest)
        finally:
            backend.close()
    except RootSetError as exc:
        _root_fail(command, exc, json_output)
    if json_output:
        emit_success(command, response)
    else:
        typer.echo(f"Root-set claim '{response['claim_id']}' is {response['status']}.")


def _provision_and_claim(backend, state_dir: Path, project_root: Path, task_id: str, actor: str, lease_minutes: float | None, request: dict[str, Any], roots: list[dict[str, Any]], registry_owner: RootSetRegistry, registry: dict[str, Any], reservation: dict[str, Any], digest: str) -> dict[str, Any]:
    from anvil.claims.manager import ClaimError, ClaimManager
    from anvil.clock import SystemClock
    from anvil.git_ops import (
        ClaimGitMutationTracker,
        apply_claim_plan,
        claim_git_metadata,
        resolve_claim_plan,
    )
    from anvil.state.models import RootSetClaimBinding, RootSetRootFact

    task = backend.get_task(task_id)
    if task is None:
        raise RootSetError("root_set_authority_lost", "canonical task is unavailable.")
    plans = []
    trackers = []
    try:
        for root in roots:
            root_path = Path(root["path"])
            plan = resolve_claim_plan(
                task_id,
                task.title,
                cwd=root_path,
                worktree=True,
                target_path=root_path.parent / f"wt-{task_id.lower()}-{root['root_id']}",
            )
            metadata = claim_git_metadata(plan)
            if metadata is None:
                raise RootSetError("root_set_provision_failed", "every root requires an isolated Git target.")
            plans.append((root, plan, metadata))
        reservation["root_results"] = [
            {
                "root_id": root["root_id"],
                "repository_id": root["repository_id"],
                "baseline_sha": metadata.claim_start_sha,
                "canonical_root": metadata.canonical_root,
                "claim_worktree": metadata.worktree_path,
                "branch": metadata.branch,
                "verification_commands": root["verification_commands"],
                "state": "intended",
            }
            for root, _plan, metadata in plans
        ]
        registry_owner.checkpoint(registry)
        for index, (_root, plan, _metadata) in enumerate(plans):
            tracker = ClaimGitMutationTracker(plan)
            apply_claim_plan(plan, cwd=Path(plan.caller_path), tracker=tracker)
            trackers.append(tracker)
            reservation["root_results"][index]["state"] = "prepared"
            registry_owner.checkpoint(registry)
        primary, _primary_plan, primary_metadata = next(item for item in plans if item[0]["root_id"] == request["primary_root_id"])
        root_facts = tuple(
            RootSetRootFact(
                **{
                    key: item[key]
                    for key in (
                        "root_id", "repository_id", "baseline_sha", "canonical_root",
                        "claim_worktree", "branch", "verification_commands",
                    )
                }
            )
            for item in reservation["root_results"]
        )
        binding = RootSetClaimBinding(
            request_id=request["request_id"],
            primary_root_id=request["primary_root_id"],
            request_digest=digest,
            root_set_digest=request_digest(
                {"primary_root_id": request["primary_root_id"], "roots": [
                    fact.model_dump(mode="json") for fact in root_facts
                ]}
            ),
            reservation_id=reservation["reservation_id"],
            root_facts=root_facts,
        )
        cfg = _load_config_optional(state_dir)
        manager = ClaimManager(
            backend, SystemClock(), actor=actor,
            project_root=(Path(primary_metadata.target_path)
                          if task.verification.profile is not None else project_root),
            **_lease_manager_kwargs(cfg, lease_override=lease_minutes),
        )

        def mark_state_append_attempted() -> None:
            # ClaimManager invokes this only after every typed eligibility
            # gate and immediately before materializing the log event.  A
            # known pre-log refusal therefore remains safely cancellable;
            # every uncertain log/SQLite outcome retains the global overhold.
            reservation["state_append_attempted"] = True
            registry_owner.checkpoint(registry)

        result = manager.claim(
            task_id,
            expected_files=primary["expected_files"],
            branch=primary_metadata.branch,
            worktree_path=primary_metadata.worktree_path,
            git_metadata=primary_metadata,
            root_set=binding,
            root_set_authorization=authorize_root_set_claim(binding, reservation),
            pre_log_check=mark_state_append_attempted,
        )
    except RootSetError:
        raise
    except Exception as exc:
        # Do not delete a prepared target after an uncertain canonical append.
        # The durable pending reservation blocks reuse until owner reconciliation
        # proves which side won; dirty targets are never removed automatically.
        if isinstance(exc, ClaimError):
            raise RootSetError("root_set_provision_failed", str(exc)) from exc
        raise RootSetError("root_set_provision_failed", "root-set targets could not be prepared safely.") from exc
    registry_owner.bind(registry, reservation, result.claim.id)
    registry_owner.checkpoint(registry)
    return _claim_response(reservation, result.claim)


def _claim_response(reservation: dict[str, Any], claim_model) -> dict[str, Any]:
    return {"schema": "anvil.root-set-claim/v1", "status": "ready", "request_id": reservation["request_id"], "request_digest": reservation["digest"], "reservation_id": reservation["reservation_id"], "claim_id": claim_model.id, "lease_expires_at": claim_model.lease_expires_at.isoformat(), "roots": reservation.get("root_results", [])}


def _load_reservation(request_id: str, actor: str, digest: str) -> dict[str, Any]:
    with RootSetRegistry().locked() as registry:
        reservation = registry["reservations"].get(request_id)
        if reservation is None or reservation.get("actor") != actor or reservation.get("digest") != digest:
            raise RootSetError("root_set_reconciliation_required", "root-set request identity is unavailable.")
        return dict(reservation)


def _original_request_identity(*, task_id: str, request_file: Path, actor: str, state_dir: Path) -> tuple[dict[str, Any], str, str]:
    """Derive a lost-response lookup identity without exposing digest rules."""
    request = _load_request(request_file)
    digest = request_digest({"task_id": task_id, "actor": actor, "state_identity": str(state_dir.resolve()), "request": {key: request[key] for key in ("schema", "request_id", "primary_root_id", "roots")}})
    return request, request["request_id"], digest


def _load_evidence_manifest(manifest_file: Path) -> dict[str, Any]:
    """Read one bounded, literal root evidence manifest without path disclosure."""
    try:
        descriptor = os.open(
            manifest_file,
            os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0),
        )
    except OSError as exc:
        raise RootSetError("root_set_evidence_invalid", "root-set evidence manifest is unavailable.") from exc
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_size > 262_144:
            raise RootSetError("root_set_evidence_invalid", "root-set evidence manifest must be a bounded regular file.")
        raw = bytearray()
        while len(raw) <= 262_144:
            chunk = os.read(descriptor, min(262_145 - len(raw), 65_536))
            if not chunk:
                break
            raw.extend(chunk)
    finally:
        os.close(descriptor)
    if len(raw) > 262_144:
        raise RootSetError("root_set_evidence_invalid", "root-set evidence manifest exceeds its bound.")
    try:
        value = json.loads(bytes(raw).decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RootSetError("root_set_evidence_invalid", "root-set evidence manifest must be valid UTF-8 JSON.") from exc
    if not isinstance(value, dict) or set(value) != {"schema", "submission_id", "serving_manifest_digest", "roots"} or value.get("schema") != "anvil.root-set-evidence/v1":
        raise RootSetError("root_set_evidence_invalid", "root-set evidence manifest has an unsupported schema.")
    try:
        _require_id(value.get("submission_id"), "submission id")
    except RootSetError as exc:
        raise RootSetError("root_set_evidence_invalid", "root-set evidence identity is invalid.") from exc
    serving_digest = value.get("serving_manifest_digest")
    if not isinstance(serving_digest, str) or not re.fullmatch(r"[0-9a-f]{64}", serving_digest):
        raise RootSetError("root_set_evidence_invalid", "root-set evidence digest is invalid.")
    roots = value.get("roots")
    if not isinstance(roots, list) or not 1 <= len(roots) <= 16:
        raise RootSetError("root_set_evidence_invalid", "root-set evidence roots are invalid.")
    result = []
    seen: set[str] = set()
    for item in roots:
        if not isinstance(item, dict) or set(item) != {"root_id", "baseline_sha", "artifact_digest", "verification_digest", "commands", "files"}:
            raise RootSetError("root_set_evidence_invalid", "root-set evidence root is invalid.")
        try:
            root_id = _require_id(item.get("root_id"), "root id")
        except RootSetError as exc:
            raise RootSetError("root_set_evidence_invalid", "root-set evidence root is invalid.") from exc
        if root_id in seen:
            raise RootSetError("root_set_evidence_invalid", "root-set evidence roots must be unique.")
        seen.add(root_id)
        baseline = item.get("baseline_sha")
        if not isinstance(baseline, str) or not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", baseline):
            raise RootSetError("root_set_evidence_invalid", "root-set evidence digest is invalid.")
        for key in ("artifact_digest", "verification_digest"):
            value_digest = item.get(key)
            if not isinstance(value_digest, str) or not re.fullmatch(r"[0-9a-f]{64}", value_digest):
                raise RootSetError("root_set_evidence_invalid", "root-set evidence digest is invalid.")
        try:
            commands = _validate_commands(item.get("commands"))
        except RootSetError as exc:
            raise RootSetError("root_set_evidence_invalid", "root-set evidence commands are invalid.") from exc
        files = item.get("files")
        if (not isinstance(files, list) or len(files) > 256
                or any(not isinstance(path, str) or not path or len(path) > 512
                       or path.startswith("/") or ".." in Path(path).parts
                       or any(ord(char) < 32 or ord(char) == 127 for char in path)
                       for path in files)):
            raise RootSetError("root_set_evidence_invalid", "root-set evidence files are invalid.")
        result.append({"root_id": root_id, "baseline_sha": baseline,
                       "artifact_digest": item["artifact_digest"],
                       "verification_digest": item["verification_digest"],
                       "commands": commands, "files": files})
    return {"schema": value["schema"], "submission_id": value["submission_id"],
            "serving_manifest_digest": serving_digest, "roots": result}


def _root_evidence_payload(binding: object, claim_id: str, manifest: dict[str, Any]) -> dict[str, Any]:
    """Validate each immutable per-root submission fact and derive owner digest."""
    facts = getattr(binding, "root_facts", ())
    expected = {fact.root_id: fact for fact in facts}
    actual = {item["root_id"]: item for item in manifest["roots"]}
    if set(actual) != set(expected):
        raise RootSetError("root_set_evidence_invalid", "root-set evidence roots do not match the canonical claim.")
    for root_id, item in actual.items():
        fact = expected[root_id]
        if (
            item["baseline_sha"] != fact.baseline_sha
            or item["commands"] != list(fact.verification_commands)
        ):
            raise RootSetError("root_set_evidence_invalid", "root-set evidence does not match frozen root facts.")
        if not item["files"] and item["artifact_digest"] != hashlib.sha256(b"").hexdigest():
            raise RootSetError("root_set_evidence_invalid", "unchanged root evidence must retain the empty patch digest.")
    owner_digest = binding.evidence_owner_manifest_digest(
        claim_id=claim_id,
        submission_id=manifest["submission_id"],
        serving_manifest_digest=manifest["serving_manifest_digest"],
        roots=manifest["roots"],
    )
    return {"schema": "anvil.root-set-evidence/v1", "submission_id": manifest["submission_id"],
            "serving_manifest_digest": manifest["serving_manifest_digest"],
            "owner_manifest_digest": owner_digest, "roots": manifest["roots"]}


def _matching_root_claim(backend, task_id: str, actor: str, request_id: str, request_digest_value: str):
    candidates = [
        claim for claim in backend.list_claims()
        if claim.task_id == task_id and claim.claimed_by == actor and claim.root_set is not None
        and claim.root_set.request_id == request_id
        and claim.root_set.request_digest == request_digest_value
    ]
    if len(candidates) != 1:
        raise RootSetError("root_set_reconciliation_required", "canonical State cannot identify the root-set claim.")
    return candidates[0]


@roots_app.command("request-digest")
def request_digest_command(
    task_id: str,
    request_file: Path = typer.Option(..., "--request-file", help="The original root-set request JSON file used for the claim."),  # noqa: B008
    actor: str = typer.Option(..., "--actor", help="Actor that made the root-set claim request."),  # noqa: B008
    json_output: bool = JSON_OPTION,
    cwd: Path | None = typer.Option(None, "--cwd", help="Project directory. Defaults to ANVIL_ROOT when set, else the current working directory.", hidden=True),  # noqa: B008
) -> None:
    """Derive the immutable lookup digest for an original root-set request."""
    command = "roots request-digest"
    state_dir = _resolve_state_dir(cwd)
    _require_state_dir(state_dir, command=command, json_output=json_output)
    try:
        _request, request_id, digest = _original_request_identity(task_id=task_id, request_file=request_file, actor=resolve_actor(actor), state_dir=state_dir)
    except RootSetError as exc:
        _root_fail(command, exc, json_output)
    data = {"schema": "anvil.root-set-request-digest/v1", "request_id": request_id, "request_digest": digest}
    if json_output:
        emit_success(command, data)
    else:
        typer.echo(f"Root-set request '{request_id}' digest derived.")


def _root_evidence_status(backend, *, task_id: str, claim, evidence: dict[str, Any]) -> dict[str, Any] | None:
    latest = backend.latest_event_payload(task_id, "evidence.submitted")
    if latest is None:
        return None
    payload, submitted_at = latest
    persisted = payload.get("root_set_evidence")
    if (payload.get("claim_id") != claim.id or not isinstance(persisted, dict)
            or persisted.get("owner_manifest_digest") != evidence["owner_manifest_digest"]):
        return None
    return {"schema": "anvil.root-set-evidence-status/v1", "status": "submitted",
            "claim_id": claim.id, "evidence_id": payload.get("evidence_id"),
            "submitted_at": submitted_at, "submission_id": evidence["submission_id"],
            "owner_manifest_digest": evidence["owner_manifest_digest"]}


@roots_app.command("evidence-status")
def evidence_status(
    task_id: str,
    request_file: Path = typer.Option(..., "--request-file", help="The original root-set request JSON file used for the claim."),  # noqa: B008
    manifest_file: Path = typer.Option(..., "--manifest-file", help="Root-set evidence manifest JSON file (schema anvil.root-set-evidence/v1)."),  # noqa: B008
    actor: str = typer.Option(..., "--actor", help="Actor that made the root-set claim request."),  # noqa: B008
    json_output: bool = JSON_OPTION,
    cwd: Path | None = typer.Option(None, "--cwd", help="Project directory. Defaults to ANVIL_ROOT when set, else the current working directory.", hidden=True),  # noqa: B008
) -> None:
    """Read the exact per-root evidence result after an uncertain response."""
    command = "roots evidence-status"
    state_dir = _resolve_state_dir(cwd)
    _require_state_dir(state_dir, command=command, json_output=json_output)
    resolved_actor = resolve_actor(actor)
    try:
        manifest = _load_evidence_manifest(manifest_file)
        _request, request_id, digest = _original_request_identity(
            task_id=task_id, request_file=request_file, actor=resolved_actor, state_dir=state_dir
        )
        backend = _open_backend(state_dir)
        try:
            claim = _matching_root_claim(backend, task_id, resolved_actor, request_id, digest)
            evidence = _root_evidence_payload(claim.root_set, claim.id, manifest)
            data = _root_evidence_status(backend, task_id=task_id, claim=claim, evidence=evidence)
            if data is None:
                data = {"schema": "anvil.root-set-evidence-status/v1", "status": "not_submitted",
                        "claim_id": claim.id, "submission_id": evidence["submission_id"],
                        "owner_manifest_digest": evidence["owner_manifest_digest"]}
        finally:
            backend.close()
    except RootSetError as exc:
        _root_fail(command, exc, json_output)
    if json_output:
        emit_success(command, data)
    else:
        typer.echo(f"Root-set evidence is {data['status']}.")


@roots_app.command("submit-evidence")
def submit_evidence(
    task_id: str,
    request_file: Path = typer.Option(..., "--request-file", help="The original root-set request JSON file used for the claim."),  # noqa: B008
    manifest_file: Path = typer.Option(..., "--manifest-file", help="Root-set evidence manifest JSON file (schema anvil.root-set-evidence/v1)."),  # noqa: B008
    command_proof_file: list[Path] | None = typer.Option(None, "--command-proof-file", help="Claim-bound command proof artifact to verify and attach to the evidence (repeatable)."),  # noqa: B008
    actor: str = typer.Option(..., "--actor", help="Actor that made the root-set claim request."),  # noqa: B008
    json_output: bool = JSON_OPTION,
    cwd: Path | None = typer.Option(None, "--cwd", help="Project directory. Defaults to ANVIL_ROOT when set, else the current working directory.", hidden=True),  # noqa: B008
) -> None:
    """Submit immutable per-root evidence without flattening root identity."""
    command = "roots submit-evidence"
    state_dir = _resolve_state_dir(cwd)
    _require_state_dir(state_dir, command=command, json_output=json_output)
    resolved_actor = resolve_actor(actor)
    try:
        manifest = _load_evidence_manifest(manifest_file)
        _request, request_id, digest = _original_request_identity(
            task_id=task_id, request_file=request_file, actor=resolved_actor, state_dir=state_dir
        )
        backend = _open_backend(state_dir, project_root=_resolve_project_dir(cwd))
        try:
            claim = _matching_root_claim(backend, task_id, resolved_actor, request_id, digest)
            evidence = _root_evidence_payload(claim.root_set, claim.id, manifest)
            previous = _root_evidence_status(backend, task_id=task_id, claim=claim, evidence=evidence)
            if previous is not None:
                data = previous
            else:
                from anvil.claims.evidence_import import (
                    CommandProofImportOverflow,
                    inspect_command_buffer,
                    require_buffer_unchanged,
                )
                from anvil.clock import SystemClock
                from anvil.roots.registry import root_set_use_authorized
                from anvil.state.models import EventDraft

                commands = [command for item in evidence["roots"] for command in item["commands"]]
                files = [f"{item['root_id']}/{path}" for item in evidence["roots"] for path in item["files"]]
                claim_bound_proofs = ()
                if command_proof_file:
                    from anvil import signing
                    from anvil.claims.command_proof_artifact import (
                        ClaimCommandProofError,
                        load_claim_command_proof,
                        verify_claim_command_proof_batch,
                    )
                    from anvil.cli.proof import _default_trust_path
                    from anvil.state.models import (
                        MAX_CLAIM_COMMAND_PROOF_ARTIFACT_BYTES,
                        MAX_CLAIM_COMMAND_PROOF_BATCH_BYTES,
                        MAX_CLAIM_COMMAND_PROOF_BATCH_ITEMS,
                    )

                    try:
                        if not hasattr(os, "O_NOFOLLOW"):
                            raise ClaimCommandProofError("platform_unsupported", "command proof import requires no-follow file open")
                        if len(command_proof_file) > MAX_CLAIM_COMMAND_PROOF_BATCH_ITEMS:
                            raise ClaimCommandProofError("batch_too_large", "command proof batch exceeds limits")
                        trusted = signing.load_trust_list(_default_trust_path())
                        loaded = []
                        total_bytes = 0
                        for path in command_proof_file:
                            descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
                            with os.fdopen(descriptor, "rb") as stream:
                                info = os.fstat(stream.fileno())
                                total_bytes += info.st_size
                                if (not stat.S_ISREG(info.st_mode)
                                        or info.st_size > MAX_CLAIM_COMMAND_PROOF_ARTIFACT_BYTES
                                        or total_bytes > MAX_CLAIM_COMMAND_PROOF_BATCH_BYTES):
                                    raise ClaimCommandProofError("source_too_large", "command proof source is invalid")
                                loaded.append(load_claim_command_proof(stream, trusted_issuers=trusted))
                        task = backend.get_task(task_id)
                        project = backend.get_project()
                        if task is None or project is None:
                            raise ClaimCommandProofError("context_missing", "command proof context is unavailable")
                        claim_bound_proofs = verify_claim_command_proof_batch(
                            loaded, claim=claim, task=task, project_id=project.id,
                            project_root=_resolve_project_dir(cwd), actor=resolved_actor,
                            declared_commands=commands, now=SystemClock().now(),
                        )
                    except (OSError, ClaimCommandProofError) as exc:
                        raise RootSetError("root_set_command_proof_invalid", "claim-bound command proof is invalid") from exc
                with root_set_use_authorized(claim.root_set, backend=backend):
                    with backend.claim_operation_lock():
                        try:
                            inspection = inspect_command_buffer(state_dir, claim.id)
                            evidence_id = "EVROOT-" + evidence["owner_manifest_digest"][:24]
                            payload = {
                                "task_id": task_id, "claim_id": claim.id,
                                "submitted_by": resolved_actor, "evidence_id": evidence_id,
                                "commands_run": commands, "files_changed": files,
                                "output_excerpt": "Per-root isolated verification retained by owner manifest.",
                                "root_set_evidence": evidence,
                                "proofs": [proof.model_dump(mode="json") for proof in (
                                    *inspection.proofs, *claim_bound_proofs)],
                            }
                            backend.append(EventDraft(
                                timestamp=SystemClock().now(), actor=resolved_actor,
                                action="evidence.submitted", target_kind="task", target_id=task_id,
                                payload_json=payload,
                            ), pre_log_check=lambda: require_buffer_unchanged(
                                state_dir, claim.id, inspection,
                            ))
                        except CommandProofImportOverflow as exc:
                            raise RootSetError(exc.code, str(exc)) from exc
                data = _root_evidence_status(backend, task_id=task_id, claim=claim, evidence=evidence)
                if data is None:
                    raise RootSetError("root_set_evidence_invalid", "root-set evidence submission was not retained.")
        finally:
            backend.close()
    except RootSetError as exc:
        _root_fail(command, exc, json_output)
    if json_output:
        emit_success(command, data)
    else:
        typer.echo(f"Root-set evidence '{data['evidence_id']}' submitted.")


@roots_app.command("status")
def status(
    request_id: str = typer.Option(..., "--request-id", help="The request_id of the original root-set request."),  # noqa: B008
    request_digest_value: str = typer.Option(..., "--request-digest", help="Immutable request digest, as returned by `roots claim` or `roots request-digest`."),  # noqa: B008
    actor: str | None = typer.Option(None, "--actor", help="Actor that made the root-set claim request. Precedence: --actor > ANVIL_ACTOR > ANVIL_GATE_ACTOR > derived local identity."),  # noqa: B008
    json_output: bool = JSON_OPTION,
    cwd: Path | None = typer.Option(None, "--cwd", help="Project directory. Defaults to ANVIL_ROOT when set, else the current working directory.", hidden=True),  # noqa: B008
) -> None:
    """Read one request using its original actor and immutable digest."""
    try:
        reservation = _load_reservation(request_id, resolve_actor(actor), request_digest_value)
        if reservation.get("state_identity") != str(_resolve_state_dir(cwd).resolve()):
            raise RootSetError("root_set_reconciliation_required", "root-set request belongs to another State identity.")
    except RootSetError as exc:
        _root_fail("roots status", exc, json_output)
    data = {
        "request_id": reservation["request_id"],
        "request_digest": reservation["digest"],
        "reservation_id": reservation["reservation_id"],
        "state": reservation["state"],
        "claim_id": reservation["claim_id"],
        "root_results": reservation.get("root_results", []),
    }
    if json_output:
        emit_success("roots status", data)
    else:
        typer.echo(f"Root-set request '{request_id}': {reservation['state']}.")


@roots_app.command("reconcile")
def reconcile(
    request_id: str = typer.Option(..., "--request-id", help="The request_id of the original root-set request."),  # noqa: B008
    request_digest_value: str = typer.Option(..., "--request-digest", help="Immutable request digest, as returned by `roots claim` or `roots request-digest`."),  # noqa: B008
    actor: str | None = typer.Option(None, "--actor", help="Actor that made the root-set claim request. Precedence: --actor > ANVIL_ACTOR > ANVIL_GATE_ACTOR > derived local identity."),  # noqa: B008
    confirm_runner_stopped: bool = typer.Option(False, "--confirm-runner-stopped", help="Confirm the runner has stopped; required to release the owner reservation once its claim is no longer active."),  # noqa: B008
    cancel_if_no_claim: bool = typer.Option(False, "--cancel-if-no-claim", help="Release a pending reservation only when the owner journal proves no State append was attempted; prepared Git targets are retained."),  # noqa: B008
    json_output: bool = JSON_OPTION,
    cwd: Path | None = typer.Option(None, "--cwd", help="Project directory. Defaults to ANVIL_ROOT when set, else the current working directory.", hidden=True),  # noqa: B008
) -> None:
    """Bind a pending request only when canonical State proves the same claim."""
    command = "roots reconcile"
    state_dir = _resolve_state_dir(cwd)
    _require_state_dir(state_dir, command=command, json_output=json_output)
    resolved_actor = resolve_actor(actor)
    try:
        backend = _open_backend(state_dir)
        try:
            with RootSetRegistry().locked() as registry:
                reservation = registry["reservations"].get(request_id)
                if reservation is None or reservation.get("actor") != resolved_actor or reservation.get("digest") != request_digest_value:
                    raise RootSetError("root_set_reconciliation_required", "root-set request identity is unavailable.")
                if reservation.get("state_identity") != str(state_dir.resolve()):
                    raise RootSetError("root_set_reconciliation_required", "root-set reservation belongs to another State identity.")
                candidates = [
                    claim
                    for claim in backend.list_claims()
                    if claim.root_set is not None
                    and claim.root_set.reservation_id == reservation["reservation_id"]
                    and claim.root_set.request_id == request_id
                    and claim.root_set.request_digest == request_digest_value
                    and claim.claimed_by == resolved_actor
                ]
                if cancel_if_no_claim:
                    if (
                        reservation.get("state") != "pending"
                        or reservation.get("state_append_attempted") is not False
                        or candidates
                    ):
                        raise RootSetError("root_set_reconciliation_required", "owner journal cannot prove a pre-State cancellation.")
                    # Prepared targets are intentionally retained; this only
                    # releases an owner reservation whose durable phase proves
                    # no canonical append was attempted.
                    reservation["state"] = "released"
                    RootSetRegistry().checkpoint(registry)
                    data = {"request_id": request_id, "state": "released", "targets_retained": True}
                    return _emit_reconcile(command, data, json_output)
                if (
                    reservation.get("state") in {"pending", "bound", "release_pending"}
                    and len(candidates) == 1
                    and candidates[0].status.value != "active"
                ):
                    # A canonical terminal reduction can succeed while the
                    # owner journal is unavailable.  Reconstruct its
                    # overhold here; never free it without the explicit stop
                    # confirmation below.
                    reservation["state"] = "release_pending"
                    registry_owner = RootSetRegistry()
                    registry_owner.checkpoint(registry)
                    if not confirm_runner_stopped:
                        raise RootSetError("root_set_reconciliation_required", "runner stop confirmation is required before releasing the owner reservation.")
                    reservation["state"] = "released"
                    registry_owner.checkpoint(registry)
                    data = {"request_id": request_id, "state": "released", "claim_id": candidates[0].id}
                    return _emit_reconcile(command, data, json_output)
                if len(candidates) != 1:
                    raise RootSetError("root_set_reconciliation_required", "canonical State does not prove exactly one root-set claim.")
                from anvil.clock import SystemClock

                if (
                    candidates[0].status.value != "active"
                    or candidates[0].lease_expires_at <= SystemClock().now()
                ):
                    raise RootSetError("root_set_reconciliation_required", "canonical root-set claim is terminal or expired.")
                root_results = reservation.get("root_results")
                if not isinstance(root_results, list) or len(root_results) != len(reservation["roots"]):
                    raise RootSetError("root_set_reconciliation_required", "root-set Git targets were not durably recorded.")
                if any(
                    not isinstance(item, dict)
                    or not isinstance(item.get("claim_worktree"), str)
                    or not Path(item["claim_worktree"]).is_dir()
                    or item.get("state") != "prepared"
                    or not _prepared_fact_matches(item, registry)
                    for item in root_results
                ):
                    raise RootSetError("root_set_reconciliation_required", "a root-set Git target is unavailable.")
                expected_pairs = {(root["root_id"], root["repository_id"]) for root in reservation["roots"]}
                result_pairs = {(item.get("root_id"), item.get("repository_id")) for item in root_results}
                if expected_pairs != result_pairs or len(result_pairs) != len(root_results):
                    raise RootSetError("root_set_reconciliation_required", "root-set Git targets do not match the request.")
                primary_matches = [
                    item
                    for item in root_results
                    if isinstance(item, dict)
                    and item.get("claim_worktree") == candidates[0].worktree_path
                ]
                primary = primary_matches[0] if len(primary_matches) == 1 else None
                if (
                    primary is None
                    or not isinstance(primary.get("claim_worktree"), str)
                    or not Path(primary["claim_worktree"]).is_dir()
                    or candidates[0].worktree_path != primary["claim_worktree"]
                ):
                    raise RootSetError("root_set_reconciliation_required", "root-set Git targets do not match canonical State.")
                binding_facts = [fact.model_dump(mode="json") for fact in candidates[0].root_set.root_facts]
                journal_facts = [
                    {key: item[key] for key in (
                        "root_id", "repository_id", "baseline_sha", "canonical_root",
                        "claim_worktree", "branch", "verification_commands",
                    )}
                    for item in root_results
                ]
                expected_digest = request_digest({
                    "primary_root_id": candidates[0].root_set.primary_root_id,
                    "roots": journal_facts,
                })
                if (
                    binding_facts != journal_facts
                    or candidates[0].root_set.primary_root_id != reservation.get("primary_root_id")
                    or candidates[0].root_set.root_set_digest != expected_digest
                ):
                    raise RootSetError("root_set_reconciliation_required", "canonical root facts do not match the owner journal.")
                RootSetRegistry.bind(registry, reservation, candidates[0].id)
                RootSetRegistry().checkpoint(registry)
                data = _claim_response(reservation, candidates[0])
        finally:
            backend.close()
    except RootSetError as exc:
        _root_fail(command, exc, json_output)
    if json_output:
        emit_success(command, data)
    else:
        typer.echo(f"Root-set request '{request_id}' reconciled.")


def _emit_reconcile(command: str, data: dict[str, Any], json_output: bool) -> None:
    """Emit a terminal reconciliation result without touching retained targets."""
    if json_output:
        emit_success(command, data)
    else:
        typer.echo(f"Root-set request '{data['request_id']}' is {data['state']}.")

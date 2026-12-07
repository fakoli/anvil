"""Config loader for anvil.

Reads a config.yaml file and returns a frozen Config dataclass.
Also provides write_default_config() and config_template() for the
`anvil init` command to scaffold a starter config.

All fields are minimal for Phase 2; extend in later phases without
breaking existing callers (add keyword-only args with defaults only).
"""

from __future__ import annotations

import dataclasses
import errno
import io
import logging
import os
import stat
import unicodedata
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final, Literal, overload

import yaml

from anvil.jev import JevConfig

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class WorktreeSetup:
    """Steps applied once to a freshly created worktree (``worktree_setup``).

    ``copy`` and ``link`` are project-relative paths taken from the main
    checkout; ``commands`` run in the new worktree, in order. Applied by
    :func:`anvil.git_ops.worktree_setup.apply_worktree_setup`.
    """

    copy: tuple[str, ...] = ()
    link: tuple[str, ...] = ()
    commands: tuple[str, ...] = ()


@dataclass(frozen=True)
class ExecutionAdapter:
    """Private owner wrapper around the exact portable adapter registration."""

    registration: dict[str, object]
    interpreter_sha256: str

    def __post_init__(self) -> None:
        import re

        value = self.registration
        fields = {
            "schema",
            "adapter_id",
            "contract_version",
            "interpreter",
            "script",
            "version",
            "code_sha256",
            "profile",
            "profile_sha256",
            "capabilities",
        }
        if type(value) is not dict or set(value) != fields:
            raise ValueError("Invalid portable execution registration fields")
        if (
            value["schema"] != "anvil.execution-adapter.v1"
            or value["adapter_id"] != "codex-pi-coordination"
            or type(value["contract_version"]) is not int
            or value["contract_version"] not in {2, 3}
        ):
            raise ValueError("Unsupported portable execution registration")
        for name in ("interpreter", "script", "profile"):
            if (
                type(value[name]) is not str
                or not 1 <= len(value[name]) <= 4096
                or not Path(value[name]).is_absolute()
                or "\0" in value[name]
            ):
                raise ValueError("Registered execution paths must be bounded absolute paths")
        if type(value["version"]) is not str or not 1 <= len(value["version"]) <= 64:
            raise ValueError("Missing installed adapter package version")
        code = value["code_sha256"]
        if type(code) is not dict or set(code) != {"script", "extension"}:
            raise ValueError("Invalid adapter code digests")
        for fingerprint in (*code.values(), value["profile_sha256"], self.interpreter_sha256):
            if type(fingerprint) is not str or not re.fullmatch(r"[0-9a-f]{64}", fingerprint):
                raise ValueError("Invalid execution input digest")
        capabilities = value["capabilities"]
        if (
            type(capabilities) is not dict
            or set(capabilities) != {"run", "saved_session_continue"}
            or capabilities["run"] is not True
            or capabilities["saved_session_continue"] is not (value["contract_version"] == 3)
        ):
            raise ValueError("Unsupported adapter capabilities")

    @property
    def interpreter(self) -> str:
        return self.registration["interpreter"]

    @property
    def script(self) -> str:
        return self.registration["script"]

    @property
    def profile(self) -> str:
        return self.registration["profile"]

    @property
    def extension(self) -> str:
        return str(Path(self.script).parent.parent / "extensions" / "coordination.js")

    @property
    def hashes(self) -> dict[str, str]:
        return {
            **self.registration["code_sha256"],
            "profile": self.registration["profile_sha256"],
            "interpreter": self.interpreter_sha256,
        }


def register_execution_adapter(
    script: Path, interpreter: Path, profile: Path, *, saved_session_continue: bool = False
) -> ExecutionAdapter:
    """Derive portable identity from installed bytes; never accept caller version claims."""
    import hashlib
    import json

    if type(saved_session_continue) is not bool:
        raise ValueError("Saved-session support must be an explicit boolean")
    paths = {
        "script": script.absolute(),
        "interpreter": interpreter.resolve(strict=True),
        "profile": profile.absolute(),
        "extension": script.absolute().parent.parent / "extensions" / "coordination.js",
    }
    hashes = {
        name: hashlib.sha256(execution_file_bytes(path)).hexdigest() for name, path in paths.items()
    }
    package = json.loads(
        execution_file_bytes(script.absolute().parent.parent / "package.json", 65536)
    )
    if type(package) is not dict or package.get("name") != "codex-pi-coordination":
        raise ValueError("Expected the installed coordination package identity")
    return ExecutionAdapter(
        {
            "schema": "anvil.execution-adapter.v1",
            "adapter_id": "codex-pi-coordination",
            "contract_version": 3 if saved_session_continue else 2,
            "interpreter": str(paths["interpreter"]),
            "script": str(paths["script"]),
            "version": package.get("version"),
            "code_sha256": {name: hashes[name] for name in ("script", "extension")},
            "profile": str(paths["profile"]),
            "profile_sha256": hashes["profile"],
            "capabilities": {"run": True, "saved_session_continue": saved_session_continue},
        },
        hashes["interpreter"],
    )


@overload
def execution_file_bytes(
    path: Path, maximum: int = 128 * 1024 * 1024, *, missing_ok: Literal[False] = False
) -> bytes: ...


@overload
def execution_file_bytes(
    path: Path, maximum: int = 128 * 1024 * 1024, *, missing_ok: Literal[True]
) -> bytes | None: ...


def execution_file_bytes(
    path: Path, maximum: int = 128 * 1024 * 1024, *, missing_ok: bool = False
) -> bytes | None:
    """Read bounded registered bytes through protected, no-follow ancestry.

    POSIX trust is root/current effective UID, not group membership. A protected
    private directory can shield writable installed files; a deeper private
    directory cannot repair an already replaceable ancestor. Missing paths grant
    no sticky-directory exception. This does not attest privileged/same-UID writers.
    """
    import os
    import stat
    from contextlib import ExitStack

    path = path.absolute()
    if ".." in path.parts or maximum < 0:
        raise ValueError("Invalid execution registration path or byte limit")
    private_ancestor = False
    parent_metadata = None
    descriptor = None
    current = Path(path.anchor)
    with ExitStack() as stack:
        for index, component in enumerate((path.anchor, *path.parts[1:])):
            if index:
                current /= component
            directory = index < len(path.parts) - 1
            try:
                if os.name == "nt":
                    # Reuse the native reparse-point-safe open; actual execution
                    # remains Linux-only, without a Windows ACL trust claim.
                    from anvil.verification_profiles import _windows_open

                    current.lstat()  # Preserve FileNotFoundError for missing_ok.
                    descriptor = _windows_open(current, directory=directory)
                else:
                    flags = os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
                    flags |= (
                        getattr(os, "O_PATH", os.O_RDONLY) | os.O_DIRECTORY
                        if directory else os.O_RDONLY | os.O_NONBLOCK
                    )
                    descriptor = os.open(component, flags, dir_fd=descriptor)
            except FileNotFoundError:
                if missing_ok:
                    if (
                        os.name == "posix" and not private_ancestor
                        and parent_metadata is not None and parent_metadata.st_mode & 0o022
                    ):
                        raise ValueError("Missing execution input has an unsafe parent") from None
                    return None
                raise
            stack.callback(os.close, descriptor)
            metadata = os.fstat(descriptor)
            path_metadata = current.lstat()
            if (
                stat.S_ISLNK(path_metadata.st_mode)
                or getattr(path_metadata, "st_file_attributes", 0) & 0x400
                or not os.path.samestat(metadata, path_metadata)
                or not (
                    stat.S_ISDIR(metadata.st_mode) if directory
                    else stat.S_ISREG(metadata.st_mode)
                )
            ):
                raise ValueError("Execution input must have regular, non-symlink ancestry")
            if os.name == "posix":
                if metadata.st_uid not in {0, os.geteuid()}:
                    raise ValueError("Execution input has an untrusted owner")
                if not private_ancestor:
                    # Sticky protects an existing trusted-owned child's entry,
                    # never its writable contents or a yet-to-be-created name.
                    parent = parent_metadata if parent_metadata is not None else metadata
                    if parent.st_mode & 0o022 and not parent.st_mode & stat.S_ISVTX:
                        raise ValueError("Execution input has a replaceable ancestor")
                if directory:
                    private_ancestor |= metadata.st_mode & 0o077 == 0
                elif metadata.st_mode & 0o022 and (
                    not private_ancestor or metadata.st_nlink != 1
                ):
                    raise ValueError("Execution input is writable through an unprotected path")
            parent_metadata = metadata
        assert descriptor is not None
        if metadata.st_size > maximum:
            raise ValueError("Execution input exceeds its byte limit")
        chunks = []
        size = 0
        while chunk := os.read(descriptor, min(65536, maximum + 1 - size)):
            size += len(chunk)
            if size > maximum:
                raise ValueError("Execution input exceeds its byte limit")
            chunks.append(chunk)
        after = os.fstat(descriptor)
        attributes = ("st_dev", "st_ino", "st_mode", "st_uid", "st_gid", "st_nlink",
                      "st_size", "st_mtime_ns", "st_ctime_ns")
        if (
            any(getattr(metadata, name) != getattr(after, name) for name in attributes)
            or size != after.st_size
            or not os.path.samestat(after, path.lstat())
        ):
            raise ValueError("Execution input changed while reading")
        return b"".join(chunks)


def execution_config_mapping(raw: bytes) -> dict[str, object]:
    """Parse owner configuration without exposing private YAML in an error."""
    try:
        value = parse_bounded_yaml(raw)
    except (yaml.YAMLError, _CannotCheck):
        raise ValueError("Global execution configuration contains invalid YAML") from None
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError("Global execution configuration must be a mapping")
    return value


def execution_adapter_from_config(raw: bytes) -> ExecutionAdapter:
    """Parse recorded identity without importing or requiring old executable bytes."""
    value = execution_config_mapping(raw)
    registration = value.get("execution_adapter")
    if type(registration) is not dict or set(registration) != {
        "registration",
        "interpreter_sha256",
    }:
        raise ValueError("Missing or invalid global execution_adapter registration")
    return ExecutionAdapter(**registration)


def validate_execution_adapter_inputs(adapter: ExecutionAdapter) -> None:
    """Recheck exact trusted inputs without promoting an existing capability."""
    import hashlib

    for name, fingerprint in adapter.hashes.items():
        actual_digest = hashlib.sha256(
            execution_file_bytes(Path(getattr(adapter, name)))
        ).hexdigest()
        if actual_digest != fingerprint:
            raise ValueError("Registered execution input changed; review registration")
    installed = register_execution_adapter(
        Path(adapter.script), Path(adapter.interpreter), Path(adapter.profile),
        saved_session_continue=adapter.registration["capabilities"]["saved_session_continue"],
    )
    if installed != adapter:
        raise ValueError("Installed execution package identity changed")
def load_execution_adapter() -> ExecutionAdapter:
    """Only the global owner file may authorize adapter code or a profile."""
    raw = execution_file_bytes(global_config_path(), 1024 * 1024, missing_ok=True)
    if raw is None:
        raise ValueError("Run is not configured; use anvil run-configure")
    adapter = execution_adapter_from_config(raw)
    validate_execution_adapter_inputs(adapter)
    return adapter


def write_execution_adapter_config(
    path: Path, adapter: ExecutionAdapter, original: bytes, *, before_publish=None
) -> bool:
    """Publish one exact owner-config preimage under the existing registration lock."""
    import dataclasses
    import os

    from anvil.execution import private_directory, sync_directory

    existing = execution_config_mapping(original)
    data = dataclasses.asdict(adapter)
    if (execution_file_bytes(path, 1024 * 1024, missing_ok=True) or b"") != original:
        raise ValueError("Global configuration changed during registration")
    if existing.get("execution_adapter") == data:
        if before_publish is not None:
            before_publish()
        if (execution_file_bytes(path, 1024 * 1024, missing_ok=True) or b"") != original:
            raise ValueError("Global configuration changed during registration")
        return False
    candidate = {**existing, "execution_adapter": data}
    appended = original + (b"\n" if original and not original.endswith(b"\n") else b"")
    appended += yaml.safe_dump({"execution_adapter": data}, sort_keys=True).encode()
    # Appending is only appropriate for a first registration; replacing a key
    # through duplicate YAML keys would conceal the old owner's configuration.
    preserve_bytes = "execution_adapter" not in existing
    try:
        preserve_bytes = preserve_bytes and parse_bounded_yaml(appended) == candidate
    except (yaml.YAMLError, _CannotCheck):
        preserve_bytes = False
    raw = appended if preserve_bytes else yaml.safe_dump(candidate, sort_keys=False).encode()
    if execution_config_mapping(raw) != candidate:
        raise ValueError("Execution registration cannot preserve the owner configuration")
    private_directory(path.parent)
    if (execution_file_bytes(path, 1024 * 1024, missing_ok=True) or b"") != original:
        raise ValueError("Global configuration changed during registration")
    lock = path.with_name(path.name + ".execution-registration.lock")
    with lock.open("xb") as guard:
        os.chmod(lock, 0o600)
        guard.write(b"registration\n")
        guard.flush()
        os.fsync(guard.fileno())
    try:
        if (execution_file_bytes(path, 1024 * 1024, missing_ok=True) or b"") != original:
            raise ValueError("Global configuration changed during registration")
        if before_publish is not None:
            before_publish()
        if original:
            backup = path.with_name(path.name + ".before-execution-" + uuid.uuid4().hex)
            with backup.open("xb") as stream:
                os.chmod(backup, 0o600)
                stream.write(original)
                stream.flush()
                os.fsync(stream.fileno())
        temporary = path.with_name(path.name + ".execution-" + uuid.uuid4().hex)
        with temporary.open("xb") as stream:
            os.chmod(temporary, 0o600)
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        if before_publish is not None:
            before_publish()
        if (execution_file_bytes(path, 1024 * 1024, missing_ok=True) or b"") != original:
            raise ValueError("Global configuration changed before registration publication")
        os.replace(temporary, path)
        sync_directory(path.parent)
    finally:
        lock.unlink()
        sync_directory(path.parent)
    return True


def preview_execution_adapter_upgrade(
    script: Path | None = None, interpreter: Path | None = None, profile: Path | None = None
) -> dict[str, object]:
    """Prepare an explicit saved-contract upgrade without executing the old adapter."""
    import dataclasses
    from datetime import timedelta

    from anvil.execution import (
        digest,
        json_bytes,
        now,
        private_directory,
        timestamp,
        validate_adapter_contract,
        write_receipt,
    )

    path = global_config_path()
    original = execution_file_bytes(path, 1024 * 1024, missing_ok=True)
    if original is None or "execution_adapter" not in execution_config_mapping(original):
        raise ValueError(
            "No execution adapter is registered, so there is nothing to upgrade. "
            "Register one first: anvil run-configure --script PATH "
            "--interpreter PATH --profile PATH --write"
        )
    previous = execution_adapter_from_config(original)
    candidate = register_execution_adapter(
        script or Path(previous.script), interpreter or Path(previous.interpreter),
        profile or Path(previous.profile), saved_session_continue=True,
    )
    if (candidate.profile != previous.profile
            or candidate.hashes["profile"] != previous.hashes["profile"]):
        raise ValueError("Registration upgrade must preserve the existing profile path and bytes")
    preview_id = uuid.uuid4().hex
    directory = path.parent / (path.name + ".execution-upgrades") / preview_id
    # Check missing ancestry before creating any owner control files.
    execution_file_bytes(directory / "preview.json", 1024 * 1024, missing_ok=True)
    private_directory(directory.parent)
    private_directory(directory)
    execution_file_bytes(directory / "preview.json", 1024 * 1024, missing_ok=True)
    candidate_path = directory / "candidate.json"
    write_receipt(candidate_path, dataclasses.asdict(candidate))
    validate_adapter_contract(candidate, path.parent, candidate_path=candidate_path)
    if execution_file_bytes(path, 1024 * 1024) != original:
        raise ValueError("Global configuration changed during upgrade preview")
    validate_execution_adapter_inputs(candidate)
    created = now()
    result = {
        "schema": "anvil.execution-registration-upgrade.v1", "preview_id": preview_id,
        "config_path": str(path), "created_at": timestamp(created),
        "expires_at": timestamp(created + timedelta(seconds=300)),
        "config_sha256": digest(original),
        "expected_registration_sha256": digest(json_bytes(dataclasses.asdict(previous))),
        "candidate_registration_sha256": digest(json_bytes(dataclasses.asdict(candidate))),
        "previous": dataclasses.asdict(previous), "candidate": dataclasses.asdict(candidate),
        "changed": previous != candidate,
    }
    write_receipt(directory / "preview.json", result)
    return result


def _read_execution_adapter_owner(
    registration: ExecutionAdapter, candidate_path: Path, cwd: Path
) -> dict[str, object]:
    """Read the candidate owner through bounded, retained descendant capture."""
    import dataclasses
    import json
    import sys
    import time

    from anvil.execution import json_bytes, private_directory
    from anvil.execution_runner import capture, validated_owner_state

    validate_execution_adapter_inputs(registration)
    candidate_bytes = execution_file_bytes(candidate_path, 1024 * 1024)
    if json.loads(candidate_bytes) != dataclasses.asdict(registration):
        raise ValueError("Registration upgrade candidate changed before owner read")
    directory = private_directory(candidate_path.parent / "owner-checks" / uuid.uuid4().hex)
    capture(
        [sys.executable, "-I", "-m", "anvil.execution_runner", "--verify-owner",
         "--candidate", str(candidate_path), "--output", str(directory / "owner-cli")],
        cwd, directory, "owner", time.monotonic() + 40, 4096, separate_stdout=True,
    )
    raw = execution_file_bytes(directory / "owner.stdout", 4096)
    selected = validated_owner_state(json.loads(raw))
    if raw != json_bytes(selected):
        raise ValueError("Noncanonical execution owner read")
    validate_execution_adapter_inputs(registration)
    if execution_file_bytes(candidate_path, 1024 * 1024) != candidate_bytes:
        raise ValueError("Registration upgrade candidate changed during owner read")
    return selected


def confirm_execution_adapter_upgrade(preview_id: str) -> dict[str, object]:
    """CAS one reviewed registration while its existing concrete owner is stopped."""
    import dataclasses
    import json
    from datetime import datetime

    from anvil.execution import (
        adapter_module,
        digest,
        identifier,
        json_bytes,
        now,
        receipt_attempt_exists,
        validate_adapter_contract,
        write_receipt,
    )

    path = global_config_path()
    directory = path.parent / (path.name + ".execution-upgrades") / identifier(preview_id)
    preview_bytes = execution_file_bytes(
        directory / "preview.json", 1024 * 1024, missing_ok=True
    )
    if preview_bytes is None:
        raise ValueError(
            f"No upgrade preview {preview_id} exists. Create one first: "
            "anvil run-configure --upgrade --preview"
        )
    preview = json.loads(preview_bytes)
    expected_fields = {
        "schema", "preview_id", "config_path", "created_at", "expires_at", "config_sha256",
        "expected_registration_sha256", "candidate_registration_sha256", "previous", "candidate",
        "changed",
    }
    if (type(preview) is not dict or set(preview) != expected_fields
            or preview["schema"] != "anvil.execution-registration-upgrade.v1"
            or preview["preview_id"] != preview_id or preview["config_path"] != str(path)):
        raise ValueError("Invalid registration upgrade preview")
    if (any(type(preview[name]) is not str or len(preview[name]) > 64
            for name in ("created_at", "expires_at", "config_sha256",
                         "expected_registration_sha256", "candidate_registration_sha256"))
            or type(preview["candidate"]) is not dict
            or set(preview["candidate"]) != {"registration", "interpreter_sha256"}):
        raise ValueError("Invalid registration upgrade preview fields")
    created = datetime.fromisoformat(preview["created_at"])
    expires = datetime.fromisoformat(preview["expires_at"])
    if (created.tzinfo is None or expires.tzinfo is None
            or (expires - created).total_seconds() != 300
            or not created <= now() < expires):
        raise ValueError("Registration upgrade preview expired or clock moved backwards")
    if receipt_attempt_exists(directory / "result.json"):
        raise ValueError("Registration upgrade preview was already confirmed")
    original = execution_file_bytes(path, 1024 * 1024)
    previous = execution_adapter_from_config(original)
    candidate = ExecutionAdapter(**preview["candidate"])
    if (digest(original) != preview["config_sha256"]
            or dataclasses.asdict(previous) != preview["previous"]
            or digest(json_bytes(dataclasses.asdict(previous)))
            != preview["expected_registration_sha256"]
            or digest(json_bytes(dataclasses.asdict(candidate)))
            != preview["candidate_registration_sha256"]
            or preview["changed"] is not (previous != candidate)
            or candidate.registration["contract_version"] != 3
            or candidate.profile != previous.profile
            or candidate.hashes["profile"] != previous.hashes["profile"]):
        raise ValueError("Registration upgrade preimage changed")
    candidate_path = directory / "candidate.json"
    candidate_bytes = execution_file_bytes(candidate_path, 1024 * 1024)
    if json.loads(candidate_bytes) != dataclasses.asdict(candidate):
        raise ValueError("Registration upgrade candidate changed")
    validate_execution_adapter_inputs(candidate)
    validate_adapter_contract(candidate, path.parent, candidate_path=candidate_path)
    module = adapter_module(candidate, require_registered=False)
    profile = module.profile_settings(Path(candidate.profile))
    validate_execution_adapter_inputs(candidate)
    lock_root = Path.home() / ".local/state/codex-pi-coordination"
    owner_key = module.digest(profile["sandbox_id"].encode())
    execution_file_bytes(lock_root / (owner_key + ".lock"), 1024 * 1024, missing_ok=True)
    execution_file_bytes(lock_root / (owner_key + ".json"), 1024 * 1024, missing_ok=True)
    with module.exclusive_owner(profile, lock_root) as journal_path:
        execution_file_bytes(lock_root / (owner_key + ".lock"), 1024 * 1024)
        journal_raw = execution_file_bytes(journal_path, 1024 * 1024, missing_ok=True)
        journal = json.loads(journal_raw) if journal_raw is not None else None
        if journal is not None and (
            type(journal) is not dict or journal.get("cleanup_complete") is not True
        ):
            raise ValueError("Execution owner custody is unresolved")
        validate_execution_adapter_inputs(candidate)
        try:
            admitted = _read_execution_adapter_owner(candidate, candidate_path, path.parent)
        except Exception:
            raise ValueError("Cannot verify the stopped execution owner") from None
        if admitted.get("id") != profile["sandbox_id"] or admitted.get("phase") != "Stopped":
            raise ValueError("Execution owner must be the exact configured stopped sandbox")
        if journal is not None:
            expected = journal.get("sandbox_after")
            if (type(expected) is not dict or expected.get("phase") != "Stopped"
                    or expected.get("id") != admitted["id"]
                    or expected.get("main_process_instance_id")
                    != admitted.get("main_process_instance_id")):
                raise ValueError("Stopped owner does not match the retained custody journal")
        def before_publish():
            validate_execution_adapter_inputs(candidate)
            if execution_file_bytes(journal_path, 1024 * 1024, missing_ok=True) != journal_raw:
                raise ValueError("Execution custody journal changed during registration")
            try:
                current = _read_execution_adapter_owner(candidate, candidate_path, path.parent)
            except Exception:
                raise ValueError("Cannot reverify the stopped execution owner") from None
            if current != admitted:
                raise ValueError("Execution owner changed during registration")
            # Owner reads may take time. Recheck every local preimage after that
            # call too, before the caller atomically publishes configuration.
            validate_execution_adapter_inputs(candidate)
            if (execution_file_bytes(journal_path, 1024 * 1024, missing_ok=True) != journal_raw
                    or execution_file_bytes(candidate_path, 1024 * 1024) != candidate_bytes
                    or execution_file_bytes(directory / "preview.json", 1024 * 1024)
                    != preview_bytes):
                raise ValueError("Registration or custody preimage changed during owner read")

        changed = write_execution_adapter_config(
            path, candidate, original, before_publish=before_publish
        )
        result = {"changed": changed, "written": changed,
                  "registration": dataclasses.asdict(candidate),
                  "preview_id": preview_id, "runtime_qualified": False}
        write_receipt(directory / "result.json", result)
        return result
# Complexity score at/above which a task is queued for sub-task
# expansion. Single source of truth: the Config dataclass default, the
# scoring engine's expansion-queue builder, and every CLI/MCP call site that
# runs without a config.yaml all read this constant. Mirrors the historical
# hardcoded ``complexity >= 4`` gate in ``planning.inference.expand_task``.
DEFAULT_AUTO_EXPAND_THRESHOLD: Final[int] = 4

# T020 — fast-lane (right-size-by-score) ceilings. A task whose complexity and
# blast_radius scores are BOTH at/below these values routes to a minimal,
# single-step work packet with a trimmed required-evidence set. These defaults
# mirror the conservative built-in ceilings the packet renderer ships with
# (``context.packets.LIGHTWEIGHT_COMPLEXITY_MAX`` /
# ``LIGHTWEIGHT_BLAST_RADIUS_MAX``); config.yaml can raise or lower them per
# project. Keeping the constants here lets the CLI/MCP call sites read a single
# source of truth without importing the (heavier) packets module just to learn
# the default.
DEFAULT_FAST_LANE_COMPLEXITY_MAX: Final[int] = 2
DEFAULT_FAST_LANE_BLAST_RADIUS_MAX: Final[int] = 2

# retro-opps T001 — review-tier thresholds. The derived light/standard/max
# review tier (``planning.scoring.review_tier``) is a pure projection over the
# six-dim score plus the B45 confirmation flags; these two knobs set where the
# tier boundaries sit. ``review_tier_max_min`` is the score at/above which
# review_risk or blast_radius forces the max tier; ``review_tier_light_risk_max``
# is the highest confirmed review_risk that still earns the light tier (which
# additionally requires the fast-lane gate and BOTH confirmation flags).
DEFAULT_REVIEW_TIER_MAX_MIN: Final[int] = 4
DEFAULT_REVIEW_TIER_LIGHT_RISK_MAX: Final[int] = 2
DEFAULT_BUNDLE_MAX_TASKS: Final[int] = 12
DEFAULT_BUNDLE_MAX_SERIAL_STAGES: Final[int] = 6


@dataclass(frozen=True)
class Config:
    """Parsed representation of config.yaml.

    Frozen so that callers cannot accidentally mutate it.  All fields have
    sensible defaults so that minimal configs work without specifying every key.
    """

    project_name: str
    project_id: str

    # ---------------------------------------------------------------------
    # LLM provider selection.
    #
    # Precedence applied by ``planning.llm_planner.resolve_planner_provider``:
    #
    # 1. ``llm_provider`` explicit in this config → wins. One of
    #    ``agent-sdk`` / ``anthropic`` / ``bedrock`` / ``custom``.
    # 2. Otherwise the default is ``agent-sdk`` — the Claude Agent SDK over
    #    the logged-in subscription (no API key). anvil is capacity-bound,
    #    not per-token-cost bound, so the subscription path is the default.
    # 3. ``llm_fallback: true`` (default false) restores the legacy env
    #    auto-detect chain *before* falling through to ``agent-sdk``:
    #    - ANTHROPIC_API_KEY  → "anthropic"  (direct API)
    #    - AWS_REGION (or AWS_DEFAULT_REGION) with no ANTHROPIC_API_KEY
    #      AND ``anthropic[bedrock]`` installed → "bedrock"
    #    - CUSTOM_LLM_BASE_URL → "custom"
    #    - else → "agent-sdk"
    #
    # We do NOT silent-fail across providers once one is chosen — community
    # consensus (research/2026) is that silent fallback breaks cost
    # predictability and surprises ops teams during incidents. Pick one per
    # process; re-launch to switch.
    # ---------------------------------------------------------------------
    llm_provider: (
        Literal[
            "agent-sdk", "codex", "agy", "harness", "openai", "anthropic", "bedrock", "custom"
        ]
        | None
    ) = None

    # Opt back into env-based provider auto-detection (the pre-agent-sdk
    # behavior). Default ``False``: with no explicit ``llm_provider``, anvil
    # uses ``agent-sdk`` and does NOT consult ANTHROPIC_API_KEY / AWS_REGION /
    # CUSTOM_LLM_BASE_URL. Set ``True`` to let those env vars pick the provider
    # again (with ``agent-sdk`` as the final fallback).
    llm_fallback: bool = False

    # API execution requires permission independently of provider selection.
    # Subscription-backed agent-sdk/codex never read API keys or fall back.
    llm_allow_api: bool = False
    # Independent typed advice; never selects a planner or participates in gates.
    jev: JevConfig = field(default_factory=JevConfig)
    llm_reasoning_effort: Literal["low", "medium", "high", "xhigh", "max"] = "medium"
    # Extra reasoning allowance for Responses only; zero preserves caller caps.
    # Explicitly increase after measuring a workload, never retry with more silently.
    openai_reasoning_budget: int = 0

    # Explicit model id (overrides ``llm_tier``). Pass when you need a
    # specific Anthropic-API id (``claude-opus-4-7-20260124``), a Bedrock
    # inference-profile id (``us.anthropic.claude-opus-4-7``), or a
    # custom-endpoint route name (``anthropic/claude-sonnet-4-6`` on
    # OpenRouter). Leave blank to use ``llm_tier``.
    llm_model: str | None = None

    # Logical tier (``opus``/``sonnet``/``haiku``) used when ``llm_model``
    # is blank. Defaults to None → providers fall back to their own
    # ``DEFAULT_TIER`` (``sonnet``). Set this in config so a project's
    # default tier is stable across provider switches.
    llm_tier: Literal["opus", "sonnet", "haiku"] | None = None

    # Bedrock-specific knobs. Only consulted when ``llm_provider`` resolves
    # to ``bedrock``. ``aws_region`` falls through to AWS_REGION /
    # AWS_DEFAULT_REGION env vars and finally to a clear SDK error — we
    # do NOT pick a silent default like ``us-east-1`` because that would
    # hide latency / billing surprises.
    bedrock_region: str | None = None
    bedrock_profile: str | None = None

    # Custom-endpoint knobs. Only consulted when ``llm_provider`` resolves
    # to ``custom``. ``base_url`` is REQUIRED for the custom path (either
    # here or via CUSTOM_LLM_BASE_URL env). ``api_key_env`` names the env
    # var to read the bearer token from — defaults to ``CUSTOM_LLM_API_KEY``,
    # which the resolver also tries before falling back to ``OPENAI_API_KEY``.
    custom_base_url: str | None = None
    custom_api_key_env: str | None = None

    # ---------------------------------------------------------------------------
    # S3 durable storage (optional). Only consulted when durable_store == "s3".
    #
    # Run `anvil backup` to push events.jsonl; `anvil restore` to pull + replay.
    # Requires boto3: pip install 'anvil-state[s3]'
    #
    # ponytail: Literal["none","s3"] only — widen to "gcs"|"azure" when
    # DurableStore impls exist for those providers.
    # ---------------------------------------------------------------------------
    durable_store: Literal["none", "s3"] = "none"
    s3_bucket: str | None = None
    s3_prefix: str = ""           # key prefix within the bucket, e.g. "anvil/my-project"
    s3_region: str | None = None  # falls back to AWS_REGION env; mirrors bedrock_region
    s3_profile: str | None = None # named AWS profile; mirrors bedrock_profile

    # Keys the project config.yaml set but that were NOT honoured because that
    # file is repository content (tracked by git) rather than the operator's
    # own file. See ``_drop_repository_controlled_keys``. Diagnostic only.
    repository_controlled_keys_ignored: tuple[str, ...] = ()

    # Lease / heartbeat durations in MINUTES. Stored as float so sub-minute
    # values (e.g. ``default_lease_minutes: 0.5`` → 30 s) round-trip without
    # being truncated to whole minutes. ClaimManager computes the lease via
    # ``timedelta(minutes=float)``, so a fractional value yields a fractional
    # lease. Whole-number configs still load as ``60.0`` / ``5.0`` and behave
    # identically to the pre-float ints.
    # 240 (was 60): real sessions showed >15-min workflows silently losing
    # their lease mid-task under the old default (post-session findings);
    # the author's standing workaround was `--lease 240` — now the default.
    default_lease_minutes: float = 240.0
    default_heartbeat_minutes: float = 5.0

    # retro-opps T008 — pre-expiry lease warning threshold (minutes). The
    # PostToolUse heartbeat hook and notify-digest warn when an active
    # claim's remaining lease drops below this. 0 disables the warnings.
    # Advisory only: nothing blocks, hooks still always exit 0.
    lease_warning_minutes: float = 10.0

    # retro-opps T007 — pre-merge freshness gate on `anvil apply`.
    #   off      — no freshness check at apply time.
    #   advisory — DEFAULT: report base staleness/conflicts alongside the
    #              evidence gate; approval always proceeds.
    #   strict   — refuse --approve (exit 1, code base_stale) when the task
    #              branch is VERIFIABLY behind its base or textually
    #              conflicted. Offline / unverifiable probes never refuse
    #              (local-first: same fail-open-on-unknown contract as the
    #              freshness module documents on is_stale).
    merge_check: Literal["off", "advisory", "strict"] = "advisory"
    # retro corpus (concurrency theme) — worktree isolation for claims.
    #   off      — no isolation behavior beyond the --worktree flag.
    #   advisory — DEFAULT: when a new claim would share the working tree
    #              with another ACTIVE claim (neither in a worktree), warn.
    #   require  — write-capable claims are isolated BY DEFAULT: `anvil
    #              claim` behaves as if --worktree was passed; an explicit
    #              --shared-tree opts a claim out (read-only / doc work).
    worktree_isolation: Literal["off", "advisory", "require"] = "advisory"
    # Bootstrap for a worktree `anvil claim` just created, and for the
    # throwaway worktree of `merge-check --run-checks`. Empty by default: no
    # setting, no change. `commands` is operator-only — a git-tracked project
    # config cannot supply it (see ``_drop_repository_controlled_keys``).
    worktree_setup: WorktreeSetup = field(default_factory=WorktreeSetup)
    # B46 — hard max-claim-age as a multiple of the base lease. After
    # ``default_lease_minutes * max_claim_age_multiplier`` since a claim was
    # created, ``renew()`` refuses (even if heartbeating), so a wedged agent
    # cannot hold a lease forever — the claim's lease then expires and the
    # stale-claim reaper takes it. Default 4x; raise it for legitimately
    # long-running tasks.
    max_claim_age_multiplier: float = 4.0
    # B49 — accept-rate governor + review-debt cap. The pull seam (`anvil next`)
    # refuses new work when the human review queue is saturated
    # (needs_review depth >= needs_review_cap) or the requesting runner's recent
    # accept-rate (over the trailing accept_rate_window_days) is below
    # accept_rate_floor. Guards against "fast dumb work" swamping human review.
    accept_rate_floor: float = 0.80
    needs_review_cap: int = 10
    accept_rate_window_days: float = 7.0

    # Issue #171 — coordinator-first execution-wave limits. These are only
    # consulted by explicit bundle planning; legacy task planning is unchanged.
    bundle_max_tasks: int = DEFAULT_BUNDLE_MAX_TASKS
    bundle_max_serial_stages: int = DEFAULT_BUNDLE_MAX_SERIAL_STAGES

    git_ops_mode: Literal["auto", "record_only", "off"] = "auto"

    # SL1-RR-1 — write-path durability mode.
    #
    # Selects how aggressively the event log is persisted to disk. The write
    # path (see state/sqlite.py append()) reads this to decide whether to
    # fsync the log before COMMIT.
    #
    #   relaxed (DEFAULT) — laptop: synchronous=NORMAL, buffered log, no
    #                       per-event fsync. Correctness does not depend on
    #                       fsync (ordering + log-authority counter + forward
    #                       catch-up guarantee replay determinism); worst case
    #                       on hard power-loss is the last few un-synced events
    #                       drop from log and projection together and the user
    #                       repeats the last action.
    #   strict            — CI/shared/server: synchronous=FULL + fsync(log)
    #                       before COMMIT. Opt-in; the only mode that fsyncs
    #                       per event.
    #
    # Defaults to "relaxed" so a config written before this key existed keeps
    # its prior (un-synced) behaviour without surprise.
    durability: Literal["relaxed", "strict"] = "relaxed"

    # Host-project branch-naming convention.
    #
    # The CLI's `claim` command creates a git branch per task. By default
    # the branch is `agent/<task_id_lower>-<slug>` — the `agent/` prefix
    # advertises that an agent (not a human) worked the task. But many
    # host projects encode their CI / PR-template / CODEOWNERS automation
    # around a `feature/` or `fix/` prefix, and the `agent/` default
    # silently bypasses those rules.
    #
    # Set this in `.anvil/config.yaml` to match the host project:
    #
    #     branch_prefix: feature   # → feature/<task>-<slug>
    #     branch_prefix: fix       # → fix/<task>-<slug>
    #     branch_prefix: ""        # → <task>-<slug>  (no prefix)
    #     branch_prefix: agent     # default; preserves the earlier behaviour
    #
    # Nested prefixes (e.g. `feature/agent`) are allowed verbatim — git
    # accepts slashes inside branch names. Validation: any string with no
    # whitespace and no leading/trailing slash. An empty string is
    # explicit opt-out and produces an unprefixed `<task>-<slug>` branch.
    branch_prefix: str = "agent"

    # T007 — cross-PRD claim guard. When a caller scopes `anvil claim` with
    # --prd / $ANVIL_PRD but names a task owned by another PRD, warn by default
    # so "execute this PRD" does not silently drift into another partition.
    # Projects that want a hard boundary can set crossPrdGuard: refuse; callers
    # may still override an intentional cross-PRD claim with `--force`.
    cross_prd_guard: Literal["warn", "refuse"] = "warn"

    # Complexity score → auto-expansion loop.
    #
    # After scoring, every task whose ``complexity`` is at/above
    # ``auto_expand_threshold`` is surfaced in an EXPANSION QUEUE section
    # (CLI ``score``) and in the ``expansion_queue`` field of the MCP
    # ``score_tasks`` response, each with the exact follow-up command
    # (``anvil expand TXXX --use-llm``). The same threshold replaces
    # the previously hardcoded ``complexity >= 4`` gate in
    # ``anvil expand``.
    #
    #   auto_expand: true            # default; emit the queue after scoring
    #   auto_expand: false           # opt out: scores are reported, no queue
    #   auto_expand_threshold: 4     # default; valid range 1-5 (score scale)
    #
    # Queueing is deterministic — the LLM-side expansion itself still only
    # happens when ``expand --use-llm`` (or the planner agent) runs.
    auto_expand: bool = True
    auto_expand_threshold: int = DEFAULT_AUTO_EXPAND_THRESHOLD

    # Git-backed events.
    #
    # Selects the event-log id/replay strategy:
    #
    #   local (DEFAULT) — sequence-numbered event ids (E000001, …), strict
    #                     sequential replay, events.jsonl stays machine-scoped
    #                     (gitignored). The pre-git-mode behaviour, byte-for-byte.
    #   git             — hash-chained event ids ("E-" + sha256(parent ‖
    #                     canonical_json(payload) ‖ actor ‖ ts)[:12]) with a
    #                     Lamport counter in the envelope; replay is
    #                     order-tolerant (dedupe by id, order by
    #                     (lamport, ts, id)) so events.jsonl can be committed
    #                     and merged across branches via `merge=union`.
    #
    # Do not flip this by hand on an existing project — `anvil
    # migrate-events --to git` rewrites the log preserving order, emits the
    # old→new id mapping, and writes .anvil/.gitattributes in one step.
    events_storage: Literal["local", "git"] = "local"

    sync_github_enabled: bool = False

    # T025/B25 — completion-evidence ENFORCEMENT mode.
    #
    # The evidence gate (``review.gates.evidence_complete``) checks submitted
    # Evidence against the task's ``Verification.required_evidence`` list. By
    # default the gate is ADVISORY: the CLI shows the verdict but
    # ``apply --approve`` transitions the task to done regardless of missing
    # items. The single most-felt pain in the benchmark + competitor analysis
    # is "agents lie about done", so this knob makes the gate ENFORCEABLE.
    #
    #   strict_evidence: false  # DEFAULT — advisory. Pre-T025 behaviour,
    #                           # byte-for-byte: gate is shown, apply still
    #                           # approves even with missing evidence.
    #   strict_evidence: true   # apply --approve REFUSES (exit 1 / JSON
    #                           # error envelope code "evidence_incomplete")
    #                           # when required evidence is missing. --reject
    #                           # is unaffected; a complete gate (or a task
    #                           # with no required_evidence) is a no-op.
    #
    # Precedence at the ``apply``/``submit`` call site:
    #   explicit --strict/--no-strict flag  >  this config field  >  default(False)
    #
    # Defaults to False so a config written before this key existed keeps its
    # prior advisory behaviour without surprise.
    strict_evidence: bool = False

    # Hook evidence capture. The PostToolUse ``capture-evidence`` hook records
    # each matching verification command (command line, exit code, a hash of
    # the full output, and secret-redacted 4000-char excerpts) into
    # ``.evidence-buffer/``; ``anvil submit`` reconciles those lines into
    # typed command proofs.
    #
    #   capture_evidence: true   # DEFAULT — the designed behaviour.
    #   capture_evidence: false  # the hook records nothing. Tasks that
    #                            # declare command ``required_proofs`` can
    #                            # then only be satisfied by an imported
    #                            # claim-bound command-proof artifact.
    capture_evidence: bool = True

    # T020 — fast-lane (right-size process by score) thresholds.
    #
    # A task whose complexity AND blast_radius scores are both at/below these
    # ceilings is "trivial": ``context.packets`` renders it a minimal,
    # single-step work packet with a trimmed required-evidence set (fewer
    # fields for the agent to satisfy) instead of the full update-protocol
    # prose. The task still records an immutable completion-evidence transition
    # exactly like any other — only the *packet shape* is right-sized, never the
    # evidence ledger. A task above either ceiling (e.g. a 1/5-complexity change
    # that touches a 5/5-blast schema/config surface) always gets the full
    # packet — the safe default.
    #
    #   fast_lane_complexity_max: 2     # DEFAULT; valid range 1-5
    #   fast_lane_blast_radius_max: 2   # DEFAULT; valid range 1-5
    #
    # Defaults mirror the renderer's built-in conservative ceilings, so a config
    # written before these keys existed keeps the exact prior routing.
    fast_lane_complexity_max: int = DEFAULT_FAST_LANE_COMPLEXITY_MAX
    fast_lane_blast_radius_max: int = DEFAULT_FAST_LANE_BLAST_RADIUS_MAX

    # retro-opps T001 — review-tier thresholds consumed by
    # ``planning.scoring.review_tier``. Same 1-5 score-scale contract and
    # validation as the fast-lane ceilings above; absent keys keep the
    # conservative defaults (max at >=4 risk/blast, light only at <=2
    # confirmed review_risk).
    #
    #   review_tier_max_min: 4          # DEFAULT; valid range 1-5
    #   review_tier_light_risk_max: 2   # DEFAULT; valid range 1-5
    review_tier_max_min: int = DEFAULT_REVIEW_TIER_MAX_MIN
    review_tier_light_risk_max: int = DEFAULT_REVIEW_TIER_LIGHT_RISK_MAX

    # Phase 9 T5 — multi-provider sync.
    #
    # ``sync_providers`` is the contents of the optional top-level
    # ``sync.providers`` YAML key. When ``None`` (key absent), every caller
    # that asks "which providers are configured?" SHOULD fall back to
    # ``sorted(anvil.sync.registry.PROVIDER_REGISTRY)`` — i.e. the
    # full set of registered providers, matching the earlier behaviour. When the
    # operator pins an explicit list, ``ReconciliationEngine`` and the
    # generic ``sync provider`` dispatch scope to that allow-list — useful
    # for projects that have multiple providers registered (github_issues,
    # linear, monday, …) but only want some of them to count toward
    # ``missing_sync_mapping`` discrepancies.
    #
    # An empty list (``sync.providers: []``) is preserved as-is — that
    # explicitly opts out of every provider (e.g. for a frozen project
    # that should no longer surface sync drift). Callers MUST disambiguate
    # ``None`` (use the registry) from ``[]`` (use nothing).
    sync_providers: tuple[str, ...] | None = None

    # Paths (resolved at load time to absolute strings).
    db_path: str = field(default="")
    events_path: str = field(default="")


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Repository-controlled project config
# ---------------------------------------------------------------------------
#
# With in-repo state (``ANVIL_STATE_LAYOUT=local`` or ``ANVIL_ROOT``) the
# project ``config.yaml`` can be a file somebody else committed. Such a file
# must not be able to (a) grant itself permission to call a paid/remote API,
# (b) choose the URL that receives the request, or (c) name the environment
# variable whose value is sent as the credential. Those three decisions belong
# to the operator: the global config, the environment, or a project config the
# operator keeps untracked (the default ``.anvil/`` is gitignored) or in the
# home workspace. A tracked file may still *restrict* (``llm_allow_api: false``).
#
# The same holds for (d) ``worktree_setup.commands``: shell commands that run
# implicitly on every worktree claim. A tracked file has no say over that list
# at all — the key is removed whatever its value or type, so the operator's
# own list (global config) is neither replaced nor extended.
#
# Similarly, (e) backup target settings (``durable_store`` when not ``none``,
# ``s3_bucket``, ``s3_prefix``, ``s3_region``, ``s3_profile``) and (f) the
# optional Jev credential variable name (``jev.api_key_env`` when overridden
# from the built-in default) are operator-owned so a repository cannot redirect
# backups or select which environment variable is sent off-host.

_API_OPERATOR_ONLY_KEYS: Final[tuple[str, ...]] = (
    "llm_allow_api",
    "custom_base_url",
    "custom_api_key_env",
)
_OPERATOR_ONLY_KEYS: Final[tuple[str, ...]] = (
    *_API_OPERATOR_ONLY_KEYS,
    "durable_store",
    "s3_bucket",
    "s3_prefix",
    "s3_region",
    "s3_profile",
)
_WORKTREE_SETUP_KEYS: Final[tuple[str, ...]] = ("copy", "link", "commands")
_WORKTREE_SETUP_COMMANDS: Final[str] = "worktree_setup.commands"
_JEV_API_KEY_ENV: Final[str] = "jev.api_key_env"
_DEFAULT_JEV_API_KEY_ENV: Final[str] = "TYPESAFE_API_KEY"


def _grants_operator_only_key(data: dict[str, object], key: str) -> bool:
    value = data.get(key)
    if key == "llm_allow_api":
        return value is True
    if key == "durable_store":
        if value is None:
            return False
        if isinstance(value, str):
            return value.strip() not in ("", "none")
        return True
    # Whatever the loader would turn into a setting, not only text: it takes
    # ``custom_base_url: 5`` as "5". The value is not written out as text to
    # find that out: one alias can stand for a list too large to write.
    if isinstance(value, str):
        return value.strip() != ""
    return value is not None


# Variables that point git at another repository, index or pathspec syntax.
# Set inside a git hook or by a wrapper, any of them would make the probe below
# answer about something other than the checkout that holds the file.
_GIT_REDIRECTING_ENV: Final[frozenset[str]] = frozenset(
    {
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "GIT_COMMON_DIR",
        "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_QUARANTINE_PATH",
        "GIT_NAMESPACE",
        "GIT_PREFIX",
        "GIT_LITERAL_PATHSPECS",
        "GIT_GLOB_PATHSPECS",
        "GIT_NOGLOB_PATHSPECS",
        "GIT_ICASE_PATHSPECS",
    }
)


def _tracked_in_work_tree(root: Path, relative: str) -> bool:
    """True unless the checkout rooted at *root* reports *relative* untracked.

    Called only for a directory that holds a ``.git`` entry. The repository is
    named with ``--git-dir`` and ``--work-tree``, so git never searches for one.
    The path is matched literally and without regard to case across NFC and NFD
    Unicode normalizations: on case-insensitive or decomposing volumes a
    repository tracking ``Config.yaml`` (or NFC/NFD spellings) still matches
    when opened under another spelling, and over-matching errs toward
    "tracked".

    After ``ls-files`` reports "did not match", an ownership probe runs without
    ``--git-dir``/``--work-tree`` so a checkout owned by another OS user (where
    Git's ``safe.directory`` rule refuses) also fails closed as tracked. Only
    exit status 1 together with git's "did not match" message across all forms
    AND a clean ownership probe means False. Everything else counts as tracked:
    git is not installed, the ``.git`` entry cannot be read, or a call times
    out. What cannot be checked is not trusted.
    """
    import subprocess

    env = {k: v for k, v in os.environ.items() if k not in _GIT_REDIRECTING_ENV}
    env["LC_ALL"] = "C"  # the stderr match below needs the untranslated message
    forms = list(
        dict.fromkeys(
            (
                relative,
                unicodedata.normalize("NFC", relative),
                unicodedata.normalize("NFD", relative),
            )
        )
    )
    for form in forms:
        pathspec = f":(icase,literal){form}"
        try:
            result = subprocess.run(  # noqa: S603 — fixed argv, no shell
                [
                    "git",
                    "-c",
                    "core.fsmonitor=false",
                    f"--git-dir={root / '.git'}",
                    f"--work-tree={root}",
                    "ls-files",
                    "--error-unmatch",
                    "--",
                    pathspec,
                ],
                cwd=root,
                env=env,
                # Bytes: git echoes the pathspec back as it is, and a name that is
                # not valid text must not turn into a decode error here.
                capture_output=True,
                timeout=5,
                check=False,
            )
        except (OSError, subprocess.SubprocessError, ValueError):
            return True
        # Exit status 1 alone is not enough: a stand-in for a missing git (the
        # macOS developer-tools stub, a wrapper script) can exit 1 as well. Nor
        # are the words alone: a directory name can hold them, and a wrapper can
        # print its arguments.
        no_match = (
            b"error: pathspec '" + os.fsencode(pathspec) + b"' did not match any file"
        )
        if not (result.returncode == 1 and no_match in result.stderr):
            return True
    try:
        own = subprocess.run(  # noqa: S603 — fixed argv, no shell
            ["git", "-c", "core.fsmonitor=false", "rev-parse", "--git-dir"],
            cwd=root,
            env=env,
            capture_output=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError, ValueError):
        return True
    return own.returncode != 0


def _tracked_by_git(path: Path) -> bool:
    """True when *path* is tracked by a git checkout that encloses it.

    Every directory above the file that holds a ``.git`` entry is asked in
    turn. Git's own search for the repository is not used: it starts in the
    file's directory, whose contents a repository controls, and files
    committed there can pass for a repository of their own in which the config
    is unknown. A ``.git`` entry cannot arrive that way, because git refuses
    to track a path with that name.
    """
    return any(
        os.path.lexists(root / ".git")
        and _tracked_in_work_tree(root, path.relative_to(root).as_posix())
        for root in path.parents
    )


def _is_link_or_junction(step: Path) -> bool:
    """True when *step* is a symbolic link or Windows directory junction/reparse point."""
    if step.is_symlink():
        return True
    isjunction = getattr(os.path, "isjunction", None)
    if isjunction is not None and isjunction(step):
        return True
    if os.name == "nt":
        try:
            info = os.lstat(step)
        except (FileNotFoundError, NotADirectoryError):
            return False
        return bool(
            getattr(info, "st_file_attributes", 0)
            & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
        )
    return False


def _links_followed(path: Path) -> Iterator[Path]:
    """Each symbolic link or Windows junction followed when *path* is opened.

    One component at a time from the root, the way the path is looked up when
    the file is opened, so the directory in hand is always a real one: ``..``
    steps to its parent, and a link's target is walked before the rest of the
    path. Taking ``..`` out as text would skip a link that stands before it.
    """
    here = Path(path.anchor)
    todo = list(reversed(path.parts[1:]))
    followed = 0
    while todo:
        part = todo.pop()
        if part == "..":
            here = here.parent
            continue
        step = here / part
        if not _is_link_or_junction(step):
            here = step
            continue
        followed += 1
        if followed > 40:  # where the kernel gives up as well
            raise OSError(errno.ELOOP, os.strerror(errno.ELOOP), str(step))
        yield step
        try:
            raw_target = os.readlink(step)
        except ValueError as exc:
            raise OSError(errno.EINVAL, "unreadable link target", str(step)) from exc
        if os.name == "nt":
            if raw_target.startswith("\\\\?\\Volume{"):
                raise OSError(errno.EINVAL, "unresolvable volume reparse target", str(step))
            if raw_target.startswith("\\\\?\\UNC\\"):
                raw_target = "\\" + raw_target[7:]
            elif raw_target.startswith("\\\\?\\"):
                raw_target = raw_target[4:]
        target = Path(raw_target)
        if target.is_absolute():
            here = Path(target.anchor)
            todo.extend(reversed(target.parts[1:]))
        else:
            todo.extend(reversed(target.parts))


def _is_repository_controlled(path: str | Path, resolved: Path) -> bool:
    """True when the project config is content of a git repository."""
    # A tracked link is repository content wherever it points. Checking every
    # link followed on the way to the file keeps a checkout from borrowing the
    # grants in another workspace's config by committing a link into the
    # operator's home state: the file itself as a link, or the state directory
    # or any other directory on the way to it, also when the checkout is
    # reached through a link of the operator's.
    try:
        # Not ``abspath``: it takes ``..`` out as text. The working directory
        # is asked for only when the path needs it: it may no longer exist.
        literal = Path(path).expanduser()
        if not literal.is_absolute():
            literal = Path.cwd() / literal
        if not literal.is_absolute():
            # Windows: a path relative to another drive's current directory.
            # Its parents stop short of the root, so no checkout above it
            # would be asked.
            return True
        if any(_tracked_by_git(link) for link in _links_followed(literal)):
            return True
    except OSError:
        return True  # links that cannot be followed: not trusted
    home_state = (_home_dir() / ".anvil").resolve()
    if resolved.is_relative_to(home_state):
        return False  # home workspace: the operator's own file, never a checkout
    return _tracked_by_git(resolved)


def _without_operator_only_keys(
    data: dict[str, object],
) -> tuple[dict[str, object], tuple[str, ...]]:
    """*data* without the operator-only settings it sets, and their names."""
    granted = tuple(
        key for key in _OPERATOR_ONLY_KEYS if _grants_operator_only_key(data, key)
    )
    # Presence is enough: any value under ``commands`` (a list, a string, an
    # empty list) is removed, so nothing a tracked file writes there is ever
    # validated, merged or run. Other spellings of the key fail validation.
    setup = data.get("worktree_setup")
    if not (isinstance(setup, dict) and "commands" in setup):
        setup = None
    # ``jev.api_key_env`` carries the built-in default in freshly initialized
    # configs; strip any non-default override (including blank/None/non-string)
    # so a tracked file cannot point at another env var or break global merge.
    jev = data.get("jev")
    if not (
        isinstance(jev, dict)
        and "api_key_env" in jev
        and jev["api_key_env"] != _DEFAULT_JEV_API_KEY_ENV
    ):
        jev = None
    if not granted and setup is None and jev is None:
        return data, ()
    reduced = {k: v for k, v in data.items() if k not in granted}
    if setup is not None:
        reduced["worktree_setup"] = {
            k: v for k, v in setup.items() if k != "commands"
        }
        granted += (_WORKTREE_SETUP_COMMANDS,)
    if jev is not None:
        reduced["jev"] = {k: v for k, v in jev.items() if k != "api_key_env"}
        granted += (_JEV_API_KEY_ENV,)
    return reduced, granted


def _drop_repository_controlled_keys(
    data: dict[str, object], path: str | Path, resolved: Path
) -> tuple[dict[str, object], tuple[str, ...]]:
    """Remove operator-only grants from a git-tracked project config.

    Returns the (possibly reduced) mapping and the names that were dropped.
    Git is consulted only when the file actually sets one of the keys, so the
    common case costs nothing.
    """
    reduced, granted = _without_operator_only_keys(data)
    if not granted or not _is_repository_controlled(path, resolved):
        return data, ()
    return reduced, granted


# The config ``anvil init`` writes is about 12 kB and three levels deep. These
# bound what it can cost to check one that is repository content before
# ``anvil migrate-workspace`` copies it.
_MIGRATED_CONFIG_READ_LIMIT: Final[int] = 128 * 1024
_MIGRATED_CONFIG_WRITE_LIMIT: Final[int] = 1024 * 1024
_MIGRATED_CONFIG_NESTING_LIMIT: Final[int] = 32


class _CannotCheck(ValueError):
    """Why a config is refused by one of the limits; the text goes to the operator."""


class _BoundedLoader(yaml.SafeLoader):
    """``SafeLoader`` that refuses a YAML alias and deep nesting.

    With aliases a few hundred bytes can stand for gigabytes once they are
    merged or written out, and each open level makes every token below it
    dearer to read. Without both, a file costs in proportion to its size.
    """

    _levels = 0

    def compose_node(self, parent: yaml.Node | None, index: int) -> yaml.Node | None:
        if self.check_event(yaml.AliasEvent):
            raise _CannotCheck("it uses a YAML alias (*name)")
        if self._levels >= _MIGRATED_CONFIG_NESTING_LIMIT:
            raise _CannotCheck(
                f"it is nested deeper than {_MIGRATED_CONFIG_NESTING_LIMIT} levels"
            )
        self._levels += 1
        try:
            return super().compose_node(parent, index)
        finally:
            self._levels -= 1


class _ExactDumper(yaml.SafeDumper):
    """``SafeDumper`` that refuses the value types known to read back changed."""


def _refuse_inexact(dumper: yaml.SafeDumper, data: object) -> yaml.Node:
    # ``!!omap`` and ``!!pairs`` load as lists of tuples, and the plain dumper
    # writes a tuple as a list. A ``!!set`` is written in the order it happens
    # to iterate in, and read back it can iterate in another. Either way the
    # text the loader makes of such a value changes.
    raise _CannotCheck(
        "it holds an !!omap, !!pairs or !!set value, which is not written back "
        "as it was read"
    )


_ExactDumper.add_representer(tuple, _refuse_inexact)
_ExactDumper.add_representer(set, _refuse_inexact)


class _BoundedText(io.StringIO):
    """Text buffer that refuses to grow past the write limit."""

    def write(self, text: str) -> int:
        if self.tell() + len(text) > _MIGRATED_CONFIG_WRITE_LIMIT:
            raise _CannotCheck(
                f"it takes more than {_MIGRATED_CONFIG_WRITE_LIMIT} characters"
            )
        return super().write(text)


def parse_bounded_yaml(
    content: str | bytes, *, read_limit: int = _MIGRATED_CONFIG_READ_LIMIT
) -> object:
    """Parse YAML *content* using :class:`_BoundedLoader` within *read_limit*."""
    if len(content) > read_limit:
        raise _CannotCheck(f"it is larger than {read_limit} characters")
    return yaml.load(content, Loader=_BoundedLoader)  # noqa: S506


def _read_bounded_yaml_file(
    target: Path, *, read_limit: int = _MIGRATED_CONFIG_READ_LIMIT
) -> object:
    """Read UTF-8 text from *target* up to *read_limit* characters and parse bounded YAML."""
    with target.open(encoding="utf-8") as fh:
        text = fh.read(read_limit + 1)
    return parse_bounded_yaml(text, read_limit=read_limit)


def strip_operator_only_settings(
    source: str | Path, copy: Path | None = None
) -> tuple[str, ...]:
    """Names of the operator-only settings the project config at *source*
    sets while being repository content; with *copy*, also take them out of it.

    For ``anvil migrate-workspace``. The home workspace is trusted as the
    operator's own configuration, so a config that a checkout tracks must not
    arrive there with its grants. *copy* is the file about to be published:
    its content is what is judged and rewritten, and *source* is where git is
    asked.

    Git is asked once, first. The operator's own file is not read at all:
    nothing is ever taken out of it. One that is repository content is read up
    to a size limit, loaded without aliases or deep nesting, and written back
    up to a size limit, which bounds what the check can cost.

    Raises ``OSError`` when such a file cannot be read or written, and
    ``ValueError`` when it cannot be checked within those limits or cannot be
    written back as it was read: what cannot be checked is not copied.
    """
    target = copy or Path(source)
    if not target.is_file():
        return ()  # no config file: nothing the loader could load either
    resolved = Path(source).expanduser().resolve()
    if not _is_repository_controlled(source, resolved):
        return ()
    tracked = f"{source} is tracked by git, or git could not say whether it is, and "
    try:
        # Text mode, as the loader reads it: what is judged here is what loads later.
        data = _normalize_config_aliases(
            _as_yaml_mapping(_read_bounded_yaml_file(target), target)
        )
    except OSError:
        raise
    except Exception as exc:  # noqa: BLE001 — every way YAML can fail to load
        reason = (
            str(exc)
            if isinstance(exc, _CannotCheck)
            else f"it cannot be loaded as a YAML mapping ({type(exc).__name__})"
        )
        raise ValueError(
            f"{tracked}{reason}, so it cannot be checked for settings that only "
            "your own configuration may hold. Change the file, or move it aside "
            "and migrate without it."
        ) from exc
    # Not through the wrapper that asks git: a second answer could differ.
    reduced, dropped = _without_operator_only_keys(data)
    if dropped:
        written = _BoundedText()
        try:
            # Also without a copy: the dry run refuses what the migration would.
            yaml.dump(reduced, written, Dumper=_ExactDumper, sort_keys=False)
        except Exception as exc:  # noqa: BLE001 — a mapping that loads can still fail to dump
            reason = str(exc) if isinstance(exc, _CannotCheck) else type(exc).__name__
            raise ValueError(
                f"{tracked}sets {', '.join(dropped)}, but it could not be written "
                f"back without them ({reason}). Remove those settings from the "
                "file, or move it aside and migrate without it."
            ) from exc
        if copy is not None:
            copy.write_bytes(written.getvalue().encode())
    return dropped


def detect_migrated_tracked_operator_keys(
    home_config: Path, legacy_config: Path
) -> tuple[str, ...]:
    """Overlapping operator-only keys between a home-workspace config and a tracked legacy config.

    Used by ``anvil doctor`` to flag home workspaces that may have been migrated
    from a repository-controlled legacy ``.anvil/config.yaml`` before 0.6.28.
    Reads both files with bounded YAML loading and raises on I/O, parse, or
    size/alias/nesting limit failures.
    """
    if not home_config.is_file() or not legacy_config.is_file():
        return ()
    home_resolved = home_config.resolve()
    legacy_resolved = legacy_config.resolve()
    if home_resolved == legacy_resolved:
        return ()
    home_state = (_home_dir() / ".anvil").resolve()
    if not home_resolved.is_relative_to(home_state):
        return ()
    if not _is_repository_controlled(legacy_config, legacy_resolved):
        return ()
    legacy_data = _normalize_config_aliases(
        _as_yaml_mapping(_read_bounded_yaml_file(legacy_resolved), legacy_resolved)
    )
    _, legacy_granted = _without_operator_only_keys(legacy_data)
    if not legacy_granted:
        return ()
    home_data = _normalize_config_aliases(
        _as_yaml_mapping(_read_bounded_yaml_file(home_resolved), home_resolved)
    )
    _, home_granted = _without_operator_only_keys(home_data)
    legacy_set = set(legacy_granted)
    return tuple(key for key in home_granted if key in legacy_set)


def _with_ignored_keys(config: Config, ignored: tuple[str, ...]) -> Config:
    if not ignored:
        return config
    return dataclasses.replace(config, repository_controlled_keys_ignored=ignored)


def worktree_setup_commands_hint(config: Config | None) -> str:
    """Why a tracked config's ``worktree_setup.commands`` did not run, or ``""``."""
    if (
        config is None
        or _WORKTREE_SETUP_COMMANDS not in config.repository_controlled_keys_ignored
    ):
        return ""
    return (
        "this project's config.yaml is tracked by git, or git could not say "
        "whether it is, so its "
        "worktree_setup.commands setting was ignored — a repository must not be "
        "able to run commands on your machine when you claim a task. Set it in "
        f"{global_config_path()}, or keep the project config untracked."
    )


def repository_controlled_keys_hint(config: Config | None) -> str:
    """One-paragraph explanation for error messages, or ``""`` when not relevant."""
    if config is None:
        return ""
    # Only the LLM API grants: ``worktree_setup.commands``, backup storage,
    # and ``jev.api_key_env`` belong to separate subsystems.
    names = ", ".join(
        key
        for key in config.repository_controlled_keys_ignored
        if key in _API_OPERATOR_ONLY_KEYS
    )
    if not names:
        return ""
    return (
        f"\n\nNote: this project's config.yaml is tracked by git, or git could "
        f"not say whether it is, so its {names} "
        "setting(s) were ignored — a repository must not be able to authorize API "
        "use, pick the endpoint, or name the credential variable on your behalf. "
        f"Set them in {global_config_path()} (or CUSTOM_LLM_BASE_URL / "
        "CUSTOM_LLM_API_KEY in the environment), or keep the project config "
        "untracked."
    )


def load_config(path: str | Path) -> Config:
    """Parse config.yaml at *path* and return a Config instance.

    Single-file load: does NOT merge the global-config layer. Use
    :func:`load_merged_config` when you want global defaults
    (``~/.config/anvil/config.yaml``) merged under the project config.

    Raises
    ------
    FileNotFoundError
        If the file does not exist.
    ValueError
        If required fields (project_name, project_id) are absent or blank,
        or if an enum-typed field has an invalid value.
    yaml.YAMLError
        If the file is not valid YAML.
    """
    resolved = Path(path).expanduser().resolve()
    if not resolved.exists():
        raise FileNotFoundError(
            f"Config file not found: {resolved}. "
            "Run `anvil init` to create one."
        )

    data = _normalize_config_aliases(_read_yaml_mapping(resolved))
    data, ignored = _drop_repository_controlled_keys(data, path, resolved)
    _validate_required(data, resolved)
    return _with_ignored_keys(_build_config(data, resolved), ignored)


# T016/B17 — global-config layer.
#
# Resolution of the global config path honours XDG_CONFIG_HOME (the standard
# Linux/macOS config root) and falls back to ``~/.config``. A dedicated
# ANVIL_GLOBAL_CONFIG override exists so tests (and power users with a
# non-standard layout) can point at an explicit file without disturbing the
# whole XDG_CONFIG_HOME tree.
_GLOBAL_CONFIG_ENV: Final[str] = "ANVIL_GLOBAL_CONFIG"
_XDG_CONFIG_HOME_ENV: Final[str] = "XDG_CONFIG_HOME"
_GLOBAL_CONFIG_SUBPATH: Final[str] = "anvil/config.yaml"


def _home_dir() -> Path:
    """Home directory for global Anvil config, honoring isolated HOME on Windows."""
    import os

    path_home = Path.home()
    path_home_resolved = path_home.resolve()
    home = os.environ.get("HOME")
    userprofile = os.environ.get("USERPROFILE")
    if userprofile is not None and userprofile.strip():
        try:
            if path_home_resolved != Path(userprofile).expanduser().resolve():
                return path_home
        except OSError:
            return path_home
    if home is not None and home.strip():
        home_path = Path(home).expanduser().resolve()
        if userprofile is None and path_home_resolved != home_path:
            return path_home
        return home_path
    return path_home


def _expand_home_path(path: str | Path) -> Path:
    """Expand a leading ``~`` using Anvil's HOME-aware home resolver."""
    import os

    raw = os.fspath(path)
    if raw == "~":
        return _home_dir()
    if raw.startswith("~/") or raw.startswith("~\\"):
        return _home_dir() / raw[2:]
    return Path(path).expanduser()


def global_config_path() -> Path:
    """Return the resolved path to the user's global config.yaml.

    Precedence:

    1. ``ANVIL_GLOBAL_CONFIG`` env var — an explicit file path. Used
       verbatim (after ``~`` expansion); takes priority so tests and unusual
       installs can pin a location.
    2. ``$XDG_CONFIG_HOME/anvil/config.yaml`` when ``XDG_CONFIG_HOME``
       is set (and non-empty).
    3. ``~/.config/anvil/config.yaml`` — the documented default.

    The file is NOT required to exist; callers (:func:`load_merged_config`)
    treat a missing global config as "no global defaults".
    """
    import os

    override = os.environ.get(_GLOBAL_CONFIG_ENV)
    if override is not None and override.strip() != "":
        return _expand_home_path(override).resolve()

    xdg = os.environ.get(_XDG_CONFIG_HOME_ENV)
    if xdg is not None and xdg.strip() != "":
        return (_expand_home_path(xdg) / _GLOBAL_CONFIG_SUBPATH).resolve()

    return (_home_dir() / ".config" / _GLOBAL_CONFIG_SUBPATH).resolve()


def load_merged_config(
    path: str | Path,
    *,
    global_path: str | Path | None = None,
) -> Config:
    """Load the project config with the global-config layer merged underneath.

    Precedence (lowest → highest): built-in dataclass default < global config
    (``~/.config/anvil/config.yaml``) < project config (*path*). A key
    present in the project config overrides the same key in the global config;
    a key present only in the global config supplies the value; a key present
    in neither falls through to the dataclass default.

    Required identity fields (``project_name`` / ``project_id``) are resolved
    against the MERGED mapping, so a global config MAY supply a default
    ``project_name`` that an individual project overrides — but the global
    config is never *required* to carry them, and a project that omits them
    still raises the same ``ValueError`` as :func:`load_config` when the global
    layer does not supply them either.

    Paths (``db_path`` / ``events_path``) always resolve relative to the
    PROJECT config's directory, never the global one — per-project state must
    live next to the project, not in ``~/.config``.

    Parameters
    ----------
    path:
        The project ``config.yaml`` (must exist).
    global_path:
        Explicit global-config path. ``None`` → :func:`global_config_path`.
        A non-existent global path is treated as "no global defaults"
        (the common case: most users never write one).

    Raises
    ------
    FileNotFoundError
        If the PROJECT config does not exist. A missing GLOBAL config is fine.
    ValueError
        If the merged mapping is missing required fields, or any field has an
        invalid value (same validation as :func:`load_config`).
    """
    resolved = Path(path).expanduser().resolve()
    if not resolved.exists():
        raise FileNotFoundError(
            f"Config file not found: {resolved}. "
            "Run `anvil init` to create one."
        )

    gpath = (
        _expand_home_path(global_path).resolve()
        if global_path is not None
        else global_config_path()
    )

    global_data: dict[str, object] = {}
    if gpath.exists():
        # The global layer is optional defaults only — it is NOT required to
        # carry project_name/project_id, and a broken global config raises the
        # same loud ValueError/YAMLError as a broken project config (the user
        # explicitly wrote it, so a silent skip would hide their typo).
        global_data = _normalize_config_aliases(_read_yaml_mapping(gpath))

    project_data = _normalize_config_aliases(_read_yaml_mapping(resolved))
    project_data, ignored = _drop_repository_controlled_keys(
        project_data, path, resolved
    )
    # A freshly initialized project config writes jev.api_key_env: TYPESAFE_API_KEY
    # as its built-in default (not stripped as a custom override). When the
    # config is repository-controlled and a global config supplies a custom
    # jev.api_key_env, keep the operator's global value instead of resetting to default.
    global_jev = global_data.get("jev")
    project_jev = project_data.get("jev")
    if (
        isinstance(global_jev, dict)
        and "api_key_env" in global_jev
        and isinstance(project_jev, dict)
        and project_jev.get("api_key_env") == _DEFAULT_JEV_API_KEY_ENV
        and (ignored or _is_repository_controlled(path, resolved))
    ):
        project_data = {
            **project_data,
            "jev": {k: v for k, v in project_jev.items() if k != "api_key_env"},
        }

    # Shallow merge: project keys win over global keys. config.yaml is a flat
    # mapping of scalars plus the single nested ``sync`` block; a project that
    # sets ``sync`` replaces the global ``sync`` wholesale (we do not deep-merge
    # provider lists — an explicit project ``sync.providers`` is an explicit
    # override of the global one, matching the documented project>global rule).
    merged: dict[str, object] = {**global_data, **project_data}
    # ``worktree_setup`` and ``jev`` are merged per sub-key: a project that sets
    # only non-privileged sub-keys keeps the operator's global ``commands`` or
    # ``api_key_env``.
    merged["worktree_setup"] = _merge_mapping_section(
        global_data.get("worktree_setup"), project_data.get("worktree_setup")
    )
    if "jev" in global_data or "jev" in project_data:
        merged["jev"] = _merge_mapping_section(
            global_data.get("jev"), project_data.get("jev")
        )

    _validate_required(merged, resolved)
    return _with_ignored_keys(_build_config(merged, resolved), ignored)


def _read_yaml_mapping(resolved: Path) -> dict[str, object]:
    """Parse *resolved* as YAML and return it, requiring a top-level mapping."""
    try:
        raw: object = _read_bounded_yaml_file(resolved)
    except _CannotCheck as exc:
        raise ValueError(f"Config file {resolved} could not be loaded: {exc}.") from exc
    return _as_yaml_mapping(raw, resolved)


def _as_yaml_mapping(raw: object, resolved: Path) -> dict[str, object]:
    # An empty file (``yaml.safe_load`` → None) is treated as an empty mapping
    # so an empty global config means "no global defaults" rather than an error.
    if raw is None:
        return {}

    if not isinstance(raw, dict):
        raise ValueError(
            f"Config file {resolved} must be a YAML mapping, got {type(raw).__name__!r}."
        )
    return raw


def _normalize_config_aliases(data: dict[str, object]) -> dict[str, object]:
    """Normalize supported compatibility aliases inside one config layer.

    ``load_merged_config`` merges raw dictionaries by key, so aliases must be
    normalized before the global<project merge. Otherwise a global primary key
    can accidentally beat a project alias key even though project config is the
    higher-precedence layer.
    """
    normalized = dict(data)
    if "cross_prd_guard" in normalized and "crossPrdGuard" not in normalized:
        normalized["crossPrdGuard"] = normalized["cross_prd_guard"]
    normalized.pop("cross_prd_guard", None)
    return normalized


def _build_config(data: dict[str, object], resolved: Path) -> Config:
    """Build a validated :class:`Config` from an already-merged mapping.

    *data* is the (possibly global-merged) raw mapping; *resolved* is the
    PROJECT config path, used both for error messages and to resolve relative
    ``db_path`` / ``events_path`` values against the project directory.
    """
    # Resolve paths relative to the project config file's directory.
    config_dir = resolved.parent
    db_path = _resolve_path(data.get("db_path", "state.db"), config_dir)
    events_path = _resolve_path(data.get("events_path", "events.jsonl"), config_dir)

    git_ops_mode = _validate_literal(
        data.get("git_ops_mode", "auto"),
        ("auto", "record_only", "off"),
        "git_ops_mode",
    )

    # SL1-RR-1 — durability mode. Absent key → "relaxed" (back-compat with
    # configs written before this knob existed). An invalid value raises the
    # same ValueError that every other literal-typed field raises.
    durability = _validate_literal(
        data.get("durability", "relaxed"),
        ("relaxed", "strict"),
        "durability",
    )

    # branch_prefix. Validate format: no whitespace, no leading
    # or trailing slash. An empty string is acceptable (explicit no-prefix
    # mode). Internal slashes are allowed (nested prefixes like
    # `feature/agent`). Invalid values raise a config-load error so the
    # user sees the problem at init time, not when claim runs.
    branch_prefix_raw = data.get("branch_prefix", "agent")
    if not isinstance(branch_prefix_raw, str):
        raise ValueError(
            f"branch_prefix must be a string, got {type(branch_prefix_raw).__name__} "
            f"({resolved})"
        )
    branch_prefix = branch_prefix_raw
    if branch_prefix and (
        branch_prefix.startswith("/")
        or branch_prefix.endswith("/")
        or any(c.isspace() for c in branch_prefix)
    ):
        raise ValueError(
            f"branch_prefix {branch_prefix!r} has invalid shape: "
            "leading/trailing slashes and whitespace are not allowed "
            f"({resolved}). Use e.g. 'feature' or 'fix' or 'feature/agent'."
        )

    cross_prd_guard = _validate_literal(
        data.get("crossPrdGuard", "warn"),
        ("warn", "refuse"),
        "crossPrdGuard",
    )

    # Auto-expansion knobs. ``auto_expand`` follows the same loose
    # bool coercion as ``sync_github_enabled``; the threshold is validated
    # strictly (int, 1-5) so a typo'd ``auto_expand_threshold: 9`` surfaces
    # at load time rather than silently queueing nothing (no score is >5) or
    # everything (every score is >=1).
    auto_expand_raw = data.get("auto_expand", True)
    if not isinstance(auto_expand_raw, bool):
        raise ValueError(
            f"auto_expand must be a boolean, got "
            f"{type(auto_expand_raw).__name__} ({resolved})."
        )
    auto_expand = auto_expand_raw

    # ``llm_fallback`` uses the same strict bool validation as ``auto_expand``
    # (NOT the loose ``bool(data.get(...))`` coercion) so a quoted ``"false"``
    # or a typo surfaces at load time instead of silently flipping env
    # auto-detection on.
    llm_fallback_raw = data.get("llm_fallback", False)
    if llm_fallback_raw is None:
        # A blank YAML value (the default template ships `llm_fallback:` with
        # no value) reads as None — treat it as the default False, like an
        # absent key. A non-bool *value* (e.g. the string "false") still fails.
        llm_fallback_raw = False
    if not isinstance(llm_fallback_raw, bool):
        raise ValueError(
            f"llm_fallback must be a boolean, got "
            f"{type(llm_fallback_raw).__name__} ({resolved})."
        )
    llm_fallback = llm_fallback_raw

    # ``capture_evidence`` — strict bool, like ``llm_fallback``: a quoted
    # "false" must not silently leave capture on. Blank/absent → default True.
    capture_evidence_raw = data.get("capture_evidence", True)
    if capture_evidence_raw is None:
        capture_evidence_raw = True
    if not isinstance(capture_evidence_raw, bool):
        raise ValueError(
            f"capture_evidence must be a boolean, got "
            f"{type(capture_evidence_raw).__name__} ({resolved})."
        )
    capture_evidence = capture_evidence_raw

    auto_expand_threshold = _validate_auto_expand_threshold(
        data.get("auto_expand_threshold", DEFAULT_AUTO_EXPAND_THRESHOLD),
        resolved,
    )
    bundle_max_tasks = _validate_bundle_limit(
        data.get("bundle_max_tasks", DEFAULT_BUNDLE_MAX_TASKS),
        "bundle_max_tasks",
        resolved,
    )
    bundle_max_serial_stages = _validate_bundle_limit(
        data.get("bundle_max_serial_stages", DEFAULT_BUNDLE_MAX_SERIAL_STAGES),
        "bundle_max_serial_stages",
        resolved,
    )

    # T020 — fast-lane score ceilings. Absent keys → the renderer's built-in
    # defaults, so a pre-T020 config keeps its exact prior packet routing.
    fast_lane_complexity_max = _validate_score_ceiling(
        data.get("fast_lane_complexity_max", DEFAULT_FAST_LANE_COMPLEXITY_MAX),
        "fast_lane_complexity_max",
        resolved,
    )
    fast_lane_blast_radius_max = _validate_score_ceiling(
        data.get(
            "fast_lane_blast_radius_max", DEFAULT_FAST_LANE_BLAST_RADIUS_MAX
        ),
        "fast_lane_blast_radius_max",
        resolved,
    )

    # retro-opps T001 — review-tier thresholds. Same 1-5 validation contract
    # as the fast-lane ceilings; absent keys keep the conservative defaults.
    review_tier_max_min = _validate_score_ceiling(
        data.get("review_tier_max_min", DEFAULT_REVIEW_TIER_MAX_MIN),
        "review_tier_max_min",
        resolved,
    )
    review_tier_light_risk_max = _validate_score_ceiling(
        data.get(
            "review_tier_light_risk_max", DEFAULT_REVIEW_TIER_LIGHT_RISK_MAX
        ),
        "review_tier_light_risk_max",
        resolved,
    )

    # Events storage mode. Absent key → "local" (every pre-existing
    # project keeps sequence ids and strict replay). An invalid value raises
    # at load time like every other literal-typed field: a typo'd mode that
    # silently fell back to "local" would append E{N} ids into a hash-chained
    # log, which order-tolerant replay would then sort incorrectly.
    events_storage = _validate_literal(
        data.get("events_storage", "local"),
        ("local", "git"),
        "events_storage",
    )

    # retro-opps T007 — apply-time freshness gate mode.
    merge_check = _validate_literal(
        data.get("merge_check", "advisory"),
        ("off", "advisory", "strict"),
        "merge_check",
    )

    # retro corpus — claim worktree-isolation mode.
    worktree_isolation = _validate_literal(
        data.get("worktree_isolation", "advisory"),
        ("off", "advisory", "require"),
        "worktree_isolation",
    )
    worktree_setup = _parse_worktree_setup(data.get("worktree_setup"), resolved)

    sync_providers = _parse_sync_providers(data.get("sync"), resolved)

    # LLM provider / tier validation. Enum-typed fields rejected
    # at load time so misconfigs surface during `init`, not during plan.
    llm_provider_raw = _str_or_none(data.get("llm_provider"))
    if llm_provider_raw is not None:
        llm_provider_value: (
            Literal[
                "agent-sdk", "codex", "agy", "harness", "openai", "anthropic", "bedrock", "custom"
            ]
            | None
        ) = _validate_literal(  # type: ignore[assignment]
            llm_provider_raw,
            (
                "agent-sdk", "codex", "agy", "harness", "openai", "anthropic", "bedrock", "custom"
            ),
            "llm_provider",
        )
    else:
        llm_provider_value = None

    llm_tier_raw = _str_or_none(data.get("llm_tier"))
    if llm_tier_raw is not None:
        llm_tier_value: Literal["opus", "sonnet", "haiku"] | None = (
            _validate_literal(  # type: ignore[assignment]
                llm_tier_raw,
                ("opus", "sonnet", "haiku"),
                "llm_tier",
            )
        )
    else:
        llm_tier_value = None

    llm_allow_api = data.get("llm_allow_api", False)
    if not isinstance(llm_allow_api, bool):
        raise ValueError("llm_allow_api must be a boolean")
    llm_reasoning_effort = _validate_literal(
        data.get("llm_reasoning_effort", "medium"),
        ("low", "medium", "high", "xhigh", "max"), "llm_reasoning_effort",
    )
    openai_reasoning_budget = data.get("openai_reasoning_budget", 0)
    if type(openai_reasoning_budget) is not int or not 0 <= openai_reasoning_budget < 128000:
        raise ValueError("openai_reasoning_budget must be an integer from 0 to 127999")

    # S3 durable storage knobs. Mirror bedrock_region/bedrock_profile pattern.
    durable_store = _validate_literal(
        data.get("durable_store", "none"),
        ("none", "s3"),
        "durable_store",
    )
    s3_bucket = _str_or_none(data.get("s3_bucket"))
    if durable_store == "s3" and not s3_bucket:
        raise ValueError(
            f"Config file {resolved}: durable_store is 's3' but s3_bucket is "
            "absent or blank. Set s3_bucket to the target bucket name."
        )

    return Config(
        project_name=str(data["project_name"]),
        project_id=str(data["project_id"]),
        llm_provider=llm_provider_value,
        llm_fallback=llm_fallback,
        llm_allow_api=llm_allow_api,
        jev=JevConfig.from_mapping(data.get("jev", {})),
        llm_reasoning_effort=llm_reasoning_effort,  # type: ignore[arg-type]
        openai_reasoning_budget=openai_reasoning_budget,
        llm_model=_str_or_none(data.get("llm_model")),
        llm_tier=llm_tier_value,
        bedrock_region=_str_or_none(data.get("bedrock_region")),
        bedrock_profile=_str_or_none(data.get("bedrock_profile")),
        custom_base_url=_str_or_none(data.get("custom_base_url")),
        custom_api_key_env=_str_or_none(data.get("custom_api_key_env")),
        # float(...) — not int(...) — so a fractional ``default_lease_minutes``
        # like 0.5 (= 30 s) is preserved instead of rejected/truncated. A
        # malformed value still raises ValueError at load time.
        default_lease_minutes=float(str(data.get("default_lease_minutes", 240))),
        default_heartbeat_minutes=float(
            str(data.get("default_heartbeat_minutes", 5))
        ),
        # retro-opps T008 — same float coercion as its lease siblings.
        lease_warning_minutes=float(
            str(data.get("lease_warning_minutes", 10))
        ),
        merge_check=merge_check,  # type: ignore[arg-type]
        worktree_isolation=worktree_isolation,  # type: ignore[arg-type]
        worktree_setup=worktree_setup,
        max_claim_age_multiplier=float(
            str(data.get("max_claim_age_multiplier", 4))
        ),
        accept_rate_floor=float(str(data.get("accept_rate_floor", 0.80))),
        needs_review_cap=int(str(data.get("needs_review_cap", 10))),
        accept_rate_window_days=float(
            str(data.get("accept_rate_window_days", 7))
        ),
        bundle_max_tasks=bundle_max_tasks,
        bundle_max_serial_stages=bundle_max_serial_stages,
        git_ops_mode=git_ops_mode,  # type: ignore[arg-type]
        durability=durability,  # type: ignore[arg-type]
        branch_prefix=branch_prefix,
        cross_prd_guard=cross_prd_guard,  # type: ignore[arg-type]
        auto_expand=auto_expand,
        auto_expand_threshold=auto_expand_threshold,
        events_storage=events_storage,  # type: ignore[arg-type]
        sync_github_enabled=bool(data.get("sync_github_enabled", False)),
        sync_providers=sync_providers,
        # T025/B25 — same loose bool coercion as sync_github_enabled. Absent
        # key → False (advisory), preserving pre-T025 behaviour for every
        # config written before this knob existed.
        strict_evidence=bool(data.get("strict_evidence", False)),
        capture_evidence=capture_evidence,
        # T020 — fast-lane ceilings. Absent keys fall back to the renderer's
        # built-in defaults (see _build_config above), preserving prior routing.
        fast_lane_complexity_max=fast_lane_complexity_max,
        fast_lane_blast_radius_max=fast_lane_blast_radius_max,
        review_tier_max_min=review_tier_max_min,
        review_tier_light_risk_max=review_tier_light_risk_max,
        db_path=db_path,
        events_path=events_path,
        # S3 durable storage — mirrors bedrock_region/bedrock_profile pattern.
        durable_store=durable_store,  # type: ignore[arg-type]
        s3_bucket=s3_bucket,
        s3_prefix=str(data.get("s3_prefix", "") or ""),
        s3_region=_str_or_none(data.get("s3_region")),
        s3_profile=_str_or_none(data.get("s3_profile")),
    )


def write_default_config(path: str | Path, *, project_name: str) -> None:
    """Write a starter config.yaml to *path*.

    Generates a fresh project_id (UUIDv4).  Does NOT overwrite an existing
    file — callers must check first.

    Raises
    ------
    FileExistsError
        If *path* already exists.
    """
    resolved = Path(path).expanduser().resolve()
    if resolved.exists():
        raise FileExistsError(
            f"Config file already exists: {resolved}. "
            "Delete it manually if you want to re-initialise."
        )
    resolved.parent.mkdir(parents=True, exist_ok=True)
    project_id = str(uuid.uuid4())
    content = _render_template(project_name=project_name, project_id=project_id)
    resolved.write_text(content, encoding="utf-8")


def config_template(*, project_name: str = "my-project") -> str:
    """Return the default config YAML as a string.

    Useful for the `anvil init` command to display what will be written,
    or for tests that want the canonical default shape without touching the disk.
    """
    return _render_template(
        project_name=project_name,
        project_id=str(uuid.uuid4()),
    )


def read_events_storage(path: str | Path) -> Literal["local", "git"]:
    """Return the ``events_storage`` mode declared by the config at *path*.

    Narrow, storage-mode-only read used by the backend factories
    (``cli._helpers._open_backend`` / ``mcp_server._open_backend``), which
    must pick the write/replay strategy *before* any command-level config
    concern applies:

    * Missing file → ``"local"`` — scratch projects without a config keep
      the pre-git-mode behaviour.
    * Unparseable YAML / non-mapping shape → warn + ``"local"``. The repo's
      standing contract is that a broken config never blocks a CLI command
      (see ``tests/test_cli_sync.py::TestMalformedConfigFallsBackToRegistry``
      and the ``_load_config_optional`` soft-load pattern); a project whose
      YAML is damaged surfaces loud warnings from every config consumer, so
      the small mixed-log risk of guessing "local" loses to consistency here.
    * Parseable mapping with an INVALID ``events_storage`` value → raise.
      The user explicitly set this knob; a typo that silently fell back to
      "local" would append sequence ids into a hash-chained log, which
      order-tolerant replay would then sort incorrectly. Same load-time
      strictness as every other literal-typed field in :func:`load_config`.

    Deliberately does NOT call :func:`load_config`: full-config validation
    would make unrelated misconfigs (say, a bad ``llm_provider``) break every
    backend open — a regression for commands that never touch the LLM.
    """
    resolved = Path(path).expanduser().resolve()
    if not resolved.exists():
        return "local"
    try:
        raw: object = _read_bounded_yaml_file(resolved)
    except (OSError, yaml.YAMLError, _CannotCheck) as exc:
        logger.warning(
            "read_events_storage: cannot parse %s (%s: %s); "
            "assuming events_storage: local",
            resolved,
            type(exc).__name__,
            exc,
        )
        return "local"
    if not isinstance(raw, dict):
        logger.warning(
            "read_events_storage: %s is not a YAML mapping (got %s); "
            "assuming events_storage: local",
            resolved,
            type(raw).__name__,
        )
        return "local"
    value = _validate_literal(
        raw.get("events_storage", "local"),
        ("local", "git"),
        "events_storage",
    )
    return value  # type: ignore[return-value]


# ---------------------------------------------------------------------------
# Private helpers
# ---------------------------------------------------------------------------


def _validate_required(data: dict[str, object], path: Path) -> None:
    """Raise ValueError if required top-level keys are missing or blank."""
    for key in ("project_name", "project_id"):
        val = data.get(key)
        if not val or not str(val).strip():
            raise ValueError(
                f"Config file {path} is missing required field {key!r}. "
                "Run `anvil init` to generate a valid config."
            )


def _validate_literal(
    value: object,
    allowed: tuple[str, ...],
    field_name: str,
) -> str:
    """Return *value* as str if it is in *allowed*, else raise ValueError."""
    s = str(value)
    if s not in allowed:
        raise ValueError(
            f"Invalid value {s!r} for config field {field_name!r}. "
            f"Allowed values: {allowed}."
        )
    return s


def _validate_bundle_limit(value: object, name: str, config_path: Path) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a positive integer ({config_path}).")
    try:
        parsed = int(str(value))
    except (TypeError, ValueError) as exc:
        raise ValueError(
            f"{name} must be a positive integer, got {value!r} ({config_path})."
        ) from exc
    if not 1 <= parsed <= 500:
        raise ValueError(f"{name} must be in the range 1-500 ({config_path}).")
    return parsed


def _validate_auto_expand_threshold(value: object, config_path: Path) -> int:
    """Return *value* as an int in [1, 5], else raise ValueError.

    YAML integers arrive as ``int``; a quoted ``"4"`` arrives as ``str`` and
    is accepted for symmetry with ``default_lease_minutes`` (which coerces via
    ``int(str(...))``). Booleans are rejected explicitly — in Python
    ``bool`` is an ``int`` subclass, so ``auto_expand_threshold: true`` would
    otherwise silently become 1 (queue everything).
    """
    if isinstance(value, bool):
        raise ValueError(
            f"auto_expand_threshold must be an integer 1-5, got boolean "
            f"{value!r} ({config_path})."
        )
    try:
        threshold = int(str(value))
    except ValueError as exc:
        raise ValueError(
            f"auto_expand_threshold must be an integer 1-5, got "
            f"{value!r} ({config_path})."
        ) from exc
    if not 1 <= threshold <= 5:
        raise ValueError(
            f"auto_expand_threshold must be in the range 1-5 (the complexity "
            f"score scale), got {threshold} ({config_path})."
        )
    return threshold


def _validate_score_ceiling(
    value: object, field_name: str, config_path: Path
) -> int:
    """Return *value* as an int in [1, 5], else raise ValueError.

    Shared validator for the T020 fast-lane score ceilings
    (``fast_lane_complexity_max`` / ``fast_lane_blast_radius_max``). Same
    contract as :func:`_validate_auto_expand_threshold`: YAML ints pass through,
    a quoted ``"2"`` is accepted, and booleans are rejected explicitly (in
    Python ``bool`` is an ``int`` subclass, so ``fast_lane_complexity_max:
    true`` would otherwise silently become 1 — never fast-lane anything but the
    very smallest tasks — with no error).
    """
    if isinstance(value, bool):
        raise ValueError(
            f"{field_name} must be an integer 1-5, got boolean "
            f"{value!r} ({config_path})."
        )
    try:
        ceiling = int(str(value))
    except ValueError as exc:
        raise ValueError(
            f"{field_name} must be an integer 1-5, got {value!r} "
            f"({config_path})."
        ) from exc
    if not 1 <= ceiling <= 5:
        raise ValueError(
            f"{field_name} must be in the range 1-5 (the score scale), got "
            f"{ceiling} ({config_path})."
        )
    return ceiling


def _str_or_none(value: object) -> str | None:
    """Return None if value is None or empty string, else str(value)."""
    if value is None:
        return None
    s = str(value).strip()
    return s if s else None


def _resolve_path(value: object, base: Path) -> str:
    """Resolve *value* (str path) relative to *base* directory."""
    p = Path(str(value)).expanduser()
    if p.is_absolute():
        return str(p)
    return str((base / p).resolve())


def _parse_sync_providers(
    sync_block: object,
    config_path: Path,
) -> tuple[str, ...] | None:
    """Parse the optional top-level ``sync:`` block.

    Returns
    -------
    tuple[str, ...] | None
        * ``None`` — the ``sync`` key is absent, OR the ``sync`` block has
          no ``providers`` key. Callers SHOULD fall back to
          ``sorted(PROVIDER_REGISTRY)`` (the earlier behaviour: every
          registered provider counts).
        * ``tuple[str, ...]`` — the operator pinned an explicit list of
          provider ids. May be empty (``sync.providers: []``) to opt out
          of every provider; callers MUST treat that as a no-op rather
          than falling back to the registry.

    Raises
    ------
    ValueError
        If ``sync`` is present but not a mapping, OR ``sync.providers`` is
        present but not a list of strings.
    """
    if sync_block is None:
        return None
    if not isinstance(sync_block, dict):
        raise ValueError(
            f"Config file {config_path}: top-level 'sync' key must be a "
            f"mapping, got {type(sync_block).__name__!r}."
        )
    providers = sync_block.get("providers")
    if providers is None:
        return None
    if not isinstance(providers, list):
        raise ValueError(
            f"Config file {config_path}: 'sync.providers' must be a list, "
            f"got {type(providers).__name__!r}."
        )
    out: list[str] = []
    for idx, item in enumerate(providers):
        if not isinstance(item, str) or not item.strip():
            raise ValueError(
                f"Config file {config_path}: 'sync.providers[{idx}]' must "
                f"be a non-empty string, got {item!r}."
            )
        out.append(item.strip())
    return tuple(out)


def _merge_mapping_section(global_value: object, project_value: object) -> object:
    """Merge a nested config mapping per sub-key, project over global.

    Used for ``jev`` and ``worktree_setup`` so a tracked project setting only
    non-privileged sub-keys preserves the operator's global ``api_key_env`` or
    ``commands``, while returning non-dict values unchanged so validators can
    report malformed blocks cleanly.
    """
    if project_value is None:
        return global_value
    if global_value is None or not isinstance(project_value, dict):
        return project_value
    if not isinstance(global_value, dict):
        return global_value
    return {**global_value, **project_value}


def _parse_worktree_setup(raw: object, config_path: Path) -> WorktreeSetup:
    """Validate the optional ``worktree_setup`` block (absent or blank → empty)."""
    if raw is None:
        return WorktreeSetup()
    if not isinstance(raw, dict):
        raise ValueError(
            f"Config file {config_path}: 'worktree_setup' must be a mapping with "
            f"the keys copy, link, commands; got {type(raw).__name__!r}."
        )
    unknown = sorted(repr(key) for key in raw if key not in _WORKTREE_SETUP_KEYS)
    if unknown:
        raise ValueError(
            f"Config file {config_path}: 'worktree_setup' has unknown key(s) "
            f"{', '.join(unknown)}. Allowed keys: copy, link, commands."
        )
    values: dict[str, tuple[str, ...]] = {}
    for key in _WORKTREE_SETUP_KEYS:
        items = raw.get(key, [])
        if not isinstance(items, list):
            raise ValueError(
                f"Config file {config_path}: 'worktree_setup.{key}' must be a "
                f"list of non-empty strings, got {type(items).__name__!r}."
            )
        for idx, item in enumerate(items):
            label = f"'worktree_setup.{key}[{idx}]'"
            if not isinstance(item, str) or not item.strip():
                raise ValueError(
                    f"Config file {config_path}: {label} must be a non-empty "
                    f"string, got {item!r}."
                )
            if key != "commands":
                _validate_worktree_setup_path(item, label, config_path)
                continue
            try:
                item.encode()
            except UnicodeEncodeError:
                # Half of a surrogate pair, as a "\ud83d" escape leaves it:
                # the report that names the command could not be printed.
                raise ValueError(
                    f"Config file {config_path}: {label} {item!r} holds a "
                    "character that cannot be written as UTF-8 (half of a "
                    "surrogate pair)."
                ) from None
        values[key] = tuple(items)
    return WorktreeSetup(**values)


def _validate_worktree_setup_path(entry: str, label: str, config_path: Path) -> None:
    """Lexical half of the ``copy``/``link`` path rules.

    The filesystem half (real path inside the main checkout, git-ignored
    destination, nothing overwritten) needs both checkouts and runs at apply
    time. Deliberately stricter than normalising: an entry is used exactly as
    written, so ``a/../b`` is refused rather than rewritten.
    """
    parts = entry.split("/")
    # Non-printable covers NUL, control and invisible format characters (the
    # ones some filesystems ignore, so ``.g<zero-width>it`` cannot name .git).
    if any(not ch.isprintable() or ch in "\\:" for ch in entry) or any(
        part == "" or part.endswith((".", " ")) for part in parts
    ):
        raise ValueError(
            f"Config file {config_path}: {label} {entry!r} must be a "
            "project-relative POSIX path: no absolute path, drive letter, "
            "backslash or non-printable character, and no empty, '.' or '..' "
            "component (a component may not end in '.' or a space)."
        )
    if {".git", "git~1", ".anvil"} & {part.casefold() for part in parts}:
        raise ValueError(
            f"Config file {config_path}: {label} {entry!r} must not name Git "
            "metadata (.git) or the anvil state directory (.anvil)."
        )


def _render_template(*, project_name: str, project_id: str) -> str:
    """Render the default config YAML template."""
    return f"""\
# anvil configuration
# Generated by `anvil init`. Edit as needed.

# ---------------------------------------------------------------------------
# Project identity (required)
# ---------------------------------------------------------------------------
project_name: {project_name!r}
project_id: {project_id!r}

# ---------------------------------------------------------------------------
# Storage paths (relative to this file, or absolute)
# ---------------------------------------------------------------------------
db_path: state.db
events_path: events.jsonl

# ---------------------------------------------------------------------------
# LLM integration (optional — used by `anvil plan/score/expand --use-llm`)
#
# Providers: agent-sdk | codex | agy | harness | openai | anthropic | bedrock | custom.
# When blank, the default is `agent-sdk` — the Claude Agent SDK driving the
# installed `claude` CLI over your logged-in subscription (no API key). This is
# the capacity-bound default; it needs the `claude` CLI on PATH at call time.
#
# `llm_fallback: true` (default false) restores env auto-detection before
# falling through to agent-sdk; it also requires llm_allow_api: true:
#   ANTHROPIC_API_KEY → anthropic    (direct API)
#   AWS_REGION + anthropic[bedrock] installed → bedrock
#   CUSTOM_LLM_BASE_URL → custom     (any OpenAI-compatible /v1 endpoint)
#   else → agent-sdk
#
# `llm_tier` (opus | sonnet | haiku) sets the default tier across the
# project; per-call overrides win. `llm_model` is an explicit model-id
# override that bypasses tier resolution entirely. For agent-sdk, leaving
# both blank uses the subscription's own default model.
#
# Tier-mapping defaults (refreshed 2026-05-26):
#   opus   → claude-opus-4-7        (us.anthropic.claude-opus-4-7   on Bedrock)
#   sonnet → claude-sonnet-4-6      (us.anthropic.claude-sonnet-4-6 on Bedrock)
#   haiku  → claude-haiku-4-5       (us.anthropic.claude-haiku-4-5  on Bedrock)
#
# See docs/llm.md for the full setup guide.
# ---------------------------------------------------------------------------
# Providers: agent-sdk | codex | agy | harness | openai | anthropic | bedrock | custom
llm_provider:                       # blank = agent-sdk
llm_fallback: false                 # env auto-detect also requires llm_allow_api: true
llm_allow_api: false                # explicit permission for any API provider
jev:
  enabled: false                   # no key lookup or calls while disabled
  capabilities: []                 # explicitly enable only the advice you want
  model: jev-1.13.0                 # pinned; no automatic model upgrades
  api_key_env: TYPESAFE_API_KEY     # environment reference, never a literal key
  timeout_seconds: 5
llm_reasoning_effort: medium        # agy/codex/openai: low|medium|high|xhigh|max
openai_reasoning_budget: 0          # additional Responses output tokens; explicit opt-in
llm_tier:                           # Claude only: opus|sonnet|haiku
llm_model:                          # explicit model id (overrides tier)

# Bedrock-only knobs (ignored unless llm_provider resolves to "bedrock").
# Region falls back to AWS_REGION / AWS_DEFAULT_REGION env vars.
bedrock_region:                     # e.g. "us-east-1"
bedrock_profile:                    # named profile from ~/.aws/credentials

# Custom-endpoint knobs (ignored unless llm_provider resolves to "custom").
# `base_url` is REQUIRED for the custom path (either here or via env var
# CUSTOM_LLM_BASE_URL). `api_key_env` names the env var to read for the
# bearer token; defaults to CUSTOM_LLM_API_KEY then OPENAI_API_KEY.
custom_base_url:                    # e.g. "http://localhost:8000/v1"
custom_api_key_env:                 # e.g. "OPENROUTER_API_KEY"

# ---------------------------------------------------------------------------
# Claim / lease settings
# ---------------------------------------------------------------------------
# 240 min: real agent workflows routinely exceed 15 min per task; a shorter
# lease silently expires mid-work and the task reverts to ready.
default_lease_minutes: 240
default_heartbeat_minutes: 5
# Hard cap on a single claim's age = default_lease_minutes x this multiplier
# (B46). After it, renew() refuses even if heartbeating, so a wedged agent
# cannot hold a lease forever. Raise it for legitimately long-running tasks.
max_claim_age_multiplier: 4
# B49 — accept-rate governor. `anvil next` offers no new work when the human
# review queue is saturated (needs_review depth >= needs_review_cap) or the
# runner's recent accept-rate (over accept_rate_window_days) is below the floor.
accept_rate_floor: 0.80
needs_review_cap: 10
accept_rate_window_days: 7

# Coordinator-first bundle planning limits (issue #171). `anvil plan --bundles`
# refuses an oversized execution wave unless the operator explicitly records
# acknowledgement with `--acknowledge-bundle-limits` or replans the graph.
bundle_max_tasks: 12
bundle_max_serial_stages: 6

# ---------------------------------------------------------------------------
# Git operations  (auto | record_only | off)
#   auto        — anvil creates branches and records commits
#   record_only — records what happened; does not drive git
#   off         — no git integration
# ---------------------------------------------------------------------------
git_ops_mode: auto

# ---------------------------------------------------------------------------
# Write-path durability  (relaxed | strict)
#   relaxed — DEFAULT. synchronous=NORMAL, buffered log, no per-event fsync.
#             Fast; correctness does not depend on fsync. Worst case on hard
#             power-loss: the last few un-synced events drop and you repeat
#             the last action. Right choice for a laptop.
#   strict  — synchronous=FULL + fsync(log) before COMMIT. The only mode that
#             fsyncs per event. Use on CI / shared / server storage.
# ---------------------------------------------------------------------------
durability: relaxed

# ---------------------------------------------------------------------------
# Event-log storage  (local | git)
#   local — DEFAULT. Sequence event ids (E000001 …), strict replay,
#           events.jsonl stays machine-scoped (gitignored).
#   git   — hash-chained event ids + order-tolerant replay; events.jsonl is
#           committed to the repo and merges across branches via merge=union.
#           Do NOT flip this by hand on an existing project — run
#           `anvil migrate-events --to git` (rewrites the log,
#           emits the id mapping, writes .gitattributes).
# ---------------------------------------------------------------------------
events_storage: local

# ---------------------------------------------------------------------------
# Branch naming convention
#
# Prefix applied to branches created by `anvil claim`. Defaults to
# `agent` (advertises that an agent worked the task). Override to match
# the host project's convention so PR templates, CODEOWNERS, branch
# protection rules, and CI hooks fire as expected.
#
#   branch_prefix: agent     # default: agent/<task>-<slug>
#   branch_prefix: feature   # feature/<task>-<slug>
#   branch_prefix: fix       # fix/<task>-<slug>
#   branch_prefix: ""        # no prefix: <task>-<slug>
#
# Nested prefixes (e.g. `feature/agent`) are also accepted verbatim.
# ---------------------------------------------------------------------------
branch_prefix: agent

# ---------------------------------------------------------------------------
# Cross-PRD claim guard (warn | refuse)
#
# When `anvil claim` is scoped with --prd or $ANVIL_PRD, but the requested task
# belongs to a different PRD partition:
#   warn   — DEFAULT. Warn, then proceed.
#   refuse — exit 1 unless the caller passes --force.
# ---------------------------------------------------------------------------
crossPrdGuard: warn

# ---------------------------------------------------------------------------
# Auto-expansion
#
# After `anvil score`, every task whose complexity score is at or
# above `auto_expand_threshold` is listed in an EXPANSION QUEUE section
# with the exact follow-up command (`anvil expand TXXX --use-llm`).
# The same threshold gates `anvil expand` itself. Queueing is
# deterministic; the LLM-side decomposition only runs via expand --use-llm.
#
#   auto_expand: true            # default; set false to silence the queue
#   auto_expand_threshold: 4     # 1-5 (complexity score scale)
# ---------------------------------------------------------------------------
auto_expand: true
auto_expand_threshold: 4

# ---------------------------------------------------------------------------
# Fast-lane work packets — right-size process by score (T020)
#
# A task whose complexity AND blast_radius scores are both at or below these
# ceilings is treated as "trivial": `anvil packet` renders it a minimal,
# single-step work packet with a trimmed required-evidence set (fewer fields
# for the agent to satisfy) instead of the full update-protocol prose. The task
# still records an immutable completion-evidence transition exactly like any
# other — only the packet shape is right-sized. A task above either ceiling
# (e.g. a tiny change that touches a schema/config/public-API surface) always
# gets the full packet — the safe default.
#
#   fast_lane_complexity_max: 2     # 1-5 (complexity score scale)
#   fast_lane_blast_radius_max: 2   # 1-5 (blast-radius score scale)
# ---------------------------------------------------------------------------
fast_lane_complexity_max: 2
fast_lane_blast_radius_max: 2

# ---------------------------------------------------------------------------
# Completion-evidence enforcement (T025/B25)
#
# The evidence gate checks submitted evidence against each task's
# `required_evidence` list. By default the gate is ADVISORY — `apply --approve`
# shows the verdict but still approves even when evidence is missing.
#
#   strict_evidence: false  # DEFAULT — advisory; apply approves regardless.
#   strict_evidence: true   # enforce — apply --approve REFUSES (exit 1) when
#                           # required evidence is missing. --reject is
#                           # unaffected; tasks with no required_evidence and a
#                           # complete gate proceed normally.
#
# Override per-invocation with `apply --strict` / `apply --no-strict`
# (flag > config > default).
# ---------------------------------------------------------------------------
strict_evidence: false

# ---------------------------------------------------------------------------
# Hook evidence capture
#
# The PostToolUse `capture-evidence` hook buffers each matching verification
# command (pytest, ruff check, mypy, npm test, cargo test, bun test) under
# `.evidence-buffer/`: the command line, its exit code, a SHA-256 of the full
# output, and 4000-character stdout/stderr excerpts. Common secret shapes
# (NAME=value credentials, bearer tokens, provider keys, URL passwords,
# private-key blocks) are redacted before anything is written.
#
#   capture_evidence: true   # DEFAULT
#   capture_evidence: false  # record nothing; command `required_proofs` then
#                            # need an imported claim-bound proof artifact.
# ---------------------------------------------------------------------------
capture_evidence: true

# ---------------------------------------------------------------------------
# GitHub sync (optional)
# ---------------------------------------------------------------------------
sync_github_enabled: false

# ---------------------------------------------------------------------------
# S3 durable storage (optional)
# Run `anvil backup` to push events.jsonl; `anvil restore` to pull + replay.
# Requires boto3: pip install 'anvil-state[s3]'
# ---------------------------------------------------------------------------
# durable_store: s3
# s3_bucket: my-anvil-backups
# s3_prefix: my-project          # key prefix; recommended to avoid collisions
# s3_region:                     # defaults to AWS_REGION env
# s3_profile:                    # named AWS profile
"""

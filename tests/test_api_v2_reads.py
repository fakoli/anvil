"""End-to-end tests for API v2 read projections and SSE event frontier stream."""

from __future__ import annotations

import base64
import hashlib
import http.client
import json
import shutil
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

import anvil.api.reads as api_reads
import anvil.api.sse as api_sse
import anvil.web as web
from anvil.claims.manager import ClaimManager
from anvil.cli import app
from anvil.cli._helpers import _resolve_state_dir, prd_source_path
from anvil.clock import FrozenClock
from anvil.project_snapshot import ProjectSnapshotError
from anvil.read_contracts import ReadErrorCode, ReadErrorV1
from anvil.state.hashing import domain_separated_sha256
from anvil.state.models import (
    BundleStatus,
    ClaimCommandEvidenceCore,
    ClaimGitMetadata,
    EventDraft,
    TaskPriority,
    claim_command_semantic_projection,
)
from anvil.state.schema import get_schema_version
from anvil.state.sqlite import SqliteBackend
from anvil.task_actions import revise_task
from tests.test_bundle_state import _bundle_payload
from tests.test_project_snapshot import _event, _prd_payload
from tests.test_sqlite import _make_evidence_payload


def _git(repo_dir: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo_dir), *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


def _init_git_repo(repo_dir: Path) -> str:
    repo_dir.mkdir(parents=True, exist_ok=True)
    _git(repo_dir, "init", "-b", "main")
    _git(repo_dir, "config", "user.email", "test@example.test")
    _git(repo_dir, "config", "user.name", "Test User")
    (repo_dir / "README.md").write_text("# Test Repo\n", encoding="utf-8")
    _git(repo_dir, "add", "README.md")
    _git(repo_dir, "commit", "-m", "init")
    return _git(repo_dir, "rev-parse", "HEAD")


def _new_backend(state_dir: Path, repo_root: Path, clock: FrozenClock) -> SqliteBackend:
    backend = SqliteBackend(
        db_path=str(state_dir / "state.db"),
        events_path=str(state_dir / "events.jsonl"),
        clock=clock,
        project_root=str(repo_root),
    )
    backend.initialize()
    return backend


def _seed_project(backend: SqliteBackend, project_id: str, name: str) -> None:
    backend.append(
        _event(
            "project.created",
            {
                "id": project_id,
                "name": name,
                "description": f"{name} description",
                "created_at": "2026-12-07T09:00:00Z",
                "updated_at": "2026-12-07T09:00:00Z",
            },
            kind="project",
            target=project_id,
        )
    )


def _ingest_prd(
    repo_root: Path,
    state_dir: Path,
    *,
    prd_id: str,
    title: str,
    markdown: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if prd_id == "default":
        prd_path = state_dir / "prd.md"
    else:
        (state_dir / "prds").mkdir(parents=True, exist_ok=True)
        prd_path = state_dir / "prds" / f"{prd_id}.md"
    prd_path.write_text(markdown, encoding="utf-8")
    monkeypatch.chdir(repo_root)
    for args in (
        ["prd", "parse", "--prd", prd_id, "--file", str(prd_path), "--json"],
        ["prd", "review", "--prd", prd_id],
        ["prd", "review", "--prd", prd_id, "--approve"],
        ["plan", "--prd", prd_id, "--no-llm", "--json"],
    ):
        res = CliRunner().invoke(app, args)
        assert res.exit_code == 0, f"{args}: {res.output}"


def _promote_task_ready(backend: SqliteBackend, task_id: str) -> None:
    backend.append(
        _event(
            "task.status_changed",
            {"task_id": task_id, "from": "drafted", "to": "reviewed"},
            kind="task",
            target=task_id,
        )
    )
    backend.append(
        _event(
            "task.status_changed",
            {"task_id": task_id, "from": "reviewed", "to": "ready"},
            kind="task",
            target=task_id,
        )
    )


@contextmanager
def _running_v2_server(config_path: Path, *, allow_writes: bool = True, actor: str = "human"):
    server = web.make_server(
        config_path,
        port=0,
        allow_writes=allow_writes,
        actor=actor if allow_writes else None,
        sse_poll_interval=0.05,
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        thread.join(timeout=3)
        server.server_close()


def _http_get(
    server: web.WebHTTPServer,
    path: str,
    *,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, Any]]:
    conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=20)
    try:
        conn.request("GET", path, headers=headers or {})
        resp = conn.getresponse()
        body = resp.read().decode("utf-8", errors="replace")
        ctype = resp.getheader("Content-Type") or ""
        return resp.status, (json.loads(body) if "application/json" in ctype and body else {})
    finally:
        conn.close()


def _read_sse_event(
    sock: socket.socket,
    buf: bytearray,
    *,
    timeout: float = 3.0,
) -> tuple[str, str | None, dict[str, Any]]:
    sock.settimeout(timeout)
    while b"\n\n" not in buf:
        chunk = sock.recv(4096)
        if not chunk:
            raise AssertionError("SSE stream closed before next frame")
        buf.extend(chunk)
    raw_frame, _, rest = buf.partition(b"\n\n")
    buf[:] = rest
    event_name = "message"
    event_id: str | None = None
    data_lines: list[str] = []
    for line in raw_frame.decode("utf-8").splitlines():
        if line.startswith(":"):
            continue
        if line.startswith("event: "):
            event_name = line[len("event: ") :]
        elif line.startswith("id: "):
            event_id = line[len("id: ") :]
        elif line.startswith("data: "):
            data_lines.append(line[len("data: ") :])
    if not data_lines:
        return _read_sse_event(sock, buf, timeout=timeout)
    return event_name, event_id, json.loads("\n".join(data_lines))


@pytest.fixture
def multi_repo_v2_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("ANVIL_STATE_LAYOUT", raising=False)
    monkeypatch.delenv("ANVIL_ROOT", raising=False)
    monkeypatch.delenv("ANVIL_PRD", raising=False)
    clock = FrozenClock(datetime(2026, 12, 7, 10, 0, tzinfo=UTC))
    config_path = tmp_path / "web.json"

    # Repo A: revised task T001 + needs_review task T002 with git branch, secret-redacted evidence & review + named PRD 'ui'
    repo_a = tmp_path / "repo-a"
    base_sha = _init_git_repo(repo_a)
    state_a = _resolve_state_dir(repo_a)
    state_a.mkdir(parents=True, exist_ok=True)
    backend_a = _new_backend(state_a, repo_a, clock)
    _seed_project(backend_a, "proj-a", "Repo Alpha")
    backend_a.close()
    _ingest_prd(
        repo_a,
        state_a,
        prd_id="default",
        title="Default PRD",
        markdown=(
            "# Default PRD\n\n## Summary\nAlpha core.\n\n## Goals\n- Ship API v2.\n\n"
            "## Requirements\n- R001: Alpha baseline.\n\n## Open Questions\nNone identified.\n\n"
            "## Features\n\n### F001: Core\n**Requirements:** R001\nCore feature.\n\n"
            "## Tasks\n\n### T001: Baseline editable task\n**Feature:** F001\nEditable spec.\n\n"
            "**Acceptance criteria:**\n- Spec works\n\n**Verification:**\n- `pytest -q`\n\n"
            "### T002: Reviewed work with branch diff\n**Feature:** F001\nReviewable diff task.\n\n"
            "**Acceptance criteria:**\n- Diff captured\n\n**Verification:**\n- `pytest -q`\n"
        ),
        monkeypatch=monkeypatch,
    )
    _ingest_prd(
        repo_a,
        state_a,
        prd_id="ui",
        title="UI Decisions PRD",
        markdown=(
            "# UI Decisions PRD\n\n## Summary\n"
            "Theme contrast uses [NEEDS DECISION: Choose dark slate contrast ratio?].\n\n"
            "## Goals\n- Consistent theme tokens.\n\n"
            "## Requirements\n- R001: UI polish.\n\n"
            "## Open Questions\n- Which monospace fallback font should be bundled?\n\n"
            "## Features\n\n### F001: Shell\n**Requirements:** R001\nShell.\n\n"
            "## Tasks\n\n### T001: Shell layout\n**Feature:** F001\nLayout.\n\n"
            "**Acceptance criteria:**\n- Clean layout\n\n**Verification:**\n- `pytest -q`\n"
        ),
        monkeypatch=monkeypatch,
    )
    backend_a = _new_backend(state_a, repo_a, clock)

    for tid in ("T001", "T002"):
        _promote_task_ready(backend_a, tid)

    t1 = backend_a.get_task("T001")
    assert t1 is not None
    clock.advance(seconds=10)
    revise_task(
        backend_a,
        "T001",
        "human",
        expected_revision=t1.revision,
        expected_status=t1.status,
        expected_updated_at=t1.updated_at,
        title="Baseline editable task (v2)",
        priority=TaskPriority.high,
        clock=clock,
    )

    # Create git branch diff with both clean code and a secret token to test redaction
    _git(repo_a, "checkout", "-b", "agent/t002-branch")
    (repo_a / "src").mkdir()
    (repo_a / "src" / "feature.py").write_text(
        'API_KEY = "sk-proj-secret1234567890abcdef123456"\nVALUE = 42\n',
        encoding="utf-8",
    )
    _git(repo_a, "add", "src/feature.py")
    _git(repo_a, "commit", "-m", "feat: add feature")
    t2_sha = _git(repo_a, "rev-parse", "HEAD")
    _git(repo_a, "checkout", "main")

    # Claim T002 with git metadata, reject once for review history, re-claim & submit
    manager_a = ClaimManager(backend_a, clock, actor="human", project_root=repo_a)
    claim_r1 = manager_a.claim(
        "T002",
        branch="agent/t002-branch",
        worktree_path=str(repo_a),
        git_metadata=ClaimGitMetadata(
            mode="isolated",
            canonical_root=str(repo_a),
            selected_default_base_ref="main",
            selected_default_base_sha=base_sha,
            claim_start_ref="main",
            claim_start_sha=base_sha,
            branch="agent/t002-branch",
            target_path=str(repo_a),
            worktree_path=str(repo_a),
        ),
    )
    ev1 = _make_evidence_payload(evidence_id="EV_R1", claim_id=claim_r1.claim.id)
    ev1["task_id"] = "T002"
    ev1["submitted_by"] = "human"
    ev1["commit_sha"] = t2_sha
    ev1["output_excerpt"] = f"stdout ghp_0123456789abcdef0123456789abcdef012345 in {repo_a}"
    backend_a.append(
        EventDraft(
            timestamp=clock.now(),
            actor="human",
            action="evidence.submitted",
            target_kind="task",
            target_id="T002",
            payload_json=ev1,
        )
    )
    clock.advance(seconds=5)
    t2_nr = backend_a.get_task("T002")
    assert t2_nr is not None
    backend_a.close()
    monkeypatch.chdir(repo_a)
    reject_res = CliRunner().invoke(
        app,
        [
            "apply",
            "T002",
            "--reject",
            "--reviewer",
            "human",
            "--reason",
            "Needs Bearer super-secret-token-xyz redacted check",
            "--json",
        ],
    )
    assert reject_res.exit_code == 0, reject_res.output
    backend_a = _new_backend(state_a, repo_a, clock)
    manager_a = ClaimManager(backend_a, clock, actor="human", project_root=repo_a)
    _promote_task_ready(backend_a, "T002")
    claim_r2 = manager_a.claim(
        "T002",
        branch="agent/t002-branch",
        worktree_path=str(repo_a),
        git_metadata=ClaimGitMetadata(
            mode="isolated",
            canonical_root=str(repo_a),
            selected_default_base_ref="main",
            selected_default_base_sha=base_sha,
            claim_start_ref="main",
            claim_start_sha=base_sha,
            branch="agent/t002-branch",
            target_path=str(repo_a),
            worktree_path=str(repo_a),
        ),
    )
    ev2 = _make_evidence_payload(evidence_id="EV_R2", claim_id=claim_r2.claim.id)
    ev2["task_id"] = "T002"
    ev2["submitted_by"] = "human"
    ev2["commands_run"] = ["pytest -q"]
    ev2["commit_sha"] = t2_sha
    ev2["output_excerpt"] = f"bearer secret-bearer-token-999999999 clean rerun home={Path.home()}"
    proof_output = b"2 passed in 0.12s (Bearer sk-proof-secret-abcdef123456)\n"
    proof_out_sha = hashlib.sha256(proof_output).hexdigest()
    ctx2 = claim_r2.claim.attestation_context
    assert ctx2 is not None
    clock.advance(seconds=1)
    proof_core = {
        "schema_version": 1,
        "project_id": "proj-a",
        "claim_id": claim_r2.claim.id,
        "generation": claim_r2.claim.generation,
        "claimed_by": "human",
        "task_id": "T002",
        "task_revision": ctx2.task_revision,
        "prd_id": "default",
        "prd_revision": ctx2.prd_revision,
        "repository_id": ctx2.repository_id,
        "claim_start_sha": ctx2.claim_start_sha,
        "cwd_relative": ".",
        "cwd_identity": "1" * 64,
        "command_base64": base64.b64encode(b"pytest -q").decode("ascii"),
        "started_at": claim_r2.claim.created_at.isoformat().replace("+00:00", "Z"),
        "ended_at": clock.now().isoformat().replace("+00:00", "Z"),
        "exit_code": 0,
        "output_base64": base64.b64encode(proof_output).decode("ascii"),
        "output_sha256": proof_out_sha,
    }
    ev2["proofs"] = [
        {
            "kind": "claim_command",
            "command": "pytest -q",
            "exit_code": 0,
            "output_sha256": proof_out_sha,
            "captured_at": clock.now().isoformat().replace("+00:00", "Z"),
            "semantic_digest": domain_separated_sha256(
                b"anvil.command-proof.v1\0",
                claim_command_semantic_projection(
                    ClaimCommandEvidenceCore.model_validate(proof_core)
                ),
            ),
            "trust_mode": "claim_owner_self_attested",
            "issuer_id": None,
            "evidence_core": proof_core,
            "issuer": None,
        }
    ]
    backend_a.append(
        EventDraft(
            timestamp=clock.now(),
            actor="human",
            action="evidence.submitted",
            target_kind="task",
            target_id="T002",
            payload_json=ev2,
        )
    )
    backend_a.close()

    # Repo B: second repository with needs_review task + bundle
    repo_b = tmp_path / "repo-b"
    _init_git_repo(repo_b)
    state_b = _resolve_state_dir(repo_b)
    state_b.mkdir(parents=True, exist_ok=True)
    backend_b = _new_backend(state_b, repo_b, clock)
    _seed_project(backend_b, "proj-b", "Repo Beta")
    backend_b.close()
    _ingest_prd(
        repo_b,
        state_b,
        prd_id="default",
        title="Beta PRD",
        markdown=(
            "# Beta PRD\n\n## Summary\nBeta summary.\n\n## Goals\n- Ship beta.\n\n"
            "## Requirements\n- R001: Beta req.\n\n## Open Questions\nNone identified.\n\n"
            "## Features\n\n### F001: Beta Core\n**Requirements:** R001\nBeta core.\n\n"
            "## Tasks\n\n### T001: Beta reviewed task\n**Feature:** F001\nReview.\n\n"
            "**Acceptance criteria:**\n- Done\n\n**Verification:**\n- `pytest -q`\n\n"
            "### T002: Beta bundle member\n**Feature:** F001\nMember.\n\n"
            "**Acceptance criteria:**\n- Done\n\n**Verification:**\n- `pytest -q`\n"
        ),
        monkeypatch=monkeypatch,
    )
    backend_b = _new_backend(state_b, repo_b, clock)
    _promote_task_ready(backend_b, "T001")
    claim_b = ClaimManager(backend_b, clock, actor="human").claim("T001")
    ev_b = _make_evidence_payload(evidence_id="EV_B1", claim_id=claim_b.claim.id)
    ev_b["task_id"] = "T001"
    ev_b["submitted_by"] = "human"
    backend_b.append(
        EventDraft(
            timestamp=clock.now(),
            actor="human",
            action="evidence.submitted",
            target_kind="task",
            target_id="T001",
            payload_json=ev_b,
        )
    )
    backend_b.append(
        EventDraft(
            timestamp=clock.now(),
            actor="human",
            action="bundle.created",
            target_kind="bundle",
            target_id="B001",
            payload_json={
                **_bundle_payload("B001", ["T002"]),
                "prd_id": "default",
                "status": BundleStatus.planned.value,
                "created_at": clock.now().isoformat(),
                "updated_at": clock.now().isoformat(),
            },
        )
    )
    backend_b.close()

    # Repo C: enrolled cleanly, then deleted to prove inbox isolation & path hiding
    repo_c = tmp_path / "repo-broken-c"
    _init_git_repo(repo_c)
    state_c = _resolve_state_dir(repo_c)
    state_c.mkdir(parents=True, exist_ok=True)
    backend_c = _new_backend(state_c, repo_c, clock)
    _seed_project(backend_c, "proj-c", "Repo Gamma")
    backend_c.close()

    schema_v = get_schema_version()
    entry_a = web.enroll_repository(config_path, repo_a)
    entry_b = web.enroll_repository(config_path, repo_b)
    entry_c = web.enroll_repository(config_path, repo_c)
    shutil.rmtree(repo_c)

    monkeypatch.delenv("ANVIL_ROOT", raising=False)
    monkeypatch.delenv("ANVIL_PRD", raising=False)

    return {
        "tmp_path": tmp_path,
        "config_path": config_path,
        "repo_a_dir": repo_a,
        "state_a": state_a,
        "repo_b_dir": repo_b,
        "state_b": state_b,
        "repo_a": entry_a,
        "repo_b": entry_b,
        "repo_c": entry_c,
        "schema_version": schema_v,
    }


def test_v2_catalog_and_inbox_aggregate_with_repo_isolation(multi_repo_v2_env: dict[str, Any]) -> None:
    tmp_path = str(multi_repo_v2_env["tmp_path"])
    repo_a = multi_repo_v2_env["repo_a"]
    repo_b = multi_repo_v2_env["repo_b"]
    repo_c = multi_repo_v2_env["repo_c"]

    with _running_v2_server(multi_repo_v2_env["config_path"]) as server:
        status, catalog = _http_get(server, "/api/v2/catalog")
        assert status == 200
        assert catalog["api_version"] == "2.0"
        assert len(catalog["repositories"]) == 3
        assert tmp_path not in json.dumps(catalog)

        status, inbox = _http_get(server, "/api/v2/inbox")
        assert status == 200
        assert inbox["api_version"] == "2.0"
        assert inbox["summary"]["repositories_total"] == 3
        assert inbox["summary"]["repositories_ok"] == 2
        assert inbox["summary"]["repositories_failed"] == 1
        assert tmp_path not in json.dumps(inbox)

        task_keys = {(t["repository_id"], t["task_id"]) for t in inbox["tasks"]}
        assert (repo_a.id, "T002") in task_keys
        assert (repo_b.id, "T001") in task_keys
        assert all(t["revision"] >= 1 and t["has_evidence"] is True for t in inbox["tasks"])

        decision_kinds = {(d["prd_id"], d["kind"]) for d in inbox["decisions"]}
        assert ("ui", "needs_decision") in decision_kinds
        assert ("ui", "open_question") in decision_kinds

        assert len(inbox["repository_errors"]) == 1
        err = inbox["repository_errors"][0]
        assert err["repository_id"] == repo_c.id
        assert err["code"] == "repository_unavailable"
        assert tmp_path not in err["message"]


def test_v2_snapshot_inspection_prd_and_bundles(multi_repo_v2_env: dict[str, Any]) -> None:
    tmp_path = str(multi_repo_v2_env["tmp_path"])
    repo_a = multi_repo_v2_env["repo_a"]
    repo_b = multi_repo_v2_env["repo_b"]

    with _running_v2_server(multi_repo_v2_env["config_path"]) as server:
        # Snapshot includes task_revisions (v2 for revised T001) and editability metadata
        status, snap = _http_get(server, f"/api/v2/repositories/{repo_a.id}/snapshot")
        assert status == 200
        assert snap["task_revisions"]["default:T001"] == 2
        assert snap["task_editability"]["default:T001"]["editable"] is True
        assert snap["task_editability"]["default:T002"]["editable"] is False
        assert snap["snapshot"]["output_schema_id"] == "anvil.state.project-snapshot.v1"

        # Inspection returns evidence, attempt_view, preflight, reviews, and scrubbed git diff
        status, insp = _http_get(
            server, f"/api/v2/repositories/{repo_a.id}/tasks/default/T002/inspection"
        )
        assert status == 200
        assert insp["revision"] == 1
        assert insp["editable"] is False
        assert insp["evidence"]["id"] == "EV_R2"
        assert "secret-bearer-token-999999999" not in json.dumps(insp["evidence"])
        assert str(Path.home()) not in json.dumps(insp["evidence"])
        assert len(insp["evidence"]["proofs"]) == 1
        assert insp["evidence"]["proofs"][0]["kind"] == "claim_command"
        assert insp["evidence"]["proofs"][0]["command"] == "pytest -q"
        assert len(insp["attempt_view"]["current"]["evidence"]["proofs"]) == 1
        assert len(insp["reviews"]) >= 1
        assert "super-secret-token-xyz" not in json.dumps(insp["reviews"])
        assert insp["attempt_view"]["identity"]["task_id"] == "T002"
        assert "problems" in insp["evidence_preflight"]

        diff = insp["git_diff"]
        assert diff["available"] is True
        assert diff["files_changed_count"] == 1
        assert diff["files"][0]["path"] == "src/feature.py"
        assert "sk-proj-secret1234567890abcdef123456" not in diff["patch"]
        assert "[REDACTED" in diff["patch"] or "VALUE = 42" in diff["patch"]
        assert tmp_path not in json.dumps(insp)

        # Refusals never leak filesystem paths or secrets (including colon identifiers)
        status, missing_task = _http_get(
            server, f"/api/v2/repositories/{repo_a.id}/tasks/default/T999/inspection"
        )
        assert status == 404
        assert missing_task["error"]["code"] == "task_not_found"
        assert tmp_path not in json.dumps(missing_task)

        for invalid_path in (
            f"/api/v2/repositories/{repo_a.id}/tasks/default/bad..id/inspection",
            f"/api/v2/repositories/{repo_a.id}/tasks/default/other:T001/inspection",
            f"/api/v2/repositories/{repo_a.id}/tasks/ui:other/T001/inspection",
        ):
            status, bad_id = _http_get(server, invalid_path)
            assert status == 400
            assert bad_id["error"]["code"] == "invalid_identifier"
            assert tmp_path not in json.dumps(bad_id)

        # PRD document endpoint
        status, prd_doc = _http_get(server, f"/api/v2/repositories/{repo_a.id}/prds/ui")
        assert status == 200
        assert prd_doc["prd_id"] == "ui"
        assert prd_doc["content_available"] is True
        assert "Choose dark slate contrast ratio?" in (prd_doc["markdown"] or "")
        assert prd_doc["counts_by_kind"]["needs_decision"] == 1
        assert prd_doc["counts_by_kind"]["open_question"] == 1

        # Bundles endpoint works in read mode too and validates queries
        status, bundles = _http_get(
            server, f"/api/v2/repositories/{repo_b.id}/bundles?prd_id=default"
        )
        assert status == 200
        assert len(bundles["plans"]) == 1
        assert bundles["plans"][0]["bundle_id"] == "B001"

        status, bad_query = _http_get(
            server, f"/api/v2/repositories/{repo_b.id}/bundles?unknown=1"
        )
        assert status == 400
        assert bad_query["error"]["code"] == "invalid_batch_query"

        # Unknown v2 route
        status, not_found = _http_get(server, "/api/v2/does-not-exist")
        assert status == 404
        assert not_found["error"]["code"] == "not_found"


def test_v2_git_diff_truncates_large_patches(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("ANVIL_STATE_LAYOUT", raising=False)
    monkeypatch.delenv("ANVIL_ROOT", raising=False)
    monkeypatch.delenv("ANVIL_PRD", raising=False)
    clock = FrozenClock(datetime(2026, 12, 7, 11, 0, tzinfo=UTC))
    config_path = tmp_path / "web.json"
    repo_dir = tmp_path / "repo-large"
    base_sha = _init_git_repo(repo_dir)
    state_dir = _resolve_state_dir(repo_dir)
    state_dir.mkdir(parents=True, exist_ok=True)
    backend = _new_backend(state_dir, repo_dir, clock)
    _seed_project(backend, "proj-large", "Repo Large")
    backend.close()
    _ingest_prd(
        repo_dir,
        state_dir,
        prd_id="default",
        title="Large PRD",
        markdown=(
            "# Large PRD\n\n## Summary\nLarge diff test.\n\n## Goals\n- Diff cap.\n\n"
            "## Requirements\n- R001: Cap.\n\n## Open Questions\nNone identified.\n\n"
            "## Features\n\n### F001: Diff\n**Requirements:** R001\nDiff.\n\n"
            "## Tasks\n\n### T001: Large diff task\n**Feature:** F001\nBig.\n\n"
            "**Acceptance criteria:**\n- Bounded\n\n**Verification:**\n- `pytest -q`\n"
        ),
        monkeypatch=monkeypatch,
    )
    backend = _new_backend(state_dir, repo_dir, clock)
    _promote_task_ready(backend, "T001")

    _git(repo_dir, "checkout", "-b", "agent/t001-big")
    # > 80 KiB diff (> MAX_GIT_DIFF_PATCH_BYTES = 65_536)
    lines = [f"line_{i:04d} = {'x' * 70}" for i in range(1200)]
    (repo_dir / "big.py").write_text("\n".join(lines) + "\n", encoding="utf-8")
    _git(repo_dir, "add", "big.py")
    _git(repo_dir, "commit", "-m", "feat: big file")
    _git(repo_dir, "checkout", "main")

    ClaimManager(backend, clock, actor="human").claim(
        "T001",
        branch="agent/t001-big",
        worktree_path=str(repo_dir),
        git_metadata=ClaimGitMetadata(
            mode="isolated",
            canonical_root=str(repo_dir),
            selected_default_base_ref="main",
            selected_default_base_sha=base_sha,
            claim_start_ref="main",
            claim_start_sha=base_sha,
            branch="agent/t001-big",
            target_path=str(repo_dir),
            worktree_path=str(repo_dir),
        ),
    )
    backend.close()
    entry = web.enroll_repository(config_path, repo_dir)
    monkeypatch.delenv("ANVIL_ROOT", raising=False)

    with _running_v2_server(config_path) as server:
        status, insp = _http_get(
            server, f"/api/v2/repositories/{entry.id}/tasks/default/T001/inspection"
        )
        assert status == 200, insp
        diff = insp["git_diff"]
        assert diff["available"] is True
        assert diff["truncated"] is True
        assert len(diff["patch"].encode("utf-8")) <= 65_536

    # Also prove MAX_GIT_DIFF_FILES (50) bound truncates file stats when > 50 files change
    repo_many = tmp_path / "repo-many-files"
    many_base = _init_git_repo(repo_many)
    many_state = _resolve_state_dir(repo_many)
    many_state.mkdir(parents=True, exist_ok=True)
    backend_many = _new_backend(many_state, repo_many, clock)
    _seed_project(backend_many, "proj-many", "Repo Many")
    backend_many.close()
    _ingest_prd(
        repo_many,
        many_state,
        prd_id="default",
        title="Many Files PRD",
        markdown=(
            "# Many Files PRD\n\n## Summary\nMany files test.\n\n## Goals\n- File cap.\n\n"
            "## Requirements\n- R001: Cap.\n\n## Open Questions\nNone identified.\n\n"
            "## Features\n\n### F001: Many\n**Requirements:** R001\nMany.\n\n"
            "## Tasks\n\n### T001: Many files task\n**Feature:** F001\nFiles.\n\n"
            "**Acceptance criteria:**\n- Capped\n\n**Verification:**\n- `pytest -q`\n"
        ),
        monkeypatch=monkeypatch,
    )
    backend_many = _new_backend(many_state, repo_many, clock)
    _promote_task_ready(backend_many, "T001")
    _git(repo_many, "checkout", "-b", "agent/t001-many")
    (repo_many / "many").mkdir()
    for i in range(55):
        (repo_many / "many" / f"f_{i:02d}.txt").write_text(f"{i}\n", encoding="utf-8")
    _git(repo_many, "add", "many")
    _git(repo_many, "commit", "-m", "feat: 55 files")
    _git(repo_many, "checkout", "main")
    ClaimManager(backend_many, clock, actor="human").claim(
        "T001",
        branch="agent/t001-many",
        worktree_path=str(repo_many),
        git_metadata=ClaimGitMetadata(
            mode="isolated",
            canonical_root=str(repo_many),
            selected_default_base_ref="main",
            selected_default_base_sha=many_base,
            claim_start_ref="main",
            claim_start_sha=many_base,
            branch="agent/t001-many",
            target_path=str(repo_many),
            worktree_path=str(repo_many),
        ),
    )
    backend_many.close()
    many_entry = web.enroll_repository(tmp_path / "web-many.json", repo_many)
    with _running_v2_server(tmp_path / "web-many.json") as server:
        status, insp = _http_get(
            server, f"/api/v2/repositories/{many_entry.id}/tasks/default/T001/inspection"
        )
        assert status == 200, insp
        assert insp["git_diff"]["available"] is True
        assert insp["git_diff"]["files_changed_count"] == 55
        assert len(insp["git_diff"]["files"]) == 50
        assert insp["git_diff"]["truncated"] is True


def test_v2_sse_origin_host_frontier_and_capacity(multi_repo_v2_env: dict[str, Any]) -> None:
    repo_a = multi_repo_v2_env["repo_a"]
    repo_b = multi_repo_v2_env["repo_b"]
    state_a = multi_repo_v2_env["state_a"]

    with _running_v2_server(multi_repo_v2_env["config_path"]) as server:
        # Enforce exact Host / Origin / Sec-Fetch-Site allowlists
        status, _ = _http_get(
            server,
            "/api/v2/events",
            headers={"Host": f"evil.example:{server.server_port}"},
        )
        assert status == 403

        status, _ = _http_get(
            server,
            "/api/v2/events",
            headers={"Origin": "https://evil.example"},
        )
        assert status == 403

        status, _ = _http_get(
            server,
            "/api/v2/events",
            headers={"Sec-Fetch-Site": "cross-site"},
        )
        assert status == 403

        # Open unfiltered SSE stream and observe live frontier advance when events.jsonl grows
        sock = socket.create_connection(("127.0.0.1", server.server_port), timeout=5)
        try:
            req = (
                f"GET /api/v2/events HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{server.server_port}\r\n"
                f"Accept: text/event-stream\r\n\r\n"
            ).encode("ascii")
            sock.sendall(req)
            buf = bytearray()
            while b"\r\n\r\n" not in buf:
                buf.extend(sock.recv(4096))
            header_bytes, _, rest = buf.partition(b"\r\n\r\n")
            assert b"200 OK" in header_bytes
            assert b"text/event-stream" in header_bytes
            buf = bytearray(rest)

            ev_name, ev_id, hello = _read_sse_event(sock, buf)
            assert ev_name == "hello"
            assert ev_id is not None
            before_a = next(r for r in hello["repositories"] if r["repository_id"] == repo_a.id)
            assert before_a["available"] is True

            # Append one synthetic event line to Repo A's events.jsonl
            time.sleep(0.05)
            with (state_a / "events.jsonl").open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"id": "E_SSE_PING", "action": "noop"}) + "\n")

            ev_name2, ev_id2, frontier = _read_sse_event(sock, buf)
            assert ev_name2 == "frontier"
            assert ev_id2 is not None and ev_id2 != ev_id
            after_a = next(
                r for r in frontier["repositories"] if r["repository_id"] == repo_a.id
            )
            assert after_a["event_count"] == before_a["event_count"] + 1
            assert after_a["frontier_sha256"] != before_a["frontier_sha256"]
        finally:
            sock.close()

        time.sleep(0.15)

        # Repository filter query validation and scoped ?repository_id= hello stream
        status_bad_repo, bad_repo_err = _http_get(
            server, "/api/v2/events?repository_id=not-hex"
        )
        assert status_bad_repo == 400
        assert bad_repo_err["error"]["code"] == "invalid_identifier"

        sock_b = socket.create_connection(("127.0.0.1", server.server_port), timeout=5)
        try:
            sock_b.sendall(
                (
                    f"GET /api/v2/events?repository_id={repo_b.id} HTTP/1.1\r\n"
                    f"Host: 127.0.0.1:{server.server_port}\r\n\r\n"
                ).encode("ascii")
            )
            buf_b = bytearray()
            while b"\r\n\r\n" not in buf_b:
                chunk_b = sock_b.recv(4096)
                assert chunk_b, "SSE stream closed before headers"
                buf_b.extend(chunk_b)
            _, _, rest_b = buf_b.partition(b"\r\n\r\n")
            ev_b_name, _, hello_b = _read_sse_event(sock_b, bytearray(rest_b))
            assert ev_b_name == "hello"
            assert [r["repository_id"] for r in hello_b["repositories"]] == [repo_b.id]
        finally:
            sock_b.close()

        time.sleep(0.15)

        # SSE slot limit (12) returns 503 on 13th connection while REST endpoints remain 200
        open_sockets: list[socket.socket] = []
        try:
            for _ in range(12):
                s = socket.create_connection(("127.0.0.1", server.server_port), timeout=5)
                s.sendall(
                    (
                        f"GET /api/v2/events HTTP/1.1\r\n"
                        f"Host: 127.0.0.1:{server.server_port}\r\n\r\n"
                    ).encode("ascii")
                )
                b = bytearray()
                while b"\n\n" not in b:
                    chunk = s.recv(4096)
                    assert chunk, f"Unexpected EOF before SSE hello: {b!r}"
                    b.extend(chunk)
                open_sockets.append(s)

            # 13th SSE stream gets 503 too_many_connections
            status13, err13 = _http_get(server, "/api/v2/events")
            assert status13 == 503
            assert err13["error"]["code"] == "too_many_connections"

            # Normal REST requests are not starved and SSE does not consume HTTP request_slots
            acquired_slots = 0
            try:
                for _ in range(8):
                    assert server.request_slots.acquire(timeout=2)
                    acquired_slots += 1
            finally:
                for _ in range(acquired_slots):
                    server.request_slots.release()

            status_cat, _ = _http_get(server, "/api/v2/catalog")
            assert status_cat == 200
        finally:
            # Leave one socket open as context exits to prove server.shutdown() doesn't hang!
            for s in open_sockets[:-1]:
                s.close()
            # Keep open_sockets[-1] until right after _running_v2_server shutdown; close on teardown
            threading.Timer(0.2, open_sockets[-1].close).start()


def test_v2_refusal_sanitization_legacy_prd_custom_reader_and_sse_cache(
    multi_repo_v2_env: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_a = multi_repo_v2_env["repo_a"]
    state_a = multi_repo_v2_env["state_a"]
    home_dir = str(Path.home())

    # 1. Legacy-unbound PRD (content_unavailable) falls back via prd_source_path (uppercase ID -> Base32)
    backend_a = _new_backend(state_a, multi_repo_v2_env["repo_a_dir"], FrozenClock(datetime(2026, 12, 7, 12, 0, tzinfo=UTC)))
    backend_a.append(
        EventDraft(
            timestamp=datetime(2026, 12, 7, 12, 0, tzinfo=UTC),
            actor="human",
            action="prd.parsed",
            target_kind="prd",
            target_id="LegacyUI",
            payload_json={
                **_prd_payload("LegacyUI", title="Legacy UI PRD", source=None),
                "project_id": "proj-a",
            },
        )
    )
    backend_a.close()
    legacy_path = prd_source_path(state_a, "LegacyUI")
    legacy_path.parent.mkdir(parents=True, exist_ok=True)
    legacy_path.write_text(
        "# Legacy UI PRD\n\n## Summary\n"
        "Legacy fallback uses [NEEDS DECISION: Keep legacy Base32 source?].\n\n"
        "## Goals\n- Preserve legacy fallbacks.\n\n## Requirements\n- R001: Compat.\n",
        encoding="utf-8",
    )

    with _running_v2_server(multi_repo_v2_env["config_path"]) as server:
        status_legacy, doc_legacy = _http_get(
            server, f"/api/v2/repositories/{repo_a.id}/prds/LegacyUI"
        )
        assert status_legacy == 200, doc_legacy
        assert doc_legacy["content_available"] is True
        assert doc_legacy["counts_by_kind"]["needs_decision"] == 1
        assert "Keep legacy Base32 source?" in (doc_legacy["markdown"] or "")

        status_inbox, inbox = _http_get(server, "/api/v2/inbox")
        assert status_inbox == 200
        assert any(
            d["prd_id"] == "LegacyUI" and "Keep legacy Base32 source?" in d["text"]
            for d in inbox["decisions"]
        )

        # 2. ProjectSnapshotError & sqlite3.Error containing secret + home/root path scrub on refusal
        secret_leak = "sk-proj-refusal-secret-1234567890abcdef"
        path_leak = f"{home_dir}/private-dir/secrets.db"

        def _boom_attempt(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
            raise ProjectSnapshotError(
                ReadErrorV1(code=ReadErrorCode.projection_not_converged, field="projection")
            )

        monkeypatch.setattr(api_reads, "read_attempt_and_preflight", _boom_attempt)
        status_refusal, err_refusal = _http_get(
            server, f"/api/v2/repositories/{repo_a.id}/tasks/default/T002/inspection"
        )
        assert status_refusal == 502
        assert err_refusal["error"]["code"] == "projection_not_converged"
        assert home_dir not in json.dumps(err_refusal)

        def _boom_open(*_args: Any, **_kwargs: Any):
            raise sqlite3.OperationalError(f"failed opening {path_leak} token={secret_leak}")

        monkeypatch.setattr(api_reads, "query_only_transaction", _boom_open)
        status_err_inbox, inbox_err = _http_get(server, "/api/v2/inbox")
        assert status_err_inbox == 200
        dumped_err = json.dumps(inbox_err)
        assert secret_leak not in dumped_err
        assert home_dir not in dumped_err

    # 3. Custom non-native reader snapshot fallback hydrates TaskRecordV1 keys & hides actions
    custom_root = tmp_path / "custom-reader-repo"
    custom_root.mkdir()
    snapshot_doc = {
        "ok": True,
        "data": {
            "operation_id": "state.project.snapshot",
            "operation_version": 1,
            "output_schema_id": "anvil.state.project-snapshot.v1",
            "api_version": "1",
            "schema_version": get_schema_version(),
            "digest_algorithm": "sha256",
            "truncated": False,
            "snapshot_digest": "a" * 64,
            "event_cursor": {"event_count": 0, "event_frontier_sha256": "0" * 64},
            "applied_limits": {},
            "payload": {
                "project": {"project_id": "proj-custom", "name": "Custom"},
                "tasks": [
                    {
                        "prd_ref": {"prd_id": "ui"},
                        "ref": {"prd_id": "ui", "task_id": "T010"},
                        "local_id": "T010",
                    }
                ],
            },
        },
    }
    reader_script = custom_root / "custom_reader.py"
    reader_script.write_text(
        f"import json; print(json.dumps({snapshot_doc!r}))\n", encoding="utf-8"
    )
    custom_repo = web.Repository(
        id="c" * 24,
        label="Custom",
        root=str(custom_root),
        project_id="proj-custom",
        reader_argv=[sys.executable, str(reader_script)],
        reader_label="Custom",
        expected_schema_version=get_schema_version(),
    )
    snap_v2 = api_reads.build_repository_snapshot(
        custom_repo,
        allow_writes=True,
        actor="human",
        shared_reader=lambda _repo, _op, _req: {"snapshot": snapshot_doc["data"]},
    )
    assert snap_v2.task_revisions["ui:T010"] == 1
    assert snap_v2.task_editability["ui:T010"].editable is False

    # 4. FrontierTracker caches events_path across polls without repeated resolver calls
    resolve_calls = 0
    orig_resolve = api_sse.resolve_enrolled_state_dir

    def _counting_resolve(path: Path) -> Path:
        nonlocal resolve_calls
        resolve_calls += 1
        return orig_resolve(path)

    monkeypatch.setattr(api_sse, "resolve_enrolled_state_dir", _counting_resolve)
    tracker = api_sse.FrontierTracker(multi_repo_v2_env["config_path"], repository_id=repo_a.id)
    tracker.snapshot()
    first_calls = resolve_calls
    assert tracker.poll() is None
    assert tracker.poll() is None
    assert resolve_calls == first_calls

    # 5. _truncate_utf8_bytes handles interior invalid UTF-8 without quadratic drop
    mixed = b"header\xff" + (b"y" * 200) + "🚀".encode()
    clipped, was_clipped = api_reads._truncate_utf8_bytes(mixed, len(mixed) - 2)
    assert was_clipped is True
    assert clipped.startswith("header\ufffdyyyyy")
    assert len(clipped.encode("utf-8")) <= len(mixed) - 2


def test_v2_settings_and_harnesses_read_probes(
    multi_repo_v2_env: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_home = tmp_path / "settings-home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.delenv("ANVIL_GLOBAL_CONFIG", raising=False)
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-secret-do-not-leak")

    with _running_v2_server(multi_repo_v2_env["config_path"], allow_writes=False) as ro_server:
        status_ro, settings_ro = _http_get(ro_server, "/api/v2/settings")
        assert status_ro == 200
        assert settings_ro["exists"] is False
        assert settings_ro["writable"] is False
        assert settings_ro["llm_provider"] is None
        assert settings_ro["llm_allow_api"] is False
        assert settings_ro["auto_expand"] is True
        assert settings_ro["auto_expand_threshold"] == 4
        assert len(settings_ro["config_digest"]) == 64

    cfg_file = fake_home / ".config" / "anvil" / "config.yaml"
    cfg_file.parent.mkdir(parents=True, mode=0o700)
    cfg_file.write_text(
        "llm_provider: agy\nllm_allow_api: false\nllm_model: gemini-3-pro\nauto_expand_threshold: 3\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        api_reads.shutil,
        "which",
        lambda cmd: f"/fake/{cmd}" if cmd in {"agy", "claude"} else None,
    )

    with _running_v2_server(multi_repo_v2_env["config_path"], allow_writes=True) as rw_server:
        st_set, settings = _http_get(rw_server, "/api/v2/settings")
        assert st_set == 200
        assert settings["exists"] is True
        assert settings["writable"] is True
        assert settings["llm_provider"] == "agy"
        assert settings["llm_model"] == "gemini-3-pro"
        assert settings["auto_expand_threshold"] == 3

        st_har, harnesses = _http_get(rw_server, "/api/v2/harnesses")
        assert st_har == 200
        assert harnesses["active_provider"] == "agy"
        assert harnesses["llm_allow_api"] is False
        assert "sk-ant-secret-do-not-leak" not in json.dumps(harnesses)
        by_id = {h["id"]: h for h in harnesses["harnesses"]}
        assert by_id["agy"]["billing_mode"] == "subscription"
        assert by_id["agy"]["recommended"] is True
        assert by_id["agy"]["available"] is True
        assert by_id["agy"]["configured"] is True
        assert by_id["codex"]["available"] is False
        assert by_id["anthropic"]["billing_mode"] == "api_token"
        assert by_id["anthropic"]["recommended"] is False
        assert by_id["anthropic"]["available"] is False

        # Refuse symlinked global config fail-closed
        target = tmp_path / "symlink-target.yaml"
        target.write_text("llm_provider: codex\n", encoding="utf-8")
        sym_cfg = tmp_path / "sym-config.yaml"
        sym_cfg.symlink_to(target)
        monkeypatch.setenv("ANVIL_GLOBAL_CONFIG", str(sym_cfg))
        st_sym, err_sym = _http_get(rw_server, "/api/v2/settings")
        assert st_sym == 502
        assert err_sym["error"]["code"] == "unsafe_config_path"

        # Refuse path traversal in ANVIL_GLOBAL_CONFIG
        monkeypatch.setenv("ANVIL_GLOBAL_CONFIG", str(tmp_path / "nested" / ".." / "cfg.yaml"))
        st_trav, err_trav = _http_get(rw_server, "/api/v2/settings")
        assert st_trav == 502
        assert err_trav["error"]["code"] == "unsafe_config_path"

        # Refuse ancestor symlink (~/.config -> symlink)
        monkeypatch.delenv("ANVIL_GLOBAL_CONFIG", raising=False)
        sym_home = tmp_path / "sym-ancestor-home"
        sym_home.mkdir()
        real_dot_config = tmp_path / "real-dot-config"
        (real_dot_config / "anvil").mkdir(parents=True)
        (real_dot_config / "anvil" / "config.yaml").write_text(
            "llm_provider: codex\n", encoding="utf-8"
        )
        (sym_home / ".config").symlink_to(real_dot_config)
        monkeypatch.setenv("HOME", str(sym_home))
        st_anc, err_anc = _http_get(rw_server, "/api/v2/settings")
        assert st_anc == 502
        assert err_anc["error"]["code"] == "unsafe_config_path"

        # Coerce string booleans strictly and scrub hand-edited secret strings on read
        safe_home = tmp_path / "scrub-home"
        scrub_cfg = safe_home / ".config" / "anvil" / "config.yaml"
        scrub_cfg.parent.mkdir(parents=True, mode=0o700)
        scrub_cfg.write_text(
            "\n".join(
                [
                    "llm_provider: agy",
                    'llm_allow_api: "false"',
                    "auto_expand: null",
                    "llm_model: sk-ant-hand-edited-secret-1234",
                    "bedrock_profile: AKIAIOSFODNN7EXAMPLE",
                    "",
                ]
            ),
            encoding="utf-8",
        )
        monkeypatch.setenv("HOME", str(safe_home))
        st_scrub, scrubbed = _http_get(rw_server, "/api/v2/settings")
        assert st_scrub == 200
        assert scrubbed["llm_allow_api"] is False
        assert scrubbed["auto_expand"] is True
        assert scrubbed["llm_model"] is None
        assert scrubbed["bedrock_profile"] is None
        dumped_scrub = json.dumps(scrubbed)
        assert "sk-ant-hand-edited-secret-1234" not in dumped_scrub
        assert "AKIAIOSFODNN7EXAMPLE" not in dumped_scrub


def test_v2_claim_telemetry_conflicts_and_merge_check_reads(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("ANVIL_STATE_LAYOUT", raising=False)
    monkeypatch.delenv("ANVIL_ROOT", raising=False)
    monkeypatch.delenv("ANVIL_PRD", raising=False)

    clock = FrozenClock(datetime(2026, 12, 7, 10, 0, tzinfo=UTC))
    repo_dir = tmp_path / "telemetry-repo"
    _init_git_repo(repo_dir)
    (repo_dir / "Cargo.toml").write_text("[package]\nname = \"demo\"\n", encoding="utf-8")
    _git(repo_dir, "add", "Cargo.toml")
    _git(repo_dir, "commit", "-m", "add cargo manifest")

    state_dir = _resolve_state_dir(repo_dir)
    state_dir.mkdir(parents=True, exist_ok=True)
    backend = _new_backend(state_dir, repo_dir, clock)
    _seed_project(backend, "proj-tel", "Telemetry Repo")
    backend.close()

    _ingest_prd(
        repo_dir,
        state_dir,
        prd_id="default",
        title="Telemetry PRD",
        markdown=(
            "# Telemetry PRD\n\n## Summary\nTelemetry & conflicts.\n\n## Goals\n- Track leases.\n\n"
            "## Requirements\n- R001: Leases.\n\n## Open Questions\nNone.\n\n"
            "## Features\n\n### F001: Core\n**Requirements:** R001\nCore.\n\n"
            "## Tasks\n\n### T001: Primary work\n**Feature:** F001\nPrimary.\n\n"
            "**Acceptance criteria:**\n- Done\n\n**Verification:**\n- `pytest -q`\n\n"
            "### T002: Sibling work\n**Feature:** F001\nSibling.\n\n"
            "**Acceptance criteria:**\n- Done\n\n**Verification:**\n- `pytest -q`\n\n"
            "### T003: Unclaimed work\n**Feature:** F001\nUnclaimed.\n\n"
            "**Acceptance criteria:**\n- Done\n\n**Verification:**\n- `pytest -q`\n"
        ),
        monkeypatch=monkeypatch,
    )
    _ingest_prd(
        repo_dir,
        state_dir,
        prd_id="other",
        title="Other PRD",
        markdown=(
            "# Other PRD\n\n## Summary\nOther.\n\n## Goals\n- Separate.\n\n"
            "## Requirements\n- R001: Other.\n\n## Open Questions\nNone.\n\n"
            "## Features\n\n### F001: Other\n**Requirements:** R001\nOther.\n\n"
            "## Tasks\n\n### T001: Other task\n**Feature:** F001\nOther.\n\n"
            "**Acceptance criteria:**\n- Done\n\n**Verification:**\n- `pytest -q`\n"
        ),
        monkeypatch=monkeypatch,
    )

    backend = _new_backend(state_dir, repo_dir, clock)
    for tid in ("T001", "T002", "T003", "other:T001"):
        _promote_task_ready(backend, tid)

    # Persist a conflict group involving T001 and T002
    backend.append(
        _event(
            "conflict_group.upserted",
            {
                "id": "CG-T001-T002",
                "name": "Shared Cargo surface",
                "task_ids": ["T001", "T002"],
                "reason": f"Overlapping files in {repo_dir}/Cargo.toml",
            },
            kind="conflict_group",
            target="CG-T001-T002",
        )
    )

    # Create git branches for T001 and T002 with a shared surface + textual conflict
    _git(repo_dir, "checkout", "-b", "agent/t001")
    (repo_dir / "README.md").write_text("# Test Repo\nLine from T001\n", encoding="utf-8")
    (repo_dir / "Cargo.toml").write_text("[package]\nname = \"demo\"\nversion = \"0.1.1\"\n", encoding="utf-8")
    _git(repo_dir, "add", "README.md", "Cargo.toml")
    _git(repo_dir, "commit", "-m", "t001 changes")
    _git(repo_dir, "checkout", "main")

    _git(repo_dir, "checkout", "-b", "agent/t002")
    (repo_dir / "README.md").write_text("# Test Repo\nConflicting line from T002\n", encoding="utf-8")
    _git(repo_dir, "add", "README.md")
    _git(repo_dir, "commit", "-m", "t002 changes")
    _git(repo_dir, "checkout", "main")

    # Claim T001 once, record stale progress, release it, then re-claim under fakoli
    monkeypatch.setenv("ANVIL_SESSION_ID", "old-sess")
    mgr_old = ClaimManager(backend, clock, actor="old-agent", project_root=repo_dir)
    old_claim = mgr_old.claim("T001").claim
    clock.advance(seconds=15)
    backend.append(
        EventDraft(
            timestamp=clock.now(),
            actor="old-agent",
            action="progress.noted",
            target_kind="task",
            target_id="T001",
            payload_json={
                "task_id": "T001",
                "actor": "old-agent",
                "notes": "stale phase",
                "noted_at": clock.now().isoformat(),
                "phase": "stale-phase-should-not-leak",
            },
        )
    )
    clock.advance(seconds=15)
    mgr_old.release(old_claim.id, reason="hand off")

    clock.advance(seconds=30)
    monkeypatch.setenv("ANVIL_SESSION_ID", "sess-t001")
    mgr_t1 = ClaimManager(backend, clock, actor="fakoli", project_root=repo_dir)
    claim_t1 = mgr_t1.claim("T001", branch="agent/t001", expected_files=["README.md"]).claim

    # Renew T001 twice and emit two progress.noted phases
    clock.advance(seconds=60)
    backend.append(
        EventDraft(
            timestamp=clock.now(),
            actor="fakoli",
            action="progress.noted",
            target_kind="task",
            target_id="T001",
            payload_json={
                "task_id": "T001",
                "actor": "fakoli",
                "notes": "starting impl",
                "noted_at": clock.now().isoformat(),
                "phase": "implementing",
            },
        )
    )
    backend.append(
        EventDraft(
            timestamp=clock.now(),
            actor="fakoli",
            action="file_changed",
            target_kind="file",
            target_id="README.md",
            payload_json={"file": "README.md", "actor": "fakoli"},
        )
    )
    clock.advance(seconds=60)
    assert mgr_t1.renew_with_result(claim_t1.id).renewed is True
    clock.advance(seconds=60)
    backend.append(
        EventDraft(
            timestamp=clock.now(),
            actor="fakoli",
            action="progress.noted",
            target_kind="task",
            target_id="T001",
            payload_json={
                "task_id": "T001",
                "actor": "fakoli",
                "notes": "running tests",
                "noted_at": clock.now().isoformat(),
                "phase": "testing",
            },
        )
    )
    backend.append(
        EventDraft(
            timestamp=clock.now(),
            actor="fakoli",
            action="file_changed",
            target_kind="file",
            target_id="README.md",
            payload_json={"file": "README.md", "actor": "fakoli"},
        )
    )
    clock.advance(seconds=60)
    assert mgr_t1.renew_with_result(claim_t1.id).renewed is True
    latest_claim_t1 = backend.get_claim(claim_t1.id)
    assert latest_claim_t1 is not None

    # Claim T002 on sibling branch with 0 renewals
    monkeypatch.setenv("ANVIL_SESSION_ID", "sess-t002")
    mgr_t2 = ClaimManager(backend, clock, actor="codex", project_root=repo_dir)
    mgr_t2.claim("T002", branch="agent/t002")
    monkeypatch.delenv("ANVIL_SESSION_ID", raising=False)
    backend.close()

    config_path = tmp_path / "web-tel.json"
    repo_entry = web.enroll_repository(config_path, repo_dir).model_copy(
        update={
            "reader_argv": [sys.executable, "-I", "-m", "anvil.cli", "project", "snapshot", "--json"],
        }
    )
    web.save_config(config_path, web.WebConfig(repositories=[repo_entry]))

    with _running_v2_server(config_path, allow_writes=True, actor="fakoli") as server:
        # 1. Snapshot claim_telemetry
        st_snap, snap = _http_get(server, f"/api/v2/repositories/{repo_entry.id}/snapshot")
        assert st_snap == 200, snap
        telemetry = snap["claim_telemetry"]
        assert set(telemetry.keys()) == {"default:T001", "default:T002"}
        t1_tel = telemetry["default:T001"]
        assert t1_tel["claim_id"] == claim_t1.id
        assert t1_tel["claimed_by"] == "fakoli"
        assert t1_tel["session_id"] == "sess-t001"
        assert t1_tel["created_at"] == latest_claim_t1.created_at.isoformat()
        assert t1_tel["lease_expires_at"] == latest_claim_t1.lease_expires_at.isoformat()
        assert t1_tel["last_heartbeat_at"] == latest_claim_t1.last_heartbeat_at.isoformat()
        assert t1_tel["renewal_count"] == 2
        assert t1_tel["last_renewed_at"] == latest_claim_t1.last_heartbeat_at.isoformat()
        assert t1_tel["latest_progress_phase"] == "testing"

        t2_tel = telemetry["default:T002"]
        assert t2_tel["claimed_by"] == "codex"
        assert t2_tel["renewal_count"] == 0
        assert t2_tel["last_renewed_at"] is None
        assert t2_tel["latest_progress_phase"] is None

        # 2. Task inspection claim_telemetry (active vs unclaimed)
        st_insp, insp = _http_get(
            server, f"/api/v2/repositories/{repo_entry.id}/tasks/default/T001/inspection"
        )
        assert st_insp == 200
        assert insp["claim_telemetry"] == t1_tel

        st_unclaimed, insp_unclaimed = _http_get(
            server, f"/api/v2/repositories/{repo_entry.id}/tasks/default/T003/inspection"
        )
        assert st_unclaimed == 200
        assert insp_unclaimed["claim_telemetry"] is None

        # 3. Conflicts read endpoint (all + filtered by prd_id + validation errors)
        st_conf, conf = _http_get(server, f"/api/v2/repositories/{repo_entry.id}/conflicts")
        assert st_conf == 200, conf
        assert conf["count"] == 1
        assert conf["conflict_groups"][0]["id"] == "CG-T001-T002"
        assert sorted(conf["conflict_groups"][0]["active_task_ids"]) == ["T001", "T002"]
        assert str(repo_dir) not in json.dumps(conf)
        assert len(conf["active_claims"]) == 2
        assert all("worktree_path" not in item for item in conf["active_claims"])

        st_conf_other, conf_other = _http_get(
            server, f"/api/v2/repositories/{repo_entry.id}/conflicts?prd_id=other"
        )
        assert st_conf_other == 200
        assert conf_other["count"] == 0
        assert conf_other["active_claims"] == []

        st_conf_missing, _ = _http_get(
            server, f"/api/v2/repositories/{repo_entry.id}/conflicts?prd_id=does-not-exist"
        )
        assert st_conf_missing == 404

        st_conf_bad, _ = _http_get(
            server, f"/api/v2/repositories/{repo_entry.id}/conflicts?prd_id=bad:id"
        )
        assert st_conf_bad == 400

        # 4. Merge-check read endpoint (clean against main, detects sibling conflict + unclaimed 200)
        st_mc, mc = _http_get(
            server, f"/api/v2/repositories/{repo_entry.id}/tasks/default/T001/merge-check"
        )
        assert st_mc == 200, mc
        assert mc["available"] is True
        assert mc["ok"] is True
        assert mc["branch"] == "agent/t001"
        assert mc["base_ref"] == "main"
        assert mc["behind_count"] == 0
        assert mc["has_conflicts"] is False
        assert mc["siblings"]["probed"] == 1
        assert mc["siblings"]["conflicts"][0]["branch"] == "agent/t002"
        assert mc["siblings"]["conflicts"][0]["files"] == ["README.md"]

        st_mc_unclaimed, mc_unclaimed = _http_get(
            server, f"/api/v2/repositories/{repo_entry.id}/tasks/default/T003/merge-check"
        )
        assert st_mc_unclaimed == 200
        assert mc_unclaimed["available"] is False
        assert mc_unclaimed["ok"] is False

        st_mc_missing, _ = _http_get(
            server, f"/api/v2/repositories/{repo_entry.id}/tasks/default/T999/merge-check"
        )
        assert st_mc_missing == 404


def test_v2_host_diagnostics_redaction_policy_and_bounded_logs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from anvil import __version__ as anvil_version
    from anvil.api.models import ScoreJobStatusV2
    from anvil.api.score_jobs import ScoreJobManager

    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.delenv("ANVIL_STATE_LAYOUT", raising=False)
    monkeypatch.delenv("ANVIL_ROOT", raising=False)
    monkeypatch.delenv("ANVIL_PRD", raising=False)

    clock = FrozenClock(datetime(2026, 12, 7, 14, 0, tzinfo=UTC))
    native_repo = tmp_path / "native-repo"
    _init_git_repo(native_repo)
    native_state = _resolve_state_dir(native_repo)
    native_state.mkdir(parents=True, exist_ok=True)
    backend = _new_backend(native_state, native_repo, clock)
    _seed_project(backend, "proj-host", "Host Diag Repo")
    _ingest_prd(
        native_repo,
        native_state,
        prd_id="default",
        title="Host PRD",
        markdown=(
            "# Host PRD\n\n## Summary\nHost test.\n\n## Goals\n- Test host endpoint.\n\n"
            "## Requirements\n- R001: Host diagnostics.\n\n"
            "## Features\n\n### F001: Host\n**Requirements:** R001\nHost.\n\n"
            "## Tasks\n\n### T001: Sample task\n**Feature:** F001\nSample.\n\n"
            "**Acceptance criteria:**\n- Works\n\n**Verification:**\n- `pytest -q`\n"
        ),
        monkeypatch=monkeypatch,
    )
    # Append an event whose reason contains credentials, URL userinfo, and sensitive paths
    secret_reason = (
        f"Authorization: Bearer tok_secret_123456789012 "
        f"sk-abcdefghijklmnopqrstuvwxyz123456 "
        f"ghp_abcdefghijklmnopqrstuvwxyz1234 "
        f"https://alice:hunter2@example.test/pr/9 "
        f"at {native_repo}/bin/secret.py and {fake_home}/.anvil/secret "
        "and /var/private/alice/.config/anvil/keys.yaml"
    )
    backend.append(
        EventDraft(
            timestamp=clock.now(),
            actor=f"agent at {native_repo}/worker",
            action="task.status_changed",
            target_kind="task",
            target_id="T001",
            payload_json={
                "task_id": "T001",
                "from": "drafted",
                "to": "reviewed",
                "reason": secret_reason,
            },
        )
    )
    backend.close()

    custom_repo = tmp_path / "custom-repo"
    _init_git_repo(custom_repo)
    custom_state = _resolve_state_dir(custom_repo)
    custom_state.mkdir(parents=True, exist_ok=True)
    custom_backend = _new_backend(custom_state, custom_repo, clock)
    _seed_project(custom_backend, "proj-custom", "Custom Reader Repo")
    custom_backend.close()

    config_path = tmp_path / "web.json"
    native_entry = web.enroll_repository(config_path, native_repo).model_copy(
        update={
            "reader_argv": [sys.executable, "-I", "-m", "anvil.cli", "project", "snapshot", "--json"]
        }
    )
    custom_entry = web.enroll_repository(config_path, custom_repo).model_copy(
        update={
            "reader_argv": [sys.executable, "-c", "print('{}')"],
            "reader_label": "custom-reader",
        }
    )
    web.save_config(config_path, web.WebConfig(repositories=[native_entry, custom_entry]))

    # 1. Read-only mode + query param rejection
    with _running_v2_server(config_path, allow_writes=False) as ro_server:
        st_bad, err_bad = _http_get(ro_server, "/api/v2/host?limit=5")
        assert st_bad == 400 and err_bad["error"]["code"] == "invalid_request"

        st_ro, host_ro = _http_get(ro_server, "/api/v2/host")
        assert st_ro == 200, host_ro
        assert host_ro["api_version"] == "2.0"
        assert host_ro["host_label"] == web.machine_identity()["label"]
        assert host_ro["machine"] == web.machine_identity()
        assert host_ro["anvil_version"] == anvil_version
        assert host_ro["schema_version"] == get_schema_version()
        assert host_ro["enrolled_repositories"] == 2
        assert host_ro["write_policy"] == {
            "allow_writes": False,
            "actor": None,
            "mode": "read_only",
            "writable_repositories": 0,
            "read_only_repositories": 2,
            "allowed_origins_count": 0,
        }

    # 2. Read-write mode, controller + score_job + frontier logs, and strict redaction
    with _running_v2_server(config_path, allow_writes=True, actor="fakoli") as rw_server:
        score_mgr = ScoreJobManager(shutdown_event=rw_server.shutdown_event)
        with score_mgr._lock:  # noqa: SLF001
            job_id = "c" * 32
            score_mgr._order.append(job_id)  # noqa: SLF001
            score_mgr._jobs[job_id] = ScoreJobStatusV2(  # noqa: SLF001
                job_id=job_id,
                repository_id=native_entry.id,
                state="failed",
                queued_at="2026-12-07T14:05:00+00:00",
                finished_at="2026-12-07T14:05:02+00:00",
                error_code="provider_unavailable",
                error_message=(
                    f"API_KEY=secret123456 at {native_repo}/cfg.yaml "
                    f"and {fake_home}/.config/anvil/config.yaml"
                ),
            )
        rw_server.score_jobs = score_mgr
        rw_server.record_activity(
            action="api.v2.mutation",
            repository_id=native_entry.id,
            actor="fakoli",
            target=f"/api/v2/repositories/{native_entry.id}/score/preview",
            message=(
                f"POST /api/v2/repositories/{native_entry.id}/score/preview "
                f"with sk-abcdefghijklmnopqrstuvwxyz123456 at {native_repo}"
            ),
        )

        st_rw, host_rw = _http_get(rw_server, "/api/v2/host")
        assert st_rw == 200, host_rw
        assert host_rw["write_policy"] == {
            "allow_writes": True,
            "actor": "fakoli",
            "mode": "read_write",
            "writable_repositories": 1,
            "read_only_repositories": 1,
            "allowed_origins_count": 0,
        }
        sources = {entry["source"] for entry in host_rw["logs"]}
        assert {"controller", "frontier", "score_job"}.issubset(sources)
        assert any(
            entry["target"] == f"/api/v2/repositories/{native_entry.id}/score/preview"
            for entry in host_rw["logs"]
        )

        serialized = json.dumps(host_rw)
        for forbidden in (
            "tok_secret_123456789012",
            "sk-abcdefghijklmnopqrstuvwxyz123456",
            "ghp_abcdefghijklmnopqrstuvwxyz1234",
            "hunter2",
            "secret123456",
            str(native_repo),
            str(native_state),
            str(custom_repo),
            str(fake_home),
            "/var/private/alice",
        ):
            assert forbidden not in serialized, f"Leaked {forbidden!r}"

    # 3. Symlink events.jsonl is refused without crashing and oversized logs set logs_truncated
    outside_secret = tmp_path / "outside.jsonl"
    outside_secret.write_text(
        json.dumps(
            {
                "timestamp": "2026-12-07T15:00:00Z",
                "actor": "attacker",
                "action": "task.scored",
                "target_kind": "task",
                "target_id": "SYMLINK_LEAK",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    custom_events = custom_state / "events.jsonl"
    custom_events.unlink()
    custom_events.symlink_to(outside_secret)

    native_events = native_state / "events.jsonl"
    padding_line = (
        json.dumps(
            {
                "timestamp": "2026-12-07T14:10:00Z",
                "actor": "human",
                "action": "progress.noted",
                "target_kind": "task",
                "target_id": "T001",
                "payload_json": {"task_id": "T001", "phase": "x" * 256},
            }
        )
        + "\n"
    )
    with native_events.open("a", encoding="utf-8") as fh:
        for _ in range(500):
            fh.write(padding_line)

    with _running_v2_server(config_path, allow_writes=False) as edge_server:
        st_edge, host_edge = _http_get(edge_server, "/api/v2/host")
        assert st_edge == 200
        assert host_edge["logs_truncated"] is True
        assert len(host_edge["logs"]) <= 80
        assert "SYMLINK_LEAK" not in json.dumps(host_edge)
        assert any(
            entry["action"] == "frontier.unavailable" and entry["level"] == "warn"
            for entry in host_edge["logs"]
        )


def test_build_inbox_batches_prd_reads_and_validates_event_log_at_most_once_per_repo(
    multi_repo_v2_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import anvil.prd_content as prd_content_mod

    repo_a = multi_repo_v2_env["repo_a"]
    repo_a_dir = multi_repo_v2_env["repo_a_dir"]
    state_a = multi_repo_v2_env["state_a"]

    # Add two more PRDs to repo_a: one bound with decisions ('extra'), one legacy-unbound ('LegacyBatch')
    _ingest_prd(
        repo_a_dir,
        state_a,
        prd_id="extra",
        title="Extra PRD",
        markdown=(
            "# Extra PRD\n\n## Summary\n"
            "Extra uses [NEEDS DECISION: Batch extra decision?].\n\n"
            "## Goals\n- Batch parity.\n\n## Requirements\n- R001: Parity.\n\n"
            "## Features\n\n### F001: Batch\n**Requirements:** R001\nBatch.\n\n"
            "## Tasks\n\n### T001: Extra task\n**Feature:** F001\nTask.\n\n"
            "**Acceptance criteria:**\n- Works\n\n**Verification:**\n- `pytest -q`\n"
        ),
        monkeypatch=monkeypatch,
    )
    backend_a = _new_backend(
        state_a,
        repo_a_dir,
        FrozenClock(datetime(2026, 12, 7, 13, 0, tzinfo=UTC)),
    )
    backend_a.append(
        EventDraft(
            timestamp=datetime(2026, 12, 7, 13, 0, tzinfo=UTC),
            actor="human",
            action="prd.parsed",
            target_kind="prd",
            target_id="LegacyBatch",
            payload_json={
                **_prd_payload("LegacyBatch", title="Legacy Batch PRD", source=None),
                "project_id": "proj-a",
            },
        )
    )
    backend_a.close()
    legacy_path = prd_source_path(state_a, "LegacyBatch")
    legacy_path.parent.mkdir(parents=True, exist_ok=True)
    legacy_path.write_text(
        "# Legacy Batch PRD\n\n## Summary\n"
        "Fallback uses [NEEDS DECISION: Keep legacy batch fallback?].\n\n"
        "## Goals\n- Compat.\n\n## Requirements\n- R001: Compat.\n",
        encoding="utf-8",
    )

    validate_calls = 0
    verify_calls = 0
    original_validate = prd_content_mod.validate_converged_event_log
    original_verify = prd_content_mod.verify_event_log_identity

    def counted_validate(conn: Any, events_fh: Any) -> tuple[int, int, int, int]:
        nonlocal validate_calls
        validate_calls += 1
        return original_validate(conn, events_fh)

    def counted_verify(events_fh: Any, identity: tuple[int, int, int, int]) -> None:
        nonlocal verify_calls
        verify_calls += 1
        return original_verify(events_fh, identity)

    monkeypatch.setattr(prd_content_mod, "validate_converged_event_log", counted_validate)
    monkeypatch.setattr(prd_content_mod, "verify_event_log_identity", counted_verify)
    monkeypatch.setattr(
        api_reads,
        "read_prd_content",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("build_inbox must not call per-PRD read_prd_content")
        ),
    )

    config = web.load_config(multi_repo_v2_env["config_path"])
    inbox = api_reads.build_inbox(config, actor="human")

    # 2 healthy repos (repo_a has 4 PRDs, repo_b has 1 PRD) + 1 unavailable repo_c = at most 2 calls
    assert validate_calls == 2
    assert verify_calls == 2
    assert inbox.summary.repositories_total == 3
    assert inbox.summary.repositories_ok == 2
    assert inbox.summary.repositories_failed == 1
    assert {(t.repository_id, t.task_id) for t in inbox.tasks} == {
        (repo_a.id, "T002"),
        (multi_repo_v2_env["repo_b"].id, "T001"),
    }
    decision_pairs = {(d.prd_id, d.text) for d in inbox.decisions}
    assert ("ui", "Choose dark slate contrast ratio?") in decision_pairs
    assert ("extra", "Batch extra decision?") in decision_pairs
    assert ("LegacyBatch", "Keep legacy batch fallback?") in decision_pairs

    # Non-content_unavailable refusal (projection_not_converged) must NOT trigger fallback markdown read
    monkeypatch.setattr(
        prd_content_mod,
        "validate_converged_event_log",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            ProjectSnapshotError(
                ReadErrorV1(code=ReadErrorCode.projection_not_converged, field="projection")
            )
        ),
    )
    inbox_non_converged = api_reads.build_inbox(config, actor="human")
    assert inbox_non_converged.summary.repositories_ok == 2
    assert len(inbox_non_converged.tasks) == 2
    assert inbox_non_converged.decisions == []


def test_build_task_inspection_degrades_gracefully_on_attempt_limit_exceeded(
    multi_repo_v2_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from anvil.attempt_view import AttemptViewError, AttemptViewRefusal

    repo_a = multi_repo_v2_env["repo_a"]

    monkeypatch.setattr(
        api_reads,
        "read_attempt_and_preflight",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AttemptViewError(
                AttemptViewRefusal(code=ReadErrorCode.limit_exceeded, field="max_event_log_bytes")
            )
        ),
    )
    insp = api_reads.build_task_inspection(repo_a, "default", "T002", allow_writes=False, actor="human")
    assert insp.task["id"] == "T002"
    assert insp.attempt_view["degraded"] is True
    assert insp.attempt_view["degraded_code"] == "limit_exceeded"
    assert insp.evidence_preflight["degraded"] is True
    assert insp.evidence_preflight["problems"] == ["attempt_view_limit_exceeded"]
    assert insp.evidence is not None

    monkeypatch.setattr(
        api_reads,
        "read_attempt_and_preflight",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            ProjectSnapshotError(
                ReadErrorV1(code=ReadErrorCode.projection_not_converged, field="projection")
            )
        ),
    )
    with pytest.raises(api_reads.ApiV2Error) as exc_info:
        api_reads.build_task_inspection(repo_a, "default", "T002", allow_writes=False, actor="human")
    assert exc_info.value.status_code == 502
    assert exc_info.value.code == "projection_not_converged"


def test_filesystem_browse_endpoint_and_read_only_guard(
    multi_repo_v2_env: dict[str, Any], tmp_path: Path
) -> None:
    config_path = multi_repo_v2_env["config_path"]
    repo_a = multi_repo_v2_env["repo_a"]
    browse_root = tmp_path / "browse-root"
    sub_anvil = browse_root / "proj-unopened"
    sub_plain = browse_root / "plain-folder"
    _init_git_repo(sub_anvil)
    sub_plain.mkdir(parents=True)
    sub_state = _resolve_state_dir(sub_anvil)
    sub_state.mkdir(parents=True, exist_ok=True)
    sub_backend = _new_backend(sub_state, sub_anvil, FrozenClock(datetime(2026, 12, 8, 12, 0, tzinfo=UTC)))
    _seed_project(sub_backend, "proj-unopened", "Unopened Project")
    sub_backend.close()

    with _running_v2_server(config_path, allow_writes=False) as ro_server:
        st_ro, body_ro = _http_get(ro_server, f"/api/v2/filesystem/browse?path={browse_root}")
        assert st_ro == 403
        assert body_ro["error"]["code"] == "writes_disabled"

    with _running_v2_server(config_path, allow_writes=True, actor="fakoli") as rw_server:
        st_ok, body_ok = _http_get(rw_server, f"/api/v2/filesystem/browse?path={browse_root}")
        assert st_ok == 200
        assert Path(body_ok["current_path"]) == browse_root.resolve()
        by_name = {entry["name"]: entry for entry in body_ok["entries"]}
        assert by_name["proj-unopened"]["has_anvil_state"] is True
        assert by_name["proj-unopened"]["already_open"] is False
        assert by_name["plain-folder"]["has_anvil_state"] is False

        # Opened repo parent directory marks repo_a as already_open
        repo_parent = Path(repo_a.root).parent
        st_parent, body_parent = _http_get(
            rw_server, f"/api/v2/filesystem/browse?path={repo_parent}"
        )
        assert st_parent == 200
        opened_entry = next(
            e for e in body_parent["entries"] if e["name"] == Path(repo_a.root).name
        )
        assert opened_entry["has_anvil_state"] is True
        assert opened_entry["already_open"] is True

        st_missing, body_missing = _http_get(
            rw_server, f"/api/v2/filesystem/browse?path={tmp_path / 'does-not-exist'}"
        )
        assert st_missing == 404
        assert body_missing["error"]["code"] == "path_not_found"


def test_web_read_index_caching_invalidation_persistence_and_single_flight(
    multi_repo_v2_env: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from anvil.api.cache import WebReadIndex

    repo_a = multi_repo_v2_env["repo_a"]
    cache_path = tmp_path / "read-cache.sqlite"
    idx1 = WebReadIndex(cache_path)
    try:
        config = web.load_runtime_config(multi_repo_v2_env["config_path"])

        # 1. Cold build_inbox pre-warms inbox_slice AND prd:{prd_id} into persistent index
        inbox1 = api_reads.build_inbox(config, actor="human", read_index=idx1)
        assert inbox1.summary.repositories_ok == 2

        fp = idx1.compute_repo_fingerprint(repo_a)
        assert fp is not None
        assert idx1.get_bytes(repo_a.id, "prd:default", fp) is not None
        assert idx1.get_bytes(repo_a.id, "prd:ui", fp) is not None

        # Warm build_inbox must NOT touch _open_read_backend for cached repos
        monkeypatch.setattr(
            api_reads,
            "_open_read_backend",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(
                AssertionError("Warm inbox should use read_index without opening state.db")
            ),
        )
        # Keep only healthy repos so the broken repo_c isn't retried
        healthy_cfg = config.model_copy(
            update={"repositories": [r for r in config.repositories if r.id != multi_repo_v2_env["repo_c"].id]}
        )
        inbox2 = api_reads.build_inbox(healthy_cfg, actor="human", read_index=idx1)
        assert inbox2.summary.repositories_ok == 2

        # 2. Single-flight coalescing invokes compute ONCE for concurrent cold misses
        calls = 0
        barrier = threading.Barrier(3)

        def slow_compute() -> bytes:
            nonlocal calls
            calls += 1
            time.sleep(0.05)
            return b'{"coalesced":true}'

        from concurrent.futures import ThreadPoolExecutor

        def worker() -> bytes:
            barrier.wait(timeout=5)
            return idx1.get_or_compute(repo_a, "test:singleflight", slow_compute)

        with ThreadPoolExecutor(max_workers=3) as pool:
            results = list(pool.map(lambda _: worker(), range(3)))
        assert results == [b'{"coalesced":true}'] * 3
        assert calls == 1
    finally:
        idx1.close()

    # 3. Persistent SQLite index serves hits across server restarts when fingerprint matches
    idx2 = WebReadIndex(cache_path)
    try:
        recomputed = False

        def fail_compute() -> bytes:
            nonlocal recomputed
            recomputed = True
            return b'{"recomputed":true}'

        loaded = idx2.get_or_compute(repo_a, "test:singleflight", fail_compute)
        assert loaded == b'{"coalesced":true}'
        assert recomputed is False

        # Non-native external reader repos bypass cache cleanly
        ext_repo = repo_a.model_copy(update={"reader_argv": [sys.executable, "-c", "print(1)"]})
        assert idx2.compute_repo_fingerprint(ext_repo) is None

        # Explicit invalidation clears cached entries for that repo
        idx2.invalidate_repo(repo_a.id)
        recomputed_after = idx2.get_or_compute(
            repo_a, "test:singleflight", lambda: b'{"recomputed":true}'
        )
        assert recomputed_after == b'{"recomputed":true}'
    finally:
        idx2.close()


def test_frontier_tracker_detects_state_revision_tag_and_workspace_changes(
    multi_repo_v2_env: dict[str, Any], tmp_path: Path
) -> None:
    config_path = multi_repo_v2_env["config_path"]
    repo_a = multi_repo_v2_env["repo_a"]
    tracker = api_sse.FrontierTracker(config_path)
    initial = tracker.snapshot()
    state_a = next(r for r in initial.repositories if r.repository_id == repo_a.id)
    assert state_a.available is True
    assert state_a.state_revision_tag is not None
    assert tracker.poll() is None

    # Adding a workspace entry triggers poll() immediately
    extra_root = tmp_path / "extra-ws"
    _init_git_repo(extra_root)
    extra_state = _resolve_state_dir(extra_root)
    extra_state.mkdir(parents=True, exist_ok=True)
    extra_backend = _new_backend(extra_state, extra_root, FrozenClock(datetime(2026, 12, 8, 12, 0, tzinfo=UTC)))
    _seed_project(extra_backend, "extra-ws", "Extra WS")
    extra_backend.close()
    extra_repo, _ = web.upsert_web_workspace(
        config_path,
        root=extra_root,
        project_id="extra-ws",
        label="Extra WS",
        schema_version=get_schema_version(),
        source="web_ui",
    )
    changed = tracker.poll()
    assert changed is not None
    assert any(r.repository_id == extra_repo.id for r in changed.repositories)
    assert web.remove_web_workspace(config_path, extra_repo.id) == "closed"
    changed_after_close = tracker.poll()
    assert changed_after_close is not None
    assert all(r.repository_id != extra_repo.id for r in changed_after_close.repositories)


def test_zero_byte_wal_does_not_change_fingerprint_or_revision_tag(
    multi_repo_v2_env: dict[str, Any], tmp_path: Path
) -> None:
    from anvil.api.cache import WebReadIndex

    repo_a = multi_repo_v2_env["repo_a"]
    state_a = multi_repo_v2_env["state_a"]
    wal_path = state_a / "state.db-wal"
    if wal_path.exists():
        wal_path.unlink()

    idx = WebReadIndex(tmp_path / "read-cache.sqlite")
    try:
        fp_missing = idx.compute_repo_fingerprint(repo_a)
        tag_missing = api_sse._state_revision_tag(state_a)
        assert fp_missing is not None
        assert tag_missing is not None

        wal_path.write_bytes(b"")
        assert wal_path.stat().st_size == 0
        assert idx.compute_repo_fingerprint(repo_a) == fp_missing
        assert api_sse._state_revision_tag(state_a) == tag_missing

        wal_path.write_bytes(b"x" * 4096)
        assert idx.compute_repo_fingerprint(repo_a) != fp_missing
        assert api_sse._state_revision_tag(state_a) != tag_missing
    finally:
        idx.close()


def test_build_inbox_coalesces_cold_scans_and_does_not_cache_errors(
    multi_repo_v2_env: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from concurrent.futures import ThreadPoolExecutor

    from anvil.api.cache import WebReadIndex
    from anvil.api.models import InboxRepoErrorV2

    config_path = multi_repo_v2_env["config_path"]
    repo_a = multi_repo_v2_env["repo_a"]
    repo_b = multi_repo_v2_env["repo_b"]
    config = web.load_runtime_config(config_path)

    counts: dict[str, int] = {}
    counts_lock = threading.Lock()
    barrier = threading.Barrier(2)
    orig_collect = api_reads._collect_repo_inbox_slice
    fail_repo_b = True

    def counted_collect(repo, *, actor, read_index=None, fingerprint=None):
        with counts_lock:
            counts[repo.id] = counts.get(repo.id, 0) + 1
        if repo.id == repo_a.id:
            try:
                barrier.wait(timeout=2)
            except threading.BrokenBarrierError:
                pass
        if repo.id == repo_b.id and fail_repo_b:
            return None, InboxRepoErrorV2(
                repository_id=repo.id,
                repository_label=repo.label,
                code="busy",
                message="Repository state is temporarily busy; retry shortly.",
            )
        return orig_collect(repo, actor=actor, read_index=read_index, fingerprint=fingerprint)

    monkeypatch.setattr(api_reads, "_collect_repo_inbox_slice", counted_collect)

    idx = WebReadIndex(tmp_path / "inbox-cache.sqlite")
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(api_reads.build_inbox, config, actor="fakoli", read_index=idx)
            f2 = pool.submit(api_reads.build_inbox, config, actor="fakoli", read_index=idx)
            r1 = f1.result(timeout=10)
            r2 = f2.result(timeout=10)
        assert counts[repo_a.id] == 1
        err_ids_1 = {e.repository_id: e.code for e in r1.repository_errors}
        err_ids_2 = {e.repository_id: e.code for e in r2.repository_errors}
        assert err_ids_1.get(repo_b.id) == "busy"
        assert err_ids_2.get(repo_b.id) == "busy"

        fail_repo_b = False
        r3 = api_reads.build_inbox(config, actor="fakoli", read_index=idx)
        assert repo_b.id not in {e.repository_id for e in r3.repository_errors}
        assert counts[repo_a.id] == 1
        assert counts[repo_b.id] >= 2
    finally:
        idx.close()

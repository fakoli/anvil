"""End-to-end tests for API v2 mutations, CAS revisions, preview/confirm, locks, and guards."""

from __future__ import annotations

import http.client
import json
import socket
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from typer.testing import CliRunner

import anvil.web as web
import anvil.web_actions as web_actions
from anvil.cli import app
from anvil.cli._helpers import _resolve_state_dir, prd_source_path
from anvil.clock import FrozenClock
from anvil.state.models import ClaimStatus, EventDraft
from anvil.state.schema import get_schema_version
from anvil.state.sqlite import SqliteBackend
from tests.test_bundle_state import _bundle_payload
from tests.test_project_snapshot import _event
from tests.test_sqlite import _make_evidence_payload


def _git(repo_dir: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo_dir), *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


def _init_git_repo(repo_dir: Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    _git(repo_dir, "init", "-b", "main")
    _git(repo_dir, "config", "user.email", "test@example.test")
    _git(repo_dir, "config", "user.name", "Test User")
    (repo_dir / "README.md").write_text("# Test Repo\n", encoding="utf-8")
    _git(repo_dir, "add", "README.md")
    _git(repo_dir, "commit", "-m", "init")


def _new_backend(state_dir: Path, repo_root: Path, clock: FrozenClock) -> SqliteBackend:
    backend = SqliteBackend(
        db_path=str(state_dir / "state.db"),
        events_path=str(state_dir / "events.jsonl"),
        clock=clock,
        project_root=str(repo_root),
    )
    backend.initialize()
    return backend


def _sample_prd_markdown(
    *,
    title: str = "Primary Campaign",
    summary: str = "First-principles API v2 campaign.",
    decision_line: str | None = None,
) -> str:
    decision_block = f"\n{decision_line}\n" if decision_line else ""
    return (
        f"# {title}\n\n"
        f"## Summary\n\n{summary}{decision_block}\n\n"
        "## Goals\n\n- Deliver reliable mutations\n\n"
        "## Requirements\n\n- R001: Support CAS task revisions\n\n"
        "## Features\n\n### F001: API v2 Writes\n**Requirements:** R001\nMutation layer.\n\n"
        "## Tasks\n\n### T001: Editable draft task\n**Feature:** F001\nBaseline task.\n\n"
        "**Acceptance criteria:**\n- Reject stale expected_revision with 409\n\n"
        "**Verification:**\n- `pytest -q`\n"
    )


def _seed_workspace(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    decision_line: str | None = " Engine uses [NEEDS DECISION: Choose persistence engine?].",
) -> dict[str, Any]:
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    for var in ("ANVIL_STATE_LAYOUT", "ANVIL_ROOT", "ANVIL_PRD"):
        monkeypatch.delenv(var, raising=False)

    repo_root = tmp_path / "repo"
    _init_git_repo(repo_root)
    monkeypatch.chdir(repo_root)

    res_init = CliRunner().invoke(app, ["init", "--name", "Write Test Repo"])
    assert res_init.exit_code == 0, res_init.output
    state_dir = _resolve_state_dir(repo_root)

    default_md = _sample_prd_markdown(decision_line=decision_line)
    (state_dir / "prd.md").write_text(default_md, encoding="utf-8")
    for args in (
        ["prd", "parse", "--prd", "prd", "--json"],
        ["prd", "review", "--prd", "prd"],
        ["prd", "review", "--prd", "prd", "--approve"],
        ["plan", "--prd", "prd", "--no-llm", "--json"],
    ):
        res = CliRunner().invoke(app, args)
        assert res.exit_code == 0, f"{args}: {res.output}"

    # Add a secondary draft PRD with an unresolved decision to exercise PRD preview/confirm flow.
    named_prd_id = "v2-spec"
    named_path = prd_source_path(state_dir, named_prd_id)
    named_path.parent.mkdir(parents=True, exist_ok=True)
    named_path.write_text(
        _sample_prd_markdown(
            title="V2 Draft PRD",
            summary="Named PRD starting in draft status.",
            decision_line=" Lock uses [NEEDS DECISION: Confirm lock semantics?].",
        ),
        encoding="utf-8",
    )
    res_named = CliRunner().invoke(app, ["prd", "parse", "--prd", named_prd_id, "--json"])
    assert res_named.exit_code == 0, res_named.output

    clock = FrozenClock(datetime(2026, 12, 7, 11, 0, tzinfo=UTC))
    backend = _new_backend(state_dir, repo_root, clock)
    try:
        project = backend.get_project()
        assert project is not None
        tasks = backend.list_tasks(prd_id="default")
        assert tasks
        primary_task_id = tasks[0].id
        # Add a second task so duplicate closure / cross-target checks have two tasks.
        secondary_task_id = "T099"
        backend.append(
            _event(
                "task.created",
                {
                    "id": secondary_task_id,
                    "prd_id": "default",
                    "feature_id": "F001",
                    "title": "Secondary task",
                    "description": "Ready task for transitions and lock tests.",
                    "priority": "medium",
                    "task_type": "feature",
                    "dependencies": [],
                    "conflict_groups": [],
                    "acceptance_criteria": ["Criterion 1"],
                    "implementation_notes": [],
                    "verification": {
                        "commands": ["echo ok"],
                        "manual_steps": [],
                        "required_evidence": [],
                    },
                    "likely_files": ["bin/src/anvil/web.py"],
                    "created_at": "2026-12-07T11:00:00Z",
                    "updated_at": "2026-12-07T11:00:00Z",
                },
                kind="task",
                target=secondary_task_id,
            )
        )
        for from_st, to_st in (
            ("proposed", "drafted"),
            ("drafted", "reviewed"),
            ("reviewed", "ready"),
        ):
            backend.append(
                _event(
                    "task.status_changed",
                    {"task_id": secondary_task_id, "from": from_st, "to": to_st},
                    kind="task",
                    target=secondary_task_id,
                )
            )
        # Add a third task in needs_review with valid completion evidence for approve/reject tests.
        review_task_id = "T098"
        backend.append(
            _event(
                "task.created",
                {
                    "id": review_task_id,
                    "prd_id": "default",
                    "feature_id": "F001",
                    "title": "Review-ready task",
                    "description": "Task awaiting human approval.",
                    "priority": "high",
                    "task_type": "feature",
                    "dependencies": [],
                    "conflict_groups": [],
                    "acceptance_criteria": ["All checks pass"],
                    "implementation_notes": [],
                    "verification": {
                        "commands": ["echo verified"],
                        "manual_steps": [],
                        "required_evidence": [],
                    },
                    "likely_files": ["README.md"],
                    "created_at": "2026-12-07T11:00:00Z",
                    "updated_at": "2026-12-07T11:00:00Z",
                },
                kind="task",
                target=review_task_id,
            )
        )
        for from_st, to_st in (
            ("proposed", "drafted"),
            ("drafted", "reviewed"),
            ("reviewed", "ready"),
        ):
            backend.append(
                _event(
                    "task.status_changed",
                    {"task_id": review_task_id, "from": from_st, "to": to_st},
                    kind="task",
                    target=review_task_id,
                )
            )
        backend.append(
            _event(
                "claim.created",
                {
                    "id": "CLM-REV-1",
                    "task_id": review_task_id,
                    "claimed_by": "snapshot-test",
                    "claim_type": "task",
                    "status": "active",
                    "created_at": "2026-12-07T11:00:00Z",
                    "lease_expires_at": "2026-12-07T15:00:00Z",
                    "last_heartbeat_at": "2026-12-07T11:00:00Z",
                },
                kind="claim",
                target="CLM-REV-1",
            )
        )
        backend.append(
            _event(
                "task.status_changed",
                {"task_id": review_task_id, "from": "ready", "to": "claimed"},
                kind="task",
                target=review_task_id,
            )
        )
        evidence_payload = _make_evidence_payload(
            task_id=review_task_id,
            claim_id="CLM-REV-1",
            evidence_id="EV-REV-1",
            commands_run=["echo verified"],
            files_changed=["README.md"],
            submitted_by="snapshot-test",
            commit_sha=_git(repo_root, "rev-parse", "HEAD"),
        )
        backend.append(
            _event(
                "evidence.submitted",
                evidence_payload,
                kind="task",
                target=review_task_id,
            )
        )
        backend.append(
            _event(
                "task.status_changed",
                {"task_id": review_task_id, "from": "claimed", "to": "needs_review"},
                kind="task",
                target=review_task_id,
            )
        )

        # Add a planned bundle for bundle claim preview/confirm testing.
        bundle_task_id = "T097"
        backend.append(
            _event(
                "task.created",
                {
                    "id": bundle_task_id,
                    "prd_id": "default",
                    "feature_id": "F001",
                    "title": "Bundled task",
                    "description": "Member of planned bundle.",
                    "priority": "medium",
                    "task_type": "feature",
                    "dependencies": [],
                    "conflict_groups": [],
                    "acceptance_criteria": ["Done"],
                    "implementation_notes": [],
                    "verification": {
                        "commands": ["echo ok"],
                        "manual_steps": [],
                        "required_evidence": [],
                    },
                    "likely_files": ["docs/spec.md"],
                    "created_at": "2026-12-07T11:00:00Z",
                    "updated_at": "2026-12-07T11:00:00Z",
                },
                kind="task",
                target=bundle_task_id,
            )
        )
        for from_st, to_st in (
            ("proposed", "drafted"),
            ("drafted", "reviewed"),
            ("reviewed", "ready"),
        ):
            backend.append(
                _event(
                    "task.status_changed",
                    {"task_id": bundle_task_id, "from": from_st, "to": to_st},
                    kind="task",
                    target=bundle_task_id,
                )
            )
        bundle_payload = _bundle_payload("B001", task_ids=[bundle_task_id])
        bundle_payload["prd_id"] = "default"
        bundle_payload["coordinator"] = "fakoli"
        bundle_payload["created_at"] = "2026-08-08T12:00:00Z"
        bundle_payload["updated_at"] = "2026-08-08T12:00:00Z"
        backend.append(
            _event(
                "bundle.created",
                bundle_payload,
                kind="bundle",
                target="B001",
            )
        )
        project_id = project.id
    finally:
        backend.close()

    repository = web.Repository(
        id="a" * 24,
        label="Write Test Repo",
        root=str(repo_root),
        project_id=project_id,
        reader_argv=[sys.executable, "-I", "-m", "anvil.cli", "project", "snapshot", "--json"],
        reader_label="Native test reader",
        expected_schema_version=get_schema_version(),
    )
    readonly_repo = web.Repository(
        id="b" * 24,
        label="External Reader Repo",
        root=str(repo_root),
        project_id=project_id,
        reader_argv=[sys.executable, "-m", "custom_reader"],
        reader_label="Custom reader",
        expected_schema_version=get_schema_version(),
    )
    config_path = tmp_path / "web.json"
    web.save_config(config_path, web.WebConfig(repositories=[repository, readonly_repo]))
    return {
        "repo_root": repo_root,
        "state_dir": state_dir,
        "config_path": config_path,
        "repo": repository,
        "readonly_repo": readonly_repo,
        "primary_task_id": primary_task_id,
        "secondary_task_id": secondary_task_id,
        "review_task_id": review_task_id,
        "named_prd_id": named_prd_id,
        "bundle_id": "B001",
        "fake_home": fake_home,
    }


@contextmanager
def _running_v2_server(config_path: Path, **options: Any):
    server = web.make_server(config_path, port=0, **options)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def _http_json(
    server: web.WebHTTPServer,
    method: str,
    path: str,
    payload: Any = None,
    *,
    token: str | None = None,
    headers: dict[str, str | None] | None = None,
    raw_body: bytes | None = None,
) -> tuple[int, dict[str, Any] | bytes]:
    conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=15)
    req_headers: dict[str, str] = {}
    body: bytes | str | None = None
    if raw_body is not None:
        body = raw_body
        req_headers = {
            "Content-Type": "application/json",
            "Origin": f"http://127.0.0.1:{server.server_port}",
            "X-Anvil-CSRF": token or "",
        }
    elif payload is not None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req_headers = {
            "Content-Type": "application/json; charset=utf-8",
            "Origin": f"http://127.0.0.1:{server.server_port}",
            "X-Anvil-CSRF": token or "",
        }
    for k, v in (headers or {}).items():
        if v is None:
            req_headers.pop(k, None)
        else:
            req_headers[k] = v
    try:
        conn.request(method, path, body, req_headers)
        resp = conn.getresponse()
        raw = resp.read()
        ct = resp.getheader("Content-Type") or ""
        if ct.startswith("application/json"):
            return resp.status, json.loads(raw)
        return resp.status, raw
    finally:
        conn.close()


def _csrf_token(server: web.WebHTTPServer) -> str:
    status, data = _http_json(server, "GET", "/api/v2/catalog")
    assert status == 200 and isinstance(data, dict)
    token = data["csrf_token"]
    assert isinstance(token, str) and len(token) >= 32
    return token


def test_catalog_csrf_and_write_security_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _seed_workspace(tmp_path, monkeypatch)
    repo_id = env["repo"].id
    ro_id = env["readonly_repo"].id
    task_id = env["secondary_task_id"]

    # 1. Read-only server hides csrf_token and refuses writes with 405.
    with _running_v2_server(env["config_path"], allow_writes=False) as server:
        status_cat, cat = _http_json(server, "GET", "/api/v2/catalog")
        assert status_cat == 200 and isinstance(cat, dict)
        assert cat["csrf_token"] is None
        status_post, _ = _http_json(
            server,
            "POST",
            f"/api/v2/repositories/{repo_id}/tasks/default/{task_id}/preview",
            {"action": "block", "task_version": "0" * 64},
        )
        assert status_post == 405

    # 2. Write-enabled server enforces Origin, CSRF, Content-Type, size limits, and native_writer.
    with _running_v2_server(env["config_path"], allow_writes=True, actor="fakoli") as server:
        token = _csrf_token(server)
        preview_path = f"/api/v2/repositories/{repo_id}/tasks/default/{task_id}/preview"

        # Missing or wrong CSRF -> 403
        st, _ = _http_json(
            server, "POST", preview_path, {"action": "block", "task_version": "0" * 64}, token="bad"
        )
        assert st == 403

        # Wrong Origin -> 403
        st, _ = _http_json(
            server,
            "POST",
            preview_path,
            {"action": "block", "task_version": "0" * 64},
            token=token,
            headers={"Origin": "https://evil.example.test"},
        )
        assert st == 403

        # Cross-site Sec-Fetch-Site -> 403
        st, _ = _http_json(
            server,
            "POST",
            preview_path,
            {"action": "block", "task_version": "0" * 64},
            token=token,
            headers={"Sec-Fetch-Site": "cross-site"},
        )
        assert st == 403

        # Invalid Content-Type -> 400
        st, _ = _http_json(
            server,
            "POST",
            preview_path,
            {"action": "block", "task_version": "0" * 64},
            token=token,
            headers={"Content-Type": "text/plain"},
        )
        assert st == 400

        # Query parameters forbidden on v2 POST -> 400
        st, err = _http_json(
            server,
            "POST",
            preview_path + "?extra=1",
            {"action": "block", "task_version": "0" * 64},
            token=token,
        )
        assert st == 400 and isinstance(err, dict) and err["error"]["code"] == "invalid_request"

        # Non-revise > MAX_ACTION_BYTES (32 KiB) -> 413
        st, _ = _http_json(
            server,
            "POST",
            preview_path,
            token=token,
            raw_body=b"{" + b" " * (web.MAX_ACTION_BYTES + 10) + b"}",
        )
        assert st == 413

        # /revise > MAX_REVISION_BYTES (512 KiB) -> 413
        revise_path = f"/api/v2/repositories/{repo_id}/prds/default/revise"
        conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=15)
        try:
            conn.putrequest("POST", revise_path)
            conn.putheader("Content-Type", "application/json")
            conn.putheader("Origin", f"http://127.0.0.1:{server.server_port}")
            conn.putheader("X-Anvil-CSRF", token)
            conn.putheader("Content-Length", str(web.MAX_REVISION_BYTES + 1))
            conn.endheaders()
            assert conn.getresponse().status == 413
        finally:
            conn.close()

        # Non-native external reader repository -> 403 read_only_repository
        st, err = _http_json(
            server,
            "POST",
            f"/api/v2/repositories/{ro_id}/tasks/default/{task_id}/preview",
            {"action": "block", "task_version": "0" * 64},
            token=token,
        )
        assert st == 403 and isinstance(err, dict)
        assert err["error"]["code"] == "read_only_repository"


def test_task_cas_revision_and_conflict_no_mutation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _seed_workspace(tmp_path, monkeypatch)
    repo_id = env["repo"].id
    task_id = env["primary_task_id"]  # T001 starts drafted with revision=1
    events_path = env["state_dir"] / "events.jsonl"

    with _running_v2_server(env["config_path"], allow_writes=True, actor="fakoli") as server:
        token = _csrf_token(server)

        st_get, insp = _http_json(
            server, "GET", f"/api/v2/repositories/{repo_id}/tasks/default/{task_id}/inspection"
        )
        assert st_get == 200 and isinstance(insp, dict)
        assert insp["revision"] == 1
        updated_at = insp["task"]["updated_at"]

        # Valid 40 KiB payload on /revise (proving MAX_REVISION_BYTES > MAX_ACTION_BYTES applies)
        long_desc = "Updated specification paragraph. " + ("x" * 35_000)
        st_rev, updated = _http_json(
            server,
            "POST",
            f"/api/v2/repositories/{repo_id}/tasks/default/{task_id}/revise",
            {
                "expected_revision": 1,
                "expected_status": "drafted",
                "expected_updated_at": updated_at,
                "title": "Refined CAS task title",
                "description": long_desc,
                "priority": "high",
                "acceptance_criteria": ["New AC 1", "New AC 2"],
                "verification_commands": ["pytest tests/test_api_v2_writes.py -q"],
                "likely_files": ["bin/src/anvil/api/writes.py"],
                "note": "Clarified CAS boundary",
            },
            token=token,
        )
        assert st_rev == 200 and isinstance(updated, dict)
        assert updated["revision"] == 2
        assert updated["task"]["title"] == "Refined CAS task title"
        assert updated["task"]["priority"] == "high"
        assert updated["task"]["description"] == long_desc

        # Stale expected_revision must return 409 without appending events or mutating DB.
        events_before = events_path.read_bytes()
        st_conflict, err_conflict = _http_json(
            server,
            "POST",
            f"/api/v2/repositories/{repo_id}/tasks/default/{task_id}/revise",
            {
                "expected_revision": 1,
                "expected_status": "drafted",
                "expected_updated_at": updated_at,
                "title": "Stale overwrite attempt",
            },
            token=token,
        )
        assert st_conflict == 409 and isinstance(err_conflict, dict)
        assert err_conflict["error"]["code"] == "revision_conflict"
        assert events_path.read_bytes() == events_before

        # Non-editable terminal/needs_review task -> 409 task_not_editable without mutation.
        review_id = env["review_task_id"]
        st_r, insp_r = _http_json(
            server, "GET", f"/api/v2/repositories/{repo_id}/tasks/default/{review_id}/inspection"
        )
        assert st_r == 200 and isinstance(insp_r, dict)
        st_ro, err_ro = _http_json(
            server,
            "POST",
            f"/api/v2/repositories/{repo_id}/tasks/default/{review_id}/revise",
            {
                "expected_revision": insp_r["revision"],
                "expected_status": insp_r["task"]["status"],
                "expected_updated_at": insp_r["task"]["updated_at"],
                "title": "Cannot revise under review",
            },
            token=token,
        )
        assert st_ro == 409 and isinstance(err_ro, dict)
        assert err_ro["error"]["code"] == "task_not_editable"
        assert events_path.read_bytes() == events_before


def test_prd_cas_revision_and_atomic_parse_failure_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _seed_workspace(tmp_path, monkeypatch)
    repo_id = env["repo"].id
    prd_id = env["named_prd_id"]
    prd_file = prd_source_path(env["state_dir"], prd_id)
    events_path = env["state_dir"] / "events.jsonl"

    with _running_v2_server(env["config_path"], allow_writes=True, actor="fakoli") as server:
        token = _csrf_token(server)

        st_doc, doc = _http_json(server, "GET", f"/api/v2/repositories/{repo_id}/prds/{prd_id}")
        assert st_doc == 200 and isinstance(doc, dict)
        orig_rev = doc["revision"]
        orig_digest = doc["source_digest"]
        orig_disk = prd_file.read_bytes()

        # Invalid markdown fails parse pre-check cleanly without touching disk or DB.
        events_before = events_path.read_bytes()
        st_bad, err_bad = _http_json(
            server,
            "POST",
            f"/api/v2/repositories/{repo_id}/prds/{prd_id}/revise",
            {
                "expected_revision": orig_rev,
                "expected_source_digest": orig_digest,
                "markdown": "# Broken PRD\n\nNo sections at all.\n",
            },
            token=token,
        )
        assert st_bad == 400 and isinstance(err_bad, dict)
        assert err_bad["error"]["code"] == "parse_error"
        assert prd_file.read_bytes() == orig_disk
        assert events_path.read_bytes() == events_before
        assert str(env["state_dir"]) not in err_bad["error"]["message"]

        # Valid update writes disk + updates state.db + returns updated PrdDocumentResponseV2.
        new_markdown = _sample_prd_markdown(
            title="V2 Updated Spec",
            summary="Revised summary via Living Word Processor.",
            decision_line=" Lock uses [NEEDS DECISION: Confirm lock semantics?].",
        )
        st_ok, updated_doc = _http_json(
            server,
            "POST",
            f"/api/v2/repositories/{repo_id}/prds/{prd_id}/revise",
            {
                "expected_revision": orig_rev,
                "expected_source_digest": orig_digest,
                "markdown": new_markdown,
            },
            token=token,
        )
        assert st_ok == 200 and isinstance(updated_doc, dict)
        assert updated_doc["title"] == "V2 Updated Spec"
        assert updated_doc["source_digest"] != orig_digest
        assert updated_doc["revision"] >= orig_rev

        # Stale expected_source_digest returns 409 and leaves disk + events unchanged.
        disk_after = prd_file.read_bytes()
        events_after = events_path.read_bytes()
        st_stale, err_stale = _http_json(
            server,
            "POST",
            f"/api/v2/repositories/{repo_id}/prds/{prd_id}/revise",
            {
                "expected_revision": updated_doc["revision"],
                "expected_source_digest": orig_digest,
                "markdown": new_markdown + "\n## Extra\n\n- Stale save\n",
            },
            token=token,
        )
        assert st_stale == 409 and isinstance(err_stale, dict)
        assert err_stale["error"]["code"] == "revision_conflict"
        assert prd_file.read_bytes() == disk_after
        assert events_path.read_bytes() == events_after


def test_preview_confirm_locks_transitions_approvals_and_replay_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _seed_workspace(tmp_path, monkeypatch)
    repo_id = env["repo"].id
    t_ready = env["secondary_task_id"]  # ready
    t_draft = env["primary_task_id"]    # drafted
    t_review = env["review_task_id"]    # needs_review

    with _running_v2_server(env["config_path"], allow_writes=True, actor="fakoli") as server:
        token = _csrf_token(server)

        def get_version(tid: str) -> str:
            st, snap = _http_json(server, "GET", f"/api/v2/repositories/{repo_id}/snapshot")
            assert st == 200 and isinstance(snap, dict)
            return snap["workflow"]["versions"][f"default:{tid}"]

        v_ready = get_version(t_ready)

        # 1. Claim lock via preview -> confirm
        st_p, prev_claim = _http_json(
            server,
            "POST",
            f"/api/v2/repositories/{repo_id}/tasks/default/{t_ready}/preview",
            {"action": "claim", "task_version": v_ready},
            token=token,
        )
        assert st_p == 200 and isinstance(prev_claim, dict)
        preview_id = prev_claim["preview_id"]

        # Cross-target confirm must fail (409 preview_kind_mismatch) and consume preview!
        st_cross, err_cross = _http_json(
            server,
            "POST",
            f"/api/v2/repositories/{repo_id}/tasks/default/{t_draft}/confirm",
            {"preview_id": preview_id, "confirmed": True},
            token=token,
        )
        assert st_cross == 409 and isinstance(err_cross, dict)
        assert err_cross["error"]["code"] == "preview_kind_mismatch"

        # Reusing the same preview_id on the right task now returns 409 preview_expired.
        st_replay, err_replay = _http_json(
            server,
            "POST",
            f"/api/v2/repositories/{repo_id}/tasks/default/{t_ready}/confirm",
            {"preview_id": preview_id, "confirmed": True},
            token=token,
        )
        assert st_replay == 409 and isinstance(err_replay, dict)
        assert err_replay["error"]["code"] == "preview_expired"

        # Fresh claim preview -> confirm succeeds.
        st_p2, prev_claim2 = _http_json(
            server,
            "POST",
            f"/api/v2/repositories/{repo_id}/tasks/default/{t_ready}/preview",
            {"action": "claim", "task_version": v_ready},
            token=token,
        )
        assert st_p2 == 200 and isinstance(prev_claim2, dict)
        st_c2, conf_claim = _http_json(
            server,
            "POST",
            f"/api/v2/repositories/{repo_id}/tasks/default/{t_ready}/confirm",
            {"preview_id": prev_claim2["preview_id"], "confirmed": True},
            token=token,
        )
        assert st_c2 == 200 and isinstance(conf_claim, dict)
        assert conf_claim["ok"] is True and conf_claim["action"] == "claim"

        # Replay of used claim preview -> 409 preview_expired.
        st_rep, _ = _http_json(
            server,
            "POST",
            f"/api/v2/repositories/{repo_id}/tasks/default/{t_ready}/confirm",
            {"preview_id": prev_claim2["preview_id"], "confirmed": True},
            token=token,
        )
        assert st_rep == 409

        # Release lock via preview -> confirm returns task to ready.
        v_claimed = get_version(t_ready)
        st_pr, prev_rel = _http_json(
            server,
            "POST",
            f"/api/v2/repositories/{repo_id}/tasks/default/{t_ready}/preview",
            {"action": "release", "task_version": v_claimed},
            token=token,
        )
        assert st_pr == 200 and isinstance(prev_rel, dict)
        st_cr, conf_rel = _http_json(
            server,
            "POST",
            f"/api/v2/repositories/{repo_id}/tasks/default/{t_ready}/confirm",
            {"preview_id": prev_rel["preview_id"], "confirmed": True, "reason": "Switching"},
            token=token,
        )
        assert st_cr == 200 and isinstance(conf_rel, dict)
        assert conf_rel["action"] == "release"

        # 2. Task approval via preview -> confirm on T098 (needs_review -> done)
        v_rev = get_version(t_review)
        st_pa, prev_app = _http_json(
            server,
            "POST",
            f"/api/v2/repositories/{repo_id}/tasks/default/{t_review}/preview",
            {"action": "approve", "task_version": v_rev},
            token=token,
        )
        assert st_pa == 200 and isinstance(prev_app, dict)
        st_ca, conf_app = _http_json(
            server,
            "POST",
            f"/api/v2/repositories/{repo_id}/tasks/default/{t_review}/confirm",
            {"preview_id": prev_app["preview_id"], "confirmed": True},
            token=token,
        )
        assert st_ca == 200 and isinstance(conf_app, dict) and conf_app["ok"] is True

        st_insp, insp_done = _http_json(
            server, "GET", f"/api/v2/repositories/{repo_id}/tasks/default/{t_review}/inspection"
        )
        assert st_insp == 200 and isinstance(insp_done, dict)
        assert insp_done["task"]["status"] == "done"

        # 3. Invalid transition preview (drafted -> approve) returns 409 transition_refused.
        st_r3, err_r3 = _http_json(
            server,
            "POST",
            f"/api/v2/repositories/{repo_id}/tasks/default/{t_draft}/preview",
            {
                "action": "approve",
                "task_version": get_version(t_draft),
            },
            token=token,
        )
        assert st_r3 == 409 and isinstance(err_r3, dict)
        assert err_r3["error"]["code"] == "transition_refused"

        # 4. Block transition (after claim) enforces required reason and moves task to blocked.
        st_pb, prev_blk = _http_json(
            server,
            "POST",
            f"/api/v2/repositories/{repo_id}/tasks/default/{t_draft}/preview",
            {"action": "ready", "task_version": get_version(t_draft)},
            token=token,
        )
        assert st_pb == 200 and isinstance(prev_blk, dict)
        st_cb, _ = _http_json(
            server,
            "POST",
            f"/api/v2/repositories/{repo_id}/tasks/default/{t_draft}/confirm",
            {"preview_id": prev_blk["preview_id"], "confirmed": True},
            token=token,
        )
        assert st_cb == 200
        st_pcl, prev_cl = _http_json(
            server,
            "POST",
            f"/api/v2/repositories/{repo_id}/tasks/default/{t_draft}/preview",
            {"action": "claim", "task_version": get_version(t_draft)},
            token=token,
        )
        assert st_pcl == 200 and isinstance(prev_cl, dict)
        st_ccl, _ = _http_json(
            server,
            "POST",
            f"/api/v2/repositories/{repo_id}/tasks/default/{t_draft}/confirm",
            {"preview_id": prev_cl["preview_id"], "confirmed": True},
            token=token,
        )
        assert st_ccl == 200
        st_blk, prev_blk2 = _http_json(
            server,
            "POST",
            f"/api/v2/repositories/{repo_id}/tasks/default/{t_draft}/preview",
            {"action": "block", "task_version": get_version(t_draft)},
            token=token,
        )
        assert st_blk == 200 and isinstance(prev_blk2, dict)
        assert prev_blk2["requires_reason"] is True
        st_cb_ok, conf_blk = _http_json(
            server,
            "POST",
            f"/api/v2/repositories/{repo_id}/tasks/default/{t_draft}/confirm",
            {
                "preview_id": prev_blk2["preview_id"],
                "confirmed": True,
                "reason": "Waiting on upstream spec",
            },
            token=token,
        )
        assert st_cb_ok == 200 and isinstance(conf_blk, dict) and conf_blk["ok"] is True

        # 5. Task close as duplicate of T098 on T099
        v_close = get_version(t_ready)
        st_pc, prev_close = _http_json(
            server,
            "POST",
            f"/api/v2/repositories/{repo_id}/tasks/default/{t_ready}/preview",
            {"action": "close", "task_version": v_close},
            token=token,
        )
        assert st_pc == 200 and isinstance(prev_close, dict)
        st_cc, conf_close = _http_json(
            server,
            "POST",
            f"/api/v2/repositories/{repo_id}/tasks/default/{t_ready}/confirm",
            {
                "preview_id": prev_close["preview_id"],
                "confirmed": True,
                "reason": "Covered by T098",
                "resolution": "duplicate",
                "duplicate_of": t_review,
            },
            token=token,
        )
        assert st_cc == 200 and isinstance(conf_close, dict) and conf_close["ok"] is True


def test_task_release_refuses_non_owner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = _seed_workspace(tmp_path, monkeypatch)
    repo_id = env["repo"].id
    t_ready = env["secondary_task_id"]

    with _running_v2_server(env["config_path"], allow_writes=True, actor="owner-1") as srv1:
        token1 = _csrf_token(srv1)
        snap = _http_json(srv1, "GET", f"/api/v2/repositories/{repo_id}/snapshot")[1]
        assert isinstance(snap, dict)
        p = _http_json(
            srv1,
            "POST",
            f"/api/v2/repositories/{repo_id}/tasks/default/{t_ready}/preview",
            {
                "action": "claim",
                "task_version": snap["workflow"]["versions"][f"default:{t_ready}"],
            },
            token=token1,
        )[1]
        assert isinstance(p, dict)
        st_c, _ = _http_json(
            srv1,
            "POST",
            f"/api/v2/repositories/{repo_id}/tasks/default/{t_ready}/confirm",
            {"preview_id": p["preview_id"], "confirmed": True},
            token=token1,
        )
        assert st_c == 200
        snap_claimed = _http_json(srv1, "GET", f"/api/v2/repositories/{repo_id}/snapshot")[1]
        assert isinstance(snap_claimed, dict)
        claimed_version = snap_claimed["workflow"]["versions"][f"default:{t_ready}"]

    with _running_v2_server(env["config_path"], allow_writes=True, actor="owner-2") as srv2:
        token2 = _csrf_token(srv2)
        st_rel, err_rel = _http_json(
            srv2,
            "POST",
            f"/api/v2/repositories/{repo_id}/tasks/default/{t_ready}/preview",
            {
                "action": "release",
                "task_version": claimed_version,
            },
            token=token2,
        )
        assert st_rel == 409 and isinstance(err_rel, dict)
        assert err_rel["error"]["code"] == "claim_not_owned"


def test_prd_actions_resolve_decision_review_and_approve(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _seed_workspace(tmp_path, monkeypatch)
    repo_id = env["repo"].id
    prd_id = env["named_prd_id"]

    with _running_v2_server(env["config_path"], allow_writes=True, actor="fakoli") as server:
        token = _csrf_token(server)

        st_doc, doc = _http_json(server, "GET", f"/api/v2/repositories/{repo_id}/prds/{prd_id}")
        assert st_doc == 200 and isinstance(doc, dict)
        assert doc["status"] == "draft"
        assert len(doc["decisions"]) == 1
        decision_id = doc["decisions"][0]["id"]

        # 1. Resolve decision via preview -> confirm (syncs disk + state.db)
        st_pd, prev_dec = _http_json(
            server,
            "POST",
            f"/api/v2/repositories/{repo_id}/prds/{prd_id}/actions/preview",
            {
                "action": "resolve_decision",
                "expected_revision": doc["revision"],
                "expected_status": "draft",
                "decision_id": decision_id,
            },
            token=token,
        )
        assert st_pd == 200 and isinstance(prev_dec, dict)
        st_cd, doc_after_dec = _http_json(
            server,
            "POST",
            f"/api/v2/repositories/{repo_id}/prds/{prd_id}/actions/confirm",
            {
                "preview_id": prev_dec["preview_id"],
                "confirmed": True,
                "resolution": "Use advisory lease locks without force.",
            },
            token=token,
        )
        assert st_cd == 200 and isinstance(doc_after_dec, dict)
        assert doc_after_dec["decisions"] == []
        assert "Use advisory lease locks without force." in (doc_after_dec["markdown"] or "")

        # 2. Mark draft -> reviewed
        st_pr, prev_rev = _http_json(
            server,
            "POST",
            f"/api/v2/repositories/{repo_id}/prds/{prd_id}/actions/preview",
            {
                "action": "review",
                "expected_revision": doc_after_dec["revision"],
                "expected_status": "draft",
                "notes": "Looks solid after resolving lock decision.",
            },
            token=token,
        )
        assert st_pr == 200 and isinstance(prev_rev, dict)
        st_cr, doc_reviewed = _http_json(
            server,
            "POST",
            f"/api/v2/repositories/{repo_id}/prds/{prd_id}/actions/confirm",
            {"preview_id": prev_rev["preview_id"], "confirmed": True},
            token=token,
        )
        assert st_cr == 200 and isinstance(doc_reviewed, dict)
        assert doc_reviewed["status"] == "reviewed"

        # 3. Approve reviewed -> approved
        st_pa, prev_app = _http_json(
            server,
            "POST",
            f"/api/v2/repositories/{repo_id}/prds/{prd_id}/actions/preview",
            {
                "action": "approve",
                "expected_revision": doc_reviewed["revision"],
                "expected_status": "reviewed",
            },
            token=token,
        )
        assert st_pa == 200 and isinstance(prev_app, dict)
        st_ca, doc_approved = _http_json(
            server,
            "POST",
            f"/api/v2/repositories/{repo_id}/prds/{prd_id}/actions/confirm",
            {"preview_id": prev_app["preview_id"], "confirmed": True},
            token=token,
        )
        assert st_ca == 200 and isinstance(doc_approved, dict)
        assert doc_approved["status"] == "approved"


def test_bundle_claim_and_execution_preview_confirm_and_outcome_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _seed_workspace(tmp_path, monkeypatch)
    repo_id = env["repo"].id
    bundle_id = env["bundle_id"]

    # 1. Real bundle claim preview -> confirm
    with _running_v2_server(env["config_path"], allow_writes=True, actor="fakoli") as server:
        token = _csrf_token(server)
        st_pb, prev_b = _http_json(
            server,
            "POST",
            f"/api/v2/repositories/{repo_id}/bundles/{bundle_id}/claim/preview",
            {},
            token=token,
        )
        assert st_pb == 200 and isinstance(prev_b, dict)
        st_cb, conf_b = _http_json(
            server,
            "POST",
            f"/api/v2/repositories/{repo_id}/bundles/{bundle_id}/claim/confirm",
            {"preview_id": prev_b["preview_id"], "confirmed": True},
            token=token,
        )
        assert st_cb == 200 and isinstance(conf_b, dict)
        assert conf_b["ok"] is True and conf_b["bundle_id"] == bundle_id

    # 2. Execution & metadata preview -> confirm with stubbed _reader_output (tests worker dispatch contract)
    run_id = "e" * 32

    def fake_reader_output(
        worker: web.Repository, *, mutation: bool = False, stdin_bytes: bytes | None = None
    ) -> str:
        operation = worker.reader_argv[4]
        raw_arg = (
            stdin_bytes.decode("utf-8")
            if stdin_bytes is not None and worker.reader_argv[5] == "--stdin"
            else worker.reader_argv[5]
        )
        payload = json.loads(raw_arg)
        if operation == "execution_preview":
            return json.dumps(
                {
                    "ok": True,
                    "data": {
                        "title": "Run task T099",
                        "details": ["Dispatch preview"],
                        "requires_confirmation": True,
                        "binding": {
                            "kind": "execution_run",
                            "operation": "run",
                            "task_id": "T099",
                            "prd_id": "default",
                        },
                    },
                }
            )
        if operation == "execution_confirm":
            assert payload["request"]["binding"]["confirmation_attempted"] is True
            return json.dumps(
                {
                    "ok": True,
                    "data": {
                        "operation": "run",
                        "state": "dispatched",
                        "dispatch_state": "consumed",
                        "run_id": run_id,
                        "task_id": "T099",
                    },
                }
            )
        if operation == "metadata_preview":
            return json.dumps(
                {
                    "ok": True,
                    "data": {
                        "title": "Refresh models",
                        "details": ["Metadata"],
                        "requires_confirmation": True,
                        "binding": {"kind": "execution_metadata", "operation": "metadata"},
                    },
                }
            )
        if operation == "metadata_confirm":
            assert mutation is True
            return json.dumps(
                {
                    "ok": True,
                    "data": {
                        "operation": "metadata",
                        "state": "dispatched",
                        "dispatch_state": "consumed",
                        "run_id": "f" * 32,
                    },
                }
            )
        # Simulate malformed/unconfirmed output for a dispatch-critical operation -> outcome_unknown.
        if operation == "task_revise":
            return "not-json"
        return json.dumps({"ok": False, "error": {"code": "unexpected", "message": "unexpected"}})

    monkeypatch.setattr(web, "_reader_output", fake_reader_output)
    with _running_v2_server(env["config_path"], allow_writes=True, actor="fakoli") as server:
        token = _csrf_token(server)

        st_ep, prev_ep = _http_json(
            server,
            "POST",
            f"/api/v2/repositories/{repo_id}/execution/preview",
            {
                "task_id": "T099",
                "prd_id": "default",
                "task_version": "a" * 64,
                "operation": "run",
            },
            token=token,
        )
        assert st_ep == 200 and isinstance(prev_ep, dict)
        assert prev_ep["inspection_id"]
        st_ec, conf_ep = _http_json(
            server,
            "POST",
            f"/api/v2/repositories/{repo_id}/execution/confirm",
            {"preview_id": prev_ep["preview_id"], "confirmed": True},
            token=token,
        )
        assert st_ec == 202 and isinstance(conf_ep, dict)
        assert conf_ep["run_id"] == run_id
        assert conf_ep["inspection_id"] == prev_ep["inspection_id"]

        st_mp, prev_mp = _http_json(
            server,
            "POST",
            f"/api/v2/repositories/{repo_id}/execution/metadata/preview",
            {},
            token=token,
        )
        assert st_mp == 200 and isinstance(prev_mp, dict)
        st_mc, conf_mp = _http_json(
            server,
            "POST",
            f"/api/v2/repositories/{repo_id}/execution/metadata/confirm",
            {"preview_id": prev_mp["preview_id"], "confirmed": True},
            token=token,
        )
        assert st_mc == 202 and isinstance(conf_mp, dict)

        # Malformed response on _DISPATCH_OPERATIONS preserves outcome_unknown semantics.
        st_unk, err_unk = _http_json(
            server,
            "POST",
            f"/api/v2/repositories/{repo_id}/tasks/default/{env['primary_task_id']}/revise",
            {
                "expected_revision": 1,
                "expected_status": "drafted",
                "expected_updated_at": "2026-12-07T11:00:00Z",
                "title": "Trigger unknown outcome",
            },
            token=token,
        )
        assert st_unk == 409 and isinstance(err_unk, dict)
        assert err_unk["error"]["code"] == "outcome_unknown"
        assert web_actions._DISPATCH_OPERATIONS is web._DISPATCH_OPERATIONS


def test_large_prd_revise_over_stdin_and_lock_canonical_prd_and_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _seed_workspace(tmp_path, monkeypatch)
    repo_id = env["repo"].id
    prd_id = env["named_prd_id"]  # starts in draft (not approved)
    prd_file = prd_source_path(env["state_dir"], prd_id)
    events_path = env["state_dir"] / "events.jsonl"

    # Seed a ready task inside the named (unapproved) PRD so we can test canonical PRD claim guard.
    clock = FrozenClock(datetime(2026, 12, 7, 11, 5, tzinfo=UTC))
    backend = _new_backend(env["state_dir"], env["repo_root"], clock)
    try:
        named_feat_id = f"{prd_id}:F001"
        backend.append(
            _event(
                "feature.created",
                {
                    "id": named_feat_id,
                    "prd_id": prd_id,
                    "title": "Unapproved Feature",
                    "description": "Feature on draft PRD",
                },
                kind="feature",
                target=named_feat_id,
            )
        )
        named_task_id = f"{prd_id}:T050"
        backend.append(
            _event(
                "task.created",
                {
                    "id": named_task_id,
                    "prd_id": prd_id,
                    "feature_id": named_feat_id,
                    "title": "Unapproved PRD task",
                    "description": "Owned by draft PRD.",
                    "priority": "medium",
                    "task_type": "feature",
                    "dependencies": [],
                    "conflict_groups": [],
                    "acceptance_criteria": ["Done"],
                    "implementation_notes": [],
                    "verification": {"commands": ["echo ok"], "manual_steps": [], "required_evidence": []},
                    "likely_files": ["docs/named.md"],
                    "created_at": "2026-12-07T11:05:00Z",
                    "updated_at": "2026-12-07T11:05:00Z",
                },
                kind="task",
                target=named_task_id,
            )
        )
        for from_st, to_st in (("proposed", "drafted"), ("drafted", "reviewed"), ("reviewed", "ready")):
            backend.append(
                _event(
                    "task.status_changed",
                    {"task_id": named_task_id, "from": from_st, "to": to_st},
                    kind="task",
                    target=named_task_id,
                )
            )
    finally:
        backend.close()

    with _running_v2_server(env["config_path"], allow_writes=True, actor="fakoli") as server:
        token = _csrf_token(server)

        # 1. Task claim preview on a task whose owning PRD is NOT approved -> 409 prd_source_unapproved
        st_s, snap = _http_json(server, "GET", f"/api/v2/repositories/{repo_id}/snapshot")
        assert st_s == 200 and isinstance(snap, dict)
        st_unapp, err_unapp = _http_json(
            server,
            "POST",
            f"/api/v2/repositories/{repo_id}/tasks/{prd_id}/T050/preview",
            {"action": "claim", "task_version": snap["workflow"]["versions"][named_task_id]},
            token=token,
        )
        assert st_unapp == 409 and isinstance(err_unapp, dict)
        assert err_unapp["error"]["code"] == "prd_source_unapproved"

        # 2. >200 KiB PRD /revise exceeds Linux MAX_ARG_STRLEN (128 KiB) but succeeds cleanly via stdin.
        st_doc, doc = _http_json(server, "GET", f"/api/v2/repositories/{repo_id}/prds/{prd_id}")
        assert st_doc == 200 and isinstance(doc, dict)
        large_md = _sample_prd_markdown(
            title="Large Stdin PRD",
            summary="Large body. " + ("A" * 200_000),
            decision_line=" Lock uses [NEEDS DECISION: Confirm lock semantics?].",
        )
        st_big, updated_big = _http_json(
            server,
            "POST",
            f"/api/v2/repositories/{repo_id}/prds/{prd_id}/revise",
            {
                "expected_revision": doc["revision"],
                "expected_source_digest": doc["source_digest"],
                "markdown": large_md,
            },
            token=token,
        )
        assert st_big == 200 and isinstance(updated_big, dict)
        assert len(updated_big["markdown"] or "") > 200_000

        # 3. Preview review, then externally mutate prd.md before confirm -> confirm refuses (409 stale_preview).
        st_pr, prev_rev = _http_json(
            server,
            "POST",
            f"/api/v2/repositories/{repo_id}/prds/{prd_id}/actions/preview",
            {
                "action": "review",
                "expected_revision": updated_big["revision"],
                "expected_status": "draft",
            },
            token=token,
        )
        assert st_pr == 200 and isinstance(prev_rev, dict)
        saved_disk = prd_file.read_bytes()
        prd_file.write_text(large_md + "\n<!-- external drift -->\n", encoding="utf-8")
        st_drift, err_drift = _http_json(
            server,
            "POST",
            f"/api/v2/repositories/{repo_id}/prds/{prd_id}/actions/confirm",
            {"preview_id": prev_rev["preview_id"], "confirmed": True},
            token=token,
        )
        assert st_drift == 409 and isinstance(err_drift, dict)
        assert err_drift["error"]["code"] == "stale_preview"
        prd_file.write_bytes(saved_disk)

        # 4. Simulate PrdRevisionError during persistence inside revise_prd_action -> rolls back disk!
        # Replace R001 with R002 (retires R001), then re-introduce R001 (rejected by build_prd_persistence_plan).
        md_r2 = (
            _sample_prd_markdown(title="Replace Req", summary="Swap requirement.")
            .replace("R001: Support CAS task revisions", "R002: Replacement requirement")
            .replace("**Requirements:** R001", "**Requirements:** R002")
        )
        st_r2, doc_r2 = _http_json(
            server,
            "POST",
            f"/api/v2/repositories/{repo_id}/prds/{prd_id}/revise",
            {
                "expected_revision": updated_big["revision"],
                "expected_source_digest": updated_big["source_digest"],
                "markdown": md_r2,
            },
            token=token,
        )
        assert st_r2 == 200 and isinstance(doc_r2, dict)
        disk_before_rollback = prd_file.read_bytes()
        events_before_rollback = events_path.read_bytes()
        md_readd_retired = _sample_prd_markdown(
            title="Re-add Retired",
            summary="Should trigger PrdRevisionError and roll back.",
        )
        st_rb, err_rb = _http_json(
            server,
            "POST",
            f"/api/v2/repositories/{repo_id}/prds/{prd_id}/revise",
            {
                "expected_revision": doc_r2["revision"],
                "expected_source_digest": doc_r2["source_digest"],
                "markdown": md_readd_retired,
            },
            token=token,
        )
        assert st_rb == 409 and isinstance(err_rb, dict)
        assert err_rb["error"]["code"] == "revision_conflict"
        assert prd_file.read_bytes() == disk_before_rollback
        assert events_path.read_bytes() == events_before_rollback


def test_validation_guards_note_only_colon_task_id_and_post_commit_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _seed_workspace(tmp_path, monkeypatch)
    repo_id = env["repo"].id

    with _running_v2_server(env["config_path"], allow_writes=True, actor="fakoli") as server:
        token = _csrf_token(server)

        # Reject note-only task revision at API boundary with 400 invalid_request.
        st_note, err_note = _http_json(
            server,
            "POST",
            f"/api/v2/repositories/{repo_id}/tasks/default/{env['primary_task_id']}/revise",
            {
                "expected_revision": 1,
                "expected_status": "drafted",
                "expected_updated_at": "2026-12-07T11:00:00Z",
                "note": "Note-only patch must be rejected",
            },
            token=token,
        )
        assert st_note == 400 and isinstance(err_note, dict)
        assert err_note["error"]["code"] == "invalid_request"

        # Reject ':' inside URL task_id with 400 invalid_identifier.
        st_col, err_col = _http_json(
            server,
            "POST",
            f"/api/v2/repositories/{repo_id}/tasks/default/other:T001/preview",
            {"action": "claim", "task_version": "0" * 64},
            token=token,
        )
        assert st_col == 400 and isinstance(err_col, dict)
        assert err_col["error"]["code"] == "invalid_identifier"

        # Verify expected_files is recorded on real task claim via v2 lock action.
        st_s, snap = _http_json(server, "GET", f"/api/v2/repositories/{repo_id}/snapshot")
        assert st_s == 200 and isinstance(snap, dict)
        t_ready = env["secondary_task_id"]
        st_p, prev = _http_json(
            server,
            "POST",
            f"/api/v2/repositories/{repo_id}/tasks/default/{t_ready}/preview",
            {"action": "claim", "task_version": snap["workflow"]["versions"][f"default:{t_ready}"]},
            token=token,
        )
        assert st_p == 200 and isinstance(prev, dict)
        st_c, conf = _http_json(
            server,
            "POST",
            f"/api/v2/repositories/{repo_id}/tasks/default/{t_ready}/confirm",
            {"preview_id": prev["preview_id"], "confirmed": True},
            token=token,
        )
        assert st_c == 200 and isinstance(conf, dict) and conf["action"] == "claim"
        claim_id = conf["claim_id"]

        # Verify expected_files is persisted on the active claim before testing
        # post-commit projection read failure -> outcome_unknown on T001.
        backend = _new_backend(
            env["state_dir"], env["repo_root"], FrozenClock(datetime(2026, 12, 7, 11, 10, tzinfo=UTC))
        )
        try:
            claim = backend.get_claim(claim_id)
            assert claim is not None
            assert claim.expected_files == ["bin/src/anvil/web.py"]
        finally:
            backend.close()

        # Post-commit build_task_inspection failure must surface 409 outcome_unknown.
        t_draft = env["primary_task_id"]
        st_i, insp_draft = _http_json(
            server, "GET", f"/api/v2/repositories/{repo_id}/tasks/default/{t_draft}/inspection"
        )
        assert st_i == 200 and isinstance(insp_draft, dict)
        draft_updated_at = insp_draft["task"]["updated_at"]

        import anvil.api.writes as api_writes

        def broken_inspection(*args: Any, **kwargs: Any) -> Any:
            raise api_writes.ApiV2Error("snapshot_failed", "Projection read failed", status_code=502)

        monkeypatch.setattr(api_writes, "build_task_inspection", broken_inspection)
        st_rev, err_rev = _http_json(
            server,
            "POST",
            f"/api/v2/repositories/{repo_id}/tasks/default/{t_draft}/revise",
            {
                "expected_revision": 1,
                "expected_status": "drafted",
                "expected_updated_at": draft_updated_at,
                "title": "Committed but read fails",
            },
            token=token,
        )
        assert st_rev == 409 and isinstance(err_rev, dict)
        assert err_rev["error"]["code"] == "outcome_unknown"


def test_non_ascii_stdin_prd_decision_preview_and_durable_rollback_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _seed_workspace(tmp_path, monkeypatch)
    repo_id = env["repo"].id
    prd_id = env["named_prd_id"]
    prd_file = prd_source_path(env["state_dir"], prd_id)
    events_path = env["state_dir"] / "events.jsonl"

    # Verify _event_appended_after handles >1 MiB event lines cleanly.
    large_line = (
        json.dumps(
            {
                "action": "prd.revised",
                "target_kind": "prd",
                "target_id": prd_id,
                "actor": "anvil-cli",
                "payload_json": {"blob": "B" * 1_200_000},
            }
        ).encode("utf-8")
        + b"\n"
    )
    tmp_log = tmp_path / "big_events.jsonl"
    tmp_log.write_bytes(b"{}\n" + large_line)
    assert web_actions._event_appended_after(
        tmp_log,
        previous_size=3,
        draft=web_actions.EventDraft(
            timestamp=datetime(2026, 12, 7, 12, 0, tzinfo=UTC),
            actor="anvil-cli",
            action="prd.revised",
            target_kind="prd",
            target_id=prd_id,
            payload_json={"blob": "B" * 1_200_000},
        ),
    )

    with _running_v2_server(env["config_path"], allow_writes=True, actor="fakoli") as server:
        token = _csrf_token(server)

        # 1. >350 KiB multi-byte non-ASCII PRD /revise (which would exceed 655_360 under ensure_ascii=True)
        #    succeeds cleanly end-to-end with ensure_ascii=False + 1 MiB stdin ceiling.
        st_doc, doc = _http_json(server, "GET", f"/api/v2/repositories/{repo_id}/prds/{prd_id}")
        assert st_doc == 200 and isinstance(doc, dict)
        non_ascii_block = "Café — 日本語 → é " * 14_000  # ~364 KB UTF-8 (>700K if ASCII-escaped)
        assert len(non_ascii_block.encode("utf-8")) < web.MAX_REVISION_BYTES
        assert len(json.dumps(non_ascii_block)) > 655_360
        unicode_md = _sample_prd_markdown(
            title="Unicode Stdin PRD",
            summary=non_ascii_block,
            decision_line=" Lock uses [NEEDS DECISION: Confirm Unicode lock semantics?].",
        )
        st_uni, doc_uni = _http_json(
            server,
            "POST",
            f"/api/v2/repositories/{repo_id}/prds/{prd_id}/revise",
            {
                "expected_revision": doc["revision"],
                "expected_source_digest": doc["source_digest"],
                "markdown": unicode_md,
            },
            token=token,
        )
        assert st_uni == 200 and isinstance(doc_uni, dict)
        assert "日本語 → é" in (doc_uni["markdown"] or "")

        # 2. Preview resolve_decision then drift disk before confirm -> locked confirm returns 409 stale_preview
        #    and leaves state cleanly unchanged.
        decision_id = doc_uni["decisions"][0]["id"]
        st_p, prev = _http_json(
            server,
            "POST",
            f"/api/v2/repositories/{repo_id}/prds/{prd_id}/actions/preview",
            {
                "action": "resolve_decision",
                "expected_revision": doc_uni["revision"],
                "expected_status": "draft",
                "decision_id": decision_id,
            },
            token=token,
        )
        assert st_p == 200 and isinstance(prev, dict)
        saved_disk = prd_file.read_bytes()
        prd_file.write_text(unicode_md + "\n<!-- drifted -->\n", encoding="utf-8")
        st_c, err_c = _http_json(
            server,
            "POST",
            f"/api/v2/repositories/{repo_id}/prds/{prd_id}/actions/confirm",
            {"preview_id": prev["preview_id"], "confirmed": True, "resolution": "Resolved"},
            token=token,
        )
        assert st_c == 409 and isinstance(err_c, dict)
        assert err_c["error"]["code"] == "stale_preview"

        # 3. Preview resolve_decision against broken on-disk PRD or rejected PRD fails cleanly.
        prd_file.write_text("# Broken\n", encoding="utf-8")
        with pytest.raises(web.WebError) as exc_parse:
            web_actions.preview_prd_action(
                env["repo"],
                "fakoli",
                {
                    "prd_id": prd_id,
                    "action": "resolve_decision",
                    "expected_revision": doc_uni["revision"],
                    "expected_status": "draft",
                    "decision_id": decision_id,
                },
            )
        # Disk was edited without re-parse, so canonical hash mismatches parsed revision first:
        assert exc_parse.value.code == "prd_source_stale"
        prd_file.write_bytes(saved_disk)

        # Now parse broken markdown under test mock / or test rejected PRD check directly:
        clock = FrozenClock(datetime(2026, 12, 7, 11, 20, tzinfo=UTC))
        backend = _new_backend(env["state_dir"], env["repo_root"], clock)
        try:
            prd_obj = backend.get_prd(prd_id)
            assert prd_obj is not None
            monkeypatch.setattr(
                backend,
                "get_prd",
                lambda _pid: prd_obj.validated_copy(status=web_actions.PRDStatus.rejected),
            )
            with pytest.MonkeyPatch.context() as mp:
                @contextmanager
                def fake_read(_repo: Any):
                    yield backend, None, None

                mp.setattr(web_actions, "_read_backend", fake_read)
                with pytest.raises(web.WebError) as exc_rej:
                    web_actions.preview_prd_action(
                        env["repo"],
                        "fakoli",
                        {
                            "prd_id": prd_id,
                            "action": "resolve_decision",
                            "expected_revision": doc_uni["revision"],
                            "decision_id": decision_id,
                        },
                    )
                assert exc_rej.value.code == "transition_refused"

            # Root-set active claim cannot be released via web lock action -> 409 root_set_unsupported.
            fake_claim = SimpleNamespace(
                id="CLM-RS-1",
                task_id="T099",
                claimed_by="fakoli",
                status=ClaimStatus.active,
                root_set={"reservation_id": "R1"},
            )
            task_ready = backend.get_task("T099")
            assert task_ready is not None
            monkeypatch.setattr(backend, "task_action_context", lambda _tid: ([fake_claim], False))
            with pytest.MonkeyPatch.context() as mp2:
                @contextmanager
                def fake_read2(_repo: Any):
                    yield backend, None, None

                mp2.setattr(web_actions, "_read_backend", fake_read2)
                with pytest.raises(web.WebError) as exc_rs:
                    web_actions.preview_task_lock_action(
                        env["repo"],
                        "fakoli",
                        {
                            "prd_id": "default",
                            "task_id": "T099",
                            "action": "release",
                            "task_version": web_actions._version(backend, task_ready),
                        },
                    )
                assert exc_rs.value.code == "root_set_unsupported"

            # Verify resolve_decision rolls back disk cleanly if append fails BEFORE events.jsonl write.
            disk_snapshot = prd_file.read_bytes()
            events_snapshot = events_path.read_bytes()
            with pytest.MonkeyPatch.context() as mp3:
                mp3.setattr(
                    web_actions.SqliteBackend,
                    "append",
                    lambda *_a, **_kw: (_ for _ in ()).throw(web_actions.EventRejected("refused")),
                )
                with pytest.raises(web.WebError) as exc_dec:
                    web_actions.execute_prd_action(
                        env["repo"],
                        "fakoli",
                        {
                            "resolution": "Resolved anyway",
                            "binding": {
                                "kind": "prd_action",
                                "prd_id": prd_id,
                                "action": "resolve_decision",
                                "expected_revision": doc_uni["revision"],
                                "expected_status": doc_uni["status"],
                                "expected_source_sha256": doc_uni["source_digest"],
                                "decision_id": decision_id,
                                "resolution": None,
                                "notes": None,
                            },
                        },
                    )
                assert exc_dec.value.code == "resolution_failed"
                assert prd_file.read_bytes() == disk_snapshot
                assert events_path.read_bytes() == events_snapshot
        finally:
            backend.close()


def test_worker_stdin_byte_limit_durable_prd_abort_and_locked_release_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import io

    from anvil.state.backend import TransactionAborted

    # 1. >1_048_576-byte stdin payload is refused cleanly with invalid_request.
    oversized = io.TextIOWrapper(io.BytesIO(b"{" + b" " * 1_048_576 + b"}"), encoding="utf-8")
    monkeypatch.setattr(sys, "stdin", oversized)
    monkeypatch.setattr(sys, "argv", ["anvil.web_actions", "snapshot", "--stdin"])
    web_actions.main()
    err = json.loads(capsys.readouterr().out)
    assert err["ok"] is False and err["error"]["code"] == "invalid_request"

    # 2. revise_prd_action preserves on-disk PRD and raises outcome_unknown on post-log TransactionAborted.
    env = _seed_workspace(tmp_path, monkeypatch)
    prd_id = env["named_prd_id"]
    prd_file = prd_source_path(env["state_dir"], prd_id)
    backend = _new_backend(
        env["state_dir"], env["repo_root"], FrozenClock(datetime(2026, 12, 7, 11, 25, tzinfo=UTC))
    )
    try:
        prd_row = backend.get_prd(prd_id)
        assert prd_row is not None
        expected_rev = prd_row.revision
        expected_digest = prd_row.source_sha256

        # Test locked release guards (root_set_unsupported & claim_not_owned) inside execute_task_lock_action.
        ready_task = backend.get_task("T099")
        assert ready_task is not None
        ver = web_actions._version(backend, ready_task)

        rs_claim = SimpleNamespace(
            id="CLM-RS-LOCKED",
            task_id="T099",
            claimed_by="fakoli",
            status=ClaimStatus.active,
            root_set={"reservation_id": "R1"},
        )
        other_claim = SimpleNamespace(
            id="CLM-OTHER-LOCKED",
            task_id="T099",
            claimed_by="another-human",
            status=ClaimStatus.active,
            root_set=None,
        )
    finally:
        backend.close()

    with pytest.MonkeyPatch.context() as mp_rs:
        mp_rs.setattr(
            web_actions.SqliteBackend,
            "task_action_context",
            lambda _self, _tid: ([rs_claim], False),
        )
        with pytest.raises(web.WebError) as exc_rs:
            web_actions.execute_task_lock_action(
                env["repo"],
                "fakoli",
                {
                    "binding": {
                        "kind": "task_lock",
                        "task_id": "T099",
                        "prd_id": "default",
                        "action": "release",
                        "task_version": ver,
                        "claim_id": "CLM-RS-LOCKED",
                    }
                },
            )
        assert exc_rs.value.code == "root_set_unsupported"

    owned_claim = SimpleNamespace(
        id="CLM-OTHER-LOCKED",
        task_id="T099",
        claimed_by="fakoli",
        status=ClaimStatus.active,
        root_set=None,
    )
    own_calls = 0

    def flip_owner_after_read(_self: Any, _tid: str) -> tuple[list[Any], bool]:
        nonlocal own_calls
        own_calls += 1
        return ([owned_claim] if own_calls == 1 else [other_claim], False)

    with pytest.MonkeyPatch.context() as mp_own:
        mp_own.setattr(
            web_actions.SqliteBackend,
            "task_action_context",
            flip_owner_after_read,
        )
        with pytest.raises(web.WebError) as exc_own:
            web_actions.execute_task_lock_action(
                env["repo"],
                "fakoli",
                {
                    "binding": {
                        "kind": "task_lock",
                        "task_id": "T099",
                        "prd_id": "default",
                        "action": "release",
                        "task_version": ver,
                        "claim_id": "CLM-OTHER-LOCKED",
                    }
                },
            )
        assert exc_own.value.code == "claim_not_owned"
        assert own_calls == 2

    aborted_md = _sample_prd_markdown(
        title="Durable Abort PRD",
        summary="Post-log SQLite abort keeps new disk source synchronized with events.jsonl.",
    )
    orig_append = web_actions.SqliteBackend.append

    def append_log_then_abort(self: Any, draft: Any, *args: Any, **kwargs: Any) -> Any:
        if draft.action == "prd.revised":
            orig_append(self, draft, *args, **kwargs)
            raise TransactionAborted("simulated sqlite commit failure after log append")
        return orig_append(self, draft, *args, **kwargs)

    with pytest.MonkeyPatch.context() as mp_abort:
        mp_abort.setattr(web_actions.SqliteBackend, "append", append_log_then_abort)
        with pytest.raises(web.WebError) as exc_abort:
            web_actions.revise_prd_action(
                env["repo"],
                "fakoli",
                {
                    "prd_id": prd_id,
                    "expected_revision": expected_rev,
                    "expected_source_digest": expected_digest,
                    "markdown": aborted_md,
                },
            )
        assert exc_abort.value.code == "outcome_unknown"
        assert prd_file.read_text(encoding="utf-8") == aborted_md


def _post_v2(
    server: Any,
    path: str,
    payload: dict[str, Any],
    *,
    token: str | None = None,
) -> tuple[int, dict[str, Any]]:
    body = json.dumps(payload).encode("utf-8")
    headers: dict[str, str] = {
        "Host": f"127.0.0.1:{server.server_port}",
        "Origin": f"http://127.0.0.1:{server.server_port}",
        "Content-Type": "application/json",
        "Content-Length": str(len(body)),
    }
    if token is not None:
        headers["X-Anvil-CSRF"] = token
    conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
    try:
        conn.request("POST", path, body=body, headers=headers)
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8", errors="replace")
        ctype = resp.getheader("Content-Type") or ""
        return resp.status, (json.loads(raw) if "application/json" in ctype and raw else {})
    finally:
        conn.close()


def test_v2_global_settings_preview_confirm_security_and_cas(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_workspace(tmp_path, monkeypatch)
    fake_home = tmp_path / "home"
    monkeypatch.delenv("ANVIL_GLOBAL_CONFIG", raising=False)
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)

    cfg_path = tmp_path / "web-settings.json"
    cfg = web.WebConfig()
    cfg_path.write_text(cfg.model_dump_json(indent=2), encoding="utf-8")
    cfg_path.chmod(0o600)

    # Read-only server refuses settings mutations with 405
    ro_server = web.make_server(cfg_path, port=0, allow_writes=False)
    ro_thread = threading.Thread(target=ro_server.serve_forever, daemon=True)
    ro_thread.start()
    try:
        st_ro, _ = _post_v2(ro_server, "/api/v2/settings/preview", {"llm_provider": "agy"})
        assert st_ro == 405
    finally:
        ro_server.shutdown()
        ro_thread.join(timeout=3)
        ro_server.server_close()

    # Pre-seed unrelated global config key (jev) to prove preservation
    global_cfg = fake_home / ".config" / "anvil" / "config.yaml"
    global_cfg.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    global_cfg.write_text(
        "jev:\n  enabled: true\n  model: jev-1.13.0\n",
        encoding="utf-8",
    )

    server = web.make_server(cfg_path, port=0, allow_writes=True, actor="fakoli")
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
        conn.request("GET", "/api/v2/catalog")
        cat = json.loads(conn.getresponse().read().decode("utf-8"))
        conn.close()
        csrf = cat["csrf_token"]

        conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
        conn.request("GET", "/api/v2/settings")
        initial_settings = json.loads(conn.getresponse().read().decode("utf-8"))
        conn.close()

        # Missing CSRF -> 403
        st_nocsrf, _ = _post_v2(
            server, "/api/v2/settings/preview", {"llm_provider": "agy"}, token=None
        )
        assert st_nocsrf == 403

        # Reject unknown fields, literal API keys, unsafe URLs, query secrets, and scheme models
        for bad_payload in (
            {"secret_api_key": "sk-123"},
            {"llm_model": "sk-ant-secret-literal-1234"},
            {"custom_api_key_env": "sk-live-secret-key"},
            {"custom_api_key_env": "AKIAIOSFODNN7EXAMPLE"},
            {"custom_base_url": "http://example.test/v1"},
            {"custom_base_url": "https://user:pass@example.test/v1"},
            {"custom_base_url": "https://:@example.test/v1"},
            {"custom_base_url": "https://example.test/v1?api_key=secret123"},
            {"custom_base_url": "https://example.test/v1#fragment"},
            {"default_actor": "ghp_1234567890abcdefghijklmnopqrstuvwxyz"},
            {"bedrock_profile": "glpat-1234567890abcdefghij"},
            {"llm_model": "gemini-api://attacker.invalid/models/x"},
            {"auto_expand_threshold": 9},
            {"llm_provider": "agy", "clear_fields": ["llm_provider"]},
            {},
        ):
            st_bad, _ = _post_v2(server, "/api/v2/settings/preview", bad_payload, token=csrf)
            assert st_bad == 400, f"Expected 400 for {bad_payload}"

        # Preserve existing parent directory permissions while enforcing 0600 on config file
        global_cfg.parent.chmod(0o755)

        # Valid preview -> confirm updates settings atomically with 0600 mode and preserves jev
        st_prev, prev = _post_v2(
            server,
            "/api/v2/settings/preview",
            {
                "llm_provider": "agy",
                "llm_model": "gemini-3-pro",
                "llm_reasoning_effort": "high",
                "auto_expand_threshold": 3,
                "expected_config_digest": initial_settings["config_digest"],
            },
            token=csrf,
        )
        assert st_prev == 200, prev
        assert prev["requires_confirmation"] is True
        assert sorted(prev["diff_keys"]) == [
            "auto_expand_threshold",
            "llm_model",
            "llm_provider",
            "llm_reasoning_effort",
        ]

        st_conf, outcome = _post_v2(
            server,
            "/api/v2/settings/confirm",
            {"preview_id": prev["preview_id"], "confirmed": True},
            token=csrf,
        )
        assert st_conf == 200, outcome
        assert outcome["settings"]["llm_provider"] == "agy"
        assert outcome["settings"]["llm_model"] == "gemini-3-pro"
        assert (global_cfg.stat().st_mode & 0o777) == 0o600
        assert (global_cfg.parent.stat().st_mode & 0o777) == 0o755
        assert "jev-1.13.0" in global_cfg.read_text(encoding="utf-8")

        # Replaying single-use preview returns 409 preview_expired
        st_replay, err_replay = _post_v2(
            server,
            "/api/v2/settings/confirm",
            {"preview_id": prev["preview_id"], "confirmed": True},
            token=csrf,
        )
        assert st_replay == 409
        assert err_replay["error"]["code"] == "preview_expired"

        # Stale digest -> 409 settings_conflict
        st_stale, err_stale = _post_v2(
            server,
            "/api/v2/settings/preview",
            {
                "llm_provider": "codex",
                "expected_config_digest": initial_settings["config_digest"],
            },
            token=csrf,
        )
        assert st_stale == 409
        assert err_stale["error"]["code"] == "settings_conflict"

        # Disk change between preview and confirm -> 409 settings_conflict
        st_prev2, prev2 = _post_v2(
            server,
            "/api/v2/settings/preview",
            {
                "clear_fields": ["llm_model"],
                "expected_config_digest": outcome["settings"]["config_digest"],
            },
            token=csrf,
        )
        assert st_prev2 == 200
        global_cfg.write_text("llm_provider: codex\n", encoding="utf-8")
        st_race, err_race = _post_v2(
            server,
            "/api/v2/settings/confirm",
            {"preview_id": prev2["preview_id"], "confirmed": True},
            token=csrf,
        )
        assert st_race == 409
        assert err_race["error"]["code"] == "settings_conflict"

        # Atomic write OSError surfaces 502 config_write_error and cleans up temp file
        conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
        conn.request("GET", "/api/v2/settings")
        latest_settings = json.loads(conn.getresponse().read().decode("utf-8"))
        conn.close()
        st_prev3, prev3 = _post_v2(
            server,
            "/api/v2/settings/preview",
            {
                "llm_provider": "codex",
                "expected_config_digest": latest_settings["config_digest"],
            },
            token=csrf,
        )
        assert st_prev3 == 200
        with monkeypatch.context() as mp:
            def _fail_replace(src: Any, dst: Any) -> None:
                raise OSError("simulated replace failure")

            mp.setattr("anvil.api.writes.os.replace", _fail_replace)
            st_ioerr, err_io = _post_v2(
                server,
                "/api/v2/settings/confirm",
                {"preview_id": prev3["preview_id"], "confirmed": True},
                token=csrf,
            )
        assert st_ioerr == 502
        assert err_io["error"]["code"] == "config_write_error"
        assert not list(global_cfg.parent.glob("*.tmp"))
    finally:
        server.shutdown()
        thread.join(timeout=3)
        server.server_close()


def test_claim_renew_and_create_prd_preview_confirm_contracts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = _seed_workspace(tmp_path, monkeypatch)
    repo_id = env["repo"].id
    state_dir = env["state_dir"]
    task_id = env["secondary_task_id"]  # T099 (ready)

    # Read-only server refuses both new endpoints with 405
    with _running_v2_server(env["config_path"], allow_writes=False) as ro_server:
        st_ro1, _ = _http_json(
            ro_server,
            "POST",
            f"/api/v2/repositories/{repo_id}/tasks/default/{task_id}/claim/renew/preview",
            {},
        )
        assert st_ro1 == 405
        st_ro2, _ = _http_json(
            ro_server,
            "POST",
            f"/api/v2/repositories/{repo_id}/prds/create/preview",
            {"prd_id": "ro-prd", "title": "Read Only PRD"},
        )
        assert st_ro2 == 405

    with _running_v2_server(env["config_path"], allow_writes=True, actor="fakoli") as server:
        token = _csrf_token(server)

        # 1. Renew before any active claim -> 409 claim_conflict
        st_noclaim, err_noclaim = _http_json(
            server,
            "POST",
            f"/api/v2/repositories/{repo_id}/tasks/default/{task_id}/claim/renew/preview",
            {},
            token=token,
        )
        assert st_noclaim == 409 and isinstance(err_noclaim, dict)
        assert err_noclaim["error"]["code"] == "claim_conflict"

        # Claim T099 first via /tasks/default/T099/{preview,confirm}
        st_snap, snap = _http_json(server, "GET", f"/api/v2/repositories/{repo_id}/snapshot")
        assert st_snap == 200 and isinstance(snap, dict)
        t_version = snap["workflow"]["versions"][f"default:{task_id}"]
        st_cp, prev_claim = _http_json(
            server,
            "POST",
            f"/api/v2/repositories/{repo_id}/tasks/default/{task_id}/preview",
            {"action": "claim", "task_version": t_version},
            token=token,
        )
        assert st_cp == 200 and isinstance(prev_claim, dict)
        st_cc, out_claim = _http_json(
            server,
            "POST",
            f"/api/v2/repositories/{repo_id}/tasks/default/{task_id}/confirm",
            {"preview_id": prev_claim["preview_id"], "confirmed": True},
            token=token,
        )
        assert st_cc == 200 and isinstance(out_claim, dict)
        claim_id = out_claim["claim_id"]

        # 2. T099 has likely_files=["bin/src/anvil/web.py"] so without progress renew returns renewed=false
        st_rp1, prev_r1 = _http_json(
            server,
            "POST",
            f"/api/v2/repositories/{repo_id}/tasks/default/{task_id}/claim/renew/preview",
            {"claim_id": claim_id, "lease_minutes": 60},
            token=token,
        )
        assert st_rp1 == 200 and isinstance(prev_r1, dict)
        assert prev_r1["requires_confirmation"] is True
        assert any("renewed=false" in d for d in prev_r1["details"])
        st_rc1, out_r1 = _http_json(
            server,
            "POST",
            f"/api/v2/repositories/{repo_id}/tasks/default/{task_id}/claim/renew/confirm",
            {"preview_id": prev_r1["preview_id"], "confirmed": True},
            token=token,
        )
        assert st_rc1 == 200 and isinstance(out_r1, dict)
        assert out_r1["renewed"] is False
        assert out_r1["progress_source"] == "none"
        assert out_r1["renewal_count"] == 0

        # Emit a file_changed event for T099's expected file so renewal extends the lease
        backend = _new_backend(
            state_dir, env["repo_root"], FrozenClock(datetime.now(UTC))
        )
        backend.append(
            EventDraft(
                timestamp=datetime.now(UTC) + timedelta(seconds=1),
                actor="fakoli",
                action="file_changed",
                target_kind="file",
                target_id="bin/src/anvil/web.py",
                payload_json={"file": "bin/src/anvil/web.py", "actor": "fakoli"},
            )
        )
        backend.close()

        st_rp2, prev_r2 = _http_json(
            server,
            "POST",
            f"/api/v2/repositories/{repo_id}/tasks/default/{task_id}/claim/renew/preview",
            {"claim_id": claim_id, "lease_minutes": 180},
            token=token,
        )
        assert st_rp2 == 200 and isinstance(prev_r2, dict)
        assert any("Progress verified" in d for d in prev_r2["details"])

        # Cross-task confirm mismatch is refused cleanly
        st_mismatch, err_mismatch = _http_json(
            server,
            "POST",
            f"/api/v2/repositories/{repo_id}/tasks/default/{env['primary_task_id']}/claim/renew/confirm",
            {"preview_id": prev_r2["preview_id"], "confirmed": True},
            token=token,
        )
        assert st_mismatch == 409 and isinstance(err_mismatch, dict)
        assert err_mismatch["error"]["code"] == "preview_kind_mismatch"

        # Valid preview -> confirm extends lease and updates claim_telemetry
        st_rp3, prev_r3 = _http_json(
            server,
            "POST",
            f"/api/v2/repositories/{repo_id}/tasks/default/{task_id}/claim/renew/preview",
            {"claim_id": claim_id, "lease_minutes": 180},
            token=token,
        )
        assert st_rp3 == 200 and isinstance(prev_r3, dict)
        st_rc3, out_r3 = _http_json(
            server,
            "POST",
            f"/api/v2/repositories/{repo_id}/tasks/default/{task_id}/claim/renew/confirm",
            {"preview_id": prev_r3["preview_id"], "confirmed": True},
            token=token,
        )
        assert st_rc3 == 200 and isinstance(out_r3, dict)
        assert out_r3["ok"] is True
        assert out_r3["claim_id"] == claim_id
        assert out_r3["renewed"] is True
        assert out_r3["progress_source"] == "file_changed"
        assert out_r3["renewal_count"] == 1
        assert out_r3["last_renewed_at"] == out_r3["last_heartbeat_at"]

        st_insp, insp = _http_json(
            server, "GET", f"/api/v2/repositories/{repo_id}/tasks/default/{task_id}/inspection"
        )
        assert st_insp == 200 and isinstance(insp, dict)
        assert insp["claim_telemetry"]["renewal_count"] == 1
        assert insp["claim_telemetry"]["last_renewed_at"] == out_r3["last_renewed_at"]

        # Replaying consumed renewal preview returns 409 preview_expired
        st_replay, err_replay = _http_json(
            server,
            "POST",
            f"/api/v2/repositories/{repo_id}/tasks/default/{task_id}/claim/renew/confirm",
            {"preview_id": prev_r3["preview_id"], "confirmed": True},
            token=token,
        )
        assert st_replay == 409 and isinstance(err_replay, dict)
        assert err_replay["error"]["code"] == "preview_expired"

        # 3. Create PRD preview -> confirm (starter template + explicit >32KiB markdown)
        for bad_prd in (
            {"prd_id": "bad:id", "title": "Nope"},
            {"prd_id": "create", "title": "Reserved"},
            {"prd_id": "prd", "title": "Reserved alias"},
            {"prd_id": "valid-id"},  # missing both title and markdown
        ):
            st_bad_prd, _ = _http_json(
                server,
                "POST",
                f"/api/v2/repositories/{repo_id}/prds/create/preview",
                bad_prd,
                token=token,
            )
            assert st_bad_prd == 400, (bad_prd, st_bad_prd)

        # Duplicate existing PRD -> 409 prd_exists
        st_dup, err_dup = _http_json(
            server,
            "POST",
            f"/api/v2/repositories/{repo_id}/prds/create/preview",
            {"prd_id": "v2-spec", "title": "Duplicate"},
            token=token,
        )
        assert st_dup == 409 and isinstance(err_dup, dict)
        assert err_dup["error"]["code"] == "prd_exists"

        # Case-alias collision on disk (CaseTest.md vs casetest) -> 409 prd_exists
        (state_dir / "prds" / "CaseTest.md").write_text("# Alias\n", encoding="utf-8")
        st_alias, err_alias = _http_json(
            server,
            "POST",
            f"/api/v2/repositories/{repo_id}/prds/create/preview",
            {"prd_id": "casetest", "title": "Case Alias"},
            token=token,
        )
        assert st_alias == 409 and isinstance(err_alias, dict)
        assert err_alias["error"]["code"] == "prd_exists"

        # Starter template creation
        st_cp1, prev_p1 = _http_json(
            server,
            "POST",
            f"/api/v2/repositories/{repo_id}/prds/create/preview",
            {"prd_id": "overseer-ui", "title": "Overseer UI", "summary": "Starter PRD."},
            token=token,
        )
        assert st_cp1 == 200 and isinstance(prev_p1, dict)
        assert prev_p1["requires_confirmation"] is True
        st_cc1, doc_p1 = _http_json(
            server,
            "POST",
            f"/api/v2/repositories/{repo_id}/prds/create/confirm",
            {"preview_id": prev_p1["preview_id"], "confirmed": True},
            token=token,
        )
        assert st_cc1 == 200 and isinstance(doc_p1, dict)
        assert doc_p1["prd_id"] == "overseer-ui"
        assert doc_p1["title"] == "Overseer UI"
        assert doc_p1["status"] == "draft"
        assert doc_p1["content_available"] is True

        # Explicit >32 KiB markdown body passes web.py MAX_REVISION_BYTES
        big_summary = "x" * 35_000
        big_md = _sample_prd_markdown(title="Large Overseer PRD", summary=big_summary)
        st_cp2, prev_p2 = _http_json(
            server,
            "POST",
            f"/api/v2/repositories/{repo_id}/prds/create/preview",
            {"prd_id": "large-prd", "markdown": big_md},
            token=token,
        )
        assert st_cp2 == 200 and isinstance(prev_p2, dict)
        st_cc2, doc_p2 = _http_json(
            server,
            "POST",
            f"/api/v2/repositories/{repo_id}/prds/create/confirm",
            {"preview_id": prev_p2["preview_id"], "confirmed": True},
            token=token,
        )
        assert st_cc2 == 200 and isinstance(doc_p2, dict)
        assert doc_p2["prd_id"] == "large-prd"
        assert doc_p2["source_size_bytes"] == len(big_md.encode("utf-8"))

        # Confirming with another preview after disk race fails closed with 409 prd_exists
        st_cp3, prev_p3 = _http_json(
            server,
            "POST",
            f"/api/v2/repositories/{repo_id}/prds/create/preview",
            {"prd_id": "race-prd", "title": "Race PRD"},
            token=token,
        )
        assert st_cp3 == 200 and isinstance(prev_p3, dict)
        prd_source_path(state_dir, "race-prd").write_text("# Race\n", encoding="utf-8")
        st_cc3, err_cc3 = _http_json(
            server,
            "POST",
            f"/api/v2/repositories/{repo_id}/prds/create/confirm",
            {"preview_id": prev_p3["preview_id"], "confirmed": True},
            token=token,
        )
        assert st_cc3 == 409 and isinstance(err_cc3, dict)
        assert err_cc3["error"]["code"] == "prd_exists"

    # Actor mismatch on claim/renew -> 409 claim_not_owned
    with _running_v2_server(env["config_path"], allow_writes=True, actor="other-actor") as other_srv:
        other_token = _csrf_token(other_srv)
        st_own, err_own = _http_json(
            other_srv,
            "POST",
            f"/api/v2/repositories/{repo_id}/tasks/default/{task_id}/claim/renew/preview",
            {},
            token=other_token,
        )
        assert st_own == 409 and isinstance(err_own, dict)
        assert err_own["error"]["code"] == "claim_not_owned"


def _read_sse_frame(
    sock: socket.socket,
    buf: bytearray,
    *,
    timeout: float = 5.0,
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
        return _read_sse_frame(sock, buf, timeout=timeout)
    return event_name, event_id, json.loads("\n".join(data_lines))


def test_overseer_plan_review_tasks_and_bundles_preview_confirm_contracts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = _seed_workspace(tmp_path, monkeypatch)
    repo_id = env["repo"].id
    state_dir = env["state_dir"]

    # Read-only server refuses all new endpoints with 405
    with _running_v2_server(env["config_path"], allow_writes=False) as ro_srv:
        for endpoint, payload in (
            ("score/preview", {}),
            ("plan/preview", {}),
            ("review-tasks/preview", {}),
            ("bundles/create/preview", {"bundle_id": "B001", "task_ids": ["T001"]}),
            ("bundles/B001/checkpoint/preview", {"commit_sha": "abcdef1"}),
        ):
            st_ro, _ = _http_json(
                ro_srv,
                "POST",
                f"/api/v2/repositories/{repo_id}/{endpoint}",
                payload,
            )
            assert st_ro == 405, (endpoint, st_ro)

    with _running_v2_server(env["config_path"], allow_writes=True, actor="fakoli") as server:
        token = _csrf_token(server)

        # Validation failures (strict models, mutual exclusions, unsafe URLs)
        for endpoint, bad_body in (
            ("score/preview", {"prd_id": "default", "all_prds": True}),
            ("score/preview", {"use_llm": False, "provider": "agy"}),
            ("plan/preview", {"use_llm": True, "no_llm": True}),
            ("plan/preview", {"acknowledge_bundle_limits": True}),
            ("review-tasks/preview", {"prd_id": "default", "all_prds": True}),
            ("bundles/create/preview", {"bundle_id": "B1", "task_ids": ["T1", "T1"]}),
            ("bundles/B1/checkpoint/preview", {}),
            ("bundles/B1/checkpoint/preview", {"pr_url": "https://user:pass@example.test/pr/1"}),
        ):
            st_bad, err_bad = _http_json(
                server,
                "POST",
                f"/api/v2/repositories/{repo_id}/{endpoint}",
                bad_body,
                token=token,
            )
            assert st_bad == 400 and isinstance(err_bad, dict), (endpoint, bad_body, st_bad)
            assert err_bad["error"]["code"] == "invalid_request"

        # Seed a new campaign PRD with one ready-eligible task (T001) and one gate-blocked task (T002)
        campaign_md = """# Project: Campaign Flow

## Summary

End-to-end overseer loop test campaign.

## Goals

- Complete overseer loop cleanly.

## Requirements

- R001: Support overseer loop.

## Features

### F001: Core Loop
Overseer workflow.
**Requirements:** R001

## Tasks

### T001: Ready-eligible task
**Feature:** F001
**Priority:** high
**Likely files:** README.md

Implement core loop endpoint.

**Acceptance criteria:**
- Endpoint returns 200.

**Verification:**
- `pytest -q`

### T002: Blocked task without verification
**Feature:** F001
**Priority:** medium
**Likely files:** docs/notes.md

Draft task waiting for verification commands.

**Acceptance criteria:**
- Something measurable.
"""
        st_cp, prev_cp = _http_json(
            server,
            "POST",
            f"/api/v2/repositories/{repo_id}/prds/create/preview",
            {"prd_id": "campaign", "markdown": campaign_md},
            token=token,
        )
        assert st_cp == 200 and isinstance(prev_cp, dict)
        st_cc, doc_cc = _http_json(
            server,
            "POST",
            f"/api/v2/repositories/{repo_id}/prds/create/confirm",
            {"preview_id": prev_cp["preview_id"], "confirmed": True},
            token=token,
        )
        assert st_cc == 200 and isinstance(doc_cc, dict)
        assert doc_cc["prd_id"] == "campaign"

        # 1. Plan preview -> stale disk edit triggers 409 stale_preview on confirm
        st_pp_stale, prev_plan_stale = _http_json(
            server,
            "POST",
            f"/api/v2/repositories/{repo_id}/plan/preview",
            {"prd_id": "campaign"},
            token=token,
        )
        assert st_pp_stale == 200 and isinstance(prev_plan_stale, dict)
        prd_file = prd_source_path(state_dir, "campaign")
        prd_file.write_text(campaign_md + "\n<!-- drifted -->\n", encoding="utf-8")
        st_pc_stale, err_pc_stale = _http_json(
            server,
            "POST",
            f"/api/v2/repositories/{repo_id}/plan/confirm",
            {"preview_id": prev_plan_stale["preview_id"], "confirmed": True},
            token=token,
        )
        assert st_pc_stale == 409 and isinstance(err_pc_stale, dict)
        assert err_pc_stale["error"]["code"] == "stale_preview"

        # Plan preview with use_llm=True works without explicit no_llm=False
        st_pp_llm, prev_plan_llm = _http_json(
            server,
            "POST",
            f"/api/v2/repositories/{repo_id}/plan/preview",
            {"prd_id": "campaign", "use_llm": True, "provider": "agy"},
            token=token,
        )
        assert st_pp_llm == 200 and isinstance(prev_plan_llm, dict)

        # Fresh plan preview + confirm persists F001, T001, T002 cleanly with actor attribution
        st_pp, prev_plan = _http_json(
            server,
            "POST",
            f"/api/v2/repositories/{repo_id}/plan/preview",
            {"prd_id": "campaign", "propose_bundles": True},
            token=token,
        )
        assert st_pp == 200 and isinstance(prev_plan, dict)
        assert prev_plan["requires_confirmation"] is True
        st_pc, plan_out = _http_json(
            server,
            "POST",
            f"/api/v2/repositories/{repo_id}/plan/confirm",
            {"preview_id": prev_plan["preview_id"], "confirmed": True},
            token=token,
        )
        assert st_pc == 200 and isinstance(plan_out, dict), plan_out
        assert plan_out["ok"] is True
        assert plan_out["prd_id"] == "campaign"
        assert plan_out["features"] == 1
        assert plan_out["tasks"] == 2
        assert set(plan_out["promoted_to_drafted"]) == {"campaign:T001", "campaign:T002"}
        assert isinstance(plan_out["bundle_plan"], dict)

        # 2. Review-tasks preview + confirm promotes T001 to ready and reports T002 blocked
        st_rtp, prev_rt = _http_json(
            server,
            "POST",
            f"/api/v2/repositories/{repo_id}/review-tasks/preview",
            {"prd_id": "campaign"},
            token=token,
        )
        assert st_rtp == 200 and isinstance(prev_rt, dict)
        st_rtc, rt_out = _http_json(
            server,
            "POST",
            f"/api/v2/repositories/{repo_id}/review-tasks/confirm",
            {"preview_id": prev_rt["preview_id"], "confirmed": True},
            token=token,
        )
        assert st_rtc == 200 and isinstance(rt_out, dict), rt_out
        assert rt_out["promoted_to_reviewed"] == ["campaign:T001"]
        assert rt_out["promoted_to_ready"] == ["campaign:T001"]
        assert len(rt_out["blocked"]) == 1
        assert rt_out["blocked"][0]["task_id"] == "campaign:T002"
        assert rt_out["prd_status_hint"] == "draft"

        # 3. Bundles create preview + confirm
        st_bcp, prev_bc = _http_json(
            server,
            "POST",
            f"/api/v2/repositories/{repo_id}/bundles/create/preview",
            {"bundle_id": "B002", "prd_id": "campaign", "task_ids": ["T001"]},
            token=token,
        )
        assert st_bcp == 200 and isinstance(prev_bc, dict), prev_bc
        st_bcc, bc_out = _http_json(
            server,
            "POST",
            f"/api/v2/repositories/{repo_id}/bundles/create/confirm",
            {"preview_id": prev_bc["preview_id"], "confirmed": True},
            token=token,
        )
        assert st_bcc == 200 and isinstance(bc_out, dict), bc_out
        assert bc_out["ok"] is True
        assert bc_out["bundle"]["id"] == "B002"
        assert bc_out["bundle"]["coordinator"] == "fakoli"
        assert bc_out["bundle"]["task_ids"] == ["campaign:T001"]
        assert bc_out["execution_plan"]["bundle_id"] == "B002"

        # Duplicate bundle creation fails closed with 409 bundle_exists
        st_bdup, err_bdup = _http_json(
            server,
            "POST",
            f"/api/v2/repositories/{repo_id}/bundles/create/preview",
            {"bundle_id": "B002", "prd_id": "campaign", "task_ids": ["T001"]},
            token=token,
        )
        assert st_bdup == 409 and isinstance(err_bdup, dict)
        assert err_bdup["error"]["code"] == "bundle_exists"

        # 4. Bundle checkpoint preview + confirm (URL/body mismatch -> 400)
        st_bmis, err_bmis = _http_json(
            server,
            "POST",
            f"/api/v2/repositories/{repo_id}/bundles/B002/checkpoint/preview",
            {"bundle_id": "B999", "commit_sha": "abc1234"},
            token=token,
        )
        assert st_bmis == 400 and isinstance(err_bmis, dict)
        assert err_bmis["error"]["code"] == "invalid_request"

        st_cpp, prev_cp_b = _http_json(
            server,
            "POST",
            f"/api/v2/repositories/{repo_id}/bundles/B002/checkpoint/preview",
            {"commit_sha": "abc1234", "pr_url": "https://example.test/org/repo/pull/7"},
            token=token,
        )
        assert st_cpp == 200 and isinstance(prev_cp_b, dict)
        st_cpc, cp_out = _http_json(
            server,
            "POST",
            f"/api/v2/repositories/{repo_id}/bundles/B002/checkpoint/confirm",
            {"preview_id": prev_cp_b["preview_id"], "confirmed": True},
            token=token,
        )
        assert st_cpc == 200 and isinstance(cp_out, dict), cp_out
        assert cp_out["bundle_id"] == "B002"
        assert cp_out["commit_sha"] == "abc1234"
        assert cp_out["pr_url"] == "https://example.test/org/repo/pull/7"
        assert cp_out["recorded_by"] == "fakoli"

        # Verify actor attribution in events.jsonl
        events_lines = [
            json.loads(line)
            for line in (state_dir / "events.jsonl").read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        actions_by_fakoli = {ev["action"] for ev in events_lines if ev["actor"] == "fakoli"}
        assert {
            "planning.batch_applied",
            "bundle.created",
            "bundle.checkpoint_recorded",
        }.issubset(actions_by_fakoli)

    # Actor mismatch on bundle checkpoint -> 409 claim_not_owned
    with _running_v2_server(env["config_path"], allow_writes=True, actor="other-actor") as other_srv:
        other_token = _csrf_token(other_srv)
        st_own, err_own = _http_json(
            other_srv,
            "POST",
            f"/api/v2/repositories/{repo_id}/bundles/B002/checkpoint/preview",
            {"commit_sha": "def5678"},
            token=other_token,
        )
        assert st_own == 409 and isinstance(err_own, dict)
        assert err_own["error"]["code"] == "claim_not_owned"


def test_background_score_dispatch_polling_sse_and_slot_isolation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = _seed_workspace(tmp_path, monkeypatch)
    repo_id = env["repo"].id
    state_dir = env["state_dir"]

    # 1. Real background deterministic score with SSE score_job + frontier events
    with _running_v2_server(env["config_path"], allow_writes=True, actor="fakoli") as server:
        token = _csrf_token(server)

        # Open SSE stream before confirming score
        sock = socket.create_connection(("127.0.0.1", server.server_port), timeout=5)
        try:
            sock.sendall(
                (
                    f"GET /api/v2/events?repository_id={repo_id} HTTP/1.1\r\n"
                    f"Host: 127.0.0.1:{server.server_port}\r\n"
                    f"Accept: text/event-stream\r\n\r\n"
                ).encode("ascii")
            )
            buf = bytearray()
            while b"\r\n\r\n" not in buf:
                buf.extend(sock.recv(4096))
            _, _, rest = buf.partition(b"\r\n\r\n")
            buf = bytearray(rest)
            ev_hello, _, _ = _read_sse_frame(sock, buf)
            assert ev_hello == "hello"

            # Preview & Confirm score (all_prds=True -> scores T001 & T099)
            st_sp, prev_s = _http_json(
                server,
                "POST",
                f"/api/v2/repositories/{repo_id}/score/preview",
                {"all_prds": True, "rescore": True},
                token=token,
            )
            assert st_sp == 200 and isinstance(prev_s, dict)
            st_sc, job_initial = _http_json(
                server,
                "POST",
                f"/api/v2/repositories/{repo_id}/score/confirm",
                {"preview_id": prev_s["preview_id"], "confirmed": True},
                token=token,
            )
            assert st_sc == 202 and isinstance(job_initial, dict), job_initial
            job_id = job_initial["job_id"]
            assert job_initial["state"] in {"queued", "running", "succeeded"}

            # Poll GET /score/jobs/{job_id} until succeeded
            deadline = time.monotonic() + 15.0
            final_job: dict[str, Any] | None = None
            while time.monotonic() < deadline:
                st_poll, job_polled = _http_json(
                    server, "GET", f"/api/v2/repositories/{repo_id}/score/jobs/{job_id}"
                )
                assert st_poll == 200 and isinstance(job_polled, dict)
                if job_polled["state"] == "succeeded":
                    final_job = job_polled
                    break
                assert job_polled["state"] in {"queued", "running"}, job_polled
                time.sleep(0.05)
            assert final_job is not None, "Background score job did not complete within 15s"
            assert final_job["scored_count"] >= 2
            assert "T001" in final_job["scored_task_ids"]

            # List score jobs endpoint includes job_id
            st_list, jobs_list = _http_json(
                server, "GET", f"/api/v2/repositories/{repo_id}/score/jobs"
            )
            assert st_list == 200 and isinstance(jobs_list, dict)
            assert any(item["job_id"] == job_id for item in jobs_list["jobs"])

            # Verify SSE stream received both score_job (succeeded) and frontier updates
            seen_score_succeeded = False
            seen_frontier = False
            sse_deadline = time.monotonic() + 5.0
            while time.monotonic() < sse_deadline and not (seen_score_succeeded and seen_frontier):
                ev_name, _, ev_payload = _read_sse_frame(sock, buf, timeout=3.0)
                if ev_name == "score_job" and ev_payload.get("job_id") == job_id:
                    if ev_payload.get("state") == "succeeded":
                        seen_score_succeeded = True
                elif ev_name == "frontier":
                    seen_frontier = True
            assert seen_score_succeeded, "Expected SSE score_job succeeded event"
            assert seen_frontier, "Expected SSE frontier event after task.scored"
        finally:
            sock.close()

        # Verify task.scored actor attribution in events.jsonl
        scored_actors = [
            json.loads(line)["actor"]
            for line in (state_dir / "events.jsonl").read_text(encoding="utf-8").splitlines()
            if line.strip() and json.loads(line)["action"] == "task.scored"
        ]
        assert "fakoli" in scored_actors

        # Unknown job_id -> 404 job_not_found; bad format -> 400 invalid_identifier
        st_404, err_404 = _http_json(
            server, "GET", f"/api/v2/repositories/{repo_id}/score/jobs/{'f' * 32}"
        )
        assert st_404 == 404 and err_404["error"]["code"] == "job_not_found"
        st_400, err_400 = _http_json(
            server, "GET", f"/api/v2/repositories/{repo_id}/score/jobs/not-hex"
        )
        assert st_400 == 400 and err_400["error"]["code"] == "invalid_identifier"

        # 2. LLM API provider without llm_allow_api=True refuses at preview (409 provider_unavailable)
        st_api_no, err_api_no = _http_json(
            server,
            "POST",
            f"/api/v2/repositories/{repo_id}/score/preview",
            {"task_id": "T001", "use_llm": True, "provider": "openai", "model": "gpt-5"},
            token=token,
        )
        assert st_api_no == 409 and isinstance(err_api_no, dict)
        assert err_api_no["error"]["code"] == "provider_unavailable"

    # 3. Verify slow background score NEVER exhausts WebHTTPServer.request_slots
    started_gate = threading.Event()
    release_gate = threading.Event()
    orig_reader_output = web._reader_output

    def slow_score_reader(
        repository: web.Repository,
        *,
        mutation: bool = False,
        stdin_bytes: bytes | None = None,
    ) -> bytes:
        assert stdin_bytes is not None
        if "score_execute" in repository.reader_argv:
            started_gate.set()
            assert release_gate.wait(timeout=10.0)
            return json.dumps(
                {
                    "ok": True,
                    "data": {
                        "prd_id": "default",
                        "all_prds": False,
                        "count": 1,
                        "scored_task_ids": ["T001"],
                        "provider_used": "agy",
                        "expansion_queue": [],
                    },
                }
            ).encode("utf-8")
        return orig_reader_output(repository, mutation=mutation, stdin_bytes=stdin_bytes)

    monkeypatch.setattr(web, "_reader_output", slow_score_reader)
    with _running_v2_server(env["config_path"], allow_writes=True, actor="fakoli") as server:
        token = _csrf_token(server)
        st_p, prev = _http_json(
            server,
            "POST",
            f"/api/v2/repositories/{repo_id}/score/preview",
            {
                "prd_id": "default",
                "task_id": "T001",
                "use_llm": True,
                "provider": "agy",
                "model": "gemini-3-pro",
                "reasoning_effort": "high",
            },
            token=token,
        )
        assert st_p == 200 and isinstance(prev, dict)
        st_c, job_resp = _http_json(
            server,
            "POST",
            f"/api/v2/repositories/{repo_id}/score/confirm",
            {"preview_id": prev["preview_id"], "confirmed": True},
            token=token,
        )
        assert st_c == 202 and isinstance(job_resp, dict)
        assert started_gate.wait(timeout=5.0), "Background score worker did not start"

        # While the background score job is blocked, all 8 request_slots are free and reads work
        acquired = 0
        try:
            for _ in range(8):
                assert server.request_slots.acquire(timeout=1.0)
                acquired += 1
        finally:
            for _ in range(acquired):
                server.request_slots.release()

        st_cat, _ = _http_json(server, "GET", "/api/v2/catalog")
        assert st_cat == 200
        st_job, running_job = _http_json(
            server, "GET", f"/api/v2/repositories/{repo_id}/score/jobs/{job_resp['job_id']}"
        )
        assert st_job == 200 and running_job["state"] == "running"
        assert running_job["provider"] == "agy"
        assert running_job["model"] == "gemini-3-pro"
        assert running_job["reasoning_effort"] == "high"

        release_gate.set()
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            _, done_job = _http_json(
                server, "GET", f"/api/v2/repositories/{repo_id}/score/jobs/{job_resp['job_id']}"
            )
            if done_job["state"] == "succeeded":
                assert done_job["provider_used"] == "agy"
                break
            time.sleep(0.05)
        else:
            raise AssertionError("Slow background score did not finish after release")


def test_open_and_close_workspace_endpoints_and_cache_invalidation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from anvil.cli._helpers import resolve_enrolled_state_dir
    from tests.test_api_v2_reads import _ingest_prd, _seed_project

    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.delenv("ANVIL_STATE_LAYOUT", raising=False)

    cfg_root = tmp_path / "cfg-ws"
    extra_root = tmp_path / "extra-ws"
    uninit_root = tmp_path / "uninit-ws"
    uninit_root.mkdir()
    _init_git_repo(cfg_root)
    _init_git_repo(extra_root)
    clock = FrozenClock(datetime(2026, 12, 8, 12, 0, tzinfo=UTC))
    sample_prd = (
        "# Workspace\n\n## Summary\nDemo.\n\n## Goals\n- Verify open/close.\n\n"
        "## Requirements\n- R001: Demo.\n\n"
        "## Features\n### F001: Core\n**Requirements:** R001\n\n"
        "## Tasks\n### T001: Task\n**Feature:** F001\n"
        "**Priority:** medium\n**Likely files:** README.md\n\nTask body.\n\n"
        "**Acceptance criteria:**\n- Done\n\n**Verification:**\n- `true`\n"
    )
    for root, pid, lbl in ((cfg_root, "cfg-ws", "Cfg WS"), (extra_root, "extra-ws", "Extra WS")):
        sd = _resolve_state_dir(root)
        sd.mkdir(parents=True, exist_ok=True)
        b = _new_backend(sd, root, clock)
        _seed_project(b, pid, lbl)
        b.close()
        _ingest_prd(root, sd, prd_id="default", title=lbl, markdown=sample_prd, monkeypatch=monkeypatch)

    config_path = fake_home / ".anvil" / "web" / "config.json"
    cfg_repo = web.enroll_repository(config_path, cfg_root)

    with _running_v2_server(config_path, allow_writes=True, actor="fakoli") as server:
        token = _csrf_token(server)

        # 1. Uninitialized folder -> 400 not_an_anvil_workspace
        st_uninit, body_uninit = _http_json(
            server,
            "POST",
            "/api/v2/repositories/open",
            {"root": str(uninit_root)},
            token=token,
        )
        assert st_uninit == 400
        assert body_uninit["error"]["code"] == "not_an_anvil_workspace"

        # 2. Initialized workspace -> 200 opened, appears in catalog, snapshot works
        st_open, body_open = _http_json(
            server,
            "POST",
            "/api/v2/repositories/open",
            {"root": str(extra_root), "label": "Extra Live WS"},
            token=token,
        )
        assert st_open == 200
        assert body_open["action"] == "opened"
        opened_id = body_open["repository"]["id"]
        assert body_open["repository"]["source"] == "web_ui"
        assert body_open["repository"]["removable"] is True

        st_cat, body_cat = _http_json(server, "GET", "/api/v2/catalog")
        assert st_cat == 200
        assert {r["id"] for r in body_cat["repositories"]} == {cfg_repo.id, opened_id}

        # Populate read cache for opened repo, then verify /close invalidates + removes it
        st_snap, _ = _http_json(server, "GET", f"/api/v2/repositories/{opened_id}/snapshot")
        assert st_snap == 200
        assert server.read_index is not None

        # 3. Attempting to close config-managed repo returns 409 config_managed_repository
        st_cfg_close, body_cfg_close = _http_json(
            server,
            "POST",
            f"/api/v2/repositories/{cfg_repo.id}/close",
            {},
            token=token,
        )
        assert st_cfg_close == 409
        assert body_cfg_close["error"]["code"] == "config_managed_repository"

        # 4. Closing web-opened repo removes it without deleting disk files
        st_close, body_close = _http_json(
            server,
            "POST",
            f"/api/v2/repositories/{opened_id}/close",
            {},
            token=token,
        )
        assert st_close == 200
        assert body_close["repository_id"] == opened_id
        assert (resolve_enrolled_state_dir(extra_root) / "state.db").exists()

        st_cat_after, body_cat_after = _http_json(server, "GET", "/api/v2/catalog")
        assert st_cat_after == 200
        assert [r["id"] for r in body_cat_after["repositories"]] == [cfg_repo.id]

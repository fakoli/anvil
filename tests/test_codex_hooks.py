"""Tests for the B41 Codex/cross-harness hook verbs: `anvil hook stop-gate` and
`anvil hook heartbeat`.

`stop-gate` is the OPT-IN Stop-hook evidence gate — it reuses `gate-check`'s
`decide_from_rows`, so a block here must agree with `gate-check` (parity). It is
default-OPEN, loop-guarded via `stop_hook_active`, and emits Codex's
`{"decision":"block",...}` + exit 2 on a block. `heartbeat` renews the actor's
active claim lease(s) on tool activity and always exits 0.
"""

from __future__ import annotations

import json
import os
import sys
import types
from pathlib import Path

from typer.testing import CliRunner

import anvil.cli.hooks  # noqa: F401
from anvil.cli import app

hooks_mod = sys.modules["anvil.cli.hooks"]
runner = CliRunner()


def test_stop_gate_help_matches_runtime_actor_precedence() -> None:
    result = runner.invoke(app, ["hook", "stop-gate", "--help"])

    assert result.exit_code == 0, result.output
    # Rich help wraps cells with a vertical table border under Typer 0.27.1;
    # remove the presentation glyph so semantic words remain contiguous.
    normalized = " ".join(result.output.replace("│", " ").split())
    precedence = normalized[normalized.index("Precedence:") :]
    assert precedence.index("--actor") < precedence.index("ANVIL_ACTOR")
    assert precedence.index("ANVIL_ACTOR") < precedence.index("ANVIL_GATE_ACTOR")
    assert precedence.index("ANVIL_GATE_ACTOR") < precedence.index("derived local")
    assert "or 'agent'" not in normalized


def test_dispatch_check_claim_extracts_payload(tmp_path, monkeypatch) -> None:
    calls: list[dict[str, object]] = []
    monkeypatch.setattr(hooks_mod, "_has_any_anvil_state", lambda cwd: True)

    def _fake_check_claim(*, file, actor, cwd):  # noqa: ANN001, ANN202,A002
        calls.append({"file": file, "actor": actor, "cwd": cwd})

    monkeypatch.setattr(hooks_mod, "hook_check_claim", _fake_check_claim)
    payload = {
        "tool_name": "Edit",
        "tool_input": {"path": "src/app.py"},
        "session_id": "sess-1",
    }
    r = runner.invoke(
        app,
        ["hook", "dispatch", "check-claim", "--cwd", str(tmp_path)],
        input=json.dumps(payload),
        catch_exceptions=False,
    )
    assert r.exit_code == 0
    assert calls == [{"file": "src/app.py", "actor": "sess-1", "cwd": tmp_path}]


def test_dispatch_uses_payload_cwd_when_flag_omitted(tmp_path, monkeypatch) -> None:
    calls: list[dict[str, object]] = []
    monkeypatch.setattr(hooks_mod, "_has_any_anvil_state", lambda cwd: True)

    def _fake_record_file_change(*, file, tool, actor, cwd):  # noqa: ANN001, ANN202,A002
        calls.append({"file": file, "tool": tool, "actor": actor, "cwd": cwd})

    monkeypatch.setattr(hooks_mod, "hook_record_file_change", _fake_record_file_change)
    payload = {
        "cwd": str(tmp_path),
        "tool_name": "Write",
        "tool_input": {"path": "src/from-payload.py"},
        "session_id": "sess-payload",
    }
    r = runner.invoke(
        app,
        ["hook", "dispatch", "record-file-change"],
        input=json.dumps(payload),
        catch_exceptions=False,
    )
    assert r.exit_code == 0
    assert calls == [
        {
            "file": "src/from-payload.py",
            "tool": "Write",
            "actor": "sess-payload",
            "cwd": tmp_path,
        }
    ]


def test_dispatch_fast_paths_without_state(tmp_path, monkeypatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr(hooks_mod, "_has_any_anvil_state", lambda cwd: False)
    monkeypatch.setattr(
        hooks_mod,
        "hook_record_file_change",
        lambda **kwargs: calls.append("record"),
    )
    payload = {
        "tool_name": "Write",
        "tool_input": {"path": "src/app.py"},
        "session_id": "sess-1",
    }
    r = runner.invoke(
        app,
        ["hook", "dispatch", "record-file-change", "--cwd", str(tmp_path)],
        input=json.dumps(payload),
        catch_exceptions=False,
    )
    assert r.exit_code == 0
    assert calls == []


def test_dispatch_capture_evidence_extracts_payload_and_temp_files(
    tmp_path, monkeypatch
) -> None:
    calls: list[dict[str, object]] = []
    temp_paths: list[Path] = []
    monkeypatch.setattr(hooks_mod, "_has_any_anvil_state", lambda cwd: True)

    def _fake_capture(
        *,
        command,
        exit_code,
        stdout_file,
        stderr_file,
        output_sha256,
        actor,
        cwd,
    ):  # noqa: ANN001, ANN202
        # The dispatcher must pass every Typer option explicitly; an omitted
        # ``output_sha256`` would arrive in the real command as an OptionInfo.
        assert output_sha256 is None
        temp_paths.extend([stdout_file, stderr_file])
        calls.append(
            {
                "command": command,
                "exit_code": exit_code,
                "stdout": stdout_file.read_text(encoding="utf-8"),
                "stderr": stderr_file.read_text(encoding="utf-8"),
                "actor": actor,
                "cwd": cwd,
            }
        )

    monkeypatch.setattr(hooks_mod, "hook_capture_evidence", _fake_capture)
    payload = {
        "tool_input": {"command": "pytest -q"},
        "tool_response": {"stdout": "ok", "stderr": "warn", "exit_code": 1},
        "session_id": "sess-2",
    }
    r = runner.invoke(
        app,
        ["hook", "dispatch", "capture-evidence", "--cwd", str(tmp_path)],
        input=json.dumps(payload),
        catch_exceptions=False,
    )
    assert r.exit_code == 0
    assert calls == [
        {
            "command": "pytest -q",
            "exit_code": 1,
            "stdout": "ok",
            "stderr": "warn",
            "actor": "sess-2",
            "cwd": tmp_path,
        }
    ]
    assert temp_paths and all(not p.exists() for p in temp_paths)


def test_dispatch_capture_evidence_ignores_non_verification_command(
    tmp_path, monkeypatch
) -> None:
    calls: list[str] = []
    monkeypatch.setattr(hooks_mod, "_has_any_anvil_state", lambda cwd: True)
    monkeypatch.setattr(
        hooks_mod,
        "hook_capture_evidence",
        lambda **kwargs: calls.append("capture"),
    )
    payload = {
        "tool_input": {"command": "echo hello"},
        "tool_response": {"stdout": "hello", "stderr": "", "exit_code": 0},
        "session_id": "sess-2",
    }
    r = runner.invoke(
        app,
        ["hook", "dispatch", "capture-evidence", "--cwd", str(tmp_path)],
        input=json.dumps(payload),
        catch_exceptions=False,
    )
    assert r.exit_code == 0
    assert calls == []


def test_dispatch_capture_evidence_never_infers_passing_exit_code(
    tmp_path, monkeypatch
) -> None:
    calls: list[str] = []
    monkeypatch.setattr(hooks_mod, "_has_any_anvil_state", lambda cwd: True)
    monkeypatch.setattr(
        hooks_mod,
        "hook_capture_evidence",
        lambda **kwargs: calls.append("capture"),
    )
    for response in (
        {"stdout": "ok"},
        {"exit_code": "not-an-int"},
        {"exit_code": "0"},
        {"exit_code": 0.5},
    ):
        payload = {
            "tool_input": {"command": "pytest -q"},
            "tool_response": response,
            "session_id": "sess-2",
        }
        result = runner.invoke(
            app,
            ["hook", "dispatch", "capture-evidence", "--cwd", str(tmp_path)],
            input=json.dumps(payload),
            catch_exceptions=False,
        )
        assert result.exit_code == 0
    assert calls == []


def test_dispatch_detect_state_renders_status_banner(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(hooks_mod, "_language_for_cwd", lambda cwd: "Python")
    monkeypatch.setattr(
        hooks_mod,
        "_active_hook_identity",
        lambda: hooks_mod._EngineIdentity("test-version", 16),
    )
    monkeypatch.setattr(
        hooks_mod,
        "_probe_plugin_manifest",
        lambda: hooks_mod._InstallationProbe("ok", "test-version"),
    )
    monkeypatch.setattr(
        hooks_mod,
        "_probe_path_engine",
        lambda: hooks_mod._InstallationProbe("ok", "test-version", 16),
    )
    monkeypatch.setattr(
        hooks_mod,
        "_status_hook_line",
        lambda cwd: ("active-claims:1 ready-tasks:2 blockers:0 prd-status:approved", 0),
    )
    r = runner.invoke(
        app,
        ["hook", "dispatch", "detect-state", "--cwd", str(tmp_path)],
        input="{}",
        catch_exceptions=False,
    )
    assert r.exit_code == 0
    payload = json.loads(r.stdout)
    assert payload["hookSpecificOutput"]["hookEventName"] == "SessionStart"
    assert payload["hookSpecificOutput"]["additionalContext"] == (
        "[anvil] Language: Python | "
        "active-claims:1 ready-tasks:2 blockers:0 prd-status:approved"
    )


def test_dispatch_heartbeat_preserves_default_actor_resolution(tmp_path, monkeypatch) -> None:
    calls: list[dict[str, object]] = []
    monkeypatch.setattr(hooks_mod, "_has_any_anvil_state", lambda cwd: True)

    def _fake_heartbeat(*, actor, cwd):  # noqa: ANN001, ANN202
        calls.append({"actor": actor, "cwd": cwd})

    monkeypatch.setattr(hooks_mod, "hook_heartbeat", _fake_heartbeat)
    r = runner.invoke(
        app,
        ["hook", "dispatch", "heartbeat", "--cwd", str(tmp_path)],
        input='{"session_id":"ignored-for-heartbeat"}',
        catch_exceptions=False,
    )
    assert r.exit_code == 0
    assert calls == [{"actor": None, "cwd": tmp_path}]


def _claim(actor: str = "agent", cid: str = "C1", task_id: str = "WT-1") -> object:
    return types.SimpleNamespace(claimed_by=actor, id=cid, task_id=task_id, expected_files=[])


def _task(
    tid: str = "WT-1",
    required: tuple[str, ...] = (),
    required_proofs: tuple[object, ...] = (),
) -> object:
    return types.SimpleNamespace(
        id=tid,
        verification=types.SimpleNamespace(
            required_evidence=list(required),
            required_proofs=list(required_proofs),
        ),
    )


class _StubBackend:
    def __init__(self, *, claims=(), task=None, evidence=None) -> None:
        self._claims = list(claims)
        self._task = task
        self._evidence = evidence

    def list_active_claims(self) -> list:
        return self._claims

    def get_task(self, _tid):  # noqa: ANN001, ANN201
        return self._task

    def get_latest_evidence(self, _tid):  # noqa: ANN001, ANN201
        return self._evidence

    def close(self) -> None:
        pass


class _NoCloseProxy:
    def __init__(self, real: object) -> None:
        self._real = real

    def __getattr__(self, name: str):  # noqa: ANN201
        return getattr(self._real, name)

    def close(self) -> None:
        pass


def _use_backend(monkeypatch, backend: object, state_dir: Path) -> None:
    # _resolve_state_dir is module-top in hooks.py; _open_backend is lazily imported
    # from anvil.cli._helpers inside the verb, so patch it at the source module.
    monkeypatch.setattr(hooks_mod, "_resolve_state_dir", lambda cwd: state_dir)
    import anvil.cli._helpers as helpers
    monkeypatch.setattr(helpers, "_open_backend", lambda sd: backend)


# --- stop-gate ---------------------------------------------------------------


def test_stop_gate_allows_when_no_claim(tmp_path, monkeypatch) -> None:
    _use_backend(monkeypatch, _StubBackend(claims=[]), tmp_path)
    r = runner.invoke(app, ["hook", "stop-gate", "--actor", "agent"], catch_exceptions=False)
    assert r.exit_code == 0


def test_stop_gate_blocks_claimed_unverified(tmp_path, monkeypatch) -> None:
    backend = _StubBackend(
        claims=[_claim()], task=_task("WT-1", required=("test output",)), evidence=None,
    )
    _use_backend(monkeypatch, backend, tmp_path)
    r = runner.invoke(app, ["hook", "stop-gate", "--actor", "agent"], catch_exceptions=False)
    assert r.exit_code == 2
    out = json.loads(r.stdout.strip().splitlines()[0])
    assert out["decision"] == "block"
    assert out["reason"]  # non-empty continuation prompt


def test_stop_gate_loop_guard(tmp_path, monkeypatch) -> None:
    # stop_hook_active in the payload → never re-block, even with an unverified claim.
    backend = _StubBackend(
        claims=[_claim()], task=_task("WT-1", required=("test output",)), evidence=None,
    )
    _use_backend(monkeypatch, backend, tmp_path)
    r = runner.invoke(
        app, ["hook", "stop-gate", "--actor", "agent"],
        input='{"stop_hook_active": true}', catch_exceptions=False,
    )
    assert r.exit_code == 0


def test_stop_gate_default_open_when_not_initialized(tmp_path) -> None:
    original = os.getcwd()
    os.chdir(tmp_path)
    try:
        r = runner.invoke(app, ["hook", "stop-gate", "--actor", "agent"], catch_exceptions=False)
    finally:
        os.chdir(original)
    assert r.exit_code == 0


def test_stop_gate_default_open_on_backend_error(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(hooks_mod, "_resolve_state_dir", lambda cwd: tmp_path)
    import anvil.cli._helpers as helpers

    def _boom(_sd):  # noqa: ANN202
        raise RuntimeError("db unavailable")

    monkeypatch.setattr(helpers, "_open_backend", _boom)
    r = runner.invoke(app, ["hook", "stop-gate", "--actor", "agent"], catch_exceptions=False)
    assert r.exit_code == 0  # never break the turn


def test_stop_gate_parity_with_gate_check(tmp_path, monkeypatch) -> None:
    """The same claimed-unverified fixture must block in BOTH gate-check (exit 2)
    and stop-gate (exit 2) — guards the shared decide_from_rows refactor."""
    backend = _StubBackend(
        claims=[_claim()], task=_task("WT-1", required=("test output",)), evidence=None,
    )
    _use_backend(monkeypatch, backend, tmp_path)
    sg = runner.invoke(app, ["hook", "stop-gate", "--actor", "agent"], catch_exceptions=False)
    # gate-check resolves via its OWN module's helpers — patch those too. (anvil.cli
    # re-exports the gate_check FUNCTION, so grab the real module via sys.modules.)
    import anvil.cli.gate_check  # noqa: F401
    gc = sys.modules["anvil.cli.gate_check"]
    monkeypatch.setattr(gc, "_resolve_state_dir", lambda cwd: tmp_path)
    monkeypatch.setattr(gc, "_open_backend", lambda sd: backend)
    gck = runner.invoke(app, ["gate-check", "--json", "--actor", "agent"], catch_exceptions=False)
    assert sg.exit_code == 2 and gck.exit_code == 2


# --- heartbeat ---------------------------------------------------------------


def test_heartbeat_no_claim_is_noop(tmp_path, monkeypatch) -> None:
    _use_backend(monkeypatch, _StubBackend(claims=[]), tmp_path)
    r = runner.invoke(app, ["hook", "heartbeat", "--actor", "agent"], catch_exceptions=False)
    assert r.exit_code == 0


def test_heartbeat_not_initialized_is_noop(tmp_path) -> None:
    original = os.getcwd()
    os.chdir(tmp_path)
    try:
        r = runner.invoke(app, ["hook", "heartbeat", "--actor", "agent"], catch_exceptions=False)
    finally:
        os.chdir(original)
    assert r.exit_code == 0


def test_heartbeat_renews_active_claim(approved_backend, frozen_clock, tmp_path, monkeypatch) -> None:
    """Real backend: heartbeat renews the actor's active claim (spy proves renew
    was invoked for the right claim) and exits 0."""
    from anvil.claims.manager import ClaimManager
    from anvil.workflows.tasks import create_workflow_task

    tid = create_workflow_task(
        approved_backend, title="t", description="d", actor="agent", clock=frozen_clock,
    )
    claim = ClaimManager(approved_backend, frozen_clock, actor="agent").claim(tid).claim

    renewed: list[str] = []
    orig_renew = ClaimManager.renew

    def _spy(self, claim_id):  # noqa: ANN001, ANN202
        renewed.append(claim_id)
        return orig_renew(self, claim_id)

    monkeypatch.setattr("anvil.claims.manager.ClaimManager.renew", _spy)
    _use_backend(monkeypatch, _NoCloseProxy(approved_backend), tmp_path)
    r = runner.invoke(app, ["hook", "heartbeat", "--actor", "agent"], catch_exceptions=False)
    assert r.exit_code == 0
    assert claim.id in renewed  # the actor's active claim was renewed


def test_heartbeat_only_renews_own_actor_claims(
    approved_backend, frozen_clock, tmp_path, monkeypatch
) -> None:
    """Heartbeat renews ONLY the actor's own claims — never another actor's lease
    (pins the claimed_by filter; without it a heartbeat would defeat lease handoff)."""
    from anvil.claims.manager import ClaimManager
    from anvil.workflows.tasks import create_workflow_task

    t_agent = create_workflow_task(
        approved_backend, title="a", description="d", actor="agent", clock=frozen_clock,
    )
    t_other = create_workflow_task(
        approved_backend, title="b", description="d", actor="other", clock=frozen_clock,
    )
    agent_claim = ClaimManager(approved_backend, frozen_clock, actor="agent").claim(t_agent).claim
    other_claim = ClaimManager(approved_backend, frozen_clock, actor="other").claim(t_other).claim

    renewed: list[str] = []
    orig_renew = ClaimManager.renew

    def _spy(self, claim_id):  # noqa: ANN001, ANN202
        renewed.append(claim_id)
        return orig_renew(self, claim_id)

    monkeypatch.setattr("anvil.claims.manager.ClaimManager.renew", _spy)
    _use_backend(monkeypatch, _NoCloseProxy(approved_backend), tmp_path)
    r = runner.invoke(app, ["hook", "heartbeat", "--actor", "agent"], catch_exceptions=False)
    assert r.exit_code == 0
    assert agent_claim.id in renewed
    assert other_claim.id not in renewed  # NEVER renew another actor's lease


def _init_anvil_root_project(proj: Path, monkeypatch) -> tuple[str, Path]:
    """Create a local-layout project at *proj* with one active short-lease claim."""
    import datetime

    from anvil.claims.manager import ClaimManager
    from anvil.cli._helpers import _open_backend
    from anvil.clock import SystemClock
    from anvil.workflows.tasks import create_workflow_task

    proj.mkdir(parents=True, exist_ok=True)
    with monkeypatch.context() as patch:
        patch.setenv("ANVIL_STATE_LAYOUT", "local")
        patch.delenv("ANVIL_ROOT", raising=False)
        patch.chdir(proj)
        res = runner.invoke(app, ["init", "--with-sample", "--name", "HookRoot"])
        assert res.exit_code == 0, res.output

    state_dir = proj / ".anvil"
    events_path = state_dir / "events.jsonl"
    clock = SystemClock()
    backend = _open_backend(state_dir)
    try:
        now = clock.now()
        tid = create_workflow_task(
            backend,
            title="Hook task",
            description="d",
            actor="owner",
            clock=clock,
            likely_files=["src/app.py"],
        )
        # Claim with a 1-minute lease so a later heartbeat visibly advances expiry.
        claim = ClaimManager(
            backend, clock, actor="owner", default_lease_minutes=1.0
        ).claim(tid, expected_files=["src/app.py"]).claim
        assert claim.lease_expires_at <= now + datetime.timedelta(minutes=2)
        return claim.id, events_path
    finally:
        backend.close()


def test_dispatch_handlers_honor_anvil_root_from_other_dir_without_home_workspaces(
    tmp_path: Path, monkeypatch
) -> None:
    """Issue #344: all four dispatchers honor ANVIL_ROOT from another cwd even
    when ~/.anvil/workspaces does not exist."""
    from anvil.cli._helpers import _open_backend

    proj = tmp_path / "proj"
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    scratch_home = tmp_path / "home"
    scratch_home.mkdir()
    assert not (scratch_home / ".anvil" / "workspaces").exists()

    monkeypatch.setenv("HOME", str(scratch_home))
    monkeypatch.setenv("USERPROFILE", str(scratch_home))
    claim_id, events_path = _init_anvil_root_project(proj, monkeypatch)
    monkeypatch.setenv("ANVIL_STATE_LAYOUT", "local")
    monkeypatch.setenv("ANVIL_ROOT", str(proj))
    monkeypatch.chdir(elsewhere)

    assert hooks_mod._outside_project(str(proj / "src" / "app.py"), None) is False
    assert hooks_mod._outside_project(str(elsewhere / "other.py"), None) is True

    # 1. check-claim warns when a different actor edits the claimed file.
    r_check = runner.invoke(
        app,
        ["hook", "dispatch", "check-claim"],
        input=json.dumps(
            {
                "tool_name": "Edit",
                "tool_input": {"path": "src/app.py"},
                "session_id": "intruder",
            }
        ),
        catch_exceptions=False,
    )
    assert r_check.exit_code == 0
    assert "[anvil:check-claim] WARNING:" in r_check.stderr
    assert claim_id in r_check.stderr

    # 2. record-file-change records a file_changed event in proj/.anvil/events.jsonl.
    before_events = events_path.read_text(encoding="utf-8").splitlines()
    r_record = runner.invoke(
        app,
        ["hook", "dispatch", "record-file-change"],
        input=json.dumps(
            {
                "tool_name": "Edit",
                "tool_input": {"path": "src/app.py"},
                "session_id": "owner",
            }
        ),
        catch_exceptions=False,
    )
    assert r_record.exit_code == 0
    after_events = events_path.read_text(encoding="utf-8").splitlines()
    assert len(after_events) == len(before_events) + 1
    assert json.loads(after_events[-1])["action"] == "file_changed"

    # 3. capture-evidence buffers command proof under proj/.anvil/.evidence-buffer/.
    monkeypatch.setenv("ANVIL_CLAIM_ID", claim_id)
    r_capture = runner.invoke(
        app,
        ["hook", "dispatch", "capture-evidence"],
        input=json.dumps(
            {
                "tool_input": {"command": "pytest -q"},
                "tool_response": {"stdout": "1 passed", "stderr": "", "exit_code": 0},
                "session_id": "owner",
            }
        ),
        catch_exceptions=False,
    )
    assert r_capture.exit_code == 0
    buffer_dir = proj / ".anvil" / ".evidence-buffer"
    assert buffer_dir.is_dir()
    assert any(buffer_dir.glob("*.json"))

    # 4. heartbeat renews the active claim in proj/.anvil/state.db.
    backend = _open_backend(proj / ".anvil")
    try:
        before_expiry = backend.get_claim(claim_id).lease_expires_at
    finally:
        backend.close()

    monkeypatch.setenv("ANVIL_ACTOR", "owner")
    r_hb = runner.invoke(
        app,
        ["hook", "dispatch", "heartbeat"],
        input="{}",
        catch_exceptions=False,
    )
    assert r_hb.exit_code == 0

    backend = _open_backend(proj / ".anvil")
    try:
        after_claim = backend.get_claim(claim_id)
        assert after_claim.lease_expires_at > before_expiry
    finally:
        backend.close()


def test_dispatch_handlers_stay_non_blocking_on_missing_anvil_root(
    tmp_path: Path, monkeypatch
) -> None:
    """Issue #344: an uninitialized/bad ANVIL_ROOT with no ~/.anvil/workspaces
    exits 0 with no traceback and no stderr error for all four handlers."""
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    missing = tmp_path / "no-state-here"
    missing.mkdir()
    scratch_home = tmp_path / "home"
    scratch_home.mkdir()
    assert not (scratch_home / ".anvil" / "workspaces").exists()

    monkeypatch.setenv("HOME", str(scratch_home))
    monkeypatch.setenv("USERPROFILE", str(scratch_home))
    monkeypatch.setenv("ANVIL_STATE_LAYOUT", "local")
    monkeypatch.setenv("ANVIL_ROOT", str(missing))
    monkeypatch.chdir(elsewhere)

    payloads = {
        "check-claim": {"tool_name": "Edit", "tool_input": {"path": "a.py"}, "session_id": "s"},
        "record-file-change": {"tool_name": "Edit", "tool_input": {"path": "a.py"}, "session_id": "s"},
        "capture-evidence": {
            "tool_input": {"command": "pytest -q"},
            "tool_response": {"stdout": "", "stderr": "", "exit_code": 0},
            "session_id": "s",
        },
        "heartbeat": {"session_id": "s"},
    }
    for handler, payload in payloads.items():
        res = runner.invoke(
            app,
            ["hook", "dispatch", handler],
            input=json.dumps(payload),
            catch_exceptions=False,
        )
        assert res.exit_code == 0, (handler, res.output)
        assert res.stdout == "", (handler, res.stdout)
        assert res.stderr == "", (handler, res.stderr)

        # Antigravity payloads still get their expected non-blocking JSON response.
        ag_res = runner.invoke(
            app,
            ["hook", "dispatch", handler],
            input=json.dumps({"hookEventName": "PreToolUse", "conversationId": "c1", **payload}),
            catch_exceptions=False,
        )
        assert ag_res.exit_code == 0, (handler, ag_res.output)
        expected_out = {"decision": "allow"} if handler == "check-claim" else {}
        assert json.loads(ag_res.stdout) == expected_out
        assert ag_res.stderr == ""


def test_has_any_anvil_state_default_home_workspace_layout(
    tmp_path: Path, monkeypatch
) -> None:
    """``_has_any_anvil_state`` detects initialized state under HOME-workspace layout."""
    from anvil.cli import hooks as hooks_mod

    home = tmp_path / "home"
    home.mkdir()
    proj = tmp_path / "proj"
    proj.mkdir()
    uninit = tmp_path / "uninit"
    uninit.mkdir()

    monkeypatch.setenv("ANVIL_STATE_LAYOUT", "workspace")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.delenv("ANVIL_ROOT", raising=False)

    assert hooks_mod._has_any_anvil_state(proj) is False

    monkeypatch.chdir(proj)
    init_res = runner.invoke(app, ["init", "--name", "HomeHookTest"], catch_exceptions=False)
    assert init_res.exit_code == 0, init_res.output
    assert not (proj / ".anvil").exists()

    assert hooks_mod._has_any_anvil_state(proj) is True
    assert hooks_mod._has_any_anvil_state(None) is True
    assert hooks_mod._has_any_anvil_state(uninit) is False

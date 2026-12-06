"""CLI contract coverage for execution bundles."""

from __future__ import annotations

import itertools
import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from anvil.cli import app
from tests.test_bundle_state import _backend, _seed


def _seed_cli_project(tmp_path):
    import hashlib
    import sqlite3
    from types import SimpleNamespace

    from anvil.cli._helpers import prd_source_path
    from anvil.planning.prd_persistence import material_content_sha256

    state_dir = tmp_path / ".anvil"
    state_dir.mkdir()
    backend = _backend(state_dir)
    try:
        _seed(backend)
    finally:
        backend.close()
    source = (
        b"# Project: release\n\n"
        b"## Summary\nBundle test.\n\n"
        b"## Goals\n- Test bundles.\n\n"
        b"## Non-Goals\n- None.\n\n"
        b"## Requirements\n- R001: Bundle tasks.\n\n"
        b"## Acceptance Criteria\n- Bundle persists.\n\n"
        b"## Risks\n- None.\n"
    )
    source_path = prd_source_path(state_dir, "release")
    source_path.parent.mkdir(parents=True, exist_ok=True)
    source_path.write_bytes(source)
    source_sha256 = hashlib.sha256(source).hexdigest()
    material_sha256 = material_content_sha256(
        SimpleNamespace(
            source_bytes=source,
            markdown=source.decode(),
            source_sha256=source_sha256,
            source_size_bytes=len(source),
            source_encoding="utf-8",
        ),
        "release",
    )
    with sqlite3.connect(state_dir / "state.db") as conn:
        conn.execute(
            "UPDATE prds SET source_bytes=?, source_sha256=?, source_size_bytes=?, "
            "source_encoding='utf-8', source_revision=revision, "
            "provenance_state='available', content_available=1, "
            "material_sha256=?, content_event_id='E-TEST-CONTENT-release', "
            "lifecycle_revision=revision, lifecycle_source_sha256=?, "
            "lifecycle_material_sha256=?, "
            "lifecycle_content_event_id='E-TEST-CONTENT-release', "
            "review_event_id='E-TEST-REVIEW-release' WHERE id='release'",
            (source, source_sha256, len(source), material_sha256, source_sha256, material_sha256),
        )
    return state_dir


def test_bundle_claim_releases_when_source_changes_during_linearization(
    tmp_path, monkeypatch
) -> None:
    import anvil.planning.prd_persistence as persistence
    from anvil.cli._helpers import prd_source_path

    state_dir = _seed_cli_project(tmp_path)
    created = _invoke(
        tmp_path,
        [
            "bundle",
            "create",
            "B001",
            "release:T001",
            "--prd",
            "release",
            "--coordinator",
            "coordinator",
            "--actor",
            "planner",
            "--json",
        ],
    )
    assert created.exit_code == 0, created.output
    before_events = (state_dir / "events.jsonl").read_bytes()
    source_path = prd_source_path(state_dir, "release")
    original = persistence.require_canonical_prd_claim_binding
    calls = 0

    def drift_after_precheck(state_dir_arg, prd):  # type: ignore[no-untyped-def]
        nonlocal calls
        original(state_dir_arg, prd)
        calls += 1
        if calls == 1:
            source_path.write_bytes(
                source_path.read_bytes() + b"\n<!-- concurrent state-only drift -->\n"
            )

    monkeypatch.setattr(
        persistence, "require_canonical_prd_claim_binding", drift_after_precheck
    )

    refused = _invoke(
        tmp_path,
        ["bundle", "claim", "B001", "--actor", "coordinator", "--json"],
    )

    assert refused.exit_code == 1
    assert json.loads(refused.output)["error"]["code"] == "prd_source_unapproved"
    assert (state_dir / "events.jsonl").read_bytes() == before_events
    import sqlite3

    with sqlite3.connect(state_dir / "state.db") as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM bundle_claims WHERE status='active'"
        ).fetchone()[0] == 0
        assert conn.execute(
            "SELECT COUNT(*) FROM claims WHERE status='active'"
        ).fetchone()[0] == 0
        assert conn.execute(
            "SELECT status FROM execution_bundles WHERE id='B001'"
        ).fetchone()[0] == "planned"


def _invoke(tmp_path, args):
    return CliRunner().invoke(
        app,
        [*args, "--cwd", str(tmp_path)],
        env={"ANVIL_STATE_LAYOUT": "local"},
    )


def test_bundle_create_show_and_list_human_json_contracts(tmp_path) -> None:
    _seed_cli_project(tmp_path)

    created = _invoke(
        tmp_path,
        [
            "bundle",
            "create",
            "B001",
            "release:T001",
            "release:T002",
            "--prd",
            "release",
            "--coordinator",
            "coordinator",
            "--actor",
            "planner",
            "--json",
        ],
    )
    assert created.exit_code == 0, created.output
    created_data = json.loads(created.output)["data"]["bundle"]
    assert created_data["id"] == "B001"
    assert created_data["task_ids"] == ["release:T001", "release:T002"]

    shown = _invoke(tmp_path, ["bundle", "show", "B001", "--json"])
    assert shown.exit_code == 0, shown.output
    assert json.loads(shown.output)["data"]["claim"] is None

    listed = _invoke(tmp_path, ["bundle", "list", "--prd", "release", "--json"])
    assert listed.exit_code == 0, listed.output
    assert [item["id"] for item in json.loads(listed.output)["data"]["bundles"]] == [
        "B001"
    ]

    human = _invoke(tmp_path, ["bundle", "show", "B001"])
    assert human.exit_code == 0, human.output
    assert "Bundle B001: planned" in human.output
    assert "Members: release:T001, release:T002" in human.output

    status = _invoke(tmp_path, ["bundle", "status", "B001", "--json"])
    assert status.exit_code == 0, status.output
    assert json.loads(status.output)["data"]["bundles"][0]["claimable"] is True


    claimed = _invoke(
        tmp_path,
        ["bundle", "claim", "B001", "--actor", "coordinator", "--json"],
    )
    assert claimed.exit_code == 0, claimed.output
    claim_data = json.loads(claimed.output)["data"]
    assert claim_data["bundle"]["status"] == "active"
    assert claim_data["actor_identity"]["actor"] == "coordinator"
    continuation = claim_data["continuation"]
    assert set(continuation) == {
        "environment",
        "renew",
        "release",
        "progress",
        "complete",
        "identity_notice",
    }
    assert continuation["renew"]["argv"][:4] == [
        "anvil", "bundle", "renew", "B001",
    ]
    assert continuation["complete"]["argv"][:4] == [
        "anvil", "bundle", "complete", "B001",
    ]
    assert "submit" not in continuation

    packet = _invoke(
        tmp_path,
        [
            "bundle",
            "packet",
            "B001",
            "--actor",
            "coordinator",
            "--format",
            "json",
            "--json",
        ],
    )
    assert packet.exit_code == 0, packet.output
    assert json.loads(packet.output)["data"]["content"]["bundle"]["id"] == "B001"

    progress = _invoke(
        tmp_path,
        [
            "bundle",
            "progress",
            "B001",
            "implementing",
            "--actor",
            "coordinator",
            "--json",
        ],
    )
    assert progress.exit_code == 0, progress.output
    assert json.loads(progress.output)["data"]["recorded"] is True


def test_releasing_a_bundle_twice_does_not_say_released_again(tmp_path) -> None:
    """The second `bundle release` is a no-op in the state layer. It used to
    print "Released bundle claim" again."""
    _seed_cli_project(tmp_path)
    created = _invoke(
        tmp_path,
        ["bundle", "create", "B001", "release:T001", "--prd", "release",
         "--coordinator", "coordinator", "--actor", "planner", "--json"],
    )
    assert created.exit_code == 0, created.output
    claimed = _invoke(tmp_path, ["bundle", "claim", "B001", "--actor", "coordinator", "--json"])
    assert claimed.exit_code == 0, claimed.output
    claim_id = json.loads(claimed.output)["data"]["claim"]["id"]

    first = _invoke(tmp_path, ["bundle", "release", "B001", "--actor", "coordinator"])
    assert first.exit_code == 0, first.output
    assert f"Released bundle claim '{claim_id}'" in first.output
    second = _invoke(tmp_path, ["bundle", "release", "B001", "--actor", "coordinator"])
    assert second.exit_code == 0, second.output
    assert "Released" not in second.output
    assert f"Bundle claim '{claim_id}' is released; there was nothing left" in second.output
    # `--json` says so too, and so does `anvil release <coordinator claim>`.
    third = _invoke(tmp_path, ["bundle", "release", "B001", "--actor", "coordinator", "--json"])
    assert third.exit_code == 0, third.output
    assert json.loads(third.output)["data"]["released"] is False
    by_claim = _invoke(tmp_path, ["release", claim_id, "--actor", "coordinator"])
    assert by_claim.exit_code == 0, by_claim.output
    assert "Released" not in by_claim.output
    assert f"Bundle claim '{claim_id}' is released; there was nothing left" in by_claim.output
    by_claim = _invoke(tmp_path, ["release", claim_id, "--actor", "coordinator", "--json"])
    assert json.loads(by_claim.output)["data"]["released"] is False


def test_a_bundle_release_that_happens_reports_released_true(tmp_path) -> None:
    for command in (["bundle", "release", "B001"], None):
        project = tmp_path / ("by-bundle" if command else "by-claim")
        project.mkdir()
        _seed_cli_project(project)
        for args in (
            ["bundle", "create", "B001", "release:T001", "--prd", "release",
             "--coordinator", "coordinator", "--actor", "planner", "--json"],
            ["bundle", "claim", "B001", "--actor", "coordinator", "--json"],
        ):
            done = _invoke(project, args)
            assert done.exit_code == 0, done.output
        claim_id = json.loads(done.output)["data"]["claim"]["id"]
        released = _invoke(
            project, [*(command or ["release", claim_id]), "--actor", "coordinator", "--json"]
        )
        assert released.exit_code == 0, released.output
        assert json.loads(released.output)["data"]["released"] is True


def test_bundle_release_after_a_forced_release_says_nothing_was_left(tmp_path) -> None:
    _seed_cli_project(tmp_path)
    for args in (
        ["bundle", "create", "B001", "release:T001", "--prd", "release",
         "--coordinator", "coordinator", "--actor", "planner", "--json"],
        ["bundle", "claim", "B001", "--actor", "coordinator", "--json"],
    ):
        done = _invoke(tmp_path, args)
        assert done.exit_code == 0, done.output
    claim_id = json.loads(done.output)["data"]["claim"]["id"]
    forced = _invoke(tmp_path, ["release", claim_id, "--actor", "someone-else", "--force"])
    assert forced.exit_code == 0, forced.output
    assert f"Released bundle claim '{claim_id}'." in forced.output
    again = _invoke(tmp_path, ["release", claim_id, "--actor", "someone-else", "--force"])
    assert again.exit_code == 0, again.output
    assert f"Bundle claim '{claim_id}' is force_released; there was nothing left" in again.output

    late = _invoke(tmp_path, ["bundle", "release", "B001", "--actor", "coordinator"])
    assert late.exit_code == 0, late.output
    assert "Released" not in late.output
    assert f"Bundle claim '{claim_id}' is force_released; there was nothing left" in late.output


@pytest.mark.parametrize("by_claim_id", [False, True])
def test_bundle_release_of_a_claim_it_finds_expired_does_not_say_released(
    tmp_path, monkeypatch, by_claim_id: bool
) -> None:
    """`bundle release` reaps expired claims before it looks. When that reap
    is what ended the claim, the line must still be true. The same holds for
    `anvil release <coordinator claim id>`."""
    from datetime import UTC, datetime, timedelta

    from anvil.clock import FrozenClock

    _seed_cli_project(tmp_path)
    for args in (
        ["bundle", "create", "B001", "release:T001", "--prd", "release",
         "--coordinator", "coordinator", "--actor", "planner", "--json"],
        ["bundle", "claim", "B001", "--actor", "coordinator", "--json"],
    ):
        done = _invoke(tmp_path, args)
        assert done.exit_code == 0, done.output
    claim_id = json.loads(done.output)["data"]["claim"]["id"]

    later = FrozenClock(datetime.now(UTC) + timedelta(days=2))
    monkeypatch.setattr("anvil.clock.SystemClock", lambda: later)
    command = ["release", claim_id] if by_claim_id else ["bundle", "release", "B001"]
    late = _invoke(tmp_path, [*command, "--actor", "coordinator"])
    assert late.exit_code == 0, late.output
    assert "Released" not in late.output
    assert f"Bundle claim '{claim_id}' is stale; there was nothing left to release" in late.output


def test_release_by_claim_id_names_the_status_the_claim_has_now(tmp_path, monkeypatch) -> None:
    """Another command ends the claim between this one's lookup and its own
    release. The line used to name the status from the lookup: `active`."""
    from anvil.bundles.manager import BundleManager

    _seed_cli_project(tmp_path)
    for args in (
        ["bundle", "create", "B001", "release:T001", "--prd", "release",
         "--coordinator", "coordinator", "--actor", "planner", "--json"],
        ["bundle", "claim", "B001", "--actor", "coordinator", "--json"],
    ):
        done = _invoke(tmp_path, args)
        assert done.exit_code == 0, done.output
    claim_id = json.loads(done.output)["data"]["claim"]["id"]

    release = BundleManager.release

    def after_another_release(self, bundle_id, **kwargs):
        assert release(self, bundle_id, **kwargs)  # the other command
        return release(self, bundle_id, **kwargs)

    monkeypatch.setattr(BundleManager, "release", after_another_release)
    late = _invoke(tmp_path, ["release", claim_id, "--actor", "coordinator"])
    assert late.exit_code == 0, late.output
    assert f"Bundle claim '{claim_id}' is released; there was nothing left" in late.output


def test_release_by_claim_id_names_that_claim_and_not_the_bundles_newest(
    tmp_path, monkeypatch
) -> None:
    """A bundle with two claim rows: an old released one and a newer one whose
    lease has run out. No command makes this state; the transition back to
    `planned` is written by hand here. `anvil release <old id>` used to print
    the newer claim's status."""
    from datetime import UTC, datetime, timedelta

    from anvil.clock import FrozenClock
    from anvil.state.models import EventDraft

    _seed_cli_project(tmp_path)
    for args in (
        ["bundle", "create", "B001", "release:T001", "--prd", "release",
         "--coordinator", "coordinator", "--actor", "planner", "--json"],
        ["bundle", "claim", "B001", "--actor", "coordinator", "--json"],
    ):
        done = _invoke(tmp_path, args)
        assert done.exit_code == 0, done.output
    old_claim = json.loads(done.output)["data"]["claim"]["id"]
    assert _invoke(tmp_path, ["bundle", "release", "B001", "--actor", "coordinator"]).exit_code == 0

    backend = _backend(tmp_path / ".anvil")
    try:
        now = datetime.now(UTC)
        backend.append(EventDraft(
            timestamp=now, actor="coordinator", action="bundle.status_changed",
            target_kind="bundle", target_id="B001",
            payload_json={
                "bundle_id": "B001",
                "creation_event_id": backend.get_bundle("B001").creation_event_id,
                "from": "replan_required", "to": "planned", "changed_at": now.isoformat(),
            },
        ))
    finally:
        backend.close()
    again = _invoke(tmp_path, ["bundle", "claim", "B001", "--actor", "coordinator", "--json"])
    assert again.exit_code == 0, again.output
    assert json.loads(again.output)["data"]["claim"]["id"] != old_claim

    later = FrozenClock(datetime.now(UTC) + timedelta(days=2))
    monkeypatch.setattr("anvil.clock.SystemClock", lambda: later)
    late = _invoke(tmp_path, ["release", old_claim, "--actor", "coordinator"])
    assert late.exit_code == 0, late.output
    assert f"Bundle claim '{old_claim}' is released; there was nothing left" in late.output


def test_mcp_bundle_release_does_not_report_a_release_another_command_made(
    tmp_path, monkeypatch
) -> None:
    """Another command ends the claim between the tool's check and its own
    release. The tool used to answer `released=true` without looking at what
    the release returned."""
    import asyncio

    from fastmcp import Client
    from fastmcp.exceptions import ToolError

    from anvil.bundles.manager import BundleManager
    from anvil.mcp_server import mcp

    _seed_cli_project(tmp_path)
    for args in (
        ["bundle", "create", "B001", "release:T001", "--prd", "release",
         "--coordinator", "coordinator", "--actor", "planner", "--json"],
        ["bundle", "claim", "B001", "--actor", "coordinator", "--json"],
    ):
        done = _invoke(tmp_path, args)
        assert done.exit_code == 0, done.output
    monkeypatch.setenv("ANVIL_STATE_LAYOUT", "local")

    release = BundleManager.release

    def after_another_release(self, bundle_id, **kwargs):
        assert release(self, bundle_id, **kwargs)  # the other command
        return release(self, bundle_id, **kwargs)

    monkeypatch.setattr(BundleManager, "release", after_another_release)

    async def call() -> None:
        async with Client(mcp) as client:
            await client.call_tool("release_task", {
                "task_id": "B001", "actor": "coordinator",
                "target_kind": "bundle", "cwd": str(tmp_path),
            })

    with pytest.raises(ToolError, match="No active bundle claim found for 'B001'"):
        asyncio.run(call())


def test_releasing_a_bundle_member_claim_names_the_coordinator_command(tmp_path) -> None:
    """`anvil release <member claim>` is refused with the command that does
    release it. It used to end in an uncaught EventRejected traceback."""
    _seed_cli_project(tmp_path)
    created = _invoke(
        tmp_path,
        ["bundle", "create", "B001", "release:T001", "release:T002", "--prd", "release",
         "--coordinator", "coordinator", "--actor", "planner", "--json"],
    )
    assert created.exit_code == 0, created.output
    claimed = _invoke(tmp_path, ["bundle", "claim", "B001", "--actor", "coordinator", "--json"])
    assert claimed.exit_code == 0, claimed.output
    member = json.loads(claimed.output)["data"]["claim"]["member_claim_ids"]["release:T001"]

    for extra in ([], ["--force"]):
        refused = _invoke(tmp_path, ["release", member, "--actor", "coordinator", *extra])
        assert refused.exit_code == 1, refused.output
        assert isinstance(refused.exception, SystemExit), repr(refused.exception)
        assert "`anvil bundle release B001`" in refused.output
    as_json = _invoke(tmp_path, ["release", member, "--actor", "coordinator", "--json"])
    assert as_json.exit_code == 1, as_json.output
    error = json.loads(as_json.output)["error"]
    assert error["code"] == "claim_error"
    assert "`anvil bundle release B001`" in error["message"]

    shown = json.loads(_invoke(tmp_path, ["bundle", "show", "B001", "--json"]).output)
    assert shown["data"]["claim"]["status"] == "active"
    released = _invoke(tmp_path, ["bundle", "release", "B001", "--actor", "coordinator"])
    assert released.exit_code == 0, released.output


def test_releasing_a_member_claim_of_an_expired_bundle_says_nothing_is_left(tmp_path) -> None:
    """Once the coordinator's lease has expired, `anvil bundle release` changes
    nothing, so the refusal must not send the user there."""
    from datetime import UTC, datetime, timedelta

    from anvil.claims.stale import detect_and_release_stale
    from anvil.clock import FrozenClock
    from anvil.state.sqlite import SqliteBackend

    _seed_cli_project(tmp_path)
    for args in (
        ["bundle", "create", "B001", "release:T001", "release:T002", "--prd", "release",
         "--coordinator", "coordinator", "--actor", "planner", "--json"],
        ["bundle", "claim", "B001", "--actor", "coordinator", "--json"],
    ):
        done = _invoke(tmp_path, args)
        assert done.exit_code == 0, done.output
    member = json.loads(done.output)["data"]["claim"]["member_claim_ids"]["release:T001"]

    state_dir = tmp_path / ".anvil"
    later = FrozenClock(datetime.now(UTC) + timedelta(days=2))
    backend = SqliteBackend(
        db_path=str(state_dir / "state.db"),
        events_path=str(state_dir / "events.jsonl"),
        clock=later,
    )
    backend.initialize()
    try:
        detect_and_release_stale(backend, later)
        claim = backend.get_claim(member)
        assert claim is not None and claim.status.value == "stale"
    finally:
        backend.close()

    for extra in ([], ["--force"]):
        refused = _invoke(tmp_path, ["release", member, "--actor", "coordinator", *extra])
        assert refused.exit_code == 1, refused.output
        assert isinstance(refused.exception, SystemExit), repr(refused.exception)
        assert "nothing to release" in refused.output
        assert "anvil bundle release" not in refused.output

    # ...and `bundle release` itself does not claim to have released anything.
    late = _invoke(tmp_path, ["bundle", "release", "B001", "--actor", "coordinator"])
    assert late.exit_code == 0, late.output
    assert "is stale; there was nothing left to release" in late.output


def test_bundle_create_preserves_spaces_and_rejects_explicit_empty_coordinator(
    tmp_path: Path,
) -> None:
    _seed_cli_project(tmp_path)
    created = _invoke(
        tmp_path,
        [
            "bundle", "create", "BSPACE", "release:T001", "--prd", "release",
            "--coordinator", " actor ", "--actor", "planner", "--json",
        ],
    )
    assert created.exit_code == 0, created.output
    assert json.loads(created.output)["data"]["bundle"]["coordinator"] == " actor "

    human_claim = _invoke(
        tmp_path,
        ["bundle", "claim", "BSPACE", "--actor", " actor "],
    )
    assert human_claim.exit_code == 0, human_claim.output
    assert "ANVIL_ACTOR" in human_claim.output
    assert "anvil bundle renew " in human_claim.output
    assert "anvil bundle release " in human_claim.output
    assert "anvil bundle progress " in human_claim.output
    assert "anvil bundle complete " in human_claim.output
    assert "BSPACE" in human_claim.output
    assert "anvil submit BSPACE" not in human_claim.output

    empty = _invoke(
        tmp_path,
        [
            "bundle", "create", "BEMPTY", "release:T002", "--prd", "release",
            "--coordinator", "", "--actor", "planner", "--json",
        ],
    )
    assert empty.exit_code != 0
    assert "Invalid coordinator identity" in empty.output


def test_bundle_create_errors_match_stable_json_code(tmp_path) -> None:
    _seed_cli_project(tmp_path)
    result = _invoke(
        tmp_path,
        [
            "bundle",
            "create",
            "B001",
            "missing:T001",
            "--prd",
            "release",
            "--coordinator",
            "coordinator",
            "--json",
        ],
    )
    assert result.exit_code != 0
    error = json.loads(result.output)["error"]
    assert error["code"] == "bundle_error"
    assert "member tasks not found" in error["message"]


def test_bundle_create_qualifies_bare_member_ids_for_named_prd(tmp_path) -> None:
    _seed_cli_project(tmp_path)

    created = _invoke(
        tmp_path,
        [
            "bundle",
            "create",
            "B002",
            "T001",
            "T002",
            "--prd",
            "release",
            "--coordinator",
            "coordinator",
            "--actor",
            "planner",
            "--json",
        ],
    )
    assert created.exit_code == 0, created.output
    created_data = json.loads(created.output)["data"]["bundle"]
    assert created_data["prd_id"] == "release"
    assert created_data["task_ids"] == ["release:T001", "release:T002"]

    cross = _invoke(
        tmp_path,
        [
            "bundle",
            "create",
            "B003",
            "other:T001",
            "--prd",
            "release",
            "--coordinator",
            "coordinator",
            "--json",
        ],
    )
    assert cross.exit_code != 0
    assert json.loads(cross.output)["error"]["code"] == "bundle_error"


def test_bundle_create_whitespace_prd_ambiguous_multi_prd_emits_json_error(tmp_path) -> None:
    """Whitespace ``--prd`` falling back on an ambiguous multi-PRD DB emits JSON error."""
    from datetime import UTC, datetime

    from tests.conftest import append_exact_approved_prd

    state_dir = _seed_cli_project(tmp_path)
    backend = _backend(state_dir)
    try:
        append_exact_approved_prd(
            backend,
            timestamp=datetime(2026, 7, 11, 18, 0, tzinfo=UTC),
            project_id="proj",
            prd_id="other",
            title="other",
            parsed_payload={
                "is_default": False,
                "summary": "Other PRD.",
                "goals": ["Other goal."],
                "non_goals": [],
                "requirements": [],
                "acceptance_criteria": [],
                "risks": [],
                "open_questions": [],
            },
        )
    finally:
        backend.close()

    res = _invoke(
        tmp_path,
        [
            "bundle",
            "create",
            "B-AMB",
            "release:T001",
            "--prd",
            "   ",
            "--coordinator",
            "coordinator",
            "--json",
        ],
    )
    assert res.exit_code != 0
    envelope = json.loads(res.output)
    assert envelope["ok"] is False
    assert envelope["error"]["code"] == "bundle_error"


def test_bundle_delivery_errors_match_stable_json_code(tmp_path) -> None:
    _seed_cli_project(tmp_path)
    result = _invoke(
        tmp_path,
        [
            "bundle",
            "checkpoint",
            "missing",
            "--commit",
            "abc123",
            "--actor",
            "coordinator",
            "--json",
        ],
    )
    assert result.exit_code != 0
    assert json.loads(result.output)["error"]["code"] == "bundle_error"


def test_bundle_delivery_without_a_reference_names_the_missing_options(tmp_path) -> None:
    _seed_cli_project(tmp_path)
    created = _invoke(
        tmp_path,
        [
            "bundle",
            "create",
            "B001",
            "release:T001",
            "--prd",
            "release",
            "--coordinator",
            "coordinator",
            "--actor",
            "planner",
            "--json",
        ],
    )
    assert created.exit_code == 0, created.output

    for subcommand, empty in itertools.product(
        ("checkpoint", "reconcile"), ([], ["--commit", "", "--pr-url", ""])
    ):
        arguments = ["bundle", subcommand, "B001", "--actor", "coordinator", *empty]
        text = _invoke(tmp_path, arguments)
        assert text.exit_code == 1
        assert text.stdout == ""
        line = text.stderr.rstrip("\n")
        assert "\n" not in line, "a usage error is one line"
        assert line.startswith("Error: ")
        assert "--commit" in line and "--pr-url" in line
        assert "commit_sha over MCP" in line and "pr_url over MCP" in line

        as_json = _invoke(tmp_path, [*arguments, "--json"])
        assert as_json.exit_code == 1
        envelope = json.loads(as_json.stdout)
        assert envelope["ok"] is False and envelope["command"] == f"bundle {subcommand}"
        assert envelope["error"]["code"] == "bundle_error"
        assert envelope["error"]["message"] == line.removeprefix("Error: ")


def test_packet_bundle_json_format_stdout_is_only_the_json_packet(tmp_path) -> None:
    state_dir = _seed_cli_project(tmp_path)
    created = _invoke(
        tmp_path,
        [
            "bundle",
            "create",
            "B001",
            "release:T001",
            "--prd",
            "release",
            "--coordinator",
            "coordinator",
            "--actor",
            "planner",
            "--json",
        ],
    )
    assert created.exit_code == 0, created.output

    result = _invoke(tmp_path, ["packet", "B001", "--bundle", "-f", "json"])

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == json.loads(
        (state_dir / "packets" / "B001.json").read_text(encoding="utf-8")
    )
    assert "Wrote packet to" in result.stderr


def test_bundle_supersede_uses_required_replacement_option(tmp_path) -> None:
    _seed_cli_project(tmp_path)
    for bundle_id, task_id in (
        ("B001", "release:T001"),
        ("B002", "release:T002"),
    ):
        created = _invoke(
            tmp_path,
            [
                "bundle",
                "create",
                bundle_id,
                task_id,
                "--prd",
                "release",
                "--coordinator",
                "coordinator",
                "--actor",
                "planner",
                "--json",
            ],
        )
        assert created.exit_code == 0, created.output

    result = _invoke(
        tmp_path,
        [
            "bundle",
            "supersede",
            "B001",
            "--replacement",
            "B002",
            "--actor",
            "coordinator",
            "--json",
        ],
    )
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["data"]["bundle"]["superseded_by"] == "B002"


def test_bundle_review_finalize_checkpoint_and_reconcile_json(tmp_path) -> None:
    _seed_cli_project(tmp_path)
    created = _invoke(
        tmp_path,
        [
            "bundle",
            "create",
            "B001",
            "release:T001",
            "release:T002",
            "--prd",
            "release",
            "--coordinator",
            "coordinator",
            "--actor",
            "planner",
            "--json",
        ],
    )
    assert created.exit_code == 0, created.output
    claimed = _invoke(
        tmp_path,
        ["bundle", "claim", "B001", "--actor", "coordinator", "--json"],
    )
    assert claimed.exit_code == 0, claimed.output
    for task_id in ("release:T001", "release:T002"):
        submitted = _invoke(
            tmp_path,
            [
                "submit",
                task_id,
                "--commands",
                "pytest -q",
                "--files-changed",
                f"src/{task_id[-1]}.py",
                "--actor",
                "coordinator",
                "--json",
            ],
        )
        assert submitted.exit_code == 0, submitted.output
        # #299: a bundle's members share one branch, so its diff is not one
        # task's work and nothing is said about scope or the report.
        assert json.loads(submitted.output)["data"]["observed_files"] == {
            "skipped": "the claim belongs to a bundle or a root set"
        }
    completed = _invoke(
        tmp_path,
        ["bundle", "complete", "B001", "--actor", "coordinator", "--json"],
    )
    assert completed.exit_code == 0, completed.output
    assert (
        json.loads(completed.output)["data"]["bundle"]["status"]
        == "implemented_unreviewed"
    )

    for reviewer, angle in (
        ("reviewer-a", "correctness"),
        ("reviewer-b", "security"),
        ("reviewer-c", "integration"),
    ):
        reviewed = _invoke(
            tmp_path,
            [
                "bundle",
                "review",
                "B001",
                "--round",
                "1",
                "--angle",
                angle,
                "--decision",
                "approve",
                "--actor",
                reviewer,
                "--json",
            ],
        )
        assert reviewed.exit_code == 0, reviewed.output

    finalized = _invoke(
        tmp_path,
        [
            "bundle",
            "finalize-review",
            "B001",
            "--actor",
            "coordinator",
            "--json",
        ],
    )
    assert finalized.exit_code == 0, finalized.output
    assert (
        json.loads(finalized.output)["data"]["bundle"]["status"]
        == "reviewed_unintegrated"
    )

    checkpoint = _invoke(
        tmp_path,
        [
            "bundle",
            "checkpoint",
            "B001",
            "--commit",
            "abc123",
            "--actor",
            "coordinator",
            "--json",
        ],
    )
    assert checkpoint.exit_code == 0, checkpoint.output
    assert json.loads(checkpoint.output)["data"]["checkpoint"]["commit_sha"] == "abc123"

    reconciled = _invoke(
        tmp_path,
        [
            "bundle",
            "reconcile",
            "B001",
            "--commit",
            "abc123",
            "--actor",
            "coordinator",
            "--json",
        ],
    )
    assert reconciled.exit_code == 0, reconciled.output
    assert json.loads(reconciled.output)["data"]["bundle"]["status"] == "integrated"


def test_bundle_manager_resolves_artifacts_against_explicit_checkout(tmp_path) -> None:
    """HOME-workspace state must never become the artifact assertion root."""
    from anvil.cli.bundle import _manager

    state_dir = tmp_path / "home" / ".anvil" / "workspaces" / "project" / ".anvil"
    state_dir.mkdir(parents=True)
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    backend = _backend(state_dir)
    try:
        manager = _manager(backend, state_dir, "coordinator", cwd=Path(checkout))
        assert manager._project_root == checkout.resolve()
        assert manager._project_root != state_dir.parent
    finally:
        backend.close()


def test_bundle_lease_mutations_run_stale_reaper(tmp_path, monkeypatch) -> None:
    """Bundle create/claim/renew/release have the same stale-state preflight as tasks."""
    import anvil.cli.bundle as bundle_cli

    _seed_cli_project(tmp_path)
    calls: list[object] = []
    monkeypatch.setattr(bundle_cli, "_reap_stale_claims", calls.append)

    created = _invoke(
        tmp_path,
        [
            "bundle",
            "create",
            "B001",
            "release:T001",
            "--prd",
            "release",
            "--coordinator",
            "coordinator",
            "--actor",
            "planner",
            "--json",
        ],
    )
    assert created.exit_code == 0, created.output

    for action in ("claim", "renew", "release"):
        result = _invoke(
            tmp_path,
            ["bundle", action, "B001", "--actor", "coordinator", "--json"],
        )
        assert result.exit_code == 0, result.output

    assert len(calls) == 4


@pytest.mark.parametrize("through", ["cli", "mcp"])
def test_bundle_create_takes_a_member_whose_bundle_claim_has_expired(
    tmp_path, monkeypatch, through
) -> None:
    """A bundle whose lease has run out stays active until a command reaps
    it. `bundle create` did not, and refused its members as taken; it worked
    after any command that reaps, such as `anvil next`."""
    _stale_bundle(tmp_path, monkeypatch)
    if through == "cli":
        created = _invoke(
            tmp_path,
            ["bundle", "create", "B002", "release:T001", "--prd", "release",
             "--coordinator", "coordinator", "--actor", "planner", "--json"],
        )
        assert created.exit_code == 0, created.output
        assert json.loads(created.output)["data"]["bundle"]["task_ids"] == ["release:T001"]
        return

    import asyncio

    from fastmcp import Client

    from anvil.mcp_server import mcp

    monkeypatch.setenv("ANVIL_STATE_LAYOUT", "local")

    async def call() -> object:
        async with Client(mcp) as client:
            return (await client.call_tool("create_bundle", {
                "bundle_id": "B002", "prd_id": "release", "task_ids": ["release:T001"],
                "coordinator": "coordinator", "actor": "planner", "cwd": str(tmp_path),
            })).data

    assert asyncio.run(call()) is not None


def _stale_bundle(tmp_path, monkeypatch) -> tuple[str, list[str]]:
    """Claim a two-member bundle, then move the clock past its lease.

    Returns the coordinator claim id and the member claim ids.
    """
    import sqlite3
    from datetime import UTC, datetime, timedelta

    from anvil.clock import FrozenClock

    _seed_cli_project(tmp_path)
    for arguments in (
        ["bundle", "create", "B001", "release:T001", "release:T002", "--prd", "release",
         "--coordinator", "coordinator", "--actor", "planner", "--json"],
        ["bundle", "claim", "B001", "--actor", "coordinator", "--json"],
    ):
        prepared = _invoke(tmp_path, arguments)
        assert prepared.exit_code == 0, prepared.output
    with sqlite3.connect(tmp_path / ".anvil" / "state.db") as conn:
        (coordinator_claim,) = conn.execute("SELECT id FROM bundle_claims").fetchone()
        members = [row[0] for row in conn.execute("SELECT id FROM claims ORDER BY id")]
    assert len(members) == 2 and coordinator_claim not in members
    later = datetime.now(UTC) + timedelta(days=2)
    monkeypatch.setattr("anvil.clock.SystemClock", lambda: FrozenClock(later))
    return coordinator_claim, members


def test_stale_bundle_member_hints_release_the_coordinator_claim(
    tmp_path, monkeypatch
) -> None:
    """A member claim cannot be released on its own; the hints must not offer it."""
    import shlex

    coordinator_claim, _members = _stale_bundle(tmp_path, monkeypatch)
    command = f'anvil release {coordinator_claim} --force --reason "stale lease"'

    scan = _invoke(tmp_path, ["sync"])
    assert scan.exit_code == 0, scan.output
    suggested = {
        line.split("suggested: ", 1)[1]
        for line in scan.output.splitlines()
        if "suggested: " in line
    }
    assert suggested == {command}
    doctor = _invoke(tmp_path, ["doctor"])
    assert doctor.output.count("anvil release ") == 2
    assert doctor.output.count(f"`anvil release {coordinator_claim} --force`") == 2

    released = _invoke(tmp_path, shlex.split(command)[1:])
    assert released.exit_code == 0, released.output
    assert "No discrepancies found." in _invoke(tmp_path, ["sync"]).output


def test_doctor_direct_read_hints_release_the_coordinator_claim(
    tmp_path, monkeypatch
) -> None:
    """The fallback that reads state.db directly must not offer member ids either."""
    coordinator_claim, members = _stale_bundle(tmp_path, monkeypatch)
    # An unusable config keeps the backend from opening, which selects the fallback.
    (tmp_path / ".anvil" / "config.yaml").write_text("events_storage: bogus\n")

    doctor = _invoke(tmp_path, ["doctor", "--json"])
    findings = {f["check"]: f for f in json.loads(doctor.stdout)["data"]["findings"]}

    assert findings["state_db"]["severity"] == "error"
    claims = findings["claims"]
    assert claims["message"].count("anvil release ") == 1
    assert f"`anvil release {coordinator_claim} --force`" in claims["message"]
    assert sorted(claims["detail"]["stale_claim_ids"]) == members


def test_sync_fix_leaves_a_stale_bundle_to_its_coordinator(
    tmp_path, monkeypatch
) -> None:
    """The automatic fix does not release a bundle, and must not look as if it tried."""
    import sqlite3

    coordinator_claim, members = _stale_bundle(tmp_path, monkeypatch)
    command = f'anvil release {coordinator_claim} --force --reason "stale lease"'

    fixed = _invoke(tmp_path, ["sync", "--fix", "--yes"])

    assert fixed.exit_code == 0, fixed.output
    for member in members:
        assert (
            f"[FAIL] stale_claim {member}: not attempted — claim '{member}' is a "
            "bundle member and the automatic fix does not release a whole bundle; "
            f"to release it, run: {command}"
        ) in fixed.output
    assert f": {command} —" not in fixed.output
    with sqlite3.connect(tmp_path / ".anvil" / "state.db") as conn:
        statuses = conn.execute(
            "SELECT status FROM claims UNION ALL SELECT status FROM bundle_claims"
        ).fetchall()
    assert statuses == [("active",)] * 3

"""Tests for native Antigravity plugin packaging, hooks, mcp-config, and install."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

import anvil
import anvil.cli.install  # noqa: F401
from anvil.cli import app

install_mod = sys.modules["anvil.cli.install"]
runner = CliRunner()

_REPO = Path(__file__).resolve().parents[1]
_AG_DIR = _REPO / "packaging" / "antigravity"
_VALID_AG_MODELS = {"inherit", "pro", "flash", "flash_lite"}
_VALID_AG_TOOLS = {
    "read_file",
    "edit_file",
    "write_file",
    "run_command",
    "manage_task",
    "search_web",
}


def test_antigravity_manifest_and_components_are_valid_and_synced() -> None:
    manifest = json.loads((_AG_DIR / "plugin.json").read_text(encoding="utf-8"))
    assert manifest["name"] == "anvil"
    assert manifest["version"] == anvil.__version__
    assert (_AG_DIR / manifest["logo"]).is_file()

    mcp_cfg = json.loads((_AG_DIR / "mcp_config.json").read_text(encoding="utf-8"))
    assert mcp_cfg["mcpServers"]["anvil"]["command"] == "anvil-mcp"
    assert mcp_cfg["mcpServers"]["anvil"]["args"] == []

    hooks_cfg = json.loads((_AG_DIR / "hooks.json").read_text(encoding="utf-8"))
    assert "anvil-state" in hooks_cfg
    suite = hooks_cfg["anvil-state"]
    assert "SessionStart" in suite and "PreToolUse" in suite and "PostToolUse" in suite

    assert (_AG_DIR / "rules" / "AGENTS.md").read_text(encoding="utf-8") == (
        _REPO / "AGENTS.md"
    ).read_text(encoding="utf-8")

    # Skills stay byte-for-byte synced with root skills/
    root_skills = sorted(d.name for d in (_REPO / "skills").iterdir() if d.is_dir())
    ag_skills = sorted(d.name for d in (_AG_DIR / "skills").iterdir() if d.is_dir())
    assert ag_skills == root_skills
    for name in root_skills:
        assert (_AG_DIR / "skills" / name / "SKILL.md").read_text(encoding="utf-8") == (
            _REPO / "skills" / name / "SKILL.md"
        ).read_text(encoding="utf-8")

    # Agents use Antigravity-native frontmatter (no Claude opus/sonnet/haiku)
    root_agents = sorted(p.name for p in (_REPO / "agents").glob("*.md"))
    ag_agents = sorted(p.name for p in (_AG_DIR / "agents").glob("*.md"))
    assert ag_agents == root_agents
    for name in ag_agents:
        raw = (_AG_DIR / "agents" / name).read_text(encoding="utf-8")
        assert raw.startswith("---\n")
        end = raw.index("\n---\n", 4)
        fm = yaml.safe_load(raw[4:end])
        assert fm["subagent"] is True
        assert fm["mainAgent"] is False
        assert fm["model"] in _VALID_AG_MODELS
        assert set(fm["tools"]).issubset(_VALID_AG_TOOLS)


def test_mcp_config_antigravity_emits_shell_free_mcp_servers() -> None:
    res = runner.invoke(app, ["mcp-config", "antigravity"])
    assert res.exit_code == 0, res.output
    data = json.loads(res.stdout)
    assert "mcpServers" in data
    spec = data["mcpServers"]["anvil"]
    assert spec["command"] in ("uv", "anvil-mcp")


def test_install_antigravity_dry_run_write_and_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    project = tmp_path / "project"
    home.mkdir()
    project.mkdir()
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("ANVIL_ROOT", str(project))

    recorded: list[list[str]] = []

    def _fake_run(cmds: list[list[str]], *, run: bool, cwd: str | None = None) -> list[dict]:
        recorded.extend(cmds)
        return [
            {"cmd": " ".join(c), "ran": run, "ok": True if run else None, "detail": ""}
            for c in cmds
        ]

    monkeypatch.setattr(install_mod, "_run_or_print", _fake_run)

    dry = runner.invoke(app, ["install", "antigravity", "--json"])
    assert dry.exit_code == 0, dry.output
    dry_data = json.loads(dry.stdout)["data"]
    assert dry_data["harness"] == "antigravity"
    assert dry_data["write"] is False
    assert dry_data["native"][0]["cmd"].startswith("agy plugin install ")

    recorded.clear()
    wr = runner.invoke(app, ["install", "antigravity", "--write", "--json"])
    assert wr.exit_code == 0, wr.output
    assert recorded and recorded[0][0:3] == ["agy", "plugin", "install"]
    assert Path(recorded[0][3]).name == "antigravity"

    recorded.clear()
    rb = runner.invoke(app, ["install", "antigravity", "--rollback", "--json"])
    assert rb.exit_code == 0, rb.output
    assert recorded == [["agy", "plugin", "uninstall", "anvil"]]


def test_antigravity_hook_dispatch_contracts(tmp_path: Path) -> None:
    # SessionStart with Antigravity camelCase payload emits injectSteps
    ss_payload = json.dumps(
        {
            "conversationId": "conv-123",
            "workspacePaths": [str(tmp_path)],
            "hookEventName": "SessionStart",
            "cwd": str(tmp_path),
        }
    )
    res = runner.invoke(app, ["hook", "dispatch", "detect-state"], input=ss_payload)
    assert res.exit_code == 0, res.output
    out = json.loads(res.stdout)
    assert "injectSteps" in out
    assert out["injectSteps"][0]["systemMessage"]["systemMessage"].startswith("[anvil]")

    # PreToolUse emits {"decision": "allow"}
    pre_payload = json.dumps(
        {
            "conversationId": "conv-123",
            "cwd": str(tmp_path),
            "hookEventName": "PreToolUse",
            "toolCall": {
                "id": "t1",
                "name": "edit_file",
                "args": {"Path": str(tmp_path / "a.py")},
            },
        }
    )
    res_pre = runner.invoke(app, ["hook", "dispatch", "check-claim"], input=pre_payload)
    assert res_pre.exit_code == 0, res_pre.output
    assert json.loads(res_pre.stdout) == {"decision": "allow"}

    # PostToolUse emits {}
    for verb in ("record-file-change", "heartbeat"):
        res_post = runner.invoke(app, ["hook", "dispatch", verb], input=pre_payload)
        assert res_post.exit_code == 0, res_post.output
        assert json.loads(res_post.stdout) == {}

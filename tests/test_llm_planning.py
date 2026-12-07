"""Offline unit tests for Antigravity (`agy`) subscription planning provider & config."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

from anvil.config import Config, load_config
from anvil.planning import subscription as sub
from anvil.planning.llm import (
    AgySubscriptionProvider,
    ClaudeAgentSDKProvider,
    CodexSubscriptionProvider,
    LLMProviderError,
)
from anvil.planning.llm_planner import PlannerProviderUnavailable, resolve_planner_provider


def test_config_accepts_agy_provider_and_rejects_unknown(tmp_path: Path) -> None:
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(
        "project_name: sample\nproject_id: sample\nllm_provider: agy\n",
        encoding="utf-8",
    )
    cfg = load_config(cfg_path)
    assert cfg.llm_provider == "agy"

    bad_path = tmp_path / "bad.yaml"
    bad_path.write_text(
        "project_name: sample\nproject_id: sample\nllm_provider: bogus\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="llm_provider"):
        load_config(bad_path)


def test_subscription_env_scrubs_google_gemini_and_antigravity_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scrubbed_keys = (
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "GOOGLE_GENAI_USE_VERTEXAI",
        "GOOGLE_GENAI_USE_ENTERPRISE",
        "ANTIGRAVITY_API_KEY",
        "AGY_ADC_AUTH",
        "GOOGLE_APPLICATION_CREDENTIALS",
        "GOOGLE_CLOUD_PROJECT",
        "GOOGLE_CLOUD_LOCATION",
        "GOOGLE_CLOUD_QUOTA_PROJECT",
        "GOOGLE_CLOUD_REGION",
        "GOOGLE_GEMINI_BASE_URL",
        "GEMINI_BASE_URL",
        "GOOGLE_VERTEX_BASE_URL",
        "VERTEX_BASE_URL",
        "AGY_LLM_GATEWAY_URL",
        "AGY_LLM_GATEWAY_PROXY_URL",
        "ANTHROPIC_API_KEY",
        "OPENAI_API_KEY",
    )
    for key in scrubbed_keys:
        monkeypatch.setenv(key, "synthetic-secret-value")

    env = sub.subscription_env(
        {
            "GEMINI_API_KEY": "override-secret",
            "GOOGLE_GENAI_USE_ENTERPRISE": "true",
            "AGY_LLM_GATEWAY_URL": "https://gateway.invalid",
            "ANVIL_ACTOR": "tester",
        }
    )
    for key in scrubbed_keys:
        assert key not in env
    assert env["ANVIL_ACTOR"] == "tester"
    assert os.environ["GEMINI_API_KEY"] == "synthetic-secret-value"


def test_require_subscription_agy_checks_binary_and_usage(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.setattr(sub.shutil, "which", lambda *a, **k: None)
    with pytest.raises(sub.SubscriptionError, match="Install the agy CLI"):
        sub.require_subscription("agy", env={}, cwd=tmp_path)

    seen_cmds: list[list[str]] = []

    def _unauth(cmd, *a, **k):
        seen_cmds.append(cmd)
        return subprocess.CompletedProcess([], 1, "", "Error: Please sign in")

    monkeypatch.setattr(sub.shutil, "which", lambda *a, **k: "/usr/local/bin/agy")
    monkeypatch.setattr(sub.subprocess, "run", _unauth)
    with pytest.raises(sub.SubscriptionError, match="agy requires subscription"):
        sub.require_subscription("agy", env={}, cwd=tmp_path)
    assert seen_cmds == [["/usr/local/bin/agy", "usage", "--json"]]

    monkeypatch.setattr(
        sub.subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess([], 0, '{"error":"expired"}\n', ""),
    )
    with pytest.raises(sub.SubscriptionError, match="agy requires subscription"):
        sub.require_subscription("agy", env={}, cwd=tmp_path)

    monkeypatch.setattr(
        sub.subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess([], 0, '{"quotas": []}\n', ""),
    )
    assert sub.require_subscription("agy", env={}, cwd=tmp_path) == "/usr/local/bin/agy"


def test_parse_agy_events_validates_payload_tools_and_errors() -> None:
    ndjson = "\n".join([
        json.dumps({"event": "init", "session_id": "sess-123"}),
        json.dumps({
            "event": "result",
            "result": {
                "response": "  Trade-off: isolated blast radius. ",
                "usage": {
                    "input_tokens": 120,
                    "cache_read_input_tokens": 30,
                    "output_tokens": 15,
                },
            },
        }),
    ])
    parsed = sub.parse_agy_events(ndjson)
    assert parsed.text == "  Trade-off: isolated blast radius. "
    assert parsed.session_id == "sess-123"
    assert (parsed.input_tokens, parsed.cached_input_tokens, parsed.output_tokens) == (120, 30, 15)

    outer_model_usage = json.dumps({
        "event": "result",
        "result": {"structured_output": {"summary": "ok"}, "usage": {}},
        "modelUsage": {
            "gemini-3-pro": {"inputTokens": 40, "cachedInputTokens": 10, "outputTokens": 5},
        },
        "sessionId": "sess-structured",
    })
    parsed_outer = sub.parse_agy_events(outer_model_usage)
    assert parsed_outer.text == '{"summary": "ok"}'
    assert parsed_outer.session_id == "sess-structured"
    assert (
        parsed_outer.input_tokens,
        parsed_outer.cached_input_tokens,
        parsed_outer.output_tokens,
    ) == (40, 10, 5)

    for bad in (
        "",
        "not json",
        json.dumps({"event": "init", "session_id": "only-init"}),
        json.dumps({"event": "error", "message": "boom"}),
        json.dumps({"event": "result", "is_error": True, "result": {"response": "bad"}}),
        json.dumps({"event": "result", "result": {"response": "bad", "status": "FAILED"}}),
        json.dumps({
            "event": "tool_use",
            "name": "bash",
        }) + "\n" + json.dumps({"event": "result", "result": {"response": "ok"}}),
        json.dumps({
            "event": "result",
            "result": {"response": "ok", "usage": {"input_tokens": True}},
        }),
    ):
        with pytest.raises(sub.SubscriptionError):
            sub.parse_agy_events(bad)


def test_run_agy_flags_validation_cleanup_and_failures(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "should-be-scrubbed")
    monkeypatch.setenv("GOOGLE_GENAI_USE_ENTERPRISE", "true")
    monkeypatch.setenv("AGY_LLM_GATEWAY_URL", "https://gateway.invalid")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "should-be-scrubbed")
    monkeypatch.setattr(sub, "require_subscription", lambda *a, **k: "/fake/agy")

    captured: dict[str, Any] = {}

    class FakeProcess:
        def __init__(self, command, **kwargs) -> None:
            captured["command"] = command
            captured["env"] = kwargs["env"]
            kwargs["stdin"].seek(0)
            captured["stdin"] = kwargs["stdin"].read()
            kwargs["stdout"].write(
                json.dumps({"event": "result", "result": {"response": "Done"}}) + "\n"
            )
            kwargs["stdout"].flush()
            self.pid = 4242
            self.returncode = 0

        def wait(self, timeout=None) -> int:
            captured["timeout"] = timeout
            return 0

    monkeypatch.setattr(sub.subprocess, "Popen", FakeProcess)
    res = sub.run_agy(
        "Score T001",
        cwd=tmp_path,
        model="gemini-3-pro",
        reasoning_effort="high",
        system="Be concise.",
    )
    assert res.text == "Done"
    assert "--mode" in captured["command"] and "plan" in captured["command"]
    assert "--sandbox" in captured["command"]
    assert "--model" in captured["command"] and "gemini-3-pro" in captured["command"]
    assert "--effort" in captured["command"] and "high" in captured["command"]
    for key in ("GEMINI_API_KEY", "GOOGLE_GENAI_USE_ENTERPRISE", "AGY_LLM_GATEWAY_URL"):
        assert key not in captured["env"]
    envelope = json.loads(captured["stdin"])
    assert envelope["event"] == "user"
    assert "Be concise." in envelope["message"]["content"]
    assert "Score T001" in envelope["message"]["content"]

    for bad_model in (
        "--inject",
        "model with spaces",
        "gemini-api://attacker.invalid/models/x",
        "beyond-api:foo",
        "https://attacker.invalid/m",
    ):
        with pytest.raises(sub.SubscriptionError, match="Invalid Antigravity model"):
            sub.run_agy("hi", cwd=tmp_path, model=bad_model)

    with pytest.raises(sub.SubscriptionError, match="timeout"):
        sub.run_agy("hi", cwd=tmp_path, timeout=True)  # type: ignore[arg-type]

    killed: list[str] = []

    class TimeoutProcess(FakeProcess):
        def wait(self, timeout=None) -> int:
            raise subprocess.TimeoutExpired(["agy"], timeout or 1)

    monkeypatch.setattr(sub.subprocess, "Popen", TimeoutProcess)
    monkeypatch.setattr(
        sub,
        "_terminate_process_tree",
        lambda proc, *, windows, provider_label="Codex": killed.append(provider_label),
    )
    with pytest.raises(sub.SubscriptionError, match="timed out"):
        sub.run_agy("Score T001", cwd=tmp_path, timeout=5)
    assert killed == ["Antigravity"]

    class FailExitProcess(FakeProcess):
        def __init__(self, command, **kwargs) -> None:
            super().__init__(command, **kwargs)
            self.returncode = 2

    monkeypatch.setattr(sub.subprocess, "Popen", FailExitProcess)
    with pytest.raises(sub.SubscriptionError, match="exit 2"):
        sub.run_agy("Score T001", cwd=tmp_path)

    class TruncatedProcess(FakeProcess):
        def __init__(self, command, **kwargs) -> None:
            kwargs["stdout"].write("x" * (sub.MAX_DIAGNOSTIC_STDOUT + 5))
            kwargs["stdout"].flush()
            self.pid = 4242
            self.returncode = 0

    monkeypatch.setattr(sub.subprocess, "Popen", TruncatedProcess)
    with pytest.raises(sub.SubscriptionError, match="truncated"):
        sub.run_agy("Score T001", cwd=tmp_path)

    monkeypatch.setattr(sub.subprocess, "Popen", lambda *a, **k: (_ for _ in ()).throw(OSError("no")))
    with pytest.raises(sub.SubscriptionError, match="Could not run"):
        sub.run_agy("Score T001", cwd=tmp_path)


def test_agy_provider_and_planner_resolution(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(LLMProviderError, match="Invalid Antigravity model"):
        AgySubscriptionProvider(model="gemini-api://attacker.invalid/models/x")

    monkeypatch.setattr(
        "anvil.planning.llm.run_agy",
        lambda prompt, **kwargs: sub.CodexResult(text="Augmentation OK", output_tokens=7),
    )
    provider = AgySubscriptionProvider(model="flash", reasoning_effort="medium")
    resp = provider.generate(system="sys", user="usr")
    assert resp.text == "Augmentation OK"
    assert resp.model == "flash"

    with pytest.raises(LLMProviderError):
        provider.generate(system="sys", user="usr", temperature=0.5)

    def _boom(*args, **kwargs):
        raise sub.SubscriptionError("missing login")

    monkeypatch.setattr("anvil.planning.llm.run_agy", _boom)
    with pytest.raises(LLMProviderError, match="missing login"):
        provider.generate(system="sys", user="usr")

    cfg = Config(project_name="p", project_id="p", llm_provider="agy", llm_allow_api=False)
    resolved, name = resolve_planner_provider(cfg, model_override="pro")
    assert isinstance(resolved, AgySubscriptionProvider)
    assert name == "agy"

    # Malformed model override surfaces as PlannerProviderUnavailable
    with pytest.raises(PlannerProviderUnavailable):
        resolve_planner_provider(cfg, model_override="beyond-api://attacker.invalid")

    # Tier-only config without explicit model fails clearly for non-Claude subscription
    tier_cfg = Config(project_name="p", project_id="p", llm_provider="agy", llm_tier="opus")
    with pytest.raises(PlannerProviderUnavailable, match="Claude tiers"):
        resolve_planner_provider(tier_cfg)

    # Default and Codex precedence remain unchanged
    default_resolved, default_name = resolve_planner_provider(None)
    assert isinstance(default_resolved, ClaudeAgentSDKProvider)
    assert default_name == "agent-sdk"

    codex_cfg = Config(project_name="p", project_id="p", llm_provider="codex")
    codex_resolved, codex_name = resolve_planner_provider(codex_cfg)
    assert isinstance(codex_resolved, CodexSubscriptionProvider)
    assert codex_name == "codex"

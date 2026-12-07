"""Subscription-only CLI execution shared by planning and behavioral evals.

Authentication remains owned by each CLI. Never read auth files or env files.
An API credential in the shell must not change the billing path of a subscription
provider; API providers are selected separately, with explicit permission.
"""

from __future__ import annotations

import json
import math
import os
import shutil
import signal
import subprocess
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

ASTRA_MODEL = "gpt-6-astra"
ReasoningEffort = Literal["low", "medium", "high", "xhigh", "max"]
REASONING_EFFORTS = ("low", "medium", "high", "xhigh", "max")
MAX_DIAGNOSTIC_STDOUT = 256 * 1024
_FORBIDDEN_AGY_MODEL_PREFIXES = (
    "gemini-api:", "blade:", "evergreen:", "beyond-api:", "http:", "https:",
)
_SKILLS_CONTEXT_NOTICE = (
    "Skill descriptions were shortened to fit the skills context budget. Codex can still see "
    "every skill, but some descriptions are shorter. Disable unused skills or plugins to leave "
    "more room for the rest."
)

# Provider/transport overrides can bypass subscription login even without a key.
_API_ENV_VARS = (
    "OPENAI_API_KEY", "CODEX_API_KEY", "OPENAI_BASE_URL", "OPENAI_API_BASE",
    "ANTHROPIC_API_KEY", "CLAUDE_API_KEY", "ANTHROPIC_AUTH_TOKEN",
    "ANTHROPIC_BASE_URL", "ANTHROPIC_CUSTOM_HEADERS", "CUSTOM_LLM_API_KEY",
    "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY",
    "CLAUDE_CODE_API_KEY_HELPER_TTL_MS",
    "GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_GENAI_USE_VERTEXAI",
    "GOOGLE_GENAI_USE_ENTERPRISE", "ANTIGRAVITY_API_KEY",
    "AGY_ADC_AUTH", "GOOGLE_APPLICATION_CREDENTIALS", "GOOGLE_CLOUD_PROJECT",
    "GOOGLE_CLOUD_LOCATION", "GOOGLE_CLOUD_QUOTA_PROJECT", "GOOGLE_CLOUD_REGION",
    "GOOGLE_GEMINI_BASE_URL", "GEMINI_BASE_URL", "GOOGLE_VERTEX_BASE_URL",
    "VERTEX_BASE_URL", "AGY_LLM_GATEWAY_URL", "AGY_LLM_GATEWAY_PROXY_URL",
)


class SubscriptionError(RuntimeError):
    """The selected subscription CLI could not complete the request."""

    def __init__(
        self, message: str, *, raw_events: str | None = None,
        raw_events_truncated: bool = False, parsed_result: CodexResult | None = None,
    ) -> None:
        super().__init__(message)
        self.raw_events = raw_events
        self.raw_events_truncated = raw_events_truncated
        self.parsed_result = parsed_result


def subscription_env(extra: Mapping[str, str] | None = None) -> dict[str, str]:
    """Build a child environment without modifying the parent's credentials."""
    env = dict(os.environ)
    env.update(extra or {})
    for name in _API_ENV_VARS:
        env.pop(name, None)
    return env


def claude_subscription_env(extra: Mapping[str, str] | None = None) -> dict[str, str]:
    """Mask inherited overrides in the SDK's additive child environment.

    The SDK merges os.environ with options.env. Empty values disable credential
    and boolean transport overrides without temporarily mutating process state.
    """
    return {**subscription_env(extra), **dict.fromkeys(_API_ENV_VARS, "")}


def require_subscription(
    provider: Literal["codex", "claude", "agy"], *, env: Mapping[str, str], cwd: Path
) -> str:
    """Check the CLI's public login status without exposing account metadata."""
    executable = shutil.which(provider, path=env.get("PATH"))
    if executable is None:
        raise SubscriptionError(f"Install the {provider} CLI and sign in to its subscription.")
    if provider == "codex":
        command = [executable, "login", "status"]
    elif provider == "agy":
        command = [executable, "usage", "--json"]
    else:
        command = [executable, "--setting-sources", "", "auth", "status"]
    try:
        result = subprocess.run(
            command, env=dict(env), cwd=cwd, capture_output=True, text=True,
            encoding="utf-8", timeout=30,
        )
        if provider == "codex":
            valid = "Logged in using ChatGPT" in result.stdout + result.stderr
        elif provider == "agy":
            if result.returncode == 0 and result.stdout.strip():
                status = json.loads(result.stdout)
                valid = isinstance(status, (dict, list)) and not (
                    isinstance(status, dict) and status.get("error")
                )
            else:
                valid = False
        else:
            status = json.loads(result.stdout)
            valid = (
                isinstance(status, dict) and status.get("loggedIn") is True
                and status.get("authMethod") == "claude.ai"
                and status.get("apiProvider") == "firstParty"
                and not status.get("apiKeySource")
                and status.get("subscriptionType") in ("pro", "max", "team", "enterprise")
            )
    except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
        raise SubscriptionError(f"Could not verify {provider} subscription login.") from exc
    if result.returncode != 0 or not valid:
        raise SubscriptionError(
            f"{provider} requires subscription login; API authentication is not allowed "
            "on this provider. Sign in to ChatGPT/Claude/Antigravity and retry."
        )
    return executable


@dataclass
class CodexResult:
    text: str
    input_tokens: int = 0
    cached_input_tokens: int = 0
    output_tokens: int = 0
    num_turns: int = 0
    session_id: str | None = None
    events: list[dict[str, Any]] = field(default_factory=list)


def _bounded_stdout(source) -> tuple[str | None, bool]:
    """Read only bounded stdout; stderr can contain provider/account detail."""
    try:
        source.seek(0)
        raw = source.read(MAX_DIAGNOSTIC_STDOUT + 1)
    except (OSError, ValueError):
        return None, False
    return raw[:MAX_DIAGNOSTIC_STDOUT], len(raw) > MAX_DIAGNOSTIC_STDOUT


def _bounded_events(raw: str) -> tuple[str, bool]:
    return raw[:MAX_DIAGNOSTIC_STDOUT], len(raw) > MAX_DIAGNOSTIC_STDOUT


def _is_skills_context_notice(item: dict[str, Any]) -> bool:
    """Accept only Codex's observed non-executing skills-budget notification."""
    return (
        set(item) == {"id", "type", "message"}
        and isinstance(item["id"], str)
        and item["type"] == "error"
        and item["message"] == _SKILLS_CONTEXT_NOTICE
    )


def parse_codex_events(output: str, *, allow_tools: bool = False) -> CodexResult:
    """Only a completed turn with a final message is a usable completion."""
    result = CodexResult(text="")
    raw_events, raw_events_truncated = _bounded_events(output)
    completed = False
    active = False
    rejected_item_type: str | None = None
    reported_failure = False
    try:
        for line in output.splitlines():
            if not line.strip():
                continue
            event = json.loads(line)
            if not isinstance(event, dict):
                raise ValueError("event must be an object")
            kind = event["type"]
            result.events.append(event)
            if kind in ("error", "turn.failed"):
                reported_failure = True
            if kind == "thread.started":
                result.session_id = event.get("thread_id")
            elif kind == "turn.started":
                if active:
                    raise ValueError("nested turn")
                active = True
                completed = False
                result.text = ""
            elif kind in ("item.started", "item.updated", "item.completed"):
                if not active:
                    raise ValueError("item outside active turn")
                item = event["item"]
                if not isinstance(item, dict):
                    raise ValueError("item must be an object")
                if item["type"] == "agent_message":
                    if (kind == "item.completed"
                            and item.get("phase", "final_answer") == "final_answer"):
                        if not isinstance(item["text"], str):
                            raise ValueError("message must be text")
                        result.text = item["text"]
                elif _is_skills_context_notice(item):
                    pass
                elif not allow_tools and item["type"] != "reasoning":
                    rejected_item_type = item["type"]
            elif kind == "turn.completed":
                if not active or not result.text.strip():
                    raise ValueError("completion without active turn and final text")
                active = False
                completed = True
                result.num_turns += 1
                usage = event.get("usage") or {}
                if not isinstance(usage, dict):
                    raise ValueError("usage must be an object")
                total = usage.get("input_tokens", 0)
                cached = usage.get("cached_input_tokens", 0)
                output_tokens = usage.get("output_tokens", 0)
                if any(type(n) is not int or n < 0 for n in (total, cached, output_tokens)):
                    raise ValueError("invalid token counts")
                if cached > total:
                    raise ValueError("cached tokens exceed input")
                result.input_tokens += total - cached
                result.cached_input_tokens += cached
                result.output_tokens += output_tokens
    except (ValueError, KeyError, TypeError) as exc:
        raise SubscriptionError(
            "Codex returned malformed completion events.", raw_events=raw_events,
            raw_events_truncated=raw_events_truncated, parsed_result=result,
        ) from exc
    if rejected_item_type is not None:
        raise SubscriptionError(
            f"Codex used a tool during a text-only completion ({rejected_item_type}).",
            raw_events=raw_events, raw_events_truncated=raw_events_truncated,
            parsed_result=result,
        )
    if reported_failure:
        raise SubscriptionError(
            "Codex reported an unsuccessful turn; no output accepted.", raw_events=raw_events,
            raw_events_truncated=raw_events_truncated, parsed_result=result,
        )
    if not completed or not result.text.strip():
        raise SubscriptionError(
            "Codex returned no completed final answer.", raw_events=raw_events,
            raw_events_truncated=raw_events_truncated, parsed_result=result,
        )
    return result


def _terminate_process_tree(
    process: subprocess.Popen[str], *, windows: bool, provider_label: str = "Codex",
) -> None:
    """Bound teardown even if a launcher or tool descendant holds output open."""
    try:
        if windows:
            subprocess.run(
                ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=5, check=True,
            )
        else:
            os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except (OSError, subprocess.SubprocessError) as exc:
        raise SubscriptionError(f"Could not terminate the {provider_label} process tree.") from exc
    finally:
        if process.poll() is None:
            process.kill()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired as exc:
            raise SubscriptionError(
                f"{provider_label} process did not stop after termination."
            ) from exc


def run_codex(
    prompt: str, *, cwd: Path, model: str = ASTRA_MODEL,
    reasoning_effort: ReasoningEffort = "medium", timeout: float = 300,
    system: str | None = None, allow_tools: bool = False,
    extra_env: Mapping[str, str] | None = None,
) -> CodexResult:
    """Run Codex using its existing ChatGPT login, never an API key.

    Text generation runs in an empty temporary directory supplied by the caller,
    with execution/patch tools disabled. Evals explicitly enable workspace tools.
    CLI token ceilings differ from API max_output_tokens; timeout bounds the run.
    """
    if (not model.strip() or reasoning_effort not in REASONING_EFFORTS
            or not math.isfinite(timeout) or timeout <= 0):
        raise SubscriptionError("Invalid Codex model, reasoning effort, or timeout.")
    env = subscription_env(extra_env)
    executable = require_subscription("codex", env=env, cwd=cwd)
    command = [
        executable, "exec", "--ignore-user-config", "--ignore-rules", "--ephemeral",
        "--skip-git-repo-check", "--json", "--color", "never", "--cd", str(cwd),
        "--model", model, "--sandbox", "workspace-write" if allow_tools else "read-only",
        "-c", 'model_provider="openai"', "-c", 'forced_login_method="chatgpt"',
        "-c", 'approval_policy="never"', "-c", 'web_search="disabled"',
        "-c", f'model_reasoning_effort="{reasoning_effort}"',
        "-c", "project_doc_max_bytes=0",
    ]
    if not allow_tools:
        command += ["-c", "features.shell_tool=false", "-c", "features.apply_patch_freeform=false"]
    if system is not None:
        command += ["-c", "developer_instructions=" + json.dumps(system)]
    command.append("-")
    try:
        # File-backed input/output avoids inherited pipes blocking teardown or
        # a large stdin write bypassing communicate's Windows timeout.
        with tempfile.TemporaryFile(mode="w+", encoding="utf-8") as stdout_file, \
                tempfile.TemporaryFile(mode="w+", encoding="utf-8") as stderr_file, \
                tempfile.TemporaryFile(mode="w+", encoding="utf-8") as stdin_file:
            stdin_file.write(prompt)
            stdin_file.seek(0)
            process = subprocess.Popen(
                command, env=env, cwd=cwd, stdin=stdin_file, stdout=stdout_file,
                stderr=stderr_file, text=True, encoding="utf-8",
                start_new_session=os.name != "nt",
            )
            try:
                process.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                try:
                    _terminate_process_tree(process, windows=os.name == "nt")
                except Exception as cleanup_error:
                    raw_events, truncated = _bounded_stdout(stdout_file)
                    raise SubscriptionError(
                        "Codex subscription request timed out; process-tree cleanup also failed.",
                        raw_events=raw_events, raw_events_truncated=truncated,
                    ) from cleanup_error
                raw_events, truncated = _bounded_stdout(stdout_file)
                raise SubscriptionError(
                    "Codex subscription request timed out.", raw_events=raw_events,
                    raw_events_truncated=truncated,
                ) from None
            except BaseException as error:
                try:
                    _terminate_process_tree(process, windows=os.name == "nt")
                except Exception as cleanup_error:
                    error.add_note(f"Codex process-tree cleanup also failed: {cleanup_error}")
                raise
            stdout, truncated = _bounded_stdout(stdout_file)
            if process.returncode != 0:
                raise SubscriptionError(
                    f"Codex subscription request failed (exit {process.returncode}); "
                    "verify subscription access and model availability.", raw_events=stdout,
                    raw_events_truncated=truncated,
                )
            if stdout is None or truncated:
                state = "unavailable" if stdout is None else "truncated"
                raise SubscriptionError(
                    f"Codex subscription stdout was {state}; no completion accepted.",
                    raw_events=stdout, raw_events_truncated=truncated,
                )
    except OSError as exc:
        raise SubscriptionError("Could not run the Codex subscription CLI.") from exc
    return parse_codex_events(stdout, allow_tools=allow_tools)


def validate_agy_model(model: str) -> str:
    """Validate an Antigravity model name, rejecting flags and endpoint URLs."""
    if not isinstance(model, str):
        raise SubscriptionError("Invalid Antigravity model name.")
    cleaned = model.strip()
    if (
        not cleaned
        or cleaned.startswith("-")
        or "://" in cleaned
        or cleaned.lower().startswith(_FORBIDDEN_AGY_MODEL_PREFIXES)
        or any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in cleaned)
    ):
        raise SubscriptionError("Invalid Antigravity model name.")
    return cleaned


def _require_nonneg_int(value: Any) -> int:
    if type(value) is not int or value < 0:
        raise ValueError("invalid token counts")
    return value


def parse_agy_events(output: str) -> CodexResult:
    """Parse Antigravity stream-json output fail-closed until a final result event."""
    result = CodexResult(text="")
    raw_events, raw_events_truncated = _bounded_events(output)
    last_event: dict[str, Any] | None = None
    last_result: dict[str, Any] | None = None
    rejected_tool: str | None = None
    reported_failure = False
    try:
        for line in output.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            event = json.loads(stripped)
            if not isinstance(event, dict):
                raise ValueError("event must be an object")
            result.events.append(event)
            kind = event.get("event") or event.get("type")
            if (
                kind == "error"
                or event.get("is_error") is True
                or event.get("status") in ("ERROR", "FAILED", "CANCELLED")
            ):
                reported_failure = True
            if kind in ("tool_use", "tool_call", "tool_result"):
                rejected_tool = str(kind)
            elif kind == "step_update":
                step = event.get("step")
                if isinstance(step, dict) and step.get("type") in ("tool_use", "tool_call"):
                    rejected_tool = str(step.get("type"))
            sid = event.get("session_id") or event.get("sessionId")
            if isinstance(sid, str) and sid:
                result.session_id = sid
            if kind == "result":
                last_event = event
                nested = event.get("result")
                last_result = nested if isinstance(nested, dict) else event
        if last_result is not None and last_event is not None:
            if (
                last_result.get("is_error") is True
                or last_result.get("status") in ("ERROR", "FAILED", "CANCELLED")
            ):
                reported_failure = True
            sid = last_result.get("session_id") or last_result.get("sessionId")
            if isinstance(sid, str) and sid:
                result.session_id = sid
            structured = last_result.get("structured_output")
            if structured is not None:
                result.text = (
                    structured if isinstance(structured, str) else json.dumps(structured)
                )
            else:
                text = last_result.get("response") or last_result.get("text")
                if isinstance(text, str):
                    result.text = text
            usage = last_result.get("usage")
            if usage is None and last_result is not last_event:
                usage = last_event.get("usage")
            if usage is not None:
                if not isinstance(usage, dict):
                    raise ValueError("usage must be an object")
                if usage:
                    inp = _require_nonneg_int(
                        usage.get("input_tokens", usage.get("inputTokens", 0))
                    )
                    cached = _require_nonneg_int(
                        usage.get(
                            "cached_input_tokens",
                            usage.get(
                                "cache_read_input_tokens",
                                usage.get("cachedInputTokens", 0),
                            ),
                        )
                    )
                    out = _require_nonneg_int(
                        usage.get("output_tokens", usage.get("outputTokens", 0))
                    )
                    result.input_tokens = inp
                    result.cached_input_tokens = cached
                    result.output_tokens = out
            model_usage = last_result.get("modelUsage")
            if model_usage is None and last_result is not last_event:
                model_usage = last_event.get("modelUsage")
            if (usage is None or usage == {}) and isinstance(model_usage, dict):
                for stats in model_usage.values():
                    if not isinstance(stats, dict):
                        raise ValueError("modelUsage entry must be an object")
                    result.input_tokens += _require_nonneg_int(
                        stats.get("inputTokens", stats.get("input_tokens", 0))
                    )
                    result.cached_input_tokens += _require_nonneg_int(
                        stats.get(
                            "cacheReadInputTokens",
                            stats.get("cachedInputTokens", stats.get("cached_input_tokens", 0)),
                        )
                    )
                    result.output_tokens += _require_nonneg_int(
                        stats.get("outputTokens", stats.get("output_tokens", 0))
                    )
            result.num_turns = 1
    except (ValueError, KeyError, TypeError) as exc:
        raise SubscriptionError(
            "Antigravity returned malformed completion events.",
            raw_events=raw_events, raw_events_truncated=raw_events_truncated,
            parsed_result=result,
        ) from exc
    if rejected_tool is not None:
        raise SubscriptionError(
            f"Antigravity used a tool during a text-only completion ({rejected_tool}).",
            raw_events=raw_events, raw_events_truncated=raw_events_truncated,
            parsed_result=result,
        )
    if reported_failure:
        raise SubscriptionError(
            "Antigravity reported an unsuccessful turn; no output accepted.",
            raw_events=raw_events, raw_events_truncated=raw_events_truncated,
            parsed_result=result,
        )
    if last_result is None or not result.text.strip():
        raise SubscriptionError(
            "Antigravity returned no completed final answer.",
            raw_events=raw_events, raw_events_truncated=raw_events_truncated,
            parsed_result=result,
        )
    return result


def run_agy(
    prompt: str, *, cwd: Path, model: str | None = None,
    reasoning_effort: ReasoningEffort = "medium", timeout: float = 300,
    system: str | None = None, extra_env: Mapping[str, str] | None = None,
) -> CodexResult:
    """Run Antigravity (`agy`) using its logged-in subscription, never an API key."""
    if model is not None:
        model = validate_agy_model(model)
    if (
        reasoning_effort not in REASONING_EFFORTS
        or isinstance(timeout, bool)
        or not isinstance(timeout, (int, float))
        or not math.isfinite(timeout)
        or timeout <= 0
    ):
        raise SubscriptionError("Invalid Antigravity reasoning effort or timeout.")
    env = subscription_env(extra_env)
    executable = require_subscription("agy", env=env, cwd=cwd)
    command = [
        executable,
        "--mode", "plan",
        "--sandbox",
        "--input-format", "stream-json",
        "--output-format", "stream-json",
        "--disable-slash-commands",
        "--settings", '{"enableTerminalSandbox":true}',
        "--effort", reasoning_effort,
    ]
    if model is not None:
        command.extend(["--model", model])
    combined_prompt = f"{system.strip()}\n\n{prompt}" if system and system.strip() else prompt
    stdin_payload = json.dumps({"event": "user", "message": {"content": combined_prompt}}) + "\n"
    try:
        with tempfile.TemporaryFile(mode="w+", encoding="utf-8") as stdout_file, \
                tempfile.TemporaryFile(mode="w+", encoding="utf-8") as stderr_file, \
                tempfile.TemporaryFile(mode="w+", encoding="utf-8") as stdin_file:
            stdin_file.write(stdin_payload)
            stdin_file.seek(0)
            process = subprocess.Popen(
                command, env=env, cwd=cwd, stdin=stdin_file, stdout=stdout_file,
                stderr=stderr_file, text=True, encoding="utf-8",
                start_new_session=os.name != "nt",
            )
            try:
                process.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                try:
                    _terminate_process_tree(
                        process, windows=os.name == "nt", provider_label="Antigravity",
                    )
                except Exception as cleanup_error:
                    raw_events, truncated = _bounded_stdout(stdout_file)
                    raise SubscriptionError(
                        "Antigravity subscription request timed out; "
                        "process-tree cleanup also failed.",
                        raw_events=raw_events, raw_events_truncated=truncated,
                    ) from cleanup_error
                raw_events, truncated = _bounded_stdout(stdout_file)
                raise SubscriptionError(
                    "Antigravity subscription request timed out.", raw_events=raw_events,
                    raw_events_truncated=truncated,
                ) from None
            except BaseException as error:
                try:
                    _terminate_process_tree(
                        process, windows=os.name == "nt", provider_label="Antigravity",
                    )
                except Exception as cleanup_error:
                    error.add_note(
                        f"Antigravity process-tree cleanup also failed: {cleanup_error}"
                    )
                raise
            stdout, truncated = _bounded_stdout(stdout_file)
            if process.returncode != 0:
                raise SubscriptionError(
                    f"Antigravity subscription request failed (exit {process.returncode}); "
                    "verify subscription access and model availability.", raw_events=stdout,
                    raw_events_truncated=truncated,
                )
            if stdout is None or truncated:
                state = "unavailable" if stdout is None else "truncated"
                raise SubscriptionError(
                    f"Antigravity subscription stdout was {state}; no completion accepted.",
                    raw_events=stdout, raw_events_truncated=truncated,
                )
    except OSError as exc:
        raise SubscriptionError("Could not run the Antigravity subscription CLI.") from exc
    return parse_agy_events(stdout)

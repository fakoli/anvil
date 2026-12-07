#!/usr/bin/env python3
"""Ephemeral hermetic schema-28 Anvil Web v2 fixture server for Web & Desktop E2E tests.

Creates two isolated git + Anvil repositories (alpha-app and beta-service) inside a
temporary HOME directory so neither ~/.anvil/workspaces nor ~/.anvil/web is touched.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
from pathlib import Path


def _run(cmd: list[str], *, cwd: Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(cmd, cwd=str(cwd), env=env, text=True, capture_output=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(
            f"Command failed ({proc.returncode}): {' '.join(cmd)}\n"
            f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
        )
    return proc


def _resolve_prd_path(init_stdout: str) -> Path:
    match = re.search(r"PRD at ([^\s]+prd\.md)", init_stdout)
    if not match:
        raise RuntimeError(f"Could not parse prd.md path from anvil init output:\n{init_stdout}")
    return Path(match.group(1))


def seed_workspace(tmp_root: Path, python_exe: str, port: int) -> tuple[Path, list[dict[str, str]]]:
    fake_home = tmp_root / "home"
    fake_home.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    env["HOME"] = str(fake_home)
    env.pop("ANVIL_ROOT", None)
    env.pop("ANVIL_PRD", None)
    env.pop("ANVIL_STATE_LAYOUT", None)
    env.pop("PYTHONPATH", None)
    for key in list(env):
        if key.startswith("GIT_"):
            env.pop(key, None)

    anvil_cmd = [python_exe, "-I", "-m", "anvil.cli"]

    # 1. Seed alpha-app (multi-PRD, dependency edge T003->T001, T001 needs_review
    # w/ diff+evidence, T002 claimed, T003+T004 ready)
    alpha = tmp_root / "alpha-app"
    (alpha / "src").mkdir(parents=True)
    (alpha / "tests").mkdir(parents=True)
    (alpha / ".gitignore").write_text("__pycache__/\n*.pyc\n", encoding="utf-8")
    (alpha / "README.md").write_text("# Alpha App E2E Fixture\n", encoding="utf-8")
    (alpha / "src" / "math_ops.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a + b\n",
        encoding="utf-8",
    )
    (alpha / "tests" / "test_math.py").write_text(
        "import unittest\nfrom src.math_ops import add\n\nclass TestMath(unittest.TestCase):\n"
        "    def test_add(self):\n        self.assertEqual(add(1, 2), 3)\n",
        encoding="utf-8",
    )
    _run(["git", "init", "-b", "main"], cwd=alpha, env=env)
    _run(["git", "config", "user.name", "E2E Operator"], cwd=alpha, env=env)
    _run(["git", "config", "user.email", "e2e@example.test"], cwd=alpha, env=env)
    _run(["git", "add", "."], cwd=alpha, env=env)
    _run(["git", "commit", "-m", "chore: initial alpha fixture"], cwd=alpha, env=env)

    init_out = _run([*anvil_cmd, "init"], cwd=alpha, env=env).stdout
    alpha_prd = _resolve_prd_path(init_out)
    alpha_state_dir = alpha_prd.parent

    alpha_prd.write_text(
        """# Project: Alpha Core

## Summary
Deterministic E2E verification project with review, board, dependency DAG, and word-processor tasks.

## Goals
- Exercise full CLI-parity and UI-native workflows cleanly.

## Requirements
- R001: Implement `multiply(a: int, b: int) -> int` with unit tests.
- R002: Implement `divide(a: float, b: float) -> float` with zero guard.
- R003: Implement `power(base: int, exp: int) -> int` after multiplication lands.
- R004: Document error codes in README.

## Open Questions
- Should negative exponents raise `ValueError` or return floats? [NEEDS DECISION]

## Features

### F001: Arithmetic Core
**Requirements:** R001, R002, R003, R004

## Tasks

### T001: Implement multiply and tests
**Feature:** F001
**Priority:** high
**Likely files:** src/math_ops.py, tests/test_math.py

Implement `multiply(a: int, b: int) -> int` and tests.

**Acceptance criteria:**
- `multiply` handles positive and negative ints

**Verification:**
- `python3 -m unittest discover -s tests`

### T002: Implement safe divide
**Feature:** F001
**Priority:** medium
**Likely files:** src/math_ops.py, tests/test_math.py

Implement `divide(a: float, b: float) -> float`.

**Acceptance criteria:**
- `divide(a, 0)` raises `ZeroDivisionError`

**Verification:**
- `python3 -m unittest discover -s tests`

### T003: Implement power helper
**Feature:** F001
**Priority:** low
**Likely files:** src/math_ops.py

Implement `power(base: int, exp: int) -> int`.

**Acceptance criteria:**
- Handles exponent 0 cleanly

**Verification:**
- `python3 -m unittest discover -s tests`

### T004: Document public math API
**Feature:** F001
**Priority:** medium
**Likely files:** README.md

Update README usage guide for all math helpers.

**Acceptance criteria:**
- Examples match function signatures

**Verification:**
- `python3 -m unittest discover -s tests`
""",
        encoding="utf-8",
    )
    _run([*anvil_cmd, "prd", "parse"], cwd=alpha, env=env)
    _run([*anvil_cmd, "prd", "review"], cwd=alpha, env=env)
    _run([*anvil_cmd, "prd", "review", "--approve"], cwd=alpha, env=env)
    _run([*anvil_cmd, "plan"], cwd=alpha, env=env)
    _run([*anvil_cmd, "score"], cwd=alpha, env=env)
    _run([*anvil_cmd, "review", "tasks"], cwd=alpha, env=env)
    _run([*anvil_cmd, "deps", "--add", "T003->T001"], cwd=alpha, env=env)

    # T001: claim -> commit -> submit -> needs_review
    _run([*anvil_cmd, "claim", "T001", "--actor", "e2e-operator"], cwd=alpha, env=env)
    (alpha / "src" / "math_ops.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a + b\n\n\n"
        "def multiply(a: int, b: int) -> int:\n    return a * b\n",
        encoding="utf-8",
    )
    (alpha / "tests" / "test_math.py").write_text(
        "import unittest\nfrom src.math_ops import add, multiply\n\n"
        "class TestMath(unittest.TestCase):\n"
        "    def test_add(self):\n        self.assertEqual(add(1, 2), 3)\n"
        "    def test_multiply(self):\n        self.assertEqual(multiply(3, 4), 12)\n",
        encoding="utf-8",
    )
    _run(["git", "add", "src/math_ops.py", "tests/test_math.py"], cwd=alpha, env=env)
    _run(["git", "commit", "-m", "feat(T001): add multiply"], cwd=alpha, env=env)
    _run(
        [
            *anvil_cmd,
            "submit",
            "T001",
            "--commands",
            "python3 -m unittest discover -s tests",
            "--files-changed",
            "src/math_ops.py,tests/test_math.py",
            "--actor",
            "e2e-operator",
        ],
        cwd=alpha,
        env=env,
    )

    # Return to main & claim T002 -> claimed / in_progress lane
    _run(["git", "checkout", "main"], cwd=alpha, env=env)
    _run([*anvil_cmd, "claim", "T002", "--actor", "e2e-operator"], cwd=alpha, env=env)
    _run(
        [
            *anvil_cmd,
            "hook",
            "record-file-change",
            "--file",
            "src/math_ops.py",
            "--tool",
            "Edit",
            "--actor",
            "e2e-operator",
        ],
        cwd=alpha,
        env=env,
    )

    # Named PRD mobile-companion with unresolved question
    prds_dir = alpha_state_dir / "prds"
    prds_dir.mkdir(parents=True, exist_ok=True)
    mobile_prd = prds_dir / "mobile-companion.md"
    mobile_prd.write_text(
        """# Project: Mobile Companion CLI

## Summary
Terminal companion formatting and color support.

## Goals
- Clean expression output on macOS and Linux.

## Requirements
- R001: Support `--format json` output for scripts.

## Open Questions
- Should `--history` persist between sessions? [NEEDS DECISION]
""",
        encoding="utf-8",
    )
    _run(
        [*anvil_cmd, "prd", "parse", "--prd", "mobile-companion", "--file", str(mobile_prd)],
        cwd=alpha,
        env=env,
    )

    # 2. Seed beta-service (second enrolled repository for dropdown switching)
    beta = tmp_root / "beta-service"
    beta.mkdir(parents=True)
    (beta / "README.md").write_text("# Beta Service\n", encoding="utf-8")
    _run(["git", "init", "-b", "main"], cwd=beta, env=env)
    _run(["git", "config", "user.name", "E2E Operator"], cwd=beta, env=env)
    _run(["git", "config", "user.email", "e2e@example.test"], cwd=beta, env=env)
    _run(["git", "add", "."], cwd=beta, env=env)
    _run(["git", "commit", "-m", "chore: initial beta fixture"], cwd=beta, env=env)

    beta_init = _run([*anvil_cmd, "init"], cwd=beta, env=env).stdout
    beta_prd = _resolve_prd_path(beta_init)
    beta_prd.write_text(
        """# Project: Beta HTTP Worker

## Summary
Background queue service fixture.

## Goals
- Provide reliable health checks.

## Requirements
- R001: Expose `/healthz` endpoint.

## Features
### F001: Health Endpoint
**Requirements:** R001

## Tasks
### T001: Implement health check handler
**Feature:** F001
**Priority:** high
**Likely files:** README.md

Return HTTP 200 on `/healthz`.

**Acceptance criteria:**
- Returns 200 OK

**Verification:**
- `true`
""",
        encoding="utf-8",
    )
    _run([*anvil_cmd, "prd", "parse"], cwd=beta, env=env)
    _run([*anvil_cmd, "prd", "review"], cwd=beta, env=env)
    _run([*anvil_cmd, "prd", "review", "--approve"], cwd=beta, env=env)
    _run([*anvil_cmd, "plan"], cwd=beta, env=env)
    _run([*anvil_cmd, "score"], cwd=beta, env=env)
    _run([*anvil_cmd, "review", "tasks"], cwd=beta, env=env)

    config_path = fake_home / ".anvil" / "web" / "config.json"
    from anvil.web import enroll_repository, load_config, make_server, save_config

    os.environ["HOME"] = str(fake_home)
    for k in ("ANVIL_ROOT", "ANVIL_PRD", "ANVIL_STATE_LAYOUT", "PYTHONPATH"):
        os.environ.pop(k, None)
    for k in [key for key in os.environ if key.startswith("GIT_")]:
        os.environ.pop(k, None)

    reader_argv = [python_exe, "-I", "-m", "anvil.cli", "project", "snapshot", "--json"]
    repo_alpha = enroll_repository(
        config_path,
        alpha,
        label="Alpha App",
        reader_argv=reader_argv,
        reader_label="E2E Anvil CLI",
    )
    repo_beta = enroll_repository(
        config_path,
        beta,
        label="Beta Service",
        reader_argv=reader_argv,
        reader_label="E2E Anvil CLI",
    )
    cfg = load_config(config_path)
    server = make_server(
        config_path,
        port=port,
        allow_writes=True,
        actor="e2e-operator",
        sse_poll_interval=0.1,
    )
    actual_port = server.server_port
    cfg = cfg.model_copy(update={"port": actual_port})
    save_config(config_path, cfg)

    return server, [repo_alpha.model_dump(), repo_beta.model_dump()]


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Start ephemeral schema-28 Anvil Web v2 E2E server"
    )
    parser.add_argument("--port", type=int, default=18781, help="Loopback port (0 for ephemeral)")
    args = parser.parse_args()

    tmp_root = Path(tempfile.mkdtemp(prefix="anvil-e2e-")).resolve()
    python_exe = os.path.abspath(sys.executable)
    server = None
    shutdown_called = threading.Event()

    def _stop(_signum: int, _frame: object) -> None:
        shutdown_called.set()
        if server is not None:
            threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)

    try:
        server, repos = seed_workspace(tmp_root, python_exe, args.port)
        ready_info = {
            "base_url": f"http://127.0.0.1:{server.server_port}",
            "port": server.server_port,
            "repositories": [{"id": r["id"], "label": r["label"]} for r in repos],
        }
        print(f"ANVIL_E2E_READY {json.dumps(ready_info)}", flush=True)
        server.serve_forever(poll_interval=0.1)
    except KeyboardInterrupt:
        pass
    finally:
        if server is not None:
            server.server_close()
        shutil.rmtree(tmp_root, ignore_errors=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

---
name: anvil-review
description: Run adversarial, evidence-verified code reviews from Claude Code, Codex, Antigravity, Pi, or Hermes using either direct CLI execution (anvil-review run --harness claude|codex|agy|pi) or operator-trusted in-session host delegation (--harness host). Use when reviewing branches, uncommitted worktrees, PRs, or running multi-stage audits inside any coding-agent harness.
---

# Anvil Review

Run cleanroom, multi-stage adversarial code reviews that force every finding through independent blind review, a skeptical verification judge, and a deterministic zero-LLM git gate before publishing a Case File (`case.html`, `case.md`, `pr-comment.md`, `reports/`).

Choose **Mode A (Direct CLI)** when `anvil-review` can shell out to an installed CLI (`claude`, `codex`, `agy`, `pi`), or **Mode B (Host-Delegated In-Session)** inside trusted interactive sessions without nested CLI binaries (such as Hermes, cloud sessions, or pure subagent loops).

## Mode A — Direct CLI Review (Claude, Codex, Antigravity, Pi)

1. Discover installed CLIs and pick a harness + pinned model:
   ```bash
   anvil-review harnesses --json
   ```
2. Run a deterministic zero-LLM smoke check or real review (keep `--out` outside `--repo`):
   ```bash
   # Use --head WORKTREE for uncommitted local changes, or HEAD for branch commits
   anvil-review run \
     --repo . \
     --base origin/main \
     --head HEAD \
     --harness claude \
     --model claude-opus-5-5 \
     --effort medium \
     --out ../anvil-review-case \
     --json
   ```
   Swap `--harness` to `codex`, `agy`, or `pi` (and supply a matching pinned `--model`, or `--harness-model`, `--stage-model`, or `--escalation-stage-model`).
3. Useful flags:
   - `--tier auto|skip|light|standard|deep`: control specialist breadth.
   - `--evidence-provenance`: add isolated PR-description claim-vs-diff checking (never waives code defects).
   - `--escalation-stage-model <model>`: escalate Stage 3 `verifier_judge` on medium/high-risk diffs.
   - `--verification-plan`: synthesize a post-`Approve` live verification checklist.
   - `--sandbox-backend openshell`: required when reviewing untrusted code/PRs.
4. Profile stage timings/tokens or validate Case Files offline:
   ```bash
   anvil-review profile --case-dir ../anvil-review-case
   anvil-review validate --case-dir ../anvil-review-case --json
   ```

## Mode B — Host-Delegated In-Session Mode (`--harness host`)

### 1. Preconditions & Trust Boundary

- **Operator-trusted inputs only:** Never use `--harness host` on untrusted PRs or fork code (`--trust untrusted`, `--sandbox-backend openshell`, `serve`, `eval`, and `compare` reject `host` with exit `2`). Host runtimes can auto-load working-tree agent configuration from `HEAD`.
- **Outside-repo output paths:** Both `--out` and `--host-dir` (default `<out>/.host/`) MUST point outside `--repo`. In-repo paths fail closed with exit `2`.
- **Explicit model pin:** Always pin a model (`--model <model>`, `--harness-model`, or `--stage-model`).
- **Frozen working tree:** Never edit, stage, delete, or create files inside `--repo` (including untracked files or dirty `WORKTREE` changes) while awaiting resume. `tree_snapshot` hashes repo state across pause/resume and aborts modified runs (`status = "failed"`, exit `1`).

### 2. Pause / Resume Loop

Run the review command with JSON output:

```bash
anvil-review run \
  --repo <repo> \
  --base <base-ref> \
  --head <head-ref-or-WORKTREE> \
  --harness host \
  --model <model> \
  --out <outside-repo-out-dir> \
  --json
```

Branch on exit code:

- **`0` (Completed):** Case File rendered in `<out>` and `<host-dir>` removed. Verify offline with:
  ```bash
  anvil-review validate --case-dir <outside-repo-out-dir> --allow-host-delegated --json
  ```
- **`1` (Execution / Tree-Mutation Failure):** Review failed (for example, mid-review tree mutation). Inspect stderr/output before retrying.
- **`2` (Protocol / Guard Error):** Configuration, boundary, or `HostProtocolError` violation. Fix and restart cleanly.
- **`3` (`status == "awaiting_host"`):** Parse stdout JSON (including `stale_stages` and `pending_tasks`) and execute every pending stage before resuming.

### 3. Executing Pending Stages (`exit 3`)

Pending stages in the same group (such as parallel Stage 2 specialists) may run concurrently:

1. Read `tasks/<stage>.json` (`prompt_abs_path`, `prompt_lines`, `prompt_bytes`, `prompt_sha256`, `required_model`, `effort`, `answer_abs_path`, `answer_meta_abs_path`).
2. Spawn a **fresh, non-forked**, read-only `anvil-reviewer` subagent (`.claude/agents/anvil-reviewer.md` / `.codex/agents/anvil-reviewer.toml`) pinned to `required_model`:
   - Never fork or reuse a subagent across stages.
   - Pass ONLY `prompt_abs_path`, `prompt_lines`, and `prompt_bytes` — never PR titles, descriptions, commit rationale, or parent hypotheses.
   - Instruct it to read `prompt_abs_path` from line 1 to EOF using paginated reads so full diffs and trailing schemas are never truncated.
3. Write the subagent's **exact verbatim final output** to `answer_abs_path` (`answers/<stage>.md`). Never paraphrase or strip JSON/Markdown fences.
4. Write `answer_meta_abs_path` (`answers/<stage>.json`) containing exact `prompt_sha256`, `model` matching `required_model` (plus `"effort"` whenever `effort` is non-null).
5. Re-run the **exact same** `anvil-review run ...` command unchanged to advance until exit `0`.

## Prohibitions

- Never modify `--repo` between `exit 3` and `exit 0` in `--harness host` mode.
- Never place `--out` or `--host-dir` inside `--repo` when running `--harness host`.
- Never fork or reuse stage subagents, paraphrase verbatim answers, or pass `host` against untrusted PRs.

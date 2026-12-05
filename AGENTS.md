# AGENTS.md — Anvil State

Anvil State is a local-first, backend-neutral **project-state engine**: it turns PRDs
into reviewed, lockable, evidence-backed work packets that humans and AI agents
can coordinate on without conflicts. State lives in SQLite inside a `.anvil/`
dir (event-sourced; `events.jsonl` is the log). By default that dir is a
per-project workspace in your HOME (`~/.anvil/workspaces/<key>/.anvil/`), shared
across every git worktree of the repo; opt into the legacy in-repo `<cwd>/.anvil`
with `ANVIL_STATE_LAYOUT=local`. Either way, let the CLI resolve the path: run a
command and read the location it echoes; never assume an in-repo `.anvil/`. Two
complementary surfaces:

- **CLI** — `anvil <command>` (single mutator, no harness dependency; on PATH
  after `uv tool install anvil-state`).
- **MCP** — `anvil-mcp` (FastMCP stdio; 27 execution tools by default, all 39
  with `ANVIL_MCP_PLANNING=1`). Run `anvil mcp-config <your-client>` to print
  client-specific config.

Both resolve the project via `ANVIL_ROOT` env var, else the current directory.
Every read command supports `--json` for a `{"ok":…,"command":…,"data":…}`
envelope. **Prefer the MCP tool if your harness has MCP; otherwise use the CLI
command in the same row.** The two provider-read operations are intentionally
CLI-only execution surfaces; MCP clients discover their versioned contracts and
schemas through `describe_surface` (needs `ANVIL_MCP_PLANNING=1`) or
`anvil describe --json`, then execute the documented CLI command.

## Native resume and frozen handoff

1. Resolve the intended checkout and CLI-selected State before acting. Inspect
   `anvil status --json` and available `anvil project snapshot --json` history.
   Unavailable State in a worktree is not proof of absent history: check project
   identity, other worktrees and recovery records before initializing. Preserve
   named PRD selection, including `anvil prd parse --prd PRD_ID`.
2. Resume from `anvil packet TASK_ID --attempt --format json` (add `--bundle`
   for a bundle ID), then read the actual work packet. Match task, claim, actor,
   generation and custody before edits. Released/expired ownership needs current
   readiness and a fresh claim; never reuse its old proof attribution. One bundle
   coordinator owns child mutations; released/stale bundles require replan, and
   root reservations require owner reconciliation. Never infer force authority.
3. Inspect `verification.profile` and the environment before costly verification;
   Anvil State validates frozen literal commands/file bindings but does not run the
   repository runner. `anvil evidence-preflight TASK_ID --json` is advisory and
   grants no submission, renewal or approval authority. Retain failed captures;
   do not trim buffers or retarget old evidence to pass a new claim.
4. Existing user authorization permits routine claim/work/submit without repeated
   confirmation. Immutable approval requires explicit user authority for that
   disposition; tool availability and green checks do not grant it. Preserve
   protected acceptance, human-only and final user project-validation gates.
5. Freeze source and actual proof attribution after required checks pass. Hand
   off task/claim/generation/commit, exact commands/results, authoritative evidence
   references, remaining risks, and observed writer-stop/custody facts. Obtain
   three independent adversarial reviews with distinct angles for each whole
   task. Authors are not independent reviewers. The coordinator validates these
   bindings/verdicts and stopped custody rather than repeating the source review.
   Repair blockers and repeat affected checks/reviews; repeat broader checks only
   for changes, failures or unresolved risks. Unknown runner stop stays unknown.

## The standalone loop

init → author/parse PRD → review → plan + score → review tasks → claim →
work packet → submit evidence → apply review verdict.

```bash
anvil init                 # scaffold state; echoes the prd.md path to author
# author the prd.md at the path init printed (see docs/prd-template.md), then:
anvil prd parse            # echoes stable source identity (default/id/custom)
anvil prd review           # draft → reviewed
anvil prd review --approve # reviewed → approved
anvil plan && anvil score
anvil review tasks         # drafted → ready; only ready tasks can be claimed
anvil next                 # pick a ready task
anvil claim T001           # lease it, get a branch
anvil packet T001          # work packet; do the work
anvil submit T001 --commands "pytest -q" --files-changed src/x.py
anvil apply T001           # show the gate verdict; a reviewer adds --approve
```

## Capabilities (MCP tool ⇄ CLI command)

| Capability | MCP tool | CLI command |
|---|---|---|
| Init project | `init_project` | `anvil init` |
| Project status | `get_project_status` | `anvil status` |
| Project summary | `get_project_summary` | `anvil status --json` |
| Provider project snapshot | discover via `describe_surface` (CLI-only execution) | `anvil project snapshot --json` |
| Provider PRD content | discover via `describe_surface` (CLI-only execution) | `anvil prd show <id> --json` |
| Parse PRD | `parse_prd` | `anvil prd parse` |
| Assess PRD readiness | `assess_prd` | `anvil prd assess` |
| Review PRD | `review_prd` | `anvil prd review …` |
| Plan tasks | `plan_tasks` | `anvil plan` |
| Score tasks | `score_tasks` | `anvil score` |
| Review tasks | `review_tasks` | `anvil review tasks …` |
| Apply review decision | `apply_review_decision` | `anvil apply` |
| Find open decisions | `find_decisions` | `anvil prd find-decisions` |
| List tasks | `list_tasks` | `anvil list` (`--open`/`--summary` are CLI-only; for a per-PRD rollup over MCP use `get_project_summary`) |
| Show one task | `get_task` | `anvil show <id>` |
| Next ready task | `get_next_task` | `anvil next` |
| Claim task | `claim_task` | `anvil claim <id>` |
| Release claim | `release_task` | `anvil release <claim-id>` |
| Renew claim lease | `renew_claim` | `anvil renew <claim-id>` |
| Work packet | `generate_work_packet` | `anvil packet <id>` |
| Attempt history (read-only) | `get_attempt_view` | `anvil packet <id> --attempt --format json` |
| Evidence preflight (advisory, read-only) | `read_evidence_preflight` | `anvil evidence-preflight <id> --json` |
| Submit progress | `submit_progress` | `anvil progress <id> <phase>` |
| Submit evidence | `submit_completion_evidence` | `anvil submit <id> --commands … --files-changed …` |
| Update task status | `update_task_status` | (via claim/submit/apply flow) |
| File-conflict check | `check_conflicts` | `anvil conflicts` |
| Dependency graph | `get_dependency_graph` | `anvil graph` |
| Edit dependencies | `edit_dependencies` | `anvil deps --add/--remove` |
| Describe surface | `describe_surface` | `anvil describe` |
| Create bundle | `create_bundle` | `anvil bundle create` |
| List bundles | `list_bundles` | `anvil bundle list` |
| Show bundle | `get_bundle` | `anvil bundle show <id>` |
| Bundle rollup/status | `get_project_status` | `anvil bundle status [id]` |
| Claim bundle | `claim_bundle` | `anvil bundle claim <id>` |
| Renew bundle lease | `renew_claim` with `target_kind="bundle"` | `anvil bundle renew <id>` |
| Release bundle lease | `release_task` with `target_kind="bundle"` | `anvil bundle release <id>` |
| Bundle work packet | `generate_bundle_packet` | `anvil bundle packet <id>` |
| Bundle progress/completion | `submit_bundle_progress` | `anvil bundle progress` / `anvil bundle complete` |
| Record bundle review | `record_bundle_review` | `anvil bundle review <id>` |
| Finalize bundle review | `finalize_bundle_review` | `anvil bundle finalize-review <id>` |
| Checkpoint bundle delivery | `checkpoint_bundle` | `anvil bundle checkpoint <id>` |
| Reconcile bundle delivery | `reconcile_bundle` | `anvil bundle reconcile <id>` |
| Supersede bundle | `supersede_bundle` | `anvil bundle supersede <id> --replacement <id>` |
| Withdraw pristine planned bundle | `withdraw_bundle` | `anvil bundle withdraw <id> --reason REASON` |

For execution bundles, one coordinator owns the bundle and all member-state mutations.
Delegates return bounded work to that coordinator; they do not independently claim bundle
members. A released or stale bundle enters `replan_required`, not a resumable paused state.
See `docs/how-to/coordinating-a-bundle.md` for the complete recovery and review flow.

(Exact tool names mirror `bin/src/anvil/mcp_server.py`; CLI commands mirror
`bin/src/anvil/cli/__init__.py`. Run `anvil describe --json` for the live list.)

### Execution vs planning surface (MCP)

To keep the per-turn context lean, the MCP server exposes only the **27
execution tools** by default — the turn-to-turn loop (next/claim/packet/submit/
status/conflicts/deps plus coordinator-bundle operations). The **12 one-shot planning tools** (`init_project`,
`parse_prd`, `assess_prd`, `review_prd`, `plan_tasks`, `score_tasks`, `review_tasks`,
`apply_review_decision`, `edit_dependencies`, `find_decisions`,
`describe_surface`, `create_bundle`) are **hidden by default** and re-appear when the server is
started with **`ANVIL_MCP_PLANNING=1`** (or `true`/`yes`/`on`). Nothing is
removed — every capability stays reachable via the CLI command in the same row,
and the full 39-tool surface returns the moment the env flag is set. Use it for
the planning phase; the steady-state execution loop needs none of the 12.

## Notes
- Review disposition policy: before presenting any Anvil State task in
  `needs_review` for acceptance, run at least three independent adversarial
  reviews with distinct angles. Treat any unresolved blocking finding as a
  failed gate; fix it and repeat the affected reviews. Record the reviewers,
  angles, verdicts, and supporting commands in the task or PR evidence. This
  review gate is automatic for every task, but it does not replace explicit human
  authority required before the immutable `anvil apply --approve` event or the
  final user project-validation gate.
- Claude Code and Codex can run Anvil State's non-blocking
  SessionStart/PreToolUse/PostToolUse **hooks** from `hooks/hooks.json`; the
  manifest uses a shell-free `uv run --quiet ... anvil.cli hook dispatch ...`
  path so Windows hosts do not depend on bare `bash`. Every capability is still
  reachable via the CLI/MCP rows above without hooks, and blocking finish gates
  remain opt-in.
- `uv` is the only prerequisite; the wrappers self-sync on first run.
- Distribution: `anvil install <harness> --write` wires the harness (dry-run by
  default). Codex also gets this `AGENTS.md` spliced into a removable block;
  MCP-only harnesses get the MCP server only, so point the agent at this file
  yourself.

# anvil architecture

> Condensed reference for the current **v0.6.35** standalone state.
> For what is planned but not yet shipped, see
> [`roadmap.md`](roadmap.md).
>
> This document is intentionally short — readable in ten minutes — and
> describes only what exists on disk today. Every entity, command, tool, and
> hook listed here has a file pointer. The lists are a summary:
> [`cli-reference.md`](cli-reference.md) and [`mcp.md`](mcp.md) are the
> complete inventories.

---

## Mental model

anvil is to agentic software work what Terraform is to infrastructure:
a canonical state file holds the project record, derived views (work packets, markdown
plans, dependency graphs) are projected from it, and the plan-then-apply
rhythm gates execution behind review. The PRD is the configuration; the
SQLite database is the state; `anvil submit` records evidence and
`anvil apply` is the reviewed commit point to `done`. Drift (stale claims,
orphan branches, sync conflicts) is detected and reconciled, not papered
over.

A single project holds **several release-scoped PRDs** in one `state.db` and one
`events.jsonl`. Each PRD is a separately-gated, revisable plan that carries a
target version/tag (a release or milestone); its requirements, features, and
tasks are partitioned by an owning `prd_id`. The single-PRD project is just the
degenerate case — one `default` PRD owning every row. Because each PRD gates
independently, the effective claim gate keys on the **task's owning PRD**: a
task is claimable only after its PRD is approved for its exact current
source/material lineage, even while a sibling PRD is still `draft`. Conflict
detection, by contrast, spans **all** PRDs — two tasks in
different PRDs that touch the same file land in one conflict group, so the
single-winner guarantee holds across the whole project, not per-PRD.

### Behaviour-first PRD readiness

The PRD is an executable contract across five layers: **PRD intent → user
behaviour → technical design → task proof → outcome evidence**. Its optional
`## Assumptions` section stores typed records (`A###` ID, statement, rationale,
and optional requirement references) in the canonical PRD projection. Parse and
revision events carry those records, SQLite persists them as JSON, and missing
fields default safely for old event logs.

`anvil prd assess` and the planning-tagged `assess_prd` MCP tool run a pure,
deterministic, read-only assessment over the parsed PRD. Findings include a
source location, explanation, and challenge question. They are advisory:
neither surface changes parsing, status gates, claims, approval, or evidence.
The parser’s optional EARS/Gherkin recognition informs the assessment; it does
not introduce a required grammar.

The planner receives all active assumptions. Packet generation then filters
them to global assumptions plus those whose requirement references intersect
the task’s feature, keeping autonomous defaults visible to implementation and
review without leaking unrelated product context.

---

## Component layers

```mermaid
graph TD
    User["Human developer"]
    Agent["AI coding agent<br/>(Claude Code, Codex, Cursor, ...)"]

    subgraph Entry["Entry surfaces"]
        CLI["CLI<br/>anvil &lt;cmd&gt;"]
        MCP["MCP server<br/>FastMCP stdio<br/>39 tools (27 on default surface)"]
        Hooks["Hooks<br/>SessionStart / PreToolUse / PostToolUse"]
    end

    subgraph Plugin["Plugin layer (operating discipline)"]
        Skills["Skills<br/>start-prd, prd, plan, claim,<br/>execute, finish, state-ops,<br/>resolve-decisions"]
        Agents["Plugin agents<br/>planner, critic, sentinel,<br/>state-keeper, docs-scribe"]
    end

    subgraph Engine["State engine"]
        Claims["Claims manager<br/>lease + heartbeat + stale reap"]
        Transitions["Transitions<br/>pure state machine"]
        Planning["Planning engine<br/>template parser + LLM helpers"]
        Context["Context engine<br/>work-packet renderer"]
        Review["Review engine<br/>gates: PRD, readiness, evidence"]
        GitOps["Git ops<br/>agent/&lt;task&gt;-&lt;slug&gt; branches"]
    end

    subgraph Storage["Storage layer"]
        Backend["Backend Protocol"]
        SQLite[("SQLite<br/>state.db<br/>WAL + BEGIN IMMEDIATE")]
        Events[("Events<br/>events.jsonl<br/>append-only")]
    end

    subgraph Sync["Sync engine"]
        SyncProto["SyncProvider Protocol<br/>+ registry"]
        GitHub["GitHubIssuesProvider<br/>gh CLI + httpx"]
    end

    User --> CLI
    User --> Skills
    Agent --> MCP
    Agent --> Skills
    Agent --> Hooks

    CLI --> Engine
    MCP --> Engine
    Hooks --> CLI
    Skills --> CLI
    Skills --> Agents
    Agents --> CLI

    Claims --> Backend
    Transitions --> Backend
    Planning --> Backend
    Context --> Backend
    Review --> Backend
    GitOps --> Backend

    Backend --> SQLite
    Backend --> Events

    CLI --> SyncProto
    SyncProto --> GitHub
    GitHub --> Backend
```

Source: [`assets/diagrams/component.mmd`](https://github.com/fakoli/anvil/blob/main/assets/diagrams/component.mmd).

<div align="center">
<img src="https://raw.githubusercontent.com/fakoli/anvil/main/assets/how-it-works.png" alt="Isometric diagram: agents claim tasks from the anvil surface, execute, and submit evidence — claim → execute → evidence → done" width="800" />
</div>

### Per-layer responsibilities

| Layer | What it owns | Key files |
|---|---|---|
| Plugin manifest | Discoverability, version, keywords | [`.claude-plugin/plugin.json`](https://github.com/fakoli/anvil/blob/main/.claude-plugin/plugin.json) |
| CLI | State operations — CRUD, scoring, packet generation, sync — plus the opt-in `anvil run` / `continue` execution runner and the local `anvil web` / `anvil-web` interface. Skill-level choreography stays in the plugin layer. | [`bin/src/anvil/cli/__init__.py`](https://github.com/fakoli/anvil/blob/main/bin/src/anvil/cli/__init__.py) |
| API v2 & SSE frontier | OpenAPI 3.1.0 HTTP and SSE surface serving snapshots, `inbox`, `host` diagnostics, global `settings`, `harnesses`, `claim_telemetry`, `conflicts` / `merge-check`, `score` jobs, `bundles`, and single-use preview/confirm writes | [`bin/src/anvil/api/`](https://github.com/fakoli/anvil/tree/main/bin/src/anvil/api), [`contracts/api-v2.openapi.json`](https://github.com/fakoli/anvil/blob/main/contracts/api-v2.openapi.json) |
| Web & Desktop workbenches | React/TypeScript browser UI (`apps/web`) and native Rust/GPUI desktop app (`apps/desktop`) sharing canonical design tokens and API v2 schemas | [`apps/web/`](https://github.com/fakoli/anvil/tree/main/apps/web), [`apps/desktop/`](https://github.com/fakoli/anvil/tree/main/apps/desktop), [`contracts/design-tokens.json`](https://github.com/fakoli/anvil/blob/main/contracts/design-tokens.json) |
| MCP server | Runtime-neutral capability surface — 39 registered stdio tools; the default execution surface serves 27 on the wire, and the 12 planning-tagged tools (including `assess_prd`) require `ANVIL_MCP_PLANNING=1` | [`bin/src/anvil/mcp_server.py`](https://github.com/fakoli/anvil/blob/main/bin/src/anvil/mcp_server.py) |
| Hooks | Non-blocking enforcement the model would otherwise forget | [`hooks/hooks.json`](https://github.com/fakoli/anvil/blob/main/hooks/hooks.json), [`bin/src/anvil/cli/hooks.py`](https://github.com/fakoli/anvil/blob/main/bin/src/anvil/cli/hooks.py) |
| Skills | Workflow choreography — one-question-at-a-time, propose approaches, gate transitions | [`skills/*/SKILL.md`](https://github.com/fakoli/anvil/tree/main/skills) |
| Plugin agents | Specialist roles owned by this plugin | [`agents/*.md`](https://github.com/fakoli/anvil/tree/main/agents) |
| Backend protocol | The seam between state-engine logic and storage; SqliteBackend is the only impl that ships | [`bin/src/anvil/state/backend.py`](https://github.com/fakoli/anvil/blob/main/bin/src/anvil/state/backend.py), [`bin/src/anvil/state/sqlite.py`](https://github.com/fakoli/anvil/blob/main/bin/src/anvil/state/sqlite.py) |
| Transitions | Pure state machine — no I/O, no DB, no side-effects beyond `model_copy()` | [`bin/src/anvil/state/transitions.py`](https://github.com/fakoli/anvil/blob/main/bin/src/anvil/state/transitions.py) |
| Claims manager | Atomic lease + heartbeat; stale detection at coordination entry points | [`bin/src/anvil/claims/manager.py`](https://github.com/fakoli/anvil/blob/main/bin/src/anvil/claims/manager.py), [`bin/src/anvil/claims/stale.py`](https://github.com/fakoli/anvil/blob/main/bin/src/anvil/claims/stale.py) |
| Planning engine | Template-first PRD parser; deterministic behavioural-readiness assessor; optional LLM task generation; deterministic six-dim scorer | [`bin/src/anvil/planning/`](https://github.com/fakoli/anvil/tree/main/bin/src/anvil/planning) |
| Context engine | Renders work packets (markdown + JSON) from canonical state, including relevant typed PRD assumptions | [`bin/src/anvil/context/packets.py`](https://github.com/fakoli/anvil/blob/main/bin/src/anvil/context/packets.py) |
| Review engine | Pure evidence-completeness gates plus evidence-contract evaluation (which reads artifacts and verification profiles); the readiness gate lives in `state/transitions.py` | [`bin/src/anvil/review/gates.py`](https://github.com/fakoli/anvil/blob/main/bin/src/anvil/review/gates.py) |
| Git ops | Auto-create `agent/<task>-<slug>` branch on `claim`; optional worktree | [`bin/src/anvil/git_ops/`](https://github.com/fakoli/anvil/tree/main/bin/src/anvil/git_ops) |
| Sync engine | Bidirectional GitHub Issues projection via the `SyncProvider` Protocol | [`bin/src/anvil/sync/`](https://github.com/fakoli/anvil/tree/main/bin/src/anvil/sync) |

The two iron rules of the layering:

1. **The state engine is the only mutation authority.** CLI and MCP are public
   state surfaces that resolve the same project state and call the same engine
   contracts; neither hand-writes storage. Active hooks delegate through the
   shell-free CLI dispatcher. The two provider reads are intentionally
   CLI-only execution transports, with their versioned contracts discoverable
   through `describe_surface`.
2. **Transitions are pure.** Every status change is a function from
   `(entity, context) -> new entity`. Persisting the result is the backend's
   job, not the transition's. This is what makes the JSONL replay possible.

---

## Data model

The full type system lives in
[`bin/src/anvil/state/models.py`](https://github.com/fakoli/anvil/blob/main/bin/src/anvil/state/models.py)
— Pydantic v2 models and enums validated at every transition
(`extra="forbid"`, `validate_assignment=True`); all timestamps are
UTC-required. The tables below intentionally summarize the core set. The
generated CLI/MCP schemas and the source model file are authoritative for the
complete public shape.

### Core enums

| Enum | Values | Purpose |
|---|---|---|
| `PRDStatus` | draft, reviewed, approved, rejected | Gates task claimability |
| `FeatureStatus` | proposed, ready, in_progress, done | Coarse-grain status on a Feature |
| `TaskStatus` | proposed, drafted, reviewed, ready, claimed, in_progress, blocked, needs_review, accepted, done, rejected, closed | The 12-status task lifecycle (see [Task lifecycle](#task-lifecycle)) |
| `TaskPriority` | low, medium, high, critical | Sort key for `anvil next` |
| `ClaimType` | task, feature, file_scope, exploratory | Distinguishes whole-task vs partial leases |
| `ClaimStatus` | active, released, stale, force_released | Lease lifecycle |
| `ReviewTargetKind` | prd, task, feature | What a `Review` row points at |
| `ReviewDecision` | approve, reject, needs_changes | Reviewer verdict |
| `ExternalSystem` | github_issues | Canonical first-party provider ids (extensible via registry) |
| `SyncState` | in_sync, local_ahead, remote_ahead, conflict, external_deleted, remote_unknown | Per-mapping conflict / health label |
| `ConflictResolutionStrategy` | local_wins, remote_wins, prompt, manual_merge | How to resolve a divergence |

### Selected embedded value objects

| Model | Purpose |
|---|---|
| `Score` | Six-dimension scoring on a Task: complexity, parallelizability, context_load, blast_radius, review_risk, agent_suitability (each 1-5 or null) |
| `Verification` | Embedded on Task: `commands`, `manual_steps`, typed `required_proofs`, legacy free-text `required_evidence`, `artifact_assertions` — the contract the evidence gate checks against |

### Core top-level entities

| Entity | Purpose |
|---|---|
| `Project` | Root entity that owns all other entities in the database — including **several PRDs** |
| `PRD` | A release/milestone-scoped, separately-gated, revisable plan carrying a target version/tag; gates claimability of the tasks it owns. A project holds one or more PRDs (a `default` PRD plus any named release PRDs), all in the same `state.db`/`events.jsonl` |
| `Requirement` | A single atomic requirement derived from a section of a PRD; partitioned by its owning `prd_id` |
| `Feature` | A logical grouping of tasks that delivers a user-observable capability; partitioned by `prd_id` |
| `Task` | The primary unit of work — claimable, scoreable, evidence-backed; carries the owning `prd_id` that its claim gate keys on |
| `Claim` | An exclusive lease that an agent holds on a Task while working on it |
| `Evidence` | Completion evidence submitted by an agent after finishing a Task |
| `Decision` | An architectural or design decision recorded for audit and context |
| `Review` | A human or agent review verdict on a PRD, Task, or Feature |
| `Event` | An immutable append-only log entry; monotonic id `E000001`, `E000002`, ... (default `events_storage: local`; `git` mode uses hash-chained `E-<hash>` ids) |
| `SyncMapping` | Tracks a Task's relationship to an issue in an external system |
| `ConflictGroup` | A named set of tasks whose `likely_files` partially overlap (a strict subset becomes a dependency edge instead) |

Type aliases (`TaskID`, `FeatureID`, `RequirementID`, `ClaimID`, `EvidenceID`,
`DecisionID`, `ReviewID`, `EventID`) are plain `str` newtypes — no runtime
overhead but grep-able at every call site.

Most entities use the shared mutable model config:

```python
_MODEL_CONFIG = ConfigDict(
    frozen=False,             # mutable for state transitions
    validate_assignment=True, # but assignment-validated end-to-end
    extra="forbid",           # unknown fields are an error
)
```

`PRD` is the exception: exact-source provenance makes it a frozen value object.
PRD lifecycle transitions construct a fully revalidated copy rather than using
assignment or Pydantic's non-validating `model_copy(update=...)` path.

---

## Task lifecycle

```mermaid
stateDiagram-v2
    [*] --> proposed: plan / expand

    proposed --> drafted: task_proposed_to_drafted
    drafted --> reviewed: task_drafted_to_reviewed<br/>gate: acceptance_criteria<br/>+ verification.commands
    reviewed --> ready: task_reviewed_to_ready
    ready --> claimed: task_ready_to_claimed<br/>gate: exact current PRD approval

    claimed --> in_progress: progress.noted
    in_progress --> blocked: task_in_progress_to_blocked<br/>(reason required)
    blocked --> in_progress: task_blocked_to_in_progress

    in_progress --> needs_review: task_in_progress_to_needs_review<br/>(evidence submitted)
    claimed --> needs_review: evidence.submitted<br/>(submit without start)

    needs_review --> accepted: task_needs_review_to_accepted<br/>gate: required proofs / evidence present
    needs_review --> rejected: task_needs_review_to_rejected<br/>(reason required)

    accepted --> done: task_accepted_to_done
    rejected --> drafted: task_rejected_to_drafted

    done --> [*]

    note right of claimed
        Claim row holds lease +
        heartbeat. Stale leases
        are reaped by queue,
        claim, renewal, progress,
        submission, and summary paths.
    end note

    note right of needs_review
        Human or critic agent
        verdict. Rejection loops
        back through drafted.
    end note

    note right of done
        A reviewer can reopen accepted
        work with apply --invalidate-accepted
        (back to drafted).
    end note
```

Source: [`assets/diagrams/lifecycle.mmd`](https://github.com/fakoli/anvil/blob/main/assets/diagrams/lifecycle.mmd).

> Note: the evidence gate on `needs_review → accepted` is computed and
> reported at apply time but **enforced** only when `strict_evidence`
> resolves true; the default path approves regardless. Exception: tasks that
> declare evidence contracts (task claims or artifact assertions) are always
> enforced (`claim_unproven`), independent of `strict_evidence`.

All 12 statuses are defined in `TaskStatus`. `closed` marks a task closed
without completion (`anvil task-action TASK close --actor ACTOR --resolution
RESOLUTION --reason REASON`, adding `--duplicate-of TARGET` when
`--resolution` is `duplicate`; resolutions are `duplicate`, `cancelled`,
`wont_do`, `obsolete`, or `cannot_reproduce`); the allowed transitions for the
rest are the public functions in
[`bin/src/anvil/state/transitions.py`](https://github.com/fakoli/anvil/blob/main/bin/src/anvil/state/transitions.py).
The module is pure (no I/O); each function returns a new `Task` via
`model_copy(update=...)`.

### Gates on the lifecycle

Three named gates appear in the transition module; each raises
`TransitionError(gate_name=...)` with a structured error envelope:

| Gate | Where it fires | What it checks |
|---|---|---|
| `readiness_gate` | drafted → reviewed | `task.acceptance_criteria` and `task.verification.commands` must both be non-empty |
| `prd_status_gate` plus canonical claim binding | ready → claimed | The task's **owning** PRD (resolved via `task.prd_id`) must be `approved`, and that approval must bind the exact persisted revision, source digest, canonical material digest, and content event. A material reparse demotes the PRD to `draft`; active claims are not revoked. |
| `evidence_gate` | needs_review → accepted | Every typed `required_proofs` item needs a matching recorded proof (a command proof with a passing exit code); legacy free-text `required_evidence` items are matched by intent-specific rules. Computed and reported at apply time, but enforced only when `strict_evidence` resolves true — the default path approves regardless, except for tasks that declare evidence contracts (see the note above) |

### Who drives each transition

| Transition | Typical driver | CLI verb |
|---|---|---|
| proposed → drafted → reviewed → ready | Planner agent or human via `plan` / `review` | `anvil plan`, `anvil review tasks` |
| ready → claimed | Coding agent (or human) | `anvil claim T012` |
| claimed → in_progress (optional) | Agent or human | `anvil task-action T012 start --actor A` |
| in_progress ↔ blocked | Agent or human | `anvil task-action T012 block --reason … --actor A` / `resume` |
| claimed or in_progress → needs_review | Coding agent submitting evidence | `anvil submit T012 ...` |
| needs_review → accepted or rejected | Human reviewer or critic agent | `anvil apply T012 --approve` / `--reject` |
| accepted → done | Auto on `apply --approve` | (implicit) |
| rejected → drafted | Automatic, same transaction as `apply --reject` | (implicit) |

Only `drafted ↔ ready` and the `blocked` toggle are exposed via the
`update_task_status` MCP tool; on the CLI, `anvil task-action` (`ready`,
`backlog`, `start`, `block`, `resume`, `close`) applies the direct moves. All
other transitions require a more specific CLI verb (claim, submit, apply) so that
the necessary side-effects (lease creation, evidence write, claim release)
happen atomically.

---

## Event log and JSONL replay

Every accepted state mutation records one `Event` in a locked, log-first
critical section:

1. Assign the monotonic id (`E000001`, `E000002`, ...) from log authority,
   append the materialized event to `events.jsonl`, and `fsync` first when
   strict durability is configured. (This is the default
   `events_storage: local`; `git` mode uses hash-chained `E-<hash>` ids so a
   committed log merges across branches — see `anvil migrate-events --to git`.)
2. Run `BEGIN IMMEDIATE`, mutate the SQLite projection, insert the same event
   into the `events` table, and commit.

If SQLite fails after the append, it rolls back while the append-only log line
remains. The failure is audited and forward catch-up on the next initialization
applies the logged event to SQLite. The log is never truncated to disguise a
post-append projection failure.

The replay guarantee is the central audit property of the engine: **replaying
`events.jsonl` from an empty database must reconstruct canonical SQLite state
exactly**. This is what makes the engine safe to back up by copying the
resolved state directory and what makes a corrupted database recoverable.

A native `anvil replay --from-events <jsonl> --into <db>` subcommand
**ships today**
([`bin/src/anvil/cli/replay.py`](https://github.com/fakoli/anvil/blob/main/bin/src/anvil/cli/replay.py) — it
refuses to target the live database) and rebuilds state from the event
log; a CI equivalence test
([`tests/test_replay_equivalence.py`](https://github.com/fakoli/anvil/blob/main/tests/test_replay_equivalence.py))
verifies the guarantee. `anvil backup` / `anvil restore` also ship —
S3 push/pull of `events.jsonl` plus a replay-based restore. Only the
`anvil snapshot` subcommand (a local sqlite `.backup` wrapper, on the
[roadmap](roadmap.md)) remains open. Copying the resolved state directory wholesale stays as the fully-local
fallback; the replay guarantee makes that safe and minimal:

```bash
# Back up before destructive work.
ANVIL_STATE_DIR="$(anvil status --path-only)"
cp -R "$ANVIL_STATE_DIR" "/backup/location/anvil-$(date +%Y-%m-%d)"
```

`events.jsonl` is the durable audit log even without replay tooling. In the
opt-in in-repo layout it may be committed alongside the repository; with the
default HOME workspace, back it up with the rest of the resolved state
directory or use `anvil backup`.

Event ids are assigned inside the lock, not before it, to eliminate a
read-before-lock race. Callers pass an id-less `EventDraft` to
`Backend.append()`, which assigns the id inside the lock.

---

## Storage layout

`anvil init` scaffolds this layout in the resolved state directory (not inside
the plugin). By default that is a per-project HOME workspace shared by every
Git worktree; `ANVIL_STATE_LAYOUT=local` opts into the legacy in-repo layout,
and `ANVIL_ROOT` supplies an explicit root:

```text
<resolved-state-dir>/
├── config.yaml         # project-level config (sync providers, lease defaults, ...)
├── state.db            # SQLite — the canonical state for ALL PRDs (WAL mode)
├── events.jsonl        # append-only audit / event log for ALL PRDs (replay source)
├── prd.md              # the default PRD source (edited by hand; `prd parse`)
├── prds/               # named release-scoped PRD sources
│   ├── v0.2.md         #   portable source filename — one per named PRD
│   └── v0.3.md
├── packets/            # generated work packets (per-task markdown / json)
├── proofs/             # signed AcceptanceProofs (created on demand)
├── .evidence-buffer/   # hook-captured verification records (created on demand)
├── audit.jsonl         # machine-local write audit trail (created on demand)
├── scan.db             # `anvil scan` codebase model (created on demand)
└── workflows/          # declarative workflow YAML (optional, edited by hand)
```

A bare `anvil init` creates only `config.yaml`, `state.db`, `events.jsonl`,
and `packets/`; the rest appears when first used.

One state.db and one events.jsonl hold **every** PRD's rows, partitioned by
`prd_id`; there is no per-PRD database. The default PRD keeps its source at
`<resolved-state-dir>/prd.md`; each named release PRD has a portable markdown
source under `<resolved-state-dir>/prds/` (resolved by `prd_source_path()` —
[`cli/_helpers.py`](https://github.com/fakoli/anvil/blob/main/bin/src/anvil/cli/_helpers.py)). Re-parsing one PRD
replaces only that PRD's rows and leaves the others untouched.

A `snapshots/` subdirectory was originally planned (and is shown in the v0
spec) but the `anvil snapshot` subcommand has not yet shipped — see
the [roadmap](roadmap.md).
Backups today are done with `anvil backup` / `anvil restore` (S3 push/pull
of `events.jsonl` plus a replay-based restore) or by copying the resolved state
directory wholesale (`cp -R`); the replay guarantee makes that safe. Run
`anvil status --path-only` before filesystem operations; see
[Where anvil stores its state](how-to/state-location.md) for the complete
resolution order shared by CLI, hooks, and MCP.

---

## Concurrency model

Multiple humans and multiple agents must coordinate on the same canonical
state without overlapping each other's work. anvil achieves this with four
mechanisms layered together:

1. **SQLite WAL + `BEGIN IMMEDIATE`.** Every mutating operation runs inside
   an immediate-mode transaction, so concurrent writers serialize at the
   SQLite layer. Reads use WAL snapshots and do not block writers.
2. **Claim leases with heartbeats.** A `Claim` row carries
   `lease_expires_at` and `last_heartbeat_at`. The CLI's `renew` command
   (and the MCP `renew_claim` tool) extends the lease. Default lease is 240
   minutes (configurable via the resolved `config.yaml`); the in-code
   default lives at [`claims/manager.py`](https://github.com/fakoli/anvil/blob/main/bin/src/anvil/claims/manager.py).
   A renewal requires new hook-observed file progress or a pending verified
   claim-bound attestation. Accepted attestations are generation-bound and
   consumed once; audit-only free-text progress does not extend a lease.
3. **Stale-claim reaping.** CLI `next`, claim/release/renew, packet,
   submit/apply, `bundle create`, and bundle-lease paths call
   [`detect_and_release_stale()`](https://github.com/fakoli/anvil/blob/main/bin/src/anvil/claims/stale.py)
   before coordinated work. MCP additionally reaps on its documented progress,
   status-summary, and task-status entry points (the exact list is below).
   CLI `progress` remains an audit-only note that can be recorded without an
   active claim, so it does not reap. Expired leases are marked
   `status=stale` (`release_reason="lease_expired"`) and the task returns to
   `ready`; read-only listers skip reaping for latency.
4. **Conflict groups.** A `ConflictGroup` row names a set of tasks whose
   `likely_files` partially overlap. `anvil next` and the
   `get_next_task` MCP tool refuse to surface a task whose conflict group
   already has an active claim — preventing two agents from being routed
   to overlapping work even when neither task is itself claimed.

The shell-free PreToolUse `hook dispatch check-claim` path adds a final layer
of safety at the Claude Code editor surface: before an Edit / Write /
NotebookEdit fires, the dispatcher checks active claim scopes and surfaces a
warning (non-blocking, per the hook contract) only when the target file overlaps
another actor's `expected_files`. It stays silent when no claim holds the file.

---

## CLI / MCP / hooks surface

### CLI commands

Full reference is available at
[`docs/cli-reference.md`](cli-reference.md). The command surface assembled
in [`bin/src/anvil/cli/__init__.py`](https://github.com/fakoli/anvil/blob/main/bin/src/anvil/cli/__init__.py):

- Lifecycle setup and inspection: `init`, `status`, `describe`, `doctor`
- PRD authoring: `prd list`, `prd source-name`, `prd show`, `prd parse`,
  `prd assess`, `prd find-decisions`, `prd resolve-decision`, `prd review`
- Planning: `plan`, `score`, `assumptions`, `expand`, `deps`, `review tasks` (sub-app)
- Listing / inspecting: `list`, `show`, `scan`, `drift`, `graph`, `conflicts`
- Provider reads: `project snapshot`, `prd show` (bounded JSON-only contracts)
- Task claiming and delivery: `next`, `claim`, `release`, `renew`, `progress`,
  `packet`, `evidence-preflight`, `submit`, `apply`, `task-action`,
  `claim-guard`, `gate-check`
- Opt-in execution runner: `run`, `run-configure`, `run-status`,
  `run-capabilities`, `continue`
- Coordinator bundles: `bundle create`, `list`, `show`, `status`,
  `execution-plan`, `claim`, `renew`, `release`, `packet`, `progress`,
  `complete`, `review`, `finalize-review`, `checkpoint`, `reconcile`,
  `supersede`, `withdraw`
- Multi-repository root sets: `roots ...` (sub-app)
- Workflows and proofs: `run-workflow`, `merge-check`, `proof verify`
- Local web interface: `web` (loopback only; also the `anvil-web` script)
- Optional cloud advice: `jev ...` (sub-app — never proof or action authority)
- Notifications: `notify-digest`
- Harness config: `mcp-config`, `install`
- Backup / restore: `backup`, `restore`
- Migration / replay / repair: `migrate state`, `migrate-events`,
  `migrate-workspace`, `replay`, `repair ...` (sub-app)
- Hooks: `hook ...` (sub-app — the active manifest uses `hook dispatch`)
- Sync: `sync ...` (sub-app — `sync github`, `sync github --health`, ...)

### MCP tools (39)

Full reference is at [`docs/mcp.md`](mcp.md). Source:
[`bin/src/anvil/mcp_server.py`](https://github.com/fakoli/anvil/blob/main/bin/src/anvil/mcp_server.py).

All 39 tools are registered, but the default execution surface serves 27
on the wire; the 12 planning-tagged tools (`parse_prd`, `assess_prd`, `plan_tasks`,
`score_tasks`, ...) require `ANVIL_MCP_PLANNING=1` (`mcp_server.py`
tag-disables them at startup).

- **Default execution surface (27):** task/project reads, claim/evidence
  mutation, dependency/conflict reads, and the complete coordinator-bundle
  execution/review/reconciliation loop.
- **Planning surface (12):** `init_project`, `parse_prd`, `assess_prd`,
  `review_prd`, `plan_tasks`, `score_tasks`, `review_tasks`,
  `apply_review_decision`, `edit_dependencies`, `find_decisions`,
  `describe_surface`, and `create_bundle`.
- **Stale-sweep entry points:** `get_next_task`, `claim_task`, `claim_bundle`,
  `create_bundle`, `release_task`, `renew_claim`, `submit_progress`,
  `submit_completion_evidence`, `update_task_status`, and
  `get_project_summary`.

Sync tools (`sync_run`, `sync_health`, `sync_status`, `sync_reconcile`) are
not yet on the MCP surface — agents that want sync today shell out via Bash
to `anvil sync`. See
the [roadmap](roadmap.md).

### Hooks (5)

Wired in [`hooks/hooks.json`](https://github.com/fakoli/anvil/blob/main/hooks/hooks.json).
The manifest calls the shell-free `anvil hook dispatch <name>` path via `uv run
--quiet --project ...`, so Codex on Windows never depends on a bare `bash`.
The legacy shell scripts remain as compatibility/test wrappers. All five hooks are
**non-blocking**: they must `exit 0` regardless of internal failure and must complete
in well under their declared timeout.

| Hook | Trigger | Active path / legacy wrapper | Purpose |
|---|---|---|---|
| `detect-state` | SessionStart | `anvil hook dispatch detect-state` / [`detect-state.sh`](https://github.com/fakoli/anvil/blob/main/hooks/detect-state.sh) | Surface project state info into the session context |
| `check-claim` | PreToolUse on `Edit / Write / NotebookEdit` | `anvil hook dispatch check-claim` / [`check-claim.sh`](https://github.com/fakoli/anvil/blob/main/hooks/check-claim.sh) | Warn (non-blocking) when the file overlaps another actor's active claim scope |
| `record-file-change` | PostToolUse on `Edit / Write / NotebookEdit` | `anvil hook dispatch record-file-change` / [`record-file-change.sh`](https://github.com/fakoli/anvil/blob/main/hooks/record-file-change.sh) | Record the change against the active claim; this `file_changed` progress is what lets a lease renew |
| `capture-evidence` | PostToolUse on `Bash` | `anvil hook dispatch capture-evidence` / [`capture-evidence.sh`](https://github.com/fakoli/anvil/blob/main/hooks/capture-evidence.sh) | When the command matches a verification pattern, buffer it as evidence for the active claim |
| `heartbeat` | PostToolUse on `Edit / Write / NotebookEdit` and on `Bash` | `anvil hook dispatch heartbeat` / [`heartbeat.sh`](https://github.com/fakoli/anvil/blob/main/hooks/heartbeat.sh) | Renew the active claim's lease |

### Skills (8)

Workflow choreography lives in [`skills/*/SKILL.md`](https://github.com/fakoli/anvil/tree/main/skills) —
start-prd, prd, plan, claim, execute, finish, state-ops, resolve-decisions.

Skill frontmatter is always loaded into the model's context (it is the
plugin's command surface), so the combined skill footprint is kept under an
explicit token budget enforced in CI — see
[`context-budget.md`](context-budget.md) and
[`tests/test_token_budget.py`](https://github.com/fakoli/anvil/blob/main/tests/test_token_budget.py).

### Plugin agents (5)

Defined in [`agents/*.md`](https://github.com/fakoli/anvil/tree/main/agents):

- `planner` — drafts feature / task decomposition from a parsed PRD
- `critic` — reviews PRD or task drafts; produces an approve / reject / needs_changes verdict
- `sentinel` — read-only evidence validator: checks that submitted evidence proves the acceptance criteria
- `state-keeper` — operational hygiene: orphan claims, drift, schema migrations
- `docs-scribe` — keeps `docs/` synchronised with shipped behaviour

Each agent's frontmatter pins `tools:` (least privilege).

---

## Workbench Overseer & API v2

The standalone `anvil web` / `anvil-web` daemon exposes a versioned OpenAPI
3.1.0 surface (`contracts/api-v2.openapi.json`) and SSE frontier stream
(`/api/v2/events`) consumed by both the React web UI (`apps/web`) and the
native Rust/GPUI desktop workbench (`apps/desktop`). Both clients share
[`contracts/design-tokens.json`](https://github.com/fakoli/anvil/blob/main/contracts/design-tokens.json).

- **Per-host controller switching:** Secondary hosts run independently with
  no shared SQLite state. Both workbenches switch between saved host profiles
  one controller at a time, accepting only `http://127.0.0.1:<port>` loopback
  or explicit `https://` origins (for example `https://board.example.test:8452`)
  and refusing `localhost`. Desktop stores profiles in
  `~/.config/anvil/workbench-hosts.json` (mode `0600`); the web UI stores
  profiles in browser `localStorage` and holds optional bearer tokens in
  memory only.
- **Global settings & subscription harnesses:** `GET /api/v2/settings` and
  `POST /api/v2/settings/{preview,confirm}` manage `~/.config/anvil/config.yaml`
  with `expected_config_digest` optimistic concurrency and secret-literal
  rejection. `GET /api/v2/harnesses` probes `PATH` availability for
  subscription CLIs (`agent-sdk` via `claude`, `codex`, and `agy`) alongside
  explicit API providers gated by `llm_allow_api: true`.
- **Claim telemetry & lease counters:** `RepositorySnapshotResponseV2.claim_telemetry`,
  `TaskInspectionResponseV2.claim_telemetry`, and `ConflictsResponseV2.active_claims`
  report `claim_id`, `claimed_by`, `session_id`, `created_at`,
  `lease_expires_at`, `last_heartbeat_at`, `renewal_count` (including bundle
  claim renewals), `last_renewed_at`, and `latest_progress_phase`, paired with
  `POST .../claim/renew/{preview,confirm}` and `GET .../merge-check`.
- **Host diagnostics (`GET /api/v2/host`):** Exposes read-only machine
  identity, `anvil_version`, `schema_version`, `enrolled_repositories`,
  `write_policy`, and bounded, path- and secret-redacted `frontier`,
  `score_job`, and `controller` activity logs.

---

## Where to read the code

Map from architectural layer to source file. Every layer of this document
points at a file you can grep.

| Layer | File(s) |
|---|---|
| Entry: CLI assembly | [`bin/src/anvil/cli/__init__.py`](https://github.com/fakoli/anvil/blob/main/bin/src/anvil/cli/__init__.py) |
| Entry: MCP server (39 tools) | [`bin/src/anvil/mcp_server.py`](https://github.com/fakoli/anvil/blob/main/bin/src/anvil/mcp_server.py) |
| Entry: hooks manifest | [`hooks/hooks.json`](https://github.com/fakoli/anvil/blob/main/hooks/hooks.json) |
| Type system | [`bin/src/anvil/state/models.py`](https://github.com/fakoli/anvil/blob/main/bin/src/anvil/state/models.py) |
| Transitions (pure) | [`bin/src/anvil/state/transitions.py`](https://github.com/fakoli/anvil/blob/main/bin/src/anvil/state/transitions.py) |
| Backend Protocol | [`bin/src/anvil/state/backend.py`](https://github.com/fakoli/anvil/blob/main/bin/src/anvil/state/backend.py) |
| SQLite impl + schema | [`bin/src/anvil/state/sqlite.py`](https://github.com/fakoli/anvil/blob/main/bin/src/anvil/state/sqlite.py), [`schema.py`](https://github.com/fakoli/anvil/blob/main/bin/src/anvil/state/schema.py) |
| Event payloads | [`bin/src/anvil/state/payloads.py`](https://github.com/fakoli/anvil/blob/main/bin/src/anvil/state/payloads.py) |
| Canonical-state snapshot (replay-equivalence) | [`bin/src/anvil/state/snapshot.py`](https://github.com/fakoli/anvil/blob/main/bin/src/anvil/state/snapshot.py) |
| Hash-chained event ids (git-backed events) | [`bin/src/anvil/state/hashing.py`](https://github.com/fakoli/anvil/blob/main/bin/src/anvil/state/hashing.py) |
| Durable storage seam (push/pull `events.jsonl` to a remote store) | [`bin/src/anvil/state/durable.py`](https://github.com/fakoli/anvil/blob/main/bin/src/anvil/state/durable.py) |
| Per-PRD status rollup | [`bin/src/anvil/state/rollup.py`](https://github.com/fakoli/anvil/blob/main/bin/src/anvil/state/rollup.py) |
| Claims manager | [`bin/src/anvil/claims/manager.py`](https://github.com/fakoli/anvil/blob/main/bin/src/anvil/claims/manager.py) |
| Stale reaping | [`bin/src/anvil/claims/stale.py`](https://github.com/fakoli/anvil/blob/main/bin/src/anvil/claims/stale.py) |
| Accept-rate governor + review-debt metrics (pull seams only) | [`bin/src/anvil/claims/metrics.py`](https://github.com/fakoli/anvil/blob/main/bin/src/anvil/claims/metrics.py) |
| Direct task moves (`task-action`) | [`bin/src/anvil/task_actions.py`](https://github.com/fakoli/anvil/blob/main/bin/src/anvil/task_actions.py) |
| Coordinator bundles | [`bin/src/anvil/bundles/`](https://github.com/fakoli/anvil/tree/main/bin/src/anvil/bundles) |
| Opt-in execution runner (`run`, `continue`) | [`bin/src/anvil/execution.py`](https://github.com/fakoli/anvil/blob/main/bin/src/anvil/execution.py), [`execution_runner.py`](https://github.com/fakoli/anvil/blob/main/bin/src/anvil/execution_runner.py) |
| Local web interface (`anvil web`, `anvil-web`) | [`bin/src/anvil/web.py`](https://github.com/fakoli/anvil/blob/main/bin/src/anvil/web.py), [`web_actions.py`](https://github.com/fakoli/anvil/blob/main/bin/src/anvil/web_actions.py) |
| API v2 & SSE frontier | [`bin/src/anvil/api/`](https://github.com/fakoli/anvil/tree/main/bin/src/anvil/api) (`reads.py`, `writes.py`, `server.py`, `sse.py`, `score_jobs.py`, `schema_export.py`) |
| Web workbench (`apps/web`) | [`apps/web/`](https://github.com/fakoli/anvil/tree/main/apps/web) (`src/`, `e2e/fixture_server.py`, `e2e/journeys.spec.ts`) |
| Desktop GPUI workbench (`apps/desktop`) | [`apps/desktop/crates/anvil-client/`](https://github.com/fakoli/anvil/tree/main/apps/desktop/crates/anvil-client), [`apps/desktop/crates/anvil-desktop/`](https://github.com/fakoli/anvil/tree/main/apps/desktop/crates/anvil-desktop) |
| Shared API v2 & UI token contracts | [`contracts/api-v2.openapi.json`](https://github.com/fakoli/anvil/blob/main/contracts/api-v2.openapi.json), [`contracts/design-tokens.json`](https://github.com/fakoli/anvil/blob/main/contracts/design-tokens.json) |
| Multi-repository root sets (`roots`; owner-global journal) | [`bin/src/anvil/roots/registry.py`](https://github.com/fakoli/anvil/blob/main/bin/src/anvil/roots/registry.py) |
| Optional Jev cloud advice (never authoritative) | [`bin/src/anvil/jev.py`](https://github.com/fakoli/anvil/blob/main/bin/src/anvil/jev.py) |
| Planning (template + LLM + scoring) | [`bin/src/anvil/planning/`](https://github.com/fakoli/anvil/tree/main/bin/src/anvil/planning) |
| Context (work packets) | [`bin/src/anvil/context/packets.py`](https://github.com/fakoli/anvil/blob/main/bin/src/anvil/context/packets.py) |
| Review gates | [`bin/src/anvil/review/gates.py`](https://github.com/fakoli/anvil/blob/main/bin/src/anvil/review/gates.py) |
| Repository-owned verification profiles | [`bin/src/anvil/verification_profiles.py`](https://github.com/fakoli/anvil/blob/main/bin/src/anvil/verification_profiles.py) |
| Git ops | [`bin/src/anvil/git_ops/`](https://github.com/fakoli/anvil/tree/main/bin/src/anvil/git_ops) |
| Brownfield scan / ingest (`<resolved-state-dir>/scan.db` → draft PRD + task graph) | [`bin/src/anvil/scan/`](https://github.com/fakoli/anvil/tree/main/bin/src/anvil/scan) |
| Declarative workflows (`<resolved-state-dir>/workflows/*.yaml` parse + run) | [`bin/src/anvil/workflows/`](https://github.com/fakoli/anvil/tree/main/bin/src/anvil/workflows) |
| Ed25519 proof signing | [`bin/src/anvil/signing.py`](https://github.com/fakoli/anvil/blob/main/bin/src/anvil/signing.py) |
| Task-id → safe path/branch component | [`bin/src/anvil/naming.py`](https://github.com/fakoli/anvil/blob/main/bin/src/anvil/naming.py) |
| Sync Protocol + registry | [`bin/src/anvil/sync/provider.py`](https://github.com/fakoli/anvil/blob/main/bin/src/anvil/sync/provider.py), [`registry.py`](https://github.com/fakoli/anvil/blob/main/bin/src/anvil/sync/registry.py) |
| GitHub provider | [`bin/src/anvil/sync/providers/github_issues.py`](https://github.com/fakoli/anvil/blob/main/bin/src/anvil/sync/providers/github_issues.py) |
| Reconciliation | [`bin/src/anvil/sync/reconciliation.py`](https://github.com/fakoli/anvil/blob/main/bin/src/anvil/sync/reconciliation.py) |
| Plugin config | [`bin/src/anvil/config.py`](https://github.com/fakoli/anvil/blob/main/bin/src/anvil/config.py) |
| Clock abstraction | [`bin/src/anvil/clock.py`](https://github.com/fakoli/anvil/blob/main/bin/src/anvil/clock.py) |

---

## What is NOT here yet

This document describes the current shipped behaviour only. What is planned
is on the [roadmap](roadmap.md); the notable open themes:

- independent re-execution of recorded commands, and a strict evidence gate by
  default;
- additional workflow-aware sync providers and provider-specific configuration;
- webhook-based sync and remaining conflict-resolution wiring;
- the local SQLite `anvil snapshot` backup/retention command (distinct from the
  shipped read-only `anvil project snapshot` provider operation);
- an MCP sync surface.

---

## Further reading

- [`mcp.md`](mcp.md) — full 39-tool MCP reference with error envelope contract
- [`github-sync.md`](github-sync.md) — bidirectional GitHub Issues sync reference
- [`sync-providers.md`](sync-providers.md) — contributor guide for new sync providers
- [`prd-template.md`](prd-template.md) — PRD authoring schema and worked example
- [`llm.md`](llm.md) — `--use-llm` augmentation, prompt caching, `RecordedLLMProvider` test pattern
- [`roadmap.md`](roadmap.md) — what is planned next

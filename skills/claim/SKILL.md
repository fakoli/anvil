---
name: claim
description: Acquire an exclusive lease on an anvil task — pick from the ready queue, check for file conflicts, claim the task, and get a working git branch to commit into. Use this skill when ready to start work on an approved task.
---

# Claim — Acquire an Exclusive Lease

Turn a `ready` task into an active claim: a persisted claim record with a
configurable 240-minute default lease, a branch checked out, and hooks watching
every file touch. This is the entry point to the agentic execution loop.
Nothing moves to `claimed` without going through here.

---

## When to Use

- Starting work on a task after `/anvil:plan` has produced a ready queue.
- When resuming after an interrupted session — follow [Native resume and frozen handoff](../../AGENTS.md#native-resume-and-frozen-handoff) before taking new ownership.
- When coordinating parallel agents — each agent claims a separate task; `claim` enforces the conflict gate.

**Do not use this skill to inspect the queue without taking work**; use `/anvil:state-ops` for that. Do not use this skill to submit completed work; that is the `finish` skill.

---

## Prerequisites

anvil must be initialized, and a ready task is claimable **iff its OWNING PRD is `approved` at its exact parsed revision**. A project can hold several release-scoped PRDs, each gated separately — the task id names its PRD (e.g. `v0.2:T001` is owned by the `v0.2` PRD; a bare `T001` by the default PRD), and the gate keys on that PRD, not on any single project-wide status. Confirm before proceeding:

```bash
anvil status --json
```

Resolve unavailable State and existing history through the shared workflow before any initialization. The claim gate enforces per-PRD: `anvil claim` refuses unless the task's owning PRD is `approved`; `reviewed` does not pass. A `default` task can be claimable while a `v0.2` task is gated. If the owning PRD is not `approved`, use `/anvil:prd` for its review and approval authority. `anvil claim TASK_ID --prd PRD_ID` is supported; a qualified task ID also identifies its PRD. `release` and `renew` accept a claim ID and have no `--prd` flag.

Commands used in this skill (all ship today; confirm any with `anvil <cmd> --help`):

| Command | Purpose |
|---|---|
| `anvil next` | Pick the highest-priority claimable task without claiming it |
| `anvil claim TASK_ID` | Acquire an exclusive lease and create a branch |
| `anvil release CLAIM_ID` | Release a claim, returning the task to `ready` |
| `anvil renew CLAIM_ID` | Extend the lease heartbeat |
| `anvil show TASK_ID` | Print full task detail |
| `anvil list --status ready` | List the ready queue |

For tasks without a verification profile, Git is optional: a claim outside a
Git repository can leave the branch field `null`. Profile-bound claims require
Git metadata and fail closed without it. In Git, use the actual branch and
worktree location echoed by `claim`; the configured branch prefix may vary.

---

## Workflow

### Step 1 — See what is claimable

Invoke `anvil next` yourself — via Bash, the MCP equivalent when available, or whichever execution primitive the runtime exposes. Surface the result inline:

```bash
anvil next
```

Returns the single highest-priority `ready` task with no unmet dependencies and no conflict-group overlap with currently active claims. Priority ordering: `critical` > `high` > `medium` > `low`; ties broken by complexity ascending (simpler first), then `created_at` ascending (oldest first).

If the user wants to see the full ready queue rather than the top pick, run `anvil list --status ready` yourself and present it.

If `next` returns nothing, the queue is empty, fully claimed, blocked by dependencies or conflict groups, or withheld by the accept-rate governor (`anvil next --json` reports why in `withheld_reason`). `next` does **not** check PRD approval: it can recommend a `ready` task whose owning PRD is not `approved`, and `anvil claim` then refuses with `owning PRD is not bound to an exact approved canonical revision`. The claim gate is **per-PRD**: each task is gated by its OWNING PRD's status, not by the project-total `PRD:` line under `PROJECT TOTAL`. When a claim is refused that way, run `anvil status` yourself and read the per-PRD blocks (`PRD <id> (<status>)`, each with its own `Tasks:` and `Active claims:` lines): the block whose status is not `approved` is the closed gate. On a multi-PRD project the project-total `PRD:` line can read `approved` while a specific PRD owning the ready task is still `draft`, so do **not** conclude "the gate is open" from that line alone. Tell the user which PRD is blocking and to run `anvil prd review --prd <id>` (then `--approve`) on it.

---

### Step 2 — Inspect the task before claiming

Once `next` returns a candidate (or the user picks one from the ready queue), run `anvil show TASK_ID` yourself and present the full task detail in chat:

```bash
anvil show T012
```

Returns: title, feature, status, priority, the derived review tier, all six score dimensions (`complexity`, `parallelizability`, `context_load`, `blast_radius`, `review_risk`, `agent_suitability`) with explanation, dependency chain, conflict groups, acceptance criteria, verification commands, `Likely Files`, any active claim on this task, and recent events.

Audit the result inline and surface anything that should give the user pause before the claim fires:

- The acceptance criteria are concrete and independently verifiable — not aspirational descriptions.
- `complexity` is 3 or under. A score of 4 or 5 means the task should have been expanded via `anvil expand --use-llm` during planning. Claiming an oversized task and then abandoning it mid-way wastes the lease window.
- `agent_suitability` matches the current executor. A score of 1 or 2 signals that the task requires architectural judgment, significant human context, or decisions that a model is likely to get wrong. Defer those tasks.
- The **review tier** (`light`/`standard`/`max`, also on `anvil next` and the work packet) tells you up front how deep the eventual review will go — a `max`-tier task deserves a stronger executor and incremental commits, since `/anvil:finish` will dispatch an adversarial critic pass against it.
- `Likely Files` does not include files that look like they belong to a different subsystem, which would be a sign the task scope drifted during authoring.

Present material scope or suitability concerns. Existing user authorization permits a routine eligible claim without another confirmation; ask only when the choice or authority is unresolved.

---

### Step 3 — Check for conflicts

Invoke `anvil claim TASK_ID` within existing authorization. The command performs the conflict check before writing anything:

```bash
anvil claim T012
```

The manager checks two conflict conditions before issuing the lease. **Both span ALL active claims regardless of PRD** — a `default`-PRD task and a `v0.2`-PRD task that touch the same file still collide, so the gate protects the whole working tree, not just one release's slice:

1. **File overlap**: any other active claim by a different actor (in any PRD) has at least one file in common with the `likely_files` of T012.
2. **Conflict group**: T012 belongs to a `conflict_group` that already has an active claim on a sibling task. Conflict groups are computed across all PRDs, so a sibling in a different release PRD counts.

If either condition is true and `--force` is not passed, `claim` refuses (exit 1) and prints the overlapping claim ID, the other actor's identity, and the overlapping files. Example:

```
Warning: task 'T012' has file conflicts with active claims:
  Claim C4F2A7B91 by 'agent-scout': overlapping files: ['src/anvil/state/backend.py']
Pass --force to override and claim anyway.
```

Surface the conflict in chat. If it is acceptable — for example, the other actor owns C4F2A7B91 on a read-only research task and T012 writes to a different function in the same file — ask the user explicitly before forcing:

> T012 conflicts with C4F2A7B91 (agent-scout) on `src/anvil/state/backend.py`. Force the claim? `--force` is audit-logged. (yes / no / inspect C4F2A7B91 first)

On `yes`, re-run with `--force` yourself:

```bash
anvil claim T012 --force
```

The override is logged as a warning (actor identity, the claim being forced, and the overlapping files), and the resulting `claim.created` event records the claim itself. Every forced claim is auditable.

---

### Step 4 — Acquire the lease

A clean claim (no conflicts, or `--force` accepted) prints the claim result. Surface it inline:

```
Claimed task 'T012' as 'agent'.
  Claim ID:    C0FCF72C8
  Lease until: 2026-05-24T19:00:00.000000+00:00
  Branch:      agent/t012-add-retry-backoff

Run `anvil renew C0FCF72C8` to extend the lease before it expires.
```

The actor defaults to `$USER` (or `agent`); pass `--actor` to override. The
`claim.created` event atomically projects the claim and the task's transition
from `ready` to `claimed`; no separate `task.status_changed` event is emitted.

If the user wants a separate git worktree (useful when running two agents in parallel from the same repo without checkout conflicts), invoke `--worktree` yourself:

```bash
anvil claim T012 --worktree
```

This creates `../wt-t012/` with the branch already checked out. Each worktree is fully independent — no stashing required when switching between tasks.

**Isolation policy** (`worktree_isolation` in config.yaml): `advisory` (default) warns when a new claim would share the checkout with another active claim; `require` makes every claim isolate into a worktree automatically — pass `--shared-tree` to opt a genuinely read-only/docs-only claim out. For any project running more than one loop concurrently, recommend `require`.

**One actor per loop**: each concurrent loop must use a distinct actor. If `ANVIL_ACTOR` is pinned, give each loop its own value — a claim (or lease renewal) arriving from a different session under the same actor is refused outright, because shared actors let one loop renew or release another loop's leases.

Without a git repo present, `claim` still succeeds. It prints a warning to stderr and omits the `Branch:` line:

```
Warning: git branch not created — not a git repository
Claimed task 'T012' as 'agent'.
  Claim ID:    C0FCF72C8
  Lease until: 2026-05-24T19:00:00.000000+00:00

Run `anvil renew C0FCF72C8` to extend the lease before it expires.
```

The claim is valid. Work proceeds in the repo root. The branch field on the Claim row is left `null`. Tell the user inline whether a branch was created so there is no surprise later.

---

### Step 5 — Work on the branch

Actual code changes happen here, inside the conversation. The agent makes the edits directly on `agent/t012-add-retry-backoff` (or the worktree branch). Commit incrementally — incremental commits make the eventual PR reviewable and give a recovery point if the session is interrupted.

The shell-free check-claim, record-file-change, and heartbeat dispatcher paths
run automatically during this phase. See `/anvil:execute` Step 3 for their
contracts.

---

### Step 6 — Heartbeat the lease

The default lease is 240 minutes unless project/global config or `claim --lease`
overrides it. Automatic PostToolUse heartbeats attempt progress-gated renewal;
invoke renewal yourself before the echoed expiry when work is still active:

```bash
anvil renew C0FCF72C8
```

Renewing extends `lease_expires_at` by the resolved lease duration from now and
updates `last_heartbeat_at` only when new hook-observed progress or a verified
pending attestation authorizes renewal. The command errors if the lease is
already expired — re-claiming is the only option at that point.

```
Renewed claim 'C0FCF72C8'.
  New lease until: 2026-05-24T23:05:00.000000+00:00
  Last heartbeat:  2026-05-24T19:05:00.000000+00:00
```

The bundled heartbeat runs after matching tool calls, so a separate five-minute
poll is not required. A missed heartbeat does not immediately lose the claim —
the lease detector runs on the next coordination operation. Once the lease
expires, the task returns to `ready` and any agent can claim it.

Only the owning actor can renew a claim. To take a task from another actor's active claim, use `release --force` (Step 8). An expired claim needs no force: the next `anvil claim` or `anvil next` marks it stale and returns its task.

---

### Step 7 — Submit when complete

Once required verification and the frozen handoff are complete, submit within existing authorization. Summarize actual results without adding a routine acknowledgment gate. `submit` requires `--commands` (the verification command(s) that were run) and `--files-changed` (the files modified); both are repeatable, so pass each flag once per value:

```bash
anvil submit T012 --commands "pytest tests/test_backoff.py -v" --files-changed "src/retry/backoff.py"
```

It transitions the task to `needs_review`, auto-releases the claim, and prints the evidence record plus a gate check:

```
Evidence submitted for task 'T012'.
  Evidence ID:  EVB5F89694
  Claim ID:     C0FCF72C8 (auto-released)
  Submitted by: agent
  Commands:     ['pytest tests/test_backoff.py -v']
  Files:        ['src/retry/backoff.py']

Task 'T012' status → needs_review.
Run `anvil apply T012` when ready for human review.
```

Report the actual `needs_review` state and proceed to `/anvil:finish` within existing authorization.

**The approval gate lives in `finish`.** `anvil apply TASK_ID --approve` requires explicit user authority for that immutable disposition, with any human-only and final project gates preserved. Invoke `/anvil:finish`; never infer approval from tool availability or successful verification.

---

### Step 8 — Release explicitly when abandoning

When authorized ordinary work must stop before completion, stop its writers and release your claim with the observed reason. Ask if the reason or authority is unknown. Bundle child and root-set custody require their coordinator recovery path in the shared workflow; this ordinary example does not release those owners:

```bash
anvil release C0FCF72C8 --reason "blocked: upstream T009 not merged"
```

The CLI confirms with `Released claim 'C0FCF72C8'.` and a `Reason:` line. The reason is stored on the Claim row and logged in the event log. Another agent can then pick up the task via `anvil next`.

To release a claim held by a different actor (use sparingly — logged in audit trail), confirm with the user before forcing:

```bash
anvil release C0FCF72C8 --force
```

`--force` bypasses the actor-ownership check and also allows closing a claim that is already `stale`. That is refused when another claim holds the task by then, because it would take the task away from that holder. Every forced release is recorded with the releasing actor's identity.

---

## Anti-pattern to avoid

The agent drives commands inline within existing authorization; it does not hand the user a numbered CLI to-do list. See `/anvil:plan` for the canonical statement. Immutable approval requires explicit user authority in `/anvil:finish`; force and custody exceptions retain their own gates.

**When to actually hand off CLI commands:** if the user explicitly opts out ("just give me the commands"), or if the runtime lacks the tool needed to execute them. In those cases, a CLI list is the right output. Otherwise, drive.

For **decision-presentation discipline** — how to surface multi-option choices (e.g., which task to claim, whether to force-claim) — see the canonical description in `/anvil:resolve-decisions`. The same structured Q&A pattern applies here.

---

## Common Pitfalls

- **Claiming while PRD is still `draft`.** `anvil claim` refuses with `Error: owning PRD is not bound to an exact approved canonical revision` (JSON code `prd_source_unapproved`) before touching anything else; only `approved` passes. Run `anvil prd review`, then `--approve`, first.
- **Ignoring the `agent_suitability` score.** Claiming a task scored `1` or `2` with an unsuitable model can consume an entire lease and produce output that needs complete rework. Check `anvil show TASK_ID` before committing.
- **Ignoring the echoed expiry on long sessions.** Bundled PostToolUse heartbeats attempt progress-gated renewal, but they do not extend a claim without qualifying progress. Inspect status and run `anvil renew CLAIM_ID` before expiry when work is genuinely continuing.
- **Calling `renew` after the lease has already expired.** `renew` refuses an expired lease (`Error: Claim '<id>' has status 'stale'; only active claims can be renewed.`) — the lease cannot be extended retroactively. Re-claim the task after it returns to `ready`.

---

## Composition with Other Skills

| Position | Skill |
|---|---|
| Before this skill | `/anvil:plan` must have produced `ready` tasks; optionally `/anvil:state-ops` to read the queue first |
| After claiming | Work the branch, heartbeat, complete; then `/anvil:finish` for submit + ship |
| If `show TASK_ID` reveals `complexity >= 4` | Return to `/anvil:plan` and expand the task (`anvil expand --use-llm`) before claiming |
| If `next` returns nothing | `/anvil:state-ops` to diagnose — check `status`, `list --status drafted`, trace blockers |

---

## Scope notes

Every command named in this skill ships today; confirm any with `anvil <cmd> --help`. The full claim, submit, and apply lifecycle is available: `submit` auto-releases the claim and moves the task to `needs_review`, and `/anvil:finish` drives `apply`.

| Surface | Notes |
|---|---|
| `anvil next` / `anvil claim` / `anvil release` / `anvil renew` | Core claim lifecycle |
| `anvil claim TASK_ID --worktree` | Optional independent worktree at `../wt-<task_id>/` |
| `anvil submit TASK_ID` | Records evidence (`--commands` + `--files-changed` required), auto-releases, moves task to `needs_review` |
| `anvil apply TASK_ID` | Human review gate (`needs_review` → accepted → done, or rejected); lives in `/anvil:finish` |
| `anvil conflicts` | Lists the persisted conflict groups |
| `hook dispatch check-claim` (PreToolUse) | Per-file overlap warning against other actors' active claims |
| `hook dispatch record-file-change` (PostToolUse) | Records touched editor-tool paths in the audit log |
| PR creation / commit assistance | Out of scope: anvil coordinates work; it does not write code |

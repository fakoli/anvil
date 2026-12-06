# Claiming and shipping a task

> Claims are how anvil coordinates concurrent work across humans and AI agents. A claim is an exclusive lease on one task plus a git branch to do the work on, recorded atomically in SQLite with a heartbeat-extended expiry so a crashed or abandoned agent never permanently parks a task. This how-to walks the full lifecycle from `next` through `apply` from one contributor's perspective — every flag and behaviour described here is verified against `bin/src/anvil/cli/` and `bin/src/anvil/claims/`.

If you have not yet authored a PRD and promoted at least one task to `ready`, start at [`getting-started.md`](getting-started.md) and [`authoring-a-prd.md`](authoring-a-prd.md). This document assumes you have an approved PRD and at least one task in `ready`.

New to the terms below (claim, lease, packet, evidence buffer, evidence gate)? See the [glossary](../glossary.md).

## The lifecycle at a glance

```text
ready → claimed → in_progress → needs_review → accepted → done
                       ↓               ↓
                    blocked         rejected → drafted
```

`claim` moves `ready → claimed`. The task stays `claimed` while you work; file changes are recorded but do not change its status. `anvil task-action T012 start --actor <owner>` is the optional explicit move to `in_progress`. `submit` moves a `claimed` or `in_progress` task to `needs_review`. `apply --approve` moves through `accepted → done`; `apply --reject` returns the task to `drafted` for rework.

The full 12-status state machine — including the named gates that fire on each transition — is documented in [`../architecture.md#task-lifecycle`](../architecture.md). The concurrency primitives that make claims safe under multi-actor load are in [`../architecture.md#concurrency-model`](../architecture.md).

## Step 1 — Pick the next task: `anvil next`

`next` is a non-mutating recommender. It scans tasks in `ready` status, filters out any with unmet dependencies or active claims (including conflict-group siblings), and returns the highest-priority candidate.

```bash
anvil next
```

Sample output:

```text
Next recommended task: T012
  Title:    Wire submit-progress evidence buffer flush
  Priority: high
  Complexity: 3

Run `anvil claim T012` to acquire the lease.
```

### How `next` ranks candidates

From `claims/manager.py::next_claimable()`, the sort key is:

1. **Priority desc** — `critical > high > medium > low`.
2. **Complexity asc** — lower score wins (simpler first); unscored tasks rank last.
3. **`created_at` asc** — oldest task wins on ties (fairness).

A task is excluded from the candidate set if any of the following hold:

- Status is not `ready`.
- Any task in `task.dependencies` is not yet `done`.
- An active claim exists for the task by any actor.
- A task in any of its `conflict_groups` already has an active claim.

The `--actor <name>` flag does not change the ranking, but the accept-rate governor is evaluated for that actor. `next` offers nothing to an actor whose recent accept rate is below `accept_rate_floor` (default `0.8` over the trailing 7 days), and offers nothing to anyone while `needs_review` holds `needs_review_cap` (default `10`) tasks. A direct `anvil claim <task_id>` bypasses only that offer throttle.

`next` reaps stale claims before scanning, so an expired claim by another actor will not hide a task from you on this call.

## Step 2 — Claim the task: `anvil claim T012`

```bash
anvil claim T012
```

What happens, in order, inside the CLI ([`cli/claim.py::claim`](https://github.com/fakoli/anvil/blob/main/bin/src/anvil/cli/claim.py)):

1. **Stale-claim reap.** `detect_and_release_stale()` releases any expired leases first so the conflict check sees current truth.
2. **Pre-claim conflict check.** `manager.check_conflicts()` compares the task's `likely_files` against the `expected_files` of every active claim by another actor. Any overlap is printed to stderr; without `--force` the command exits non-zero before mutating state.
3. **Atomic claim transaction.** `manager.claim()` emits a `claim.created` event; the backend's SQLite handler inserts the `Claim` row and flips the task to `claimed` inside one `BEGIN IMMEDIATE` transaction.
4. **Deterministic Git plan.** The CLI freezes the canonical repository root, selected local/upstream base, exact claim-start commit, branch owner, target path, caller cleanliness, and worktree topology before state mutation.
5. **Transactional state + Git apply.** Under one cross-process lock, the CLI revalidates that plan, records the claim, and then checks out the shared branch or creates/reuses the isolated worktree. A Git failure or interruption releases state and compensates invocation-owned artifacts. Temporary ownership refs keep that cleanup reliable across normal ref packing, reftable compaction, and reflog expiry; successful claims retire them.

This is a local coordination guarantee, not protection from another process
deliberately erasing Git's ownership history. Anvil preserves external branch
replacements whenever a distinct ref, reflog, or filesystem-identity witness
remains. If another actor deletes and recreates the exact branch at the exact
same commit and then removes every continuity witness (for example by both
packing refs and expiring reflogs) before compensation, Git exposes no way to
distinguish the replacement from the invocation-owned ref. Do not run that
destructive sequence concurrently with a claim transaction.

Sample output:

```text
Claimed task 'T012' as 'alice'.
  Claim ID:    C9F3A2104
  Lease until: 2026-05-25T15:23:00+00:00
  Branch:      agent/t012-wire-submit-progress-evidence-buffer-flush

  Actor:        'alice'
  Actor identity is local coordination and audit attribution, not cryptographic authentication.
  Pin for continuation: `export ANVIL_ACTOR=alice`
Run `anvil renew C9F3A2104 --actor alice` to extend the lease before it expires.
```

### Claim flags

| Flag | Effect |
|---|---|
| `--worktree` | Create or safely reuse the planned isolated worktree at `../wt-<task_id>/`, with the task ID lowercased (for example `../wt-t012/`). A dirty caller is allowed because isolated mode never moves it; an existing target worktree must be clean and bound to the planned branch. For `--separate-git-dir`, run this from the main checkout; a linked caller safely refuses because Git does not record the main checkout path. |
| `--force` | Override file-overlap and conflict-group warnings; the conflict event is still logged. Use sparingly. |
| `--actor <name>` | Local audit identity recorded on the claim. Precedence is explicit `--actor` > `ANVIL_ACTOR` > legacy `ANVIL_GATE_ACTOR` > derived `$USER`/signing fingerprint/`agent` plus a session discriminator. It is not cryptographic authentication. Claim output returns exact structured continuation argv/environment data. |
| `--lease <minutes>` | Lease duration for this claim, overriding `default_lease_minutes` from project/global `config.yaml` (precedence: this flag > project config > global config > built-in default of `240`). |
| `--branch <name>` | Attach the claim to an existing or caller-named branch instead of the generated `agent/<task_id>-<slug>` name. The branch is checked out if it exists, created otherwise, and the name is recorded on the claim. |

### Preparing a new worktree

A fresh worktree holds tracked files only, so it has no `.env` and no installed dependencies. Add `worktree_setup` to `config.yaml` to prepare each worktree a claim creates. Pick one of two ways to get dependencies into it.

Share what the main checkout already has installed:

```yaml
worktree_setup:
  copy: [".env", ".env.local"]     # files copied from the main checkout
  link: ["node_modules"]           # symlinks pointing at the main checkout
```

Or install into the worktree itself:

```yaml
worktree_setup:
  copy:     [".env", ".env.local"]
  commands: ["npm ci"]             # run in the new worktree, in order
```

Do not combine the two for the same directory. A linked directory **is** the main checkout's directory, not a copy: a command that rewrites what is inside it does so for the main checkout and for every other worktree linked to it (`npm ci` in the worktree empties the main checkout's `node_modules` before it installs; removing the link itself, as `rm -rf node_modules` does, leaves that directory alone). Do not link a virtualenv either: a linked virtualenv with an editable install runs the main checkout's source, not the worktree's.

Setup runs after the claim is recorded, and the lease clock keeps running while it does, so keep setup well under the lease. A step that fails or times out does not fail the claim: you keep the lease and the worktree, and the claim output lists what was copied, linked, run, skipped and failed. Every `copy` and `link` destination must be git-ignored in the worktree, so those two never add a diff or an untracked file to the task branch. What a command writes is not checked: keep it git-ignored as well, or it shows up as untracked work. `commands` only runs from your global config or an untracked project config; a `config.yaml` tracked by git cannot run commands on your machine. Setup is applied only to a worktree the claim itself creates: not to a reused worktree, not to worktrees created by `anvil run`, and not to `anvil roots claim`. The full rules and limits are under [`anvil claim`](../cli-reference.md#claim).

### What the claim records

The `Claim` row carries `expected_files` (copied from `task.likely_files`), `claimed_by`, `lease_expires_at` (now + default lease), `last_heartbeat_at`, and `status="active"`. Git-backed claims also carry a monotonic generation and immutable attestation context for external progress. The `expected_files` list is what the shell-free `hook dispatch check-claim` PreToolUse path uses to warn when an Edit/Write targets another actor's recorded scope; `check-claim.sh` is the retained legacy wrapper.

### Git is not required

When Git is missing or the resolved project is not a repository, claim planning
selects the state-only path: the claim still succeeds without a branch. Anvil
therefore remains usable for writing, research, and other non-source projects.

## Step 3 — Get the work packet: `anvil packet T012`

```bash
anvil packet T012
```

The packet is the complete context one agent needs to execute the task — and nothing else. It is rendered from canonical state by [`context/packets.py::render_packet`](https://github.com/fakoli/anvil/blob/main/bin/src/anvil/context/packets.py) and written to `.anvil/packets/T012.md`.

> Every `.anvil/…` path in this guide is shorthand for wherever `anvil status` reports state actually lives — by default a per-project HOME workspace under `~/.anvil/workspaces/<key>/`, not an in-repo directory. See [`getting-started.md#where-your-state-lives`](getting-started.md#where-your-state-lives).

Sections in the markdown packet:

- **Header** — task ID, title, feature, status, priority, agent-suitability and complexity scores.
- **Goal** — the task description verbatim.
- **Acceptance criteria** — bulleted, from `task.acceptance_criteria`.
- **Dependencies (completed)** and **(open)** — the upstream context separated by status.
- **Scope (likely files)** — file paths the agent should focus on.
- **Constraints / non-goals** — from `task.implementation_notes`.
- **Decisions affecting this task** — pre-filtered to ones that reference this task.
- **Verification** — the commands, required-evidence list, and manual steps the gate will check against on apply.
- **Active claim** — claim ID, lease expiry, branch, worktree (when a claim is held).
- **Update protocol** — the exact `renew` and `submit` commands plus a
  `hook_environment` containing `ANVIL_ACTOR` and `ANVIL_CLAIM_ID` for this
  claim. Apply that environment in the process that invokes tools; absent or
  mismatched hook context is deliberately orphaned rather than guessed.

### Two formats

```bash
anvil packet T012                # markdown → .anvil/packets/T012.md
anvil packet T012 --format json  # JSON → .anvil/packets/T012.json
anvil packet T012 -f json        # short form
```

The JSON form mirrors the markdown sections one-for-one and is what the MCP `generate_work_packet` tool returns to agents. The CLI also echoes the content to stdout. The markdown form comes after a `Wrote packet to <path>` line and a blank line. In the JSON form stdout is the packet alone and that line goes to stderr, so `anvil packet T012 -f json` can be piped straight into a JSON parser.

## Step 4 — Do the work

Switch to the agent branch and edit the files in scope. Four hooks fire during the work session:

- **`hook dispatch check-claim` (PreToolUse on Edit/Write/NotebookEdit)** — warns to stderr if the file you are about to edit overlaps another actor's claim scope. Non-blocking by hook contract.
- **`hook dispatch record-file-change` (PostToolUse on Edit/Write/NotebookEdit)** — records the change against the active claim for orphan detection.
- **`capture-evidence` dispatcher (PostToolUse on Bash)** — when the command
  matches a verification pattern (`pytest`, `npm test`, `cargo test`, `ruff`,
  `mypy`, ...) and the packet's hook environment exactly matches the active
  claim owner/session, the output is buffered with claim-bound attribution.
  Git claims use immutable repository context; non-Git claims bind the current
  task/PRD snapshot and omit repository identity.
  The legacy `capture-evidence.sh` wrapper delegates to this path. Missing or
  stale context lands in `orphan.json`; see
  [`../evidence-buffer.md`](../evidence-buffer.md).
- **`hook dispatch heartbeat` (PostToolUse on Edit/Write/NotebookEdit and Bash)** — renews your active claim's lease when qualifying progress has been recorded, and warns when a lease is close to expiry. Non-blocking.

File changes do not change the task's status: it stays `claimed` until `submit`, unless you run `anvil task-action T012 start --actor alice` to mark it `in_progress`.

## Step 5 — Renew the lease before it expires

A claim's lease expires after `default_lease_minutes` (the `ClaimManager` ships
with `240` as the in-code default; the project-level override lives in the
resolved `config.yaml`). Renew it before expiry:

```bash
anvil renew C9F3A2104 --actor alice
```

Sample output:

```text
Renewed claim 'C9F3A2104'.
  New lease until: 2026-05-25T19:23:00+00:00
  Last heartbeat:  2026-05-25T15:23:00+00:00
```

The heartbeat sets `last_heartbeat_at = now` and `lease_expires_at = now + default_lease_minutes` only when new hook-observed file progress or a pending verified attestation authorizes it. Only the exact persisted owner can renew an active claim. A mismatch refuses with the owner and structured `--actor` / `ANVIL_ACTOR` remedies. Pin `ANVIL_ACTOR` in the agent-loop environment, or carry the claim output's actor argument on each command. Pass `renew C9F3A2104 --lease <minutes>` to override the renewal duration.

Renewal has a ceiling. Once a claim is older than the lease duration × `max_claim_age_multiplier` (default `4`, so 16 hours at the default lease), `renew` refuses and the claim goes stale when its lease runs out. Release and re-claim to continue, or raise the multiplier in `config.yaml` for long tasks.

When work is produced outside Anvil's hooks, follow [Attesting progress from an
external writer](attesting-external-progress.md) to construct the exact `file`
or `commit` envelope. An accepted artifact is consumed by one renewal;
free-text progress notes never extend the lease.

### What happens if you do not renew

When the lease passes its expiry, the **next queue or coordination call by any actor** (`next`, `claim`, `renew`, `packet`, `submit`, `apply`, …) runs `detect_and_release_stale()` at entry, which emits a `claim.stale` event for every expired claim. The SQL handler flips the claim's status to `stale` and the task's status back to `ready`. The audit trail records the original claimant — nothing is silently lost.

A `renew` against an already-expired lease is refused. The command reaps the expired claim first, then reports `Error: Claim 'C9F3A2104' has status 'stale'; only active claims can be renewed.` Re-claiming is a fresh `claim T012`; the old claim row remains in history as `stale`.

You can force-release someone else's active claim with `--force`:

```bash
anvil release C9F3A2104 --force --reason "reclaiming for hot-fix"
```

A stale claim no longer holds its task, so there is nothing to take back from it. Force-releasing one only closes its record, and is refused when another claim holds the task by then.

Note that `release` takes the **claim ID** (`C9F3A2104`), not the task ID — claims have their own identifier (`C` + 8 hex chars) so the audit trail survives multiple claims per task over time.

## Step 6 — Submit evidence: `anvil submit T012`

```bash
anvil submit T012 \
    --commands "pytest tests/test_submit.py -v" \
    --files-changed "bin/src/anvil/cli/packet_apply.py" \
    --files-changed "tests/test_submit.py" \
    --output-file /tmp/pytest-output.log \
    --pr-url "https://github.com/you/repo/pull/142"
```

### Submit flags

| Flag | Required? | Effect |
|---|---|---|
| `--commands` | yes | Verification command that was run (e.g. `pytest tests/`). Repeatable — pass `--commands` once per command so a command containing a comma survives intact. |
| `--files-changed` | yes | File path modified. Repeatable — pass `--files-changed` once per path. |
| `--output-file` | no | Path to a file whose contents are read (truncated to 8000 chars) and stored as the output excerpt. |
| `--command-proof-file` | no | Repeatable path to a bounded claim-bound typed command-proof artifact. The whole batch is validated before submission and each proof command must exactly match one `--commands` value. |
| `--pr-url` | no | Pull request URL — checked by the evidence gate when `required_evidence` mentions "PR" or "pull request". |
| `--commit-sha` | no | Commit SHA pinned to this submission. |
| `--known-limitations` | no | Free-text caveats. Checked by the evidence-gate fallback when a required-evidence item does not match any structured field. |
| `--screenshots` | no | Comma-separated paths to screenshot files — required when `required_evidence` mentions "screenshot" (the gate checks `evidence.screenshots` is non-empty). |
| `--actor` | no | Submitting actor under the same precedence as claim. When a claim is active, the exact persisted owner is required; foreign submission refuses before evidence is appended. |

Back-compat: passing `--commands` (or `--files-changed`) exactly once still
splits that single value on commas, so the older
`--commands "a,b" --files-changed "x,y"` form keeps working — but the
repeatable form above is canonical and is the only form that survives a
value with an embedded comma intact.

`--output-file` is descriptive only. A log containing `exit: 0` does not
become a typed proof and cannot satisfy `verification.required_proofs`.
Use the hook-captured per-claim buffer or import a valid artifact with
`--command-proof-file`. Imported artifacts are reported as
`claim_owner_self_attested` unless their configured issuer signature verifies;
they are never described as independently executed by Anvil.

For `configured_issuer_verified` proofs, both the live append and later replay
revalidate the issuer against `ANVIL_TRUST_LIST` or the default
`~/.anvil/trust.txt`. Back up and restore that trust list with Anvil state, and
retain the signing public key or fingerprint: missing or changed membership
fails closed and aborts replay. `claim_owner_self_attested` replay is independent
of the external trust list.

`submit` locates the active claim for the task (one per task at most), constructs an `Evidence` row with a fresh ID (`EV` + 8 hex), emits an `evidence.submitted` event, and the backend handler atomically:

Actor identity is local audit attribution, not cryptographic authentication. It prevents accidental cross-agent lifecycle mutation; it is not an authorization boundary.

1. Inserts the `Evidence` row.
2. Transitions the task from `claimed` (or `in_progress`) to `needs_review`.
3. Releases the active claim.

The output prints an **evidence gate summary** so you see immediately whether the submission will pass the apply gate:

```text
Evidence submitted for task 'T012'.
  Evidence ID:  EVA1B2C3D4
  Claim ID:     C9F3A2104 (auto-released)
  Submitted by: alice
  ...
Task 'T012' status → needs_review.
Run `anvil apply T012` when ready for human review.
Evidence gate: PASSED — all required evidence present.
```

If descriptive `task.verification.required_evidence` is unsatisfied you get:

```text
Evidence gate: INCOMPLETE
  Missing descriptive required_evidence:
    - test output
    - PR link
```

`submit` cannot be re-run to add the missing item. The first `submit` already released the claim and moved the task to `needs_review`, so a second one is refused with `no active claim found for task 'T012'`. Check command-proof coverage before you submit with `anvil evidence-preflight T012 --json`. To repair an incomplete submission, reject it (`anvil apply T012 --reject --reason "<text>"`), run `anvil review tasks` to promote the task back to `ready`, re-claim it, and submit again with the missing evidence (`--commands` for test output, `--pr-url` for PR link, etc.).

Missing typed requirements are listed separately (`missing_claim_bound_proofs`
in `--json` output):

```text
Evidence gate: INCOMPLETE
  Missing typed required_proofs:
    - `pytest tests/test_submit.py -v` exits 0
  --output-file is descriptive only and cannot satisfy typed proofs.
```

Supply a matching hook-observed proof or a valid claim-bound artifact; adding
the expected words to `--output-file` cannot repair that gate.

### How the evidence gate matches

[`review/gates.py::evidence_complete`](https://github.com/fakoli/anvil/blob/main/bin/src/anvil/review/gates.py) maps each item in `required_evidence` to a structured field using substring rules:

| Required-evidence item contains | Checked against |
|---|---|
| "test", "pytest", "cargo test" | `evidence.commands_run` (and the command must actually execute tests — `pytest --collect-only` does not satisfy) |
| "PR" (word-boundary) or "pull request" | `evidence.pr_url` |
| "screenshot" | `evidence.screenshots` non-empty (populated via `--screenshots path1.png,path2.png` on `submit`) |
| "files changed" | `evidence.files_changed` non-empty |
| anything else | substring match in `evidence.output_excerpt` or `evidence.known_limitations` |

Match is case-insensitive. The word-boundary on "PR" exists because plain substring matching gave false positives on words like "improve", "approve", "process".

## Step 7 — Apply: `anvil apply T012`

`apply` is the merge gate, and it is meant to be a reviewer's decision. The approval tool is not on the default MCP surface, so an agent limited to those tools cannot approve; it is on the opt-in planning surface as `apply_review_decision`. Nothing in the CLI stops a script or an agent with shell access from running `anvil apply --approve`, and an actor can approve its own submission. The approval records who gave it. Use `--strict`, or set `strict_evidence: true`, so approval is refused until the required proof is on record.

### Review-only mode (no flag)

Run `apply` without `--approve` or `--reject` to see the gate verdict without mutating state:

```bash
anvil apply T012
```

```text
Task 'T012' awaiting review (status: needs_review).

Evidence gate: PASSED — all required evidence present.

Pass --approve to accept or --reject --reason TEXT to reject.
```

### Approve

```bash
anvil apply T012 --approve
```

Emits a `task.applied` event with `decision="accepted"`. The handler transitions `needs_review → accepted → done` atomically and records the reviewer (defaults to `$USER`, then `human` — set with `--reviewer`).

```text
Task 'T012' approved by 'alice' → done.
```

### Reject

```bash
anvil apply T012 --reject --reason "missing rate-limit test for the 429 path"
```

`--reject` requires `--reason` (the CLI errors out otherwise). The task transitions `needs_review → rejected → drafted`, the reason is logged on the `task.applied` event, and the task rests at `drafted`. Run `anvil review tasks` to promote it back to `ready`, then re-claim it. If the rework needs a PRD change, re-run `anvil prd parse`, `anvil prd review`, `anvil prd review --approve`, `anvil plan` and `anvil score` before `anvil review tasks`.

`--approve` and `--reject` are mutually exclusive — passing both errors out.

## When something goes wrong

| Symptom | Cause | Fix |
|---|---|---|
| `Task 'T012' cannot be claimed: status is 'claimed'` | Someone (you or another actor) already holds the claim. | `anvil show T012` lists the holder and claim ID under Active Claims. Wait for it to finish or for its lease to expire: an expired claim is marked stale by the next `anvil claim` or `anvil next`, and the task is free again. To take the task from a claim that is still active, `anvil release C... --force`. |
| `owning PRD is not bound to an exact approved canonical revision` | The task's PRD is parsed or reviewed but not approved. | Run `anvil prd review`, then `anvil prd review --approve`. |
| `conflicts with active claims: ... overlapping files: [...]` | Another actor's claim's `expected_files` overlap yours. | Coordinate, wait, or `claim --force` if you are sure. The conflict is logged either way. |
| `Claim 'C...' has status 'stale'; only active claims can be renewed.` | You let the lease lapse; the expired claim was reaped. | `anvil claim T012` again. |
| `no active claim found for task 'T012'` on `submit` | The claim was released or expired before you submitted. | Re-claim and submit again. A re-claim starts a new suffixed branch (for example `...-2`); pass `--branch <earlier agent branch>` to continue on the earlier one. |
| `Evidence gate: INCOMPLETE` | `submit` did not satisfy the task's `required_evidence` or `required_proofs`. | `submit` already released the claim and cannot be re-run. Reject with `apply --reject --reason "<text>"`, run `anvil review tasks`, re-claim, and submit again with the missing evidence. |
| `--reject requires --reason TEXT` | You passed `--reject` without `--reason`. | Add `--reason "<text>"`. |
| `expected 'needs_review'` on apply | Task is not in `needs_review` — likely you ran `apply` before `submit`. | Run `submit` first. |

### Abandoning a claim cleanly

```bash
anvil release C9F3A2104 --reason "abandoning, blocked on upstream API"
```

The task returns to `ready` and is immediately claimable by anyone. The reason is recorded on the `claim.released` event so the next claimant has context.

### Force-releasing someone else's claim

```bash
anvil release C9F3A2104 --force --reason "recovery; original actor offline"
```

`--force` bypasses the actor-ownership check and lets you release anyone's `active` claim, or close a `stale` one. A bundle member's claim is the exception: it is released only through its bundle. A stale claim whose task another claim now holds is refused, because releasing it would take the task away from that holder. The original `claimed_by` is preserved on the event for audit.

## What gets recorded

Every accepted mutation runs through the locked, log-first write path: Anvil
assigns the monotonic event id and appends to `events.jsonl`, then applies the
same event to the SQLite projection inside `BEGIN IMMEDIATE`. A post-append
SQLite failure rolls back and is repaired by forward catch-up; the log line is
never discarded. A full claim → ship cycle produces this event sequence:

```text
claim.created      → claim row inserted; task ready → claimed
file_changed       × N (one per recorded edit)
claim.renewed      × K (one per heartbeat)
evidence.submitted → Evidence row inserted; task claimed → needs_review; claim auto-released
task.applied       → task needs_review → accepted → done (or → rejected → drafted)
```

Captured verification commands are not events. They are buffered in
`.anvil/.evidence-buffer/<claim-id>.json` and carried into `evidence.submitted`
as proofs.

This is the audit trail that backs anvil's replay guarantee — see [`../architecture.md#event-log-and-jsonl-replay`](../architecture.md).

## Where to next

- [Full concurrency model and conflict semantics: `../architecture.md#concurrency-model`](../architecture.md)
- [The evidence buffer and how the capture-evidence dispatcher feeds `submit`: `../evidence-buffer.md`](../evidence-buffer.md)
- [Sync state to GitHub Issues: `../github-sync.md`](../github-sync.md)
- [MCP surface for agents: `../mcp.md`](../mcp.md)
- [PRD template and the readiness gate: `../prd-template.md`](../prd-template.md)

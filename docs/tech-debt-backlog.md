# anvil — Tech Debt Backlog

Items deferred from PR-level critic + Greptile reviews. Each entry links the originating PR + finding so the rationale survives. Ordered by priority within section.

**Status legend**: `OPEN` = unaddressed; `TARGETED-PN` = scheduled for Phase N; `DONE` = closed in commit; `MOVED-P9-BACKLOG` = forward-carried into [`phase-9-backlog.md`](archive/phase-9-backlog.md) for v2.x tracking; `MOVED-P11-BACKLOG` = consolidated under a Phase 11 audit finding in [`phase-11-backlog.md`](archive/phase-11-backlog.md).

> **Phase 9 (v1.9.0) status, 2026-05-25.** PR #49 (Phase 8) deferred a
> handful of items that PR #50 (Phase 9) closed: the audit-honesty
> `sync.pull.completed`-vs-`deferred` confusion, the `local_moved`-only
> `in_sync` bug-collapse, and the Phase 7 C2/C3/C4 leftovers. Items
> below carrying `DONE (Phase 9)` were closed in that release. Items
> tagged `MOVED-P9-BACKLOG` are not abandoned — they have moved to
> `phase-9-backlog.md` where they sit alongside the v2.x roadmap
> (Linear/Monday/Jira providers, webhook sync, immediate-apply
> `*_applied` variants).
>
> **Backlog-hygiene pass, 2026-05-26 (post-v1.10.0).** Audited the 18
> remaining `OPEN` items against the current code in `main`. Found that
> CL-1, CL-3, CL-8, CL-11, CL-13, and PS-1 were silently closed during
> the PR #49 / v1.7.1 welder backlog wave (those closures were recorded
> in `CHANGELOG.md` § 1.7.1 but the per-item `Status` lines here still
> said `OPEN`). Updated to `DONE (v1.7.1)` with commit-trail cross-refs.
> Verified the remaining 12 items are still genuine debt — see the
> `**Status**: OPEN` lines that survive this pass. No item was moved to
> `phase-11-backlog.md`; the closest cross-ref is CL-10 ↔ P11-HK-N3
> (capture-evidence pattern set), but those are independent findings
> on the same file rather than the same fix — both stay where they are.

---

## State migration review (PR #259)

### MIG-1 · Concurrent local-to-Git event conversion (HIGH)

**Status**: Implemented for current-engine POSIX local conversion, pending delivery qualification.
Originally deferred from [Copilot review 5847760385](https://github.com/fakoli/anvil/pull/259#pullrequestreview-5847760385).

Conversion introduces a permanent sibling coordination token. Native initialization,
query-only reads, appends and destination replay honor it; waiters that opened the
old log before token creation refuse after acquiring their obsolete lock. The
conversion holds the stable token across full task/bundle custody admission,
backups, atomic log publication and in-place SQLite projection publication.
Retained local backends refuse once the storage fence records Git format.

Conversion is restricted to histories without event-bound PRD lifecycle/lineage,
bundle creation/disposition grants or accepted work (including legacy unbound
acceptance). The ID map does not preserve those authority references or exported
signed event ranges. Admission refuses before a new token, repeats under custody,
and checks the original before-history during resume. Unsupported old pending
conversions stay fenced with all recovery artifacts intact pending an explicitly
reviewed migration/recovery. No reapproval or proof rewriting is performed.
Staged publication digests prove file/projection integrity, not equivalence of
derived authority across an event-ID change.

Destructive local `init --force` joins this boundary before deletion: it validates
paths, creates or reuses the permanent token, drains any earlier event writer and
holds custody through reset and bootstrap. It refuses pending local/event-format
recovery and Git-backed State before changing authority. Local reset discards old
SQLite journals with the database; fresh initialization creates no token. Stop
other clients before a destructive reset: this is not a transactional reset or a
promise that previously retained clients can safely reuse a replaced database.

Raw live database descriptors are isolated in a bounded owned child: closing any
raw SQLite database descriptor in the retaining process can release its POSIX
locks and strand subsequent WAL commits. Schema probes share one cumulative 2s
budget per native open/read; stable copy and fsync owners use a 10s budget. Normal
initialized appends create no inspection process. Failure never falls back to
raw parent-process I/O, and an unreaped worker retains explicit ownership.
Warm backup captures committed WAL rows and the log under native custody, then
uploads only closed private files after releasing that custody. Evidence lookup
propagates database errors; only a genuinely absent evidence row returns None.

A pending marker fences ordinary access after interruption. The native
`migrate-events --to git --resume --yes` command validates State/database/token
identities, all staged file digests and the live before/after projection before
completing publication. Original backups and failed staging evidence remain.
The focused migration tests exercise retained writers, an old-inode waiter,
a new claim during conversion, task/bundle custody disagreement, publication
faults, process death and recovery tampering.

Windows apply/resume refuses before State access: POSIX mode bits do not enforce
private Windows backup ACLs, and no Windows artifact ACL implementation is claimed.
Dry-run inspection and schema-only migration remain available there.

Older engine processes do not implement this protocol and must stop before
conversion; mixed-version concurrent conversion is unqualified. No live State
conversion is part of this repair. Schema-only fleet rollout continues to use
`migrate state`, preserving event bytes. Bounded local fixture timings do not
establish a universal latency target or fleet-scale qualification.

## E13 agent-fleet (PRs #57–#65) — deferred review findings

From the blind opus-level review of the full E13 body. The confirmed findings
were addressed in the hardening PR (#65) — the docstring overclaims were
corrected, the B49 rework-misattribution and strict no-evidence branch were
fixed, B45's flag was marked experimental, and the governor's withhold reason is
now surfaced. Genuinely deferred (need more than a docstring/local fix):

### E13-1 · CommandProof authenticity rests on a trusted hook writer (HIGH)
**Status**: OPEN (docstrings corrected; real hardening deferred). The evidence
buffer (`.anvil/.evidence-buffer/<claim-id>.json`) is a plaintext file the gated
agent can write, and `output_sha256` is recorded but never re-verified — so in a
harness where the agent can write the buffer, a determined agent can fabricate a
passing `CommandProof`. The "observed, not asserted / non-gameable" docstrings
were downgraded to an accurate TRUST BOUNDARY note (models.py / gates.py /
packet_apply._read_command_proofs). Real hardening (any of): (a) the hook writes
the full captured output somewhere `submit` re-hashes against `output_sha256` and
rejects mismatches; (b) an out-of-tree / append-only-by-the-hook buffer; (c) a
trusted out-of-band writer / sandboxed re-execution. All require harness changes
beyond the engine; pick one once the bake-off (B50) shows whether strict-evidence
is being relied on for adversarial (not just honest-but-sloppy) agents.

### E13-2 · MCP `get_next_task` bypasses the B45 ceilings and B49 governor
**Status**: RESOLVED (autonomous-lifecycle-hardening T010). MCP and CLI now use
the same `within_risk_ceiling` helper and `AcceptRateMetrics` calculation at the
same pull boundary. MCP returns the full governor projection even when no task
is offered, so clients can distinguish an empty queue from review saturation or
an actor below the configured floor.

### E13-3 · B45 risk-confirmation source (makes `--max-blast/--max-review-risk` functional)
**Status**: RESOLVED (v0.4.0 T009) — with a documented caveat. The
`anvil review tasks` gate now confirms the engine risk scores on the
drafted→ready promotion, re-emitting `task.scored` with `blast_radius_confirmed`
/ `review_risk_confirmed` set (shared helper `plan.confirm_task_risk_scores`, the
`init --with-sample` seeder mirrors it; a later re-score preserves the flags via
the `_write_task_scored` merge). A ceilinged `next` now returns confirmed
within-ceiling ready tasks instead of an empty queue.

**Caveat (be honest about the semantics):** the readiness gate checks
acceptance-criteria + verification, NOT the risk numbers, so promotion is a
*lightweight acceptance* of the engine's heuristic scores as trustworthy for
ceiling routing — not a per-dimension human risk sign-off. The `blast<=max_blast`
routing still works (high-blast tasks are withheld), but "confirmed" no longer
implies an explicit human verdict on that specific score. A stronger, distinct
risk-review action (e.g. `anvil confirm-risk`) is a possible follow-up if the
lightweight acceptance proves too permissive. End-to-end test:
`test_cli.py::TestReviewTasks::test_review_tasks_confirms_risk_scores_making_the_ceiling_live`.

## B42 Phase 2 finish-gate (PR #48) — deferred review findings

From the PR #48 adversarial review. The MUST (ANVIL_ROOT vs `event.cwd` false-block)
and the SHOULDs (multi-claim coverage, read-time-corruption default-open,
"mirrors exactly" wording) were fixed in the PR. Deferred NITs:

### FG-1 · OpenClaw plugin `index.ts` has no automated test
**Status**: OPEN. The node plugin (`packaging/openclaw/plugin/index.ts`) is a thin
shell-out + JSON→action mapper with no unit test, because CI has no JS toolchain.
Mitigated: the `gate-check --json` single-line-output coupling that `parseEnvelope`
relies on is pinned by `test_json_output_is_exactly_one_line`, and `parseEnvelope`
has a whole-blob fallback. Close by adding a `node:test`/vitest harness (parse +
handler stubs) and a CI step, **or** accept the Python-side contract test as
sufficient.

### FG-2 · `gate-check` opens the backend read-write (idempotent migration)
**Status**: OPEN. `_open_backend` → `SqliteBackend.initialize()` can WAL-write /
apply a schema migration, so the verb is not a pure reader. Wording softened in the
docstring/README ("opening may apply an idempotent migration"). Close by adding a
true read-only/immutable sqlite open path for gate-check if a finalize must never
touch the user's db.

### FG-3 · No real-backend test for continue-with-COMPLETE-evidence
**Status**: OPEN. The real-`SqliteBackend` tests cover block + continue-with-no-
required-evidence, but not "active claim + complete evidence → continue" — awkward
because `submit_completion_evidence` auto-releases the claim (so the steady state
has no active claim). Decision logic is covered by the stub test
`test_continue_when_evidence_complete`.

---

## B44 home-workspace (PR #53) — deferred review findings

### B44-1 · Bare-name workspace residual collision (cross-project)
**Status**: DONE. A pre-existing **bare-name** workspace
(`~/.anvil/workspaces/<basename>/`) used to be honored for any project with that
basename whenever it had a `state.db`, so a second repo with the same name resolved
to the first one's db. `_home_workspace_base` now honors a bare-name workspace only
when `.anvil/workspace-owner.json` (`{"version": 1, "canonical_root": ...}`, a
regular non-link file of bounded size) names the caller's canonical root; anything
else resolves to the hashed key exactly as for a new project. Existing bare dirs
are neither re-keyed nor adopted on first use (both would guess at ownership):
`anvil migrate-workspace --adopt-legacy [--yes]` writes the marker on operator
request and refuses when the workspace is bound elsewhere, its marker is invalid,
or the project already has a hashed-key workspace. The CLI "not initialized"
messages, the SessionStart hint and plain `migrate-workspace` name an unclaimed
bare workspace so a pre-#42 user is not silently stranded. Pinned by
`test_existing_bare_key_workspace_is_honored`,
`test_unmarked_bare_key_workspace_is_not_honored`,
`test_partial_bare_workspace_falls_to_hashed` and
`tests/test_workspace_owner_marker.py`.

### B44-2 · PostToolUse hooks inert under the home-workspace layout
**Status**: DONE / superseded. The active `hooks.json` manifest uses the
shell-free Python dispatcher, whose state resolver supports the default HOME
workspace plus local layout and `ANVIL_ROOT`. The legacy wrappers retain their
local fast-path but are no longer wired; their limitation is compatibility-only
unless a future manifest restores them.

### B44-3 · migrate-workspace copies a live SQLite db without quiescing
**Status**: OPEN (low risk). `migrate-workspace` copies the whole `.anvil/` (incl.
`-wal`/`-shm`) of LEGACY in-repo state. If that legacy db were being actively written
during the (manual, explicit) migrate, the WAL snapshot could be inconsistent. Low
risk depends on the caller stopping legacy writers first. The copy now runs in
a bounded owned child to preserve retained parent SQLite locks; this does not
make a concurrently changing whole tree transactional. Opaque legacy bytes and
sidecars remain unchanged, without current-schema validation or source recovery.
A future consistency protocol must preserve those legacy recovery semantics.

---

## Drift workspace-layout (PR #74) — deferred review findings

PR #74 fixed the overloaded-`state_dir` bug class (drift/doctor resolved
checkout-relative paths against the shared workspace state dir). Two non-blocking
review findings were deferred:

### DW-1 · `_resolve_project_root` takes `cwd` verbatim (subdir footgun)

**From**: PR #74 multi-lens review #5. **Status**: OPEN (low, pre-existing).

Running `drift`/`sync`/`doctor` from a repo SUBDIRECTORY (e.g. `<repo>/bin`) makes
repo-root-relative `likely_files` resolve to `<repo>/bin/bin/src/widget.py` and
false-flag. Pre-existing: the legacy path had identical cwd-relative behaviour, and
`_resolve_state_dir` already requires `<cwd>/.anvil` to exist so local layout was
never run from a subdir either. **Fix**: derive the root via
`git -C <cwd> rev-parse --show-toplevel`, falling back to `cwd.resolve()`.

### DW-2 · `_resolve_project_root` duplicates the `_resolve_base_dir` precedence ladder

**From**: PR #74 multi-lens review #6. **Status**: OPEN (low, no behavioural bug).

`_resolve_project_root` re-implements the explicit-cwd / `ANVIL_ROOT` / `Path.cwd()`
precedence inline (minus the workspace remap), so the two could drift if precedence
ever changes. Kept separate deliberately — collapsing it onto `_resolve_base_dir`
needs a `local_layout: bool` kwarg, i.e. MORE branching, not less. **Fix (optional)**:
add a cross-link comment, or only unify if a third caller appears.

---

## SL-1 (replay integrity) follow-ups

### SL1-RR-1 · A poison canonical line aborts a full replay

**From**: SL-1 Wave 3 critic, surfaced by the replay-equivalence fixture work. **Status**: DONE (branch `feat/anvil-sl1-rr-1-event-sourcing`).

The fix went beyond the original Option A (append-JSONL-only-after-COMMIT). It adopted the **full event-sourced write path**: a decide/apply split (`_check_*` / `_write_*` per action), `append(EventDraft) -> Event | None` as the sole production write entry point, log-as-id-authority via `flock` (closing the PR #41 Critic-3 cross-process id-collision race), append-only `events.jsonl` with a sibling `audit.jsonl` for rejections and idempotent no-ops, and strict no-skip-list replay via `_write_*` only. The design also closed the inverse post-COMMIT audit gap (crash between COMMIT and JSONL write). `apply_event`, `next_event_id`, and `PENDING_EVENT_ID` were removed. Tracked in fakoli-style principle **P4** `open_work` — that open work is now resolved.

---

## Phase 8 / Phase 9 closures (sync + LLM cleanups)

These items came out of PR #49 (Phase 8) critic + Greptile reviews and the
PR #45/47 Phase 7 deferrals; PR #50 (Phase 9, v1.9.0) closed them.

### P9-1 · Audit-event honesty — `sync.pull.completed` emitted on deferred branches

**From**: PR #49 critic CONSIDER #1. **Status**: DONE (Phase 9 T5 — `feat/anvil-phase-9`).

v1.8.0 emitted `sync.pull.completed` for six conflict-resolution branches that did NOT actually mutate local state (`local_wins_deferred`, `remote_wins_deferred`, `prompt_defaulted_to_local`, `prompt_chose_local`, `prompt_chose_remote`, `prompt_skipped`). The JSONL was lying about what happened.

**Fix**: those branches now emit `sync.pull.deferred` (truthful) with the same resolution token in the payload. `sync.pull.completed` is reserved for the four honest cases enumerated in `SyncPullCompletedPayload`'s docstring (clean pull, tombstone, in_sync no-divergence, local-moved-only with paired `sync.push.deferred` hint). 5 new tests in `tests/test_cli_sync.py::TestDeferredConflictBranchesEmitPullDeferred`.

---

### P9-2 · `local_moved`-only path collapsed `sync_state` to `in_sync` instead of `local_ahead`

**From**: PR #49 critic CONSIDER #2. **Status**: DONE (Phase 9 T5).

When the local Task had moved ahead of `last_synced_at` and the remote had not changed, the engine used to set `sync_state="in_sync"` (wrong — the local was clearly ahead). The wrong state meant `anvil sync` (reconciliation) could not surface the task as needing a push.

**Fix**: the branch now sets `sync_state="local_ahead"` and emits a `sync.push.deferred` audit event with `resolution="local_moved_no_push"` so operators can grep `events.jsonl` for tasks awaiting a follow-up `--push`. 2 new tests in `tests/test_cli_sync.py::TestLocalMovedOnlyEmitsLocalAhead`.

---

### P9-3 · `SyncAuditPayload` was a single all-optional model — accepted nonsense payloads

**From**: PR #49 critic + Phase 9 T3 plan. **Status**: DONE (Phase 9 T3).

v1.8.0's `SyncAuditPayload` declared every field as `str | None = None`, so a `sync.batch.completed` event with `strategy="foo"` validated fine (the `strategy` field belongs to `sync.conflict_detected` only). Field-vs-action mismatches were silently accepted.

**Fix**: replaced with a Pydantic v2 discriminated union — one concrete subclass per `sync.*` action, `extra="forbid"` on each, dispatched O(1) on the `action` literal. `ACTION_TO_PAYLOAD` exported for the SQLite dispatcher. Backwards-compatible: the `SyncAuditPayload` name still exists as a module-level type-form (`Annotated[Union[...], Field(discriminator="action")]`). Callers that used `SyncAuditPayload.model_validate(d)` directly migrate to `TypeAdapter(SyncAuditPayload).validate_python(d)` or look up the concrete subclass via `ACTION_TO_PAYLOAD[action]`.

---

### P9-4 · `RecordedLLMProvider.record_key` ignored `max_tokens` / `temperature`

**From**: Phase 7 C2 deferral. **Status**: DONE (Phase 9 T6).

v1.7.0's recorded-provider key was `sha256(system + "\n---\n" + user)` — two recordings produced under different tuning args silently collided. Tests that pre-computed keys against the wrong constant would unknowingly mask real engine drift.

**Fix**: extended signature to `record_key(system, user, *, max_tokens=4096, temperature=0.0)`; canonical hash now folds in `str(int(max_tokens))` and `repr(float(temperature))` as length-prefixed chunks 3 and 4. `repr(float(...))` is the spec-conformant round-trip encoding so `0`, `0.0`, `0.00` all collapse to the same key. 4 new tests in `tests/test_llm.py::TestRecordedLLMProviderKey`; collateral updates to 8 call sites in `tests/test_llm_integration.py` + 1 in `tests/test_cli.py` to pass the correct per-call-site constant (`_SCORE_EXPLAIN_MAX_TOKENS=300`, `_DESCRIPTION_ENRICH_MAX_TOKENS=400`, `_EXPAND_MAX_TOKENS=2000`).

---

### P9-5 · Brainstorm-flow bridge used fuzzy detection

**From**: Phase 7 C3 deferral. **Status**: DONE (Phase 9 T6).

`skills/brainstorm/SKILL.md` had fuzzy prose ("if fakoli-flow seems available") for detecting whether to bridge to `/fakoli-flow:brainstorm`. The detection was non-deterministic across sessions.

**Fix**: explicit `claude plugin list 2>/dev/null | grep -q "^fakoli-flow"` shell check with exit-code-driven branching. Slash-command name corrected to the fully-qualified `/fakoli-flow:brainstorm` (the old `/flow:brainstorm` was a typo that would have broken the bridge invocation when fakoli-flow IS installed). Detection is OPTIONAL — exit non-zero (or missing `claude` binary) falls through to the local interview.

---

### P9-6 · `expand --use-llm` had no `--format prd` UX

**From**: Phase 7 C4 deferral. **Status**: DONE (Phase 9 T6).

`anvil expand T012 --use-llm` printed human-readable per-subtask blocks that the user had to manually translate into PRD `### TXxx` markdown before `prd parse`. The translation step was lossy and error-prone.

**Fix**: added `--format {text,prd}` Typer flag. `--format prd` emits ready-to-paste markdown blocks matching `docs/prd-template.md`'s `## Tasks` schema. `**Feature:**` and `**Priority:**` fields are populated from the parent task's metadata (critic CONSIDER fix — eliminates the manual-edit step). 11 new tests in `tests/test_cli_plan.py` covering both formats + validation + help-text.

---

### P9-7 · Multi-provider config — no way to opt out of every sync provider

**From**: Phase 9 T5 plan. **Status**: DONE (Phase 9 T5).

v1.8.0 had no config knob for narrowing or opting out of the sync provider iteration; the engine always iterated `sorted(PROVIDER_REGISTRY)`.

**Fix**: optional top-level `sync.providers` config key with three-way semantics: absent = registry fallback (v1.8.0 default), explicit list = use it, empty list = opt out entirely. `Config.sync_providers: tuple[str, ...] | None` pins both behaviours; 7 new tests in `tests/test_config.py::TestSyncProvidersConfig`. Documented in `docs/sync-providers.md` § "Per-provider configuration (v1.9.0)".

---

### P9-8 · Two new plugin-owned doc agents — marketplace-scribe + docs-scribe

**From**: User directive in Phase 9 plan T4. **Status**: DONE (Phase 9 T4).

The plugin needed agents specifically for its own documentation maintenance so doc drift could be addressed without pulling in the marketplace-wide `fakoli-crew:keeper` for plugin-internal work.

**Fix**: created `agents/marketplace-scribe.md` (cyan, opus — owns `.claude-plugin/marketplace.json`, root README plugins table, `registry/*.json`) and `agents/docs-scribe.md` (purple, opus — owns plugin `docs/`, `CHANGELOG.md`, `plugin.json.description`). Both defer outward to crew when crew is installed. Color collisions checked vs the existing four agents (planner=white, critic=magenta, sentinel=gray, state-keeper=teal).

---

## Phase 6 Must-Close (Backend Protocol coherence + concurrency)

These three items MUST land in Phase 6 because the MCP server inherits all of them.

### P6-1 · Backend Protocol gaps — three `backend._conn` reach-throughs in cli.py

**From**: PR #41 Critic-2 (architecture). **Status**: DONE (PR #44, feat/anvil-phase-6-prep).

Three CLI callers bypass the Backend Protocol via `backend._conn`:
- `_fetch_recent_events` (cli.py:1388) — used by `show TASK_ID`
- `packet` feature lookup (cli.py:1773) — reads features by positional `row[4]`, fragile to schema changes
- `_fetch_latest_evidence` (cli.py:2195) — used by `apply`

The MCP server will need all three queries. Without Protocol methods, the MCP impl will inherit the same reach-through pattern and the abstraction is dead by construction.

**Fix**: extend `Backend` Protocol with `get_feature(feature_id)`, `list_events(target_id, target_kind, limit)`, `get_latest_evidence(task_id)`. Implement in `SqliteBackend`. Eliminate every `backend._conn` access in `cli.py`.

---

### P6-2 · `next_event_id` race — read-before-lock allows event drop

**From**: PR #41 Critic-3. **Status**: DONE (PR #44, via PENDING_EVENT_ID sentinel pattern).

`next_event_id` is `SELECT MAX(id)` with no lock. Two concurrent processes (CLI + MCP server is the first realistic scenario) can both observe MAX=N, both attempt `INSERT E{N+1}`, and the second's `INSERT OR IGNORE` silently no-ops — event survives in JSONL but missing from SQLite events table. Replay then produces a diverging DB.

**Attempted fix** in PR #41: switch to UUID-based IDs. **Reverted** because:
- Schema CHECK constraint `id GLOB 'E[0-9]*'` rejects hex chars
- ~60 tests hardcode `E000001`/`E000002` sequential expectations

**Proper fix for Phase 6**: generate the ID INSIDE `apply_event`'s `BEGIN IMMEDIATE` transaction. Callers pass `event_without_id` (or a `partial_event` shape); `apply_event` assigns ID inside the lock. Update the schema CHECK constraint if needed (or stay sequential — the inside-lock generation makes sequential safe).

Single-CLI usage is race-free today. The MCP server in Phase 6 is the trigger for actually fixing this.

---

### P6-3 · `TaskStatus.stale` is structurally unreachable

**From**: PR #41 Critic-2. **Status**: DONE (Option A — feat/anvil-phase-6-prep).

`_handle_claim_stale` transitions the task directly from `claimed/in_progress/blocked` → `ready`, bypassing `TaskStatus.stale` entirely. Option A (delete the dead code) was executed:
- `TaskStatus.stale` removed from `models.py` enum
- `task_to_stale()`, `task_stale_to_ready()`, and `_claim_expired()` removed from `transitions.py` and `__all__`
- `stale_count` removed from the `status` command output (`cli/init_status.py`)
- Task lifecycle diagram updated in `docs/specs/2026-05-24-anvil-v0.md`
- Related tests in `test_models.py` and `test_transitions.py` updated
- `ClaimStatus.stale` is intentionally preserved — claims CAN be stale; tasks cannot.

---

## Phase 6 Should-Close (CLI organization + dispatch consistency)

### P6-4 · `cli.py` is 2,499 lines — split into per-command modules

**From**: PR #41 Critic-2. **Status**: DONE (PR #44 — split into 8-module cli/ package).

The file is past the tipping point for a single module. By Phase 8 with `sync`, `replay`, and MCP wiring added, this becomes 4,000+ lines.

**Suggested split** (natural boundaries already visible in the code):
```
cli/
├── __init__.py          # assembles sub-apps; ~60 lines
├── _helpers.py          # _open_backend, _resolve_state_dir, _next_event_id, _reap_stale_claims, _get_project_id
├── init.py              # init, status
├── prd.py               # prd parse, prd review
├── plan.py              # plan, score, expand, review tasks, list, show
├── claim.py             # claim, release, renew, next
├── packet_apply.py      # packet, submit, apply
├── hooks.py             # hook check-claim, hook record-file-change, hook capture-evidence
└── conflicts.py         # conflicts (Phase 6+)
```

Zero runtime risk; pure refactor; do it BEFORE Phase 6 adds MCP wiring.

---

### P6-5 · Event handler dispatch + payload validation centralization

**From**: PR #41 Critic-2. **Status**: DONE (PR #44 — 17 per-action Pydantic payload models + dict dispatch).

`_apply_mutation` has a 17-handler `elif` chain. Each handler signature differs (some take `event_id`, some take `timestamp`, some take neither). Each does ad-hoc `payload.get(...)` validation.

**Fix**: per-action Pydantic payload models (`PrdParsedPayload`, `EvidenceSubmittedPayload`, etc.) validated once before routing. Removes duplicated checks; Phase 8 GitHub-sync event payloads become trivial to add.

---

## Cleanup (any phase; small surface)

### CL-1 · check-claim.sh ignores its own CLI subcommand

**From**: PR #41 Critic-2. **Status**: DONE (v1.7.1 — `hooks/check-claim.sh` now invokes `anvil hook check-claim --file --actor` (the Phase 5 per-file subcommand); coarse status-parse fallback fires only when the CLI is unavailable).

Phase 4 added `cli.py:hook_check_claim` with full per-file `expected_files` checking. `check-claim.sh` was not updated to call it — still uses the Phase 4 coarse "any active claim → warn" approach. Per-file warning logic in CLI is dead from the hook's perspective.

**Fix**: replace count-based logic in `check-claim.sh` with `"$CLI" hook check-claim --file "$FILE_PATH" --actor "$ACTOR"`. Fall through to coarse check only when CLI unavailable.

---

### CL-2 · `--commands` / `--files-changed` comma-split corrupts embedded commas

**From**: PR #41 Critic-1. **Status**: OPEN.

`cli.py:1926`: `commands.split(",")` mangles `pytest --runxfail,foo.py` into `["pytest --runxfail", "foo.py"]`. File paths with commas (legal on macOS/Linux) corrupt similarly.

**Fix**: accept the flags multiple times (`--command CMD` repeatable) instead of comma-splitting. Update execute SKILL.md doc example.

---

### CL-3 · `_reap_stale_claims` swallows `SchemaMismatch`

**From**: PR #41 Critic-3. **Status**: DONE (v1.7.1 — `cli/_helpers.py::_reap_stale_claims` now re-raises `SchemaMismatch` and narrows the swallow to `(StateLocked, TransactionAborted)`).

`cli.py:1413-1427`: bare `except Exception: pass` swallows schema mismatches. A user with an outdated DB sees a confusing secondary error from their primary command instead of the clean SchemaMismatch.

**Fix**: catch and re-raise `SchemaMismatch`; swallow only operational errors.

---

### CL-4 · ConflictGroup records never persisted

**From**: PR #41 Critic-3. **Status**: OPEN.

`infer_all()` produces ConflictGroup records. `plan` counts and prints them. But nothing writes them to the `conflict_groups` table — the table is always empty. The future `conflicts` CLI command will return empty.

**Fix**: in `plan`, emit a `conflict_group.created` event per group; add handler.

---

### CL-5 · `conflicts` command referenced in docstring but not implemented

**From**: PR #41 Critic-3. **Status**: OPEN.

`cli.py:22` module docstring lists `conflicts` as Phase 5. The `@app.command` registration is missing. `anvil --help` lies.

**Fix**: implement the command (depends on CL-4 for actual data).

---

### CL-6 · `anvil evidence attach` references → already replaced

**From**: PR #41 Critic-2. **Status**: DONE (PR #41 fixup commit).

---

### CL-7 · `agents/critic.md` + `agents/sentinel.md` color collisions with fakoli-crew

**From**: PR #41 Critic-1. **Status**: DONE (this PR — state/critic purple → magenta; state/sentinel cyan → gray).

`anvil/agents/critic.md` uses `color: purple` — same as `fakoli-crew:keeper`. `sentinel.md` uses `color: cyan` — same as `fakoli-crew:scout`. When both plugins are installed (the documented expected configuration), the agent picker shows two purple agents and two cyan agents with no visual distinction.

**Fix**: assign distinct unused colors (e.g., `orange` for critic, `yellow` for sentinel).

---

### CL-8 · Double-submit with different evidence_id inserts duplicate row

**From**: PR #41 Critic-1. **Status**: DONE (v1.7.1 — `_handle_evidence_submitted` now rejects double-submit with a different `evidence_id` for the same claim by emitting the established `warn.idempotent_no_op` JSONL tombstone instead of inserting a duplicate row).

`_handle_evidence_submitted` only blocks duplicate evidence_id (via `INSERT OR IGNORE`). If a caller submits twice with DIFFERENT evidence_ids on a task already at `needs_review`, the second INSERT succeeds; two evidence rows now exist for one submission slot. `_fetch_latest_evidence` returns whichever has the later `submitted_at` — non-deterministic when FrozenClock gives both the same timestamp in tests.

**Fix**: pre-INSERT check — if `evidence_id` is new but task is already at/past `needs_review`, reject with a clear error.

---

### CL-9 · `gates._contains_test_keyword` matches `pytest --collect-only`

**From**: PR #41 Critic-1. **Status**: DONE (v1.7.1 — `review/gates.py::_COLLECT_ONLY_RE` word-boundary regex rejects `--collect-only` / `--co`; 6 regression tests in `test_review.py`).

`pytest --collect-only` exits 0 but runs zero tests. A task requiring "test pass" evidence is satisfied by an agent who only collected tests.

**Fix**: exclude `--collect-only` / `--co` patterns in `_contains_test_keyword`.

---

### CL-10 · capture-evidence.sh + gates.py pattern sets are not aligned

**From**: PR #41 Critic-1. **Status**: OPEN.

Hook captures: pytest, ruff check, mypy, npm test, cargo test, bun test.
Gate recognizes additionally: go test, mvn test, gradle test, make test, python -m unittest, pnpm test.

Agent running `go test ./...` gets no capture (hook skips it) but the gate passes the requirement. Reviewer sees PASSED with no evidence for that command.

**Fix**: lift the pattern set into Phase 6 config (`.anvil/config.yaml`); both hook and gate read from one source.

---

### CL-11 · `template.py:374` calls `datetime.now()` directly

**From**: PR #41 Critic-3. **Status**: DONE (v1.7.1 — `planning/template.py::_parse_tasks` now requires a `clock: Clock` parameter; `parse_prd` accepts an optional `clock: Clock` that defaults to `SystemClock()` for backwards compat. CL-11 docstring on `_parse_tasks` makes the contract explicit).

`_parse_tasks` bypasses the Clock abstraction. Parsed task timestamps are not test-controllable without monkeypatching.

**Fix**: pass a Clock parameter through `parse_prd`; default to `SystemClock()` for backwards compat.

---

### CL-12 · `score_all()`, `infer_dependencies()`, `infer_conflict_groups()` dead public API

**From**: PR #41 Critic-3. **Status**: OPEN.

These are in `__all__` but have no callers outside the module. Misleading public surface.

**Fix**: remove from `__all__` (keep callable internally). Or remove entirely if truly unused.

---

### CL-13 · `next_event_id` returns hardcoded `"E000001"` when conn is None

**From**: PR #41 Critic-2. **Status**: DONE (v1.7.1 — `SqliteBackend.next_event_id` now opens with `conn = self._require_conn()`; the docstring explicitly cites CL-13 and explains the silent-collision footgun the change closes).

The other `Backend` methods call `_require_conn()` to raise on uninitialized state. `next_event_id` instead silently returns a plausible-looking ID. A caller invoking it before `initialize()` gets a misleading success.

**Fix**: call `self._require_conn()` first.

---

### CL-14 · `skills/finish/SKILL.md` references nonexistent `review.created` event

**From**: PR #41 Critic-2. **Status**: DONE (this PR — text now describes the actual `task.applied` event semantics).

SKILL.md line 99 states "Two events are appended to `events.jsonl`: `review.created` and `task.status_changed`." Neither is emitted by `apply`; the actual event is `task.applied`.

**Fix**: update skill body to match the implemented event name.

---

### CL-15 · `.evidence-buffer/` directory has no documented contract

**From**: PR #41 Critic-2. **Status**: DONE (this PR — docs/evidence-buffer.md covers format, lifecycle, orphan.json policy, sentinel interaction, cleanup).

Historical discovery: the legacy wrapper and hook subcommand wrote the buffer,
but its lifecycle was undocumented. The active shell-free dispatcher now owns
capture, `anvil submit` reconciles claim-bound records, and `orphan.json`
remains explicit diagnostic data until manually cleaned.

**Fix**: add a `docs/evidence-buffer.md` covering format, relationship to `submit`, sentinel's consume-and-rotate behavior, and rotation policy.

---

### CL-16 · `_handle_claim_stale` task transition skips the `stale` intermediate

**From**: PR #41 Critic-2. **Status**: DONE; resolved via P6-3 (Option A — dead code deleted).

---

## Test Quality (any phase; suite hygiene)

### TQ-1 · `_sqlite_dump` docstring claims user_version filtering; doesn't filter

**From**: PR #41 Critic-4. **Status**: OPEN.

`tests/test_sqlite.py:101-116`. Currently harmless (CPython's `iterdump()` doesn't emit `PRAGMA user_version` today). If that ever changes, all 5 audit-guarantee replay tests flap nondeterministically.

**Fix**: either implement the documented filter or delete the misleading docstring claim.

---

### TQ-2 · `test_replay_includes_claim_stale` skips `prd.reviewed`

**From**: PR #41 Critic-4. **Status**: OPEN.

Tests an invalid state sequence (`prd.parsed → prd.approved` without `prd.reviewed`). If the handler ever enforces a reviewed prerequisite, this test breaks cryptically.

**Fix**: insert the `prd.reviewed` event between parsed and approved.

---

### TQ-3 · Two `unittest.mock.patch` usages on `SqliteBackend` violate the no-mocking rule

**From**: PR #41 Critic-4. **Status**: OPEN.

`test_claims.py:1179-1212` patches `apply_event`. `test_claims.py:1224-1257` patches `list_active_claims` to return a fabricated non-active claim — exercising a defensive branch that can never fire in practice.

**Fix**: replace with real failure injection (e.g., `DELETE FROM tasks` to force the stale handler's task UPDATE to match 0 rows). Or delete the unreachable defensive branch + test entirely.

---

### TQ-4 · `test_init_creates_state_directory` first invoke pollutes real cwd

**From**: PR #41 Critic-4. **Status**: OPEN.

`tests/test_cli.py:37-42`: the first `runner.invoke` runs without `chdir(tmp_path)`, then the result is immediately overwritten. Could create `.anvil/` in the test-runner cwd.

**Fix**: delete the dead first-invoke block.

---

### TQ-5 · `test_version_still_works` hardcodes "1.4.0"

**From**: PR #41 Critic-4. **Status**: DONE (PR #42 fixup — test now imports `__version__` from `anvil`).

Fails on every version bump. Should assert `from anvil import __version__` then `assert __version__ in result.output`.

---

### TQ-6 · `_do_init_and_plan` doesn't assert exit codes

**From**: PR #41 Critic-4. **Status**: OPEN.

`tests/test_cli.py:940-972`. If `prd parse` or `plan` fails, all tests using the helper silently get `task_id = None` and skip the real behavior via vacuous `assert task_id is not None`.

**Fix**: add `assert result.exit_code == 0` after each sub-command.

---

### TQ-7 · Phase 3 CLI tests assert on output strings, not SQLite state

**From**: PR #41 Critic-4. **Status**: OPEN.

`test_plan_generates_features_and_tasks` asserts `"feature" in result.output.lower()`. An implementation that prints "feature not created" would pass.

**Fix**: end each CLI integration test with a direct SQLite row-count assertion.

---

### TQ-8 · `tests/test_sqlite.py` is 3924 lines — split per phase

**From**: PR #41 Critic-4. **Status**: OPEN.

Natural split points already marked with section comments. Split into `test_sqlite_phase2.py` ... `test_sqlite_phase5.py`.

---

## Performance / Scale

### PS-1 · `_check_group_conflicts` has N+1 query

**From**: PR #41 Critic-2. **Status**: DONE (v1.7.1 — `ClaimManager._check_group_conflicts` collapses 1+N round-trips into 2 via a single bulk `list_tasks()` + in-memory `dict[task_id, Task]` lookup; docstring carries the PS-1 reference).

For each active claim, `manager.py:700-720` calls `backend.get_task(active_claim.task_id)` inside a loop. With 10 parallel agents, a claim operation costs 1 + N + N SQL round-trips.

**Fix**: prefetch all tasks for active claims in a single `list_tasks()` call and build a local map.

---

### PS-2 · Snapshots/ directory is dead scaffolding

**From**: PR #41 Critic-2. **Status**: DONE (this PR — `init` no longer pre-creates `.anvil/snapshots/`; the `anvil snapshot` command will create it on first use when implemented).

`init` creates `.anvil/snapshots/`, prints it, preserves it on `--force`. Nothing writes to it. Either implement `anvil snapshot` (a `sqlite3 .backup` wrapper) or stop creating the directory.

---

## Install hardening (Codex-native PR) — deferred review findings

The adversarial review of the install backup/rollback/skills diff confirmed 20
findings; the criticals/highs were fixed in the PR (Codex-native pivot deleted the
TOML splicer; instruction markers anchored; crash-safe + per-project + refcounted
manifest; symlink-safe; atomic restore; pip-read guarded). The lower-severity tail
is deferred here.

### IN-1 · Rollback of a `created` instruction file deletes it without a content check

**From**: install-safety-review #6, re-confirmed HIGH by install-v2-verify #1/#8.
**Status**: DONE (this PR).

Fixed: the manifest now records a per-path `kind` (`config`/`instruction`/`skill`),
and `_rollback` surgically strips only anvil's marked block from instruction files
(wiring up the previously-dead `_strip_instruction`) instead of blanket-deleting.
The user's prose — added before OR after install — survives; the file is deleted
only when stripping leaves nothing. Covered by
`test_rollback_strips_block_from_adopted_instruction_file`.

### IN-5 · Orphan `.anvil-bak` if a crash lands between `_backup` and `_record_writes`

**From**: install-v2-verify #12. **Status**: PARTLY RESOLVED (PR #322). For a JSON
config file, rollback no longer puts an orphaned backup back over a file that has
changed since: it removes only the `anvil` server and keeps the rest. The orphan is
still adopted as the backup on the next run, as described below.

`_track` physically copies `file→.anvil-bak` while building `touched`; if the
process dies before `_record_writes` persists the manifest, the backup is orphaned
(not referenced) and `_backup`'s never-clobber rule pins it as "pristine" on the
next run. Tiny window. **Fix**: sweep orphan `.anvil-bak` files not referenced by
the manifest on the next install/rollback, or record intent before copying.

### IN-6 · A failed Codex native command still exits 0

**From**: install-v2-verify (refuted for the supported path). **Status**: OPEN (low).

The marketplace-source half is DONE (this PR): `anvil install codex` now uses the
public `fakoli/anvil` slug, which resolves for every install method (no dependency
on a local `.claude-plugin/marketplace.json`). Remaining: when a `codex` command
actually runs and fails (returncode ≠ 0), `_run_or_print` shows a `⚠` with detail
but the CLI still exits 0. **Fix**: surface a non-zero exit on a real native-command
failure (while keeping "codex not on PATH → print → success").

### IN-2 · Markers inside a user code-fence are treated as a real block

**From**: install-safety-review #12. **Status**: OPEN (low).

The anchored `_BLOCK_RE` still matches a well-formed BEGIN/END pair even if the user
pasted it inside a fenced code block as documentation. We already refuse on *stray*
or *multiple* markers; a single clean pair inside a fence would still be replaced.
**Fix**: treat any marker occurrence inside a ``` fence as ambiguous → refuse.

### IN-3 · `--rollback` of a JSON/TOML config with no backup is a no-op ("skipped")

**From**: install-safety-review #16. **Status**: OPEN (low).

If a modified config has no usable backup (shouldn't happen — backups are recorded
before writes), rollback reports `skipped` and leaves our server entry in place.
**Fix**: fall back to structural removal of just the `anvil` server key (JSON) /
`[mcp_servers.anvil]` block (TOML).

### IN-4 · Full wheel packaging of `AGENTS.md` + `skills/`

**From**: install-safety-review #9. **Status**: OPEN (low).

`_plan_actions` now *guards* the `<repo>/AGENTS.md` read (a stripped wheel degrades
to "no instruction write" instead of crashing). But a `pip install anvil` wheel still
wouldn't *ship* `AGENTS.md`. Real installs run from the curl'd source checkout, so
this only affects a hypothetical wheel. **Fix**: `force-include` `AGENTS.md` into the
wheel and load via `importlib.resources`. (The old neutral `.agents/skills/` drop —
and its `_skill_pairs` helper — were removed in B38; only the codex `AGENTS.md`
splice still reads a repo file.)

---

## Agent SDK provider (PR #78) — deferred `/code-review max` findings

The agent-sdk default-provider change shipped with a multi-agent review; the
real, in-scope findings were fixed in PR #78. These were deferred (pre-existing,
inherent, or low-value) with rationale.

### AS-1 · `_load_config_optional` silently downgrades a pinned provider on a malformed config

**From**: /code-review max #3. **Status**: OPEN (medium).

When `.anvil/config.yaml` is unreadable/malformed, `_load_config_optional`
warns to stderr and returns `None`; the resolver then defaults to `agent-sdk`,
so a project that pinned `llm_provider: bedrock` (for compliance/data residency)
silently runs against the Claude subscription. Pre-existing: the
swallow-and-return-`None` design predates the agent-sdk flip (before it, the
`None` path env-detected `anthropic` or hard-failed — also not honoring the
pin). **Fix**: on a *malformed* (vs absent) config, fail loudly for LLM
resolution rather than falling through to the default. Broad blast radius
(`_load_config_optional` feeds every command), so deferred from the PR.

### AS-2 · `ClaudeAgentSDKProvider` drops `max_tokens` / `temperature`

**From**: /code-review max #4. **Status**: OPEN (low).

The Agent SDK / `claude` CLI exposes no per-call `max_tokens` / `temperature`
equivalent, so the provider accepts them for `LLMProvider` compatibility but
does not forward them (documented in the class docstring). Output length is
governed by the prompt (e.g. score's "1-3 sentence" instruction) + the
subscription. **Fix (if needed)**: map to `output_config.effort` /
`task_budget`, or formalize the divergence in the `LLMProvider` contract.

### AS-3 · `score --use-llm` emits a per-task fail-open warning when the `claude` CLI is absent

**From**: /code-review max #5. **Status**: OPEN (low).

With the keyless agent-sdk default, `score --use-llm` on a box without the CLI
fails open per task (deterministic scores still written), logging one stderr
warning per task. **Fix**: dedupe to a single warning per run, or short-circuit
the augmentation after the first provider failure.

### AS-4 · thread-offload runs the `claude` subprocess in a worker-thread event loop

**From**: /code-review max #14. **Status**: OPEN (low, defensive).

`_run_blocking_until_complete`'s running-loop fallback offloads
`anyio.run(query(...))` to a `ThreadPoolExecutor` worker; spawning the CLI
subprocess via asyncio in a non-main thread relies on Python 3.11's
`ThreadedChildWatcher` (works on 3.11). The branch is currently reached only by
tests — no in-tree caller invokes `generate()` from inside a running loop.
**Fix (if a real async caller appears)**: verify subprocess spawn under the
worker-thread loop across supported platforms.

---

## VP-1 · `anvil doctor` verification_paths false-positives under a decoupled `ANVIL_ROOT` workspace

**From**: v0.3 T011 follow-up (per-PRD gate session). **Status**: OPEN (low, advisory-only).

`_check_verification_paths` resolves a task's verification-command path tokens
against the "project root" returned by `_resolve_project_root`. With `ANVIL_ROOT`
pointing at a dedicated task workspace decoupled from the code checkout (e.g.
`~/.anvil/releases/anvil-v0.3`), `_resolve_project_root(None)` returns that
workspace dir, which contains no `bin/` or `tests/` — so EVERY path token is
flagged "does not resolve from the project root" (false positive). The cwd-aware
`cd bin && …` fix landed this session makes the check correct when project_root
IS a checkout; this is the orthogonal "state dir != checkout" gap (same class as
PR #74). **Fix**: give doctor a real checkout signal distinct from the state-root
`ANVIL_ROOT` (resolve the nearest git checkout from cwd, or add `--checkout`), and
resolve verification/likely-files paths against it. Until then the warning is
advisory and harmless.

---

## Closed in PR #41 fixup commits (for reference)

- DONE · Greptile #1: `_is_pr_related` bare "pr" substring
- DONE · Greptile #2: capture-evidence.sh 8 python3 spawns → 1
- DONE · Greptile #3: `packet --format json` echoes JSON not markdown
- DONE · Greptile #4: `_fetch_latest_evidence` datetime parsed 3x → 1x
- DONE · Critic-1: `task.applied --reject` auto-promote to drafted
- DONE · Critic-3: `warn.idempotent_no_op` replay crash
- DONE · Critic-3: `release()` double-emit destroying evidence
- DONE · Critic-3: `claim()` double-emit
- DONE · Critic-3: capture-evidence.sh `datetime.utcnow()` deprecated
- DONE · Critic-2: `evidence attach` ghost command
- DONE · Critic-4: 3 hook tests with always-passing assertions (+ exposed a real heredoc/pipe bug in capture-evidence.sh)

## Native web legacy layout selection (PR #257)

**Status**: DEFERRED. The default web reader deliberately clears inherited `ANVIL_STATE_LAYOUT` and uses canonical HOME-workspace state; local-only legacy `.anvil` projects require an explicit trusted reader that sets its own local layout. If both layouts exist, HOME wins. Native per-repository layout selection is outside this read-only foundation; actual HOME-workspace projects are qualified, and no automatic migration or fallback is authorized.

## Native web custom catalog custody (PR #257)

**Status**: DEFERRED. Custom catalog files and their containing paths must be trusted and protected against replacement because reader argv is executable operator configuration. Final-file mode checks and atomic writes do not establish owner/parent custody. Managed deployment must enforce private owner inputs under protected directories; broader custody validation is outside this qualified read-only foundation. This is not authorization for HTTP-supplied commands or untrusted catalogs.

## Backend read methods are unserialized across threads (PR #282)

**Status**: DEFERRED. `SqliteBackend.append()` now serializes its own pre-lock reads, but public read methods (`get_feature`, `get_task`, `get_claim`, `get_latest_evidence`, and the rest) still run on the one shared `sqlite3` connection without the in-process lock. Threads that share a backend and call them while another thread appends can get `InterfaceError`, or a row belonging to another statement; on Python 3.14 eight threads running the full workflow-task lifecycle (`create_workflow_task`, claim, submit, apply) failed in roughly one iteration in six, first at `get_feature` under `_ensure_workflow_feature`. No shipped code path shares a backend across threads today (the MCP server opens one per tool call; the runner and fan-out are sequential), so this affects tests and embedders. **Fix**: take `_proc_lock` in the read methods or give each thread its own connection, then extend `tests/test_workflow_fanout_concurrency.py` to the full lifecycle.

## Drain-loop skeleton does not detect non-command evidence requirements (PR #292)

**Status**: DEFERRED. `packaging/loops/ci-drain.sh` hands in command proofs and changed files only, and its pre-submit check reads `required_command_proofs` from `anvil evidence-preflight`. The preflight reports legacy `required_evidence`, non-command `required_proofs` (`diff`, `link`, `assertion`) and `artifact_assertions` as a fixed `unassessed` list rather than per task, so a task that requires any of them passes the check, is submitted, and is then refused by `apply --approve --strict`; the script exits 1 with the task in `needs_review`. The script's comments and the loop guide say the `submit` line must be extended for such tasks. **Fix**: read the task's `verification` block from `anvil next --json` before claiming and stop there when it lists a requirement the body does not supply, or have the preflight report those requirements per task. Raised by Codex on PR #292.

## Sibling probe budget is checked only between git passes (PR #308)

**Status**: DEFERRED. `_probe_siblings` in `bin/src/anvil/cli/merge_check.py` gives the sibling pass of `anvil merge-check` a 60-second budget (`_SIBLING_BUDGET_SECONDS`) but reads the clock only before it starts work on a branch: before the textual probe and, since PR #309, before the shared-surface pass. Nothing stops a pass that is already running. `probe_conflicts` in `bin/src/anvil/git_ops/freshness.py` makes two git calls (`rev-parse`, then `merge-tree`), each bounded only by the 10-second `_GIT_TIMEOUT_SECONDS`, so a probe that starts just inside the budget can finish about 20 seconds past it. It bites a caller that wraps `merge-check` in its own timeout sized to the documented 60 seconds, on a repository where git is slow. The overrun is bounded and the pass is advisory, so the cost is a late answer, never a wrong one. **Fix**: pass the deadline down to `_run_git` so each call gets the smaller of the git timeout and the time left, or document the budget as 60 seconds plus one pass.

## Expired claims that were never reaped are probed as siblings and count toward the cap (PR #308)

**Status**: DEFERRED. `_sibling_branches` in `bin/src/anvil/cli/merge_check.py` takes its candidates from `SqliteBackend.list_active_claims()` (`bin/src/anvil/state/sqlite.py`), which returns every claim whose status is `active` without reading `lease_expires_at`; the protocol docstring in `bin/src/anvil/state/backend.py` promises a non-expired lease. An expired lease keeps the status `active` until a command that reaps stale claims runs (`_reap_stale_claims` in `bin/src/anvil/cli/_helpers.py`), and `merge-check` does not reap. Until then the dead claim's branch is probed, can be listed as a conflict, and takes one of the 20 places (`_MAX_SIBLINGS`, filled in task-id order), so a live claim with a higher task id can be cut off as truncated. Confirmed by moving one claim's `lease_expires_at` into the past: its branch was still probed, and with the cap lowered to one it took the only place. The list is advisory, so nothing is blocked by it. **Fix**: skip claims whose lease has expired in `_sibling_branches`, and make `list_active_claims` and its docstring agree.

## Base fetch in `merge-check` can stall on a credential prompt (PR #308)

**Status**: RESOLVED (PR #318) for git's own prompt: `_run_git` in `bin/src/anvil/git_ops/freshness.py` now sets `GIT_TERMINAL_PROMPT=0`, and the fetch against a remote that answers 401 returns at once. A prompt that ssh itself shows for an SSH remote is not controlled by that variable and can still hold the fetch for the timeout; that case is unverified. As recorded before the fix: `_run_git` in `bin/src/anvil/git_ops/freshness.py`, which PR #308 made the one git runner for `merge-check`, starts git with the caller's environment unchanged. The read-only runner of the same name in `bin/src/anvil/git_ops/worktree.py` sets `GIT_TERMINAL_PROMPT=0`; this one does not, and redirecting standard input, which it does, is not enough, because git asks for credentials on the controlling terminal. `resolve_base` runs `git fetch origin --quiet` through it. When `origin` wants credentials that no helper supplies, an interactive `anvil merge-check`, or the merge gate of `anvil apply` (on unless `merge_check` is `off`), which shares the base probe, shows git's `Username for ...` prompt, waits out the 10-second git timeout and falls back to the local base with the reason `fetch failed (timed out)`. Reproduced on Linux with a pseudo-terminal and a local server that answers 401; with `GIT_TERMINAL_PROMPT=0` in the environment the same call returned at once with git's own message. The stall is bounded by the timeout, and the fallback is the same one an offline project gets. **Fix**: build the environment as the other runner does, or share one runner between the two modules.

## Shared-surface pass reads two diffs without re-checking the sibling budget (PR #309)

**Status**: DEFERRED. `_probe_siblings` in `bin/src/anvil/cli/merge_check.py` checks the 60-second sibling budget once before it calls `_shared_surfaces` for a branch. `_shared_surfaces` then reads the sibling's changed files and, when both branches touched the same surface, the files that differ between the two tips: two `git diff` calls with no check between them and no deadline passed in, each bounded only by the 10-second git timeout. A pass that starts just inside the budget can run about 20 seconds past it when both diffs succeed, and about 40 when the second one fails: on a non-zero exit `_diff_paths` in `bin/src/anvil/git_ops/freshness.py` asks `missing_ref_reason` about each of the two refs, two more git calls under the same timeout. This is the same kind of limit as the textual probe's, recorded above for PR #308, with a longer worst case, and it bites in the same case: slow git under a caller's own timeout. The automated reviewer raised it as optional. **Fix**: the deadline passed down to `_run_git` that is proposed there covers both, provided the calls `missing_ref_reason` makes take it too.

## Pinned test collection in the Windows timing script is out of date (PR #309)

**Status**: RESOLVED (PR #354). `TIMING_EXPECTED_NODE_COUNT` and `TIMING_EXPECTED_NODE_IDS_SHA256` in `scripts/windows_pytest_timing.py` are updated to the current collection (`219` tests across `tests/test_git_ops.py` and `tests/test_reconciliation.py`), and `tests/test_windows_pytest_timing.py` runs a live `pytest --collect-only` check that fails if future changes cause the pin to drift. Historical note: `scripts/windows_pytest_timing.py` previously pinned `167` tests when the two files held `168` before PR #308 and `205` as of PR #314, with only synthetic-id coverage in `tests/test_windows_pytest_timing.py`.

## Sidecar safety check: its Windows branches are untested and unverified (PR #310)

**Status**: DEFERRED. `_regular` in `bin/src/anvil/cli/local_event_repair.py` decides for `init --force`, `restore`, event-format migration and `repair local-event` whether a state file or SQLite sidecar (`-wal`, `-shm`, `-journal`) is safe, absent or refused. Two of its Windows behaviours rest on reasoning alone. The clause that refuses a reparse point (`st_file_attributes & FILE_ATTRIBUTE_REPARSE_POINT`) is never true in the suite: no test hands `_regular` an `lstat` result that carries `st_file_attributes`, and the two tests that fake a reparse point (`tests/test_projection_repair.py`) exercise the separate check in `bin/src/anvil/cli/repair.py`. And PR #310 counts a regular file with a link count of zero as absent, on the reading that `lstat` reports zero where it cannot open an entry; whether a sidecar whose deletion is pending takes that path or raises `PermissionError` is unverified on Windows. `_regular` catches only `FileNotFoundError`, so a `PermissionError` would bring back the spurious `force initialization refused` that the PR removed (shown on Linux by making `lstat` raise). **Fix**: add a test that feeds `_regular` a reparse-point result, and settle the delete-pending case on a Windows machine before choosing whether that error means absent or refused.

## `anvil restore` ends in a traceback when its path check refuses or cannot read a file (PR #310)

**Status**: RESOLVED (PR #318, PR #324). A refusal by the check (`_Refusal`) ends in one `Error: restore refused: ...` line and exit 1 (PR #318), and an `OSError` from the underlying `lstat`, such as `PermissionError`, ends in one `Error: restore cannot check ...` line and exit 1 (PR #324). As recorded before the fixes: `restore` in `bin/src/anvil/cli/backup.py` calls `_require_safe_restore_paths` at its start and again inside `_publish_restore`, but the only exception it handles is the storage client's. The refusal the check raises on purpose (`_Refusal`, for example `unsafe recovery artifact` for a symlinked `state.db-wal`) and any `OSError` from the underlying `lstat` both escape: the command exits 1 with a Python traceback instead of an `Error:` line. The other users of the same check handle both; `init --force` prints `force initialization refused: ...`, and `migrate-events` and `repair local-event` report a refusal. Reproduced on Linux with a symlinked sidecar, and with `lstat` made to raise `PermissionError`. The live state is not touched in either case, because every check runs before publication. **Fix**: catch `OSError` and `RuntimeError` around the checks in `restore` and print a one-line refusal as the other commands do.

## `init --force` deletes a database that another process still has open (PR #310)

**Status**: DEFERRED. `_initialize_project_state` in `bin/src/anvil/cli/init_status.py` unlinks `state.db`, its sidecars and `events.jsonl` after `_force_initialization_lock` has taken the state-operation token and drained writers holding the event-log lock. Neither step notices a process that only has the database open, such as a long-lived reader. On Linux the reset succeeds and that process is left on the removed file: with one connection held open across `anvil init --force`, the path pointed at a new inode, a fresh connection saw the new project, and the held connection went on returning the old project's rows from a file with no name left. On Windows deleting an open file is normally refused, which would end the reset with an unhandled `PermissionError` at the first unlink; that is unverified on Windows. PR #310 and PR #311 closed the two sidecar races and left this one. **Fix**: decide the contract first: refuse the reset while another process has the database open, or document that processes holding the state open must be restarted after a forced init. Refusing needs a lock that every backend connection holds for its lifetime: SQLite's own locks do not show an idle connection, so an exclusive lock taken before the unlink would succeed beside one.

## Unconditional database-file deletes: changed edge cases and thin tests (PR #311)

**Status**: DEFERRED. PR #311 replaced "look the file up, then delete it" with `Path.unlink(missing_ok=True)` in `SqliteBackend._remove_db_files` (`bin/src/anvil/state/sqlite.py`, shared by the four replay paths) and in the forced-init reset in `bin/src/anvil/cli/init_status.py`. Three edge cases changed with it; the changelog does not mention them and no test covers them. A dangling symlink at one of the paths used to be skipped, because `os.path.exists` follows links, and is now removed; only the replay paths can reach this, since forced init refuses a symlinked state file first. A path whose parent is not a directory, and a missing file on a read-only filesystem, used to count as absent and now raise (`NotADirectoryError`, and `OSError` with `EROFS`), because `missing_ok` suppresses `FileNotFoundError` only. All three were observed on Linux, the last two on the delete call itself and not through a command; they are unverified on macOS and Windows. The tests are narrow in two ways. The fixture `sidecars_found_then_gone` in `tests/test_db_file_removal.py` patches only `os.path.exists` and `Path.exists`, so a regression that guards the delete with `lexists`, `isfile` or a `stat` call would pass. And no test puts a real `-wal` or `-shm` file beside the database and asserts that a replay or a forced init removes it; only the rollback journal has such an assertion, for forced init, in `tests/test_event_format_migration_safety.py`. **Fix**: plant each sidecar and assert it is gone afterwards, model the race at the delete itself (a file every lookup finds but whose removal raises `FileNotFoundError`), and say in the changelog which errors now surface.

## `replay_to_event_id` has no caller outside the test suite (PR #311)

**Status**: DEFERRED. Two of the four delete sites PR #311 changed belong to `SqliteBackend.replay_to_event_id` (`bin/src/anvil/state/sqlite.py`), which is also declared on the backend protocol in `bin/src/anvil/state/backend.py`. A search of the repository finds no production caller. Under `bin/src/anvil` the name appears only in its own definition, its two private helpers (`_replay_to_event_id_under_lock`, `_replay_to_event_id_git`) and their error messages; nothing in `scripts/`, `packaging/` or `benchmarks/` uses it; and no CLI command or MCP tool reaches it, since `anvil replay`, `anvil restore` and `anvil doctor` all go through `replay_from_empty`. It is called from six test modules (`tests/test_replay_equivalence.py`, `tests/test_git_events.py`, `tests/test_prd_source_provenance.py`, `tests/test_db_file_removal.py`, `tests/test_event_format_migration_safety.py`, `tests/test_local_event_recovery_guard.py`) and described in `docs/specs/2026-06-22-multi-prd-revisable.md` as the way to rebuild state as of an earlier PRD revision. So it is a tested entry point that nothing ships: about 230 lines with their own git-backed variant, which every change to replay has to keep in step. **Fix**: either expose it (a bounded `anvil replay`) or remove it with its tests and the protocol method; decide before the next change to the replay paths.

## CI type check covers three files and does not load the strict settings (PR #311)

**Status**: DEFERRED (also noted in the #305 audit; CI workflow changes remain maintainer-owned). The CI step "Enforce total planning and scoring types" in `.github/workflows/ci.yml` runs mypy from the repository root on `bin/src/anvil/mcp_server.py`, `bin/src/anvil/planning/scoring.py` and `bin/src/anvil/cli/plan.py`. The project's `[tool.mypy]` table, with `strict = true`, is in `bin/pyproject.toml`, and there is no mypy configuration at the root, so the step runs with mypy's defaults (its verbose log says `Config File: Default`) and passes. Run from `bin`, where the table is found, the same three files report 9 errors, all in `mcp_server.py`. The rest of the engine is not type-checked in CI: with mypy 2.1.0 on this branch, `bin/src/anvil` reports 249 errors in 47 of its 141 files under the defaults and 361 errors in 58 files under the strict table. Files changed by PRs #308 to #312 are among them; under the strict table `_sibling_branches` in `bin/src/anvil/cli/merge_check.py`, for one, is reported for its unannotated `backend` parameter. New code can therefore add type errors without a check failing, and the step enforces less than its name says. Closing the gap means clearing the 9 strict errors in the listed files and choosing how the remaining ones are tracked, by a per-module list or by a count that may only fall; how the step is then configured is left to the maintainers.

## Windows CI runs a hand-kept list of test files that new files do not join (PR #311)

**Status**: DEFERRED. Linux CI runs the default suite across all test files (200 as of PR #314), but the Windows jobs run named tests only. The "Run Windows delivery partition" step in `.github/workflows/python-tests.yml` lists 24 files and three single tests; the `windows-focused-checks` job in `.github/workflows/ci.yml` adds `tests/test_git_ops.py`, `tests/test_reconciliation.py`, `tests/test_windows_pytest_timing.py` and one class from `tests/test_cli.py`; the dependency-floor job runs one selection from `tests/test_install_manifests.py` and two whole packaging test files, `tests/test_release_artifact_contract.py` and `tests/test_installed_wheel.py`. A file that nobody adds to a list never runs on Windows. All three test files created by PRs #308 to #314 are missing: `tests/test_surface_key.py` (PR #309), `tests/test_db_file_removal.py` (PR #311) and `tests/test_observed_files.py` (PR #314). So are three existing files those PRs extended, `tests/test_local_event_repair.py` (PR #310), `tests/test_install.py` (PR #312) and `tests/test_jev.py` (PR #313), and the merge-check sibling tests that PR #308 and PR #309 added to `tests/test_cli.py`, which lie outside the one listed class; the additions those two PRs and PR #314 made to `tests/test_git_ops.py` do run. It matters most for PR #310 and PR #311, whose fixes turn on file removal and `lstat` behaviour that differs on Windows and has so far run on Linux only. Until tests are selected by rule and not by name, the author of a PR that adds or extends a platform-sensitive test file has to add it to a list by hand, and nothing reminds them.

## A forced release recorded before the guard still replays to a task that is `ready` under an active claim (PR #319)

**Status**: DEFERRED. PR #319 refuses `anvil release <claim> --force` for a stale claim when another active claim holds the task. The guard is in `_check_claim_released` in `bin/src/anvil/state/sqlite.py` on purpose; `_write_claim_released` is unchanged so that logs written before the guard replay as they did. The cost is that an event log which already holds such a release still rebuilds to the bad state: the task is `ready` while another claim on it is `active`, so the holder cannot submit and nobody else can claim. Two ways to get such a log remain: it was written by a version before PR #319, or, with git-backed event storage, two clones each recorded a valid event (a re-claim in one, a forced release of the old claim in the other) and the merged log holds both. The second route can also leave two `active` claims on one task. `anvil doctor` has no check for either state, so a project in it is not told. The check also reads the holder before the write lock is taken. `_check_claim_stale` and the rest of `_check_claim_released` read that way too, while `_check_claim_created` and `_check_claim_renewed` take the lock (`BEGIN IMMEDIATE`) before they read; no failure from that was produced. The merged-log route was read from the code, not reproduced. **Fix**: add a `doctor` check that reports a task that is `ready`, or held twice, while a claim on it is `active`, with the release command that clears it; then decide whether replay should skip the task update when another active claim holds the task.

## `anvil bundle create` checks its members before expired claims are reaped (PR #324)

**Status**: RESOLVED (PR #332). `anvil bundle create` and the MCP `create_bundle` tool now run the stale-claim detector before they look at the members, and the pinned test counts four commands. The four lists that name the commands and tools running the detector (two in `docs/mcp.md`, two in `docs/architecture.md`) name it since PR #334; the two one-line summaries that name kinds of path and not commands (the introduction of `docs/mcp.md` and the note in the task lifecycle diagram of `docs/architecture.md`) are unchanged. As recorded: `bundle claim`, `bundle renew` and `bundle release` run the stale-claim detector first, and `tests/test_bundle_cli.py::test_bundle_lease_mutations_run_stale_reaper` pins exactly those three. `bundle create` (and the MCP `create_bundle` tool) does not, and `_check_bundle_created` refuses a member task that has an `active` claim or that belongs to a bundle that is still active. A claim or bundle whose lease has expired keeps its `active` status until some command reaps it, so `bundle create` can refuse members that are in fact free, and succeeds if the user first runs any command that reaps (`anvil next`, `anvil claim`, `anvil release`). Found while reviewing PR #324 and reproduced: `bundle create` refused a member whose claim had expired but had not been reaped, and succeeded after `anvil next`. **Fix**: call the detector at the start of `bundle create` and its MCP tool, and extend the pinned test to four commands.

## The web console answers "could not be confirmed" for a duplicate close with no target (PR #332)

**Status**: RESOLVED (PR #334). The endpoint now refuses, before dispatch and with `invalid_request`, a duplicate close without a target, a target given with another resolution, and a close without a resolution (which met the same catch-all); `tests/test_web_actions.py` covers the three. As recorded: found in the review of PR #332. The web console's action endpoint has fixed messages of its own for a close that the closure model would refuse: a close with no reason answers `reason_required`, and one with an unknown resolution answers `invalid_request`. A close with resolution `duplicate` and no duplicate target is not caught by those checks. It reaches the closure model, whose validation error falls into the catch-all at the end of `main` in `bin/src/anvil/web_actions.py`, and the answer is `outcome_unknown`: "The result could not be confirmed. Refresh and inspect the task before trying another change." Reproduced through the endpoint; the task was unchanged. The cost is a user sent to inspect a task for a result that is in fact known. **Fix**: refuse a duplicate close without a target, and a target given with any other resolution, before dispatch, with `invalid_request` as for the other field errors.

## Orphan-task advice from `anvil plan`: four cases the corrected messages still miss (PR #323)

**Status**: PARTLY RESOLVED (PR #333). The first three gaps below are closed. `orphan_prune_advice` counts the duplicate-closure reference and words it as lasting while the closing task is in state. It walks the orphans in the order a forced run deletes them, so it still offers `--prune-force` when the closed duplicate is itself an orphan that is deleted before the task it points at, and names the task as held when the order is the other way round (the first version of PR #333 said "cannot be deleted" in both orders; its review ran the first and the forced run deleted both). The state layer's own refusal of such a delete names the task and says to put it back in the PRD source. `plan --json` and the MCP `plan_tasks` refusal carry the claim id beside each orphan that has an active claim; the CLI's JSON message also carries the release hint. For a bundle member the hint says that releasing the coordinator claim releases the whole bundle. `tests/test_cli.py` has one case per record kind (claim, evidence, bundle membership, duplicate closure, and a claim together with a duplicate closure), each with and without a second orphan for the "After that" clause, and one that removes a closed duplicate and its target in one edit, in both orders. Still open: the fourth gap (a second refusal at parse time), and the order dependence described below, which needs a decision on whether a forced run may delete a closed duplicate together with the task it points at; the advice reports that order and does not change it. On the order itself, the note below says the listing came back in creation order: in the runs made, the rows of a group came back by status first and then in creation order, which is what an unsorted query answered from the `(prd_id, status)` index gives. One thing the new wording leaves rough: when the orphan a closed duplicate points at is itself still in `proposed`, `drafted` or `ready` status, the advice names it although the list above the advice shows only the orphans past `ready`. As recorded: PR #323 made `anvil plan` say which orphan tasks cannot be deleted and what to do instead. A review of that change found four smaller gaps. First, an orphan that another task was closed as a duplicate of is still offered `--prune-force`, which the state layer then refuses ("task is referenced by an audited duplicate closure"); `orphan_prune_advice` in `bin/src/anvil/planning/_plan_helpers.py` counts claim, evidence and bundle rows as protecting a task but not that reference. For such an orphan still in `proposed`, `drafted` or `ready` status, `plan` is refused, with or without the flag, with that state-layer line alone and no advice to put the task back in the PRD source (reproduced). The protection lasts only while the task that was closed as the duplicate is itself in state: once that one has been pruned, the target is deleted like any other orphan. When both are removed from the source in one edit, the forced run's outcome depends on which delete comes first. Orphans still in `proposed`, `drafted` or `ready` status are deleted before those past `ready` (`build_prune_event_drafts`); within each group the order is the one the task listing returns, which its query does not sort (in the runs made it was the order the tasks were created), and each delete is checked after the one before it. A target still in one of those three statuses is therefore checked while the closed duplicate is still in state, and the run is refused (reproduced with a `ready` target, whichever of the two has the lower id). When the target is itself past `ready`, the forced run deleted both when the duplicate had been created first and was refused when the target had (reproduced, including a duplicate with the lower id that was created second). The documentation and skills name this protection since PR #325; the tool's advice does not. Second, `plan --json` and the MCP `plan_tasks` tool give the advice without the claim id that the text output prints beside each task. Third, for a task that is a bundle member the advice says to release its claim and names the coordinator claim, without saying that this releases the whole bundle. Fourth, putting a task back in the PRD source can meet a second refusal at parse time when the same edit also re-adds a requirement id that was superseded; the advice is still right for the task, but the user gets a second error to work through. `tests/` does not pin the "After that, --prune-force deletes the other orphan(s)" clause or the bundle and evidence rows in the protected set. **Fix**: add the duplicate-closure reference to the protected set, carry the claim id in the JSON error detail, say "releases the bundle" for a member, and add one test per row kind.

## The `v0.6.27` tag and the changelog disagree about the release (PR #311)

**Status**: PARTLY RESOLVED (PR #337). The published release is the record that cannot change, so the changelog was corrected to it. The `v0.6.27` release was published on 2026-12-05 from the tag on `aacecc9`; the `[0.6.27]` heading now carries that date. Nine entries that stood under `[Unreleased]` describe changes that are in the tagged tree and were moved into `[0.6.27]`: the four that were under `[Unreleased]` at the tag, and five that PR #303 added afterwards about code the tag already held (`anvil install antigravity`, the `anvil-state` command name, the **Anvil State** naming, the fix for a deleted enrolled clone, and the `ci-drain.sh` fix). Still open: nothing checks that a release tag and its changelog heading agree; that check belongs in `scripts/release.py` or a test beside it. As recorded: `CHANGELOG.md` heads the release `## [0.6.27] - 2026-11-16`. The `v0.6.27` tag is a lightweight tag, with no date or message of its own, on commit `aacecc9`, which was committed on 2026-12-05, nineteen days later. At that commit the changelog already had entries under `## [Unreleased]`, so the tagged tree contains changes the changelog does not count as part of 0.6.27. Checked with `git log -1 --format=%ai v0.6.27` and against the tag on `origin`. The clone used was shallow, so the commit that was current on 2026-11-16 could not be read, and whether the tag was moved or first created late is not known. It matters to anyone who builds or bisects from the tag, or who reads the changelog to learn what a tagged version contains; PRs #308 to #312 all add to the same `[Unreleased]` block, so the next release inherits the question of where 0.6.27 ended. **Fix**: decide which record is authoritative before the next release and correct the other; then have `scripts/release.py`, or a test beside it, check that a release tag and its changelog heading agree.

## `anvil install`: the closing line and flag handling miss two cases (PR #312)

**Status**: DEFERRED. PR #312 made the last line of `anvil install <harness> --write` follow what the run left behind, with the aim that the rollback hint appears exactly when `--rollback` has something to act on. Two cases in `install` (`bin/src/anvil/cli/install.py`) fall outside that. First, the line is chosen from what this run recorded (`touched`, `native_cmds`, `native_package`), not from the stored install record. For `pi`, a run that finds no package to deliver (no local checkout and no `ANVIL_PI_PACKAGE`) records nothing and deliberately keeps an earlier record; it ends with `# Nothing was written.` although `anvil install pi --rollback` still acts on that record and runs `pi remove` for it. Second, `--write` and `--rollback` are accepted together: the rollback branch runs first and returns, so the command undoes the install, exits 0 and never says that `--write` was ignored. Both were reproduced through the CLI. Neither loses data; the cost is a user told the opposite of what the command can do or did. **Fix**: choose the closing line from the stored record as well as from the run, and refuse the two flags together with exit code 2, as the command does for its other unusable flag combinations.

## A leftover `.anvil-bak` file is adopted as the backup and restored on rollback (PR #312)

**Status**: PARTLY RESOLVED (PR #322). For a JSON config file, `install --rollback` now compares the live file, less the `anvil` server, with the backup; when they differ it removes only that server and keeps the rest, so a leftover is no longer put back over the user's config. A leftover that cannot be read as a JSON object is kept and its path printed, unless the config holds nothing but anvil's server (or only what a fresh install writes), in which case it is put back whole. A leftover is also put back whole when the config is empty, or when it differs from the config only in a server table that is not an object. A leftover that holds the very `anvil` server the install recorded is taken for anvil's own and is not put back. One that holds a different `anvil` server has that server put into the config, because rollback cannot tell it from a server the user had before the install; rollback prints a note when it puts a server back, and when a copy put back over an empty config holds one. A backup that goes back whole prints no note unless the file was empty: when the backup holds an `anvil` server that is not the one the install wrote and nothing else has changed, it goes back with that server in it, as before the fix. Rollback compares with the server install recorded before it wrote (`entry` in `~/.anvil/install-log.json`); a record made by an earlier version has none. For such a record a server of that name in the backup always counts as the user's: the backup goes back whole when nothing else changed, and the server is put back otherwise. A backup taken while anvil was already installed then leaves anvil's server in the file, as before the fix; taking the server now in the file as a stand-in was tried and lost a user's own server that had been put back after the install. For a config file that several projects' installs share, the recorded server is the last writer's. Still open: `install --write` adopts the leftover and reports `Backed up originals to <file>.anvil-bak` although the run copied nothing, and rollback deletes the leftover afterwards (when it could be read), so a leftover that was the true original from a lost record is gone once the server has been removed. When the config file itself can no longer be read as a JSON object, rollback reports `skipped` and drops the install record while anvil's server is still in the file; the note tells the user to remove it by hand or to put the kept backup back, and a later `--rollback` has nothing recorded to act on. This includes a file that install's own write cut off (a full disk or a file-size limit met part way): the earlier rollback put the backup back over it, and this one leaves the cut-off file and the backup for the user. A server table or an `anvil` entry that was JSON `null` before the install is read as absent, as the merge reads it: when the file was edited afterwards, rollback rewrites it without that `null` and removes the backup (the automated review of PR #322 pointed this out; a `null` holds no server, so nothing configured is lost). As recorded before the fix: `_backup` in `bin/src/anvil/cli/install.py` never overwrites an existing `<file>.anvil-bak`, so that the first copy stays the pre-install original across re-runs. It applies the rule even when the install manifest has no record for the file, which is the case for a backup left by an earlier install whose record is gone, or for any file that happens to carry the name. `install --write` then records the leftover as this install's backup, the closing line from PR #312 reports `Backed up originals to <file>.anvil-bak` although this run copied nothing, and `install --rollback` restores it. Reproduced with a config file and an unrelated `.anvil-bak` beside it: rollback replaced the user's config with the leftover's contents and deleted the leftover, and the content the file had before the install was kept nowhere. The opposite choice is not safe either: a leftover can be the true original from a lost record, and overwriting it would destroy that. **Fix**: when a backup exists that the manifest does not know, stop and ask the user to move it, or back up under a name that cannot collide, instead of adopting it silently.

## Deadline tests: loosened bounds miss a single slow run, and three older tests keep narrow margins (PR #313)

**Status**: DEFERRED. So that one pause no longer fails them, the deadline tests in `tests/test_jev.py` now allow each run 2.5 s (half of a 5-second stall) and require only the fastest of several runs to finish within 0.25 s: four runs with a 50 ms budget in `test_deadline_kills_and_reaps_stalled_http_repeatedly`, three with 10 ms in `test_spawned_worker_success_and_startup_timeout_are_reaped`. That catches an engine that overruns every time, but a regression that slows some runs, or all but one, to as much as 2.5 s passes. `test_client_startup_stall_is_bounded_before_request_started` has one run, so 2.5 s is its only bound for a 50 ms budget. The new `test_start_notice_racing_the_deadline_is_still_reported` checks what the report says but puts no bound on elapsed time and does not assert that the worker was reaped. Three tests elsewhere keep the kind of fixed bound that PR #313 removed here; timed on an idle Linux machine, `test_trial_uses_one_shared_worker_cleanup_allowance` (`tests/test_benchmark_runner.py`) asserts `0.4 < elapsed < 0.75` and takes about 0.55 s, `test_crash_claim_sqlite_operations_obey_absolute_deadline` (`tests/test_benchmark_engine.py`) asserts under 0.5 s and takes about 0.12 s, and `test_schema_mismatch_probe_timeout_is_typed_and_bounded` (`tests/test_cli.py`) asserts under 0.5 s and takes about 0.01 s. PR #313 measured one garbage-collection pause at 139 ms, so the first, with 0.2 s to spare, is the likeliest to fail on a loaded runner; none failed during this check. **Fix**: bound the median of the repeated runs and not only the fastest, give the start-notice test an elapsed bound and a reaped-worker assertion, and widen the benchmark-runner bound or drive it from a controlled clock.

## Observed-files report: symlinked paths inside the repository, and thin tests around the checkouts tried (PR #314)

**Status**: DEFERRED. `_project_relative` in `bin/src/anvil/cli/packet_apply.py` turns a full path given to `submit --files-changed` into the name git uses by trying the path as written, then its fully resolved form, against the current checkout and the checkout the claim records. Two shapes still come out with a different name from git's and so appear under both "reported but not changed" and "changed but not reported" for an honest report: a path that goes through a symlinked directory inside the repository (the path as written matches the checkout first, so the link is never resolved), and a tracked symlink reached through a symlinked prefix (resolving the whole path follows the link to its target, while git names the link). The report is advisory and stores nothing, so the cost is a misleading line, not a wrong decision. Three smaller gaps came out of the same review: no test fails when the current checkout is dropped from the list of checkouts tried; the fallback for older claims that carry no git metadata is untested; and for a claim made with `--worktree` the recorded checkout is the worktree, so main-checkout paths reported for such a claim are matched from the main checkout only, which the reference's phrase "the checkout the claim was made in" does not make clear. Relative spellings that climb out of a subdirectory project (`../`) are compared as written. **Fix**: resolve the parent directory of the reported path and keep its last component, try that spelling first, and add one test per shape; pin the current checkout with a `--worktree` claim that reports main-checkout paths.

## Commands that take state from `ANVIL_ROOT` but do part of their work in the shell's directory (PR #315)

**Status**: DEFERRED (hook dispatchers resolved in PR #345). PR #315 documented this split rather than changing it, because which behaviour is intended is a maintainer decision. With `ANVIL_ROOT` set and no `--cwd`, state is read from the project `ANVIL_ROOT` names, but `anvil submit` reads the claim gate's artifacts from the current directory, `anvil apply` runs its merge check and its claim gate there, and `anvil merge-check` runs its git checks there; `anvil run-workflow` runs step proof commands in the current directory even when `--cwd` is given. In a check made while writing the help text, `apply --approve` run from an unrelated directory reported "not a git repository" for the merge check and judged a claim proven from an artifact that existed only in that directory. The hook-dispatcher gap was resolved in PR #345: `_has_any_anvil_state` in `bin/src/anvil/cli/hooks.py` now delegates to `_resolve_state_dir` so `check-claim`, `record-file-change`, `capture-evidence`, and `heartbeat` honor `ANVIL_ROOT` consistently with `detect-state`. **Fix**: decide whether a decoupled state root is meant to carry the project directory with it; if it is, resolve the working directory for these gates with `_resolve_project_dir`, as the observed-files report in the same commands already does, and add a test per command that runs from a second directory.

## One agent-prompt instruction and the hidden `--cwd` options were left out of the text pass (PR #315)

**Status**: PARTLY RESOLVED (PR #324). The state-keeper prompt and its packaged copy now check with `anvil status` instead of looking for `.anvil/`, and tell the agent to read the state directory from the `Path:` line of `anvil status` wherever the prompt says `.anvil/`. The prompt's other sentences still spell the directory `.anvil/` (the report directory, the evidence buffer, the database and the event log), and it globs `packets/*.md` relative to the working directory. The hidden `--cwd` options still carry no help string. As recorded before the fix: PR #315 corrected other sentences in `agents/state-keeper.md` and its packaged copy, but the prompt still tells the agent to confirm that an in-repository `.anvil/` directory exists and to stop when it does not; with the default home-workspace layout there is no such directory in an initialized project, so an agent that follows the prompt literally stops on a healthy project. About thirty `--cwd` options that are hidden from `--help` carry no help string at all, so the corrected wording from PR #315 reaches only the options that already had one. PR #315 changed neither. **Fix**: have the state-keeper prompt resolve the state directory through `anvil status` (as the `state-ops` skill already describes) instead of looking for `.anvil/`, and give the hidden options the help sentence the visible `--cwd` options carry.

## Release and backup commands: four cases left after the second small-fix pass (PR #324)

**Status**: PARTLY RESOLVED (PR #327, PR #330). The first three cases below are fixed: `BundleManager.release` returns whether it released anything, both commands print and report from that (`"released"` in `--json`), and an unknown `s3_profile` ends in one `Error:` line. The fourth was reproduced with root's override of permission bits dropped (PR #334) and is wider than recorded. Three conditions were run, each in a scratch project with no durable store configured. With the state directory itself not searchable (local layout), `anvil backup` and `anvil doctor` end in a `PermissionError` traceback; `status`, `list`, `next` and `packet` print one line, but a misleading one (`[schema_probe_failed]`, "database schema unknown is unknown", with advice to retry or upgrade); `restore` prints one line that names the permission error. With the workspace directory that holds the state directory not searchable (default layout), `backup`, `status`, `list`, `next`, `packet` and `doctor` each end in a `PermissionError` traceback and `restore` prints one line. With the state directory searchable but not writable (local layout), `status`, `list`, `next` and `packet` end in an `OperationalError: attempt to write a readonly database` traceback; `backup` and `restore` stop at their durable-store check ("durable_store is not configured") and `doctor` prints its report. Handling these per command would repeat one guard in every command; one handler at the command-line entry point would change what every command does on a permission error, which is a decision and is left open. Review of PR #327 found three more; PR #330 fixed two of them and one related case. The MCP `release_task` tool with `target_kind="bundle"` returned `released=true` without looking at what `BundleManager.release` returned; when another command ended the claim between the tool's check and its call, it reported a release that did not happen. It now answers "No active bundle claim found", as for a plain repeat. A malformed `AWS_ENDPOINT_URL_S3` raised a bare `ValueError` from the storage client; it is now the one `Error:` line. And `anvil release <coordinator-claim-id>`, when nothing was released, read the claim again by bundle id and so could name another claim's status; it now reads the claim the id names. Still open: `anvil release <coordinator-claim-id> --json` on a repeat carries no claim status and echoes a `reason` that was never recorded (the task-claim branch of the command has no status key either; add one to both if a script needs it). Also still open, and reachable only through a hand-written `bundle.status_changed` event back to `planned` (no command writes one): a bundle can then hold an old ended claim and a newer active one, and `anvil release <old claim id>` releases the newer claim, because `BundleManager.release` takes the bundle's current claim; the fix is to refuse or answer "nothing left" in the command when the claim the id names is not active. As recorded: PR #324 made `anvil bundle release` say that there was nothing left to release when the coordinator claim was no longer active. Four neighbouring cases were found in its review and left alone, because they lie outside the files that change declared. First, `anvil release <coordinator-claim-id>` (the bundle branch of `release` in `bin/src/anvil/cli/claim.py`) still prints `Released bundle claim '<id>'.`, and `"released": true` with `--json`, when the claim was released or stale before the command ran. Second, `anvil bundle release --json` returns the same envelope for a release that happened and for a repeat; the claim's `status` field reads `released` in both, so a script cannot tell them apart. `BundleManager.release` in `bin/src/anvil/bundles/manager.py` knows which it was (the state layer reports the repeat as a no-op) but returns nothing. Third, with `durable_store: s3`, `boto3` installed and an `s3_profile` that does not exist, `anvil backup` and `anvil restore` end in a `ProfileNotFound` traceback; only the missing-`boto3` case prints one `Error:` line. Fourth, `anvil backup` ends in a traceback when the state directory cannot be searched (`PermissionError`); a `config.yaml` that alone cannot be read is already reported in one `Error:` line. None of these changes state: the cost is a wrong or unreadable last line. **Fix**: have `BundleManager.release` return whether it released anything and let both commands print and report from that (a new JSON key is an additive change); catch the storage client's configuration errors where `_make_store` builds the client; and give `backup` the same one-line `OSError` handling `restore` has.

## `anvil sync --fix` removes an orphan worktree with `--force`, and decides by branch name (PR #321)

**Status**: DEFERRED, needs a maintainer decision. `_fix_orphan_worktree` in `bin/src/anvil/sync/reconciliation.py` runs `git worktree remove --force <path>`, and `anvil sync` prints the same command as the suggestion. `--force` is what lets git remove a worktree that has modified or untracked files, so work left uncommitted in a worktree whose claim was released or went stale is deleted by `anvil sync --fix --yes` with no warning that the worktree was dirty. The sibling fix for an orphan branch runs `git branch -D`, which drops unmerged commits from the branch list the same way. PR #321 stopped two checkouts from being reported at all: the main working tree, and any checkout in which the scanned state records a `--shared-tree` claim. What is left is decided by branch name alone: any other linked worktree on an `agent/t...` branch with no active claim on its task is treated as anvil's leftover, whether or not a claim ever recorded that path as its worktree. One case where that is wrong was reproduced: with the in-repository `local` state layout each checkout has its own state, so a shared-tree claim made in a linked worktree is recorded only there, and a scan from the main checkout still reports that worktree and `--fix` removes it. With the default layout both checkouts share one state and the worktree is not reported. A checkout moved with `git worktree move` after its shared-tree claim no longer matches the recorded path and is reported again, in either layout. In the other direction, a worktree anvil created for a claim is no longer reported once a `--shared-tree` claim has been made inside it and the scanned state records that claim, so that leftover stays until it is removed by hand. **Fix**: decide whether `--fix` should remove a worktree with uncommitted changes at all (the cautious form is to drop `--force`, let git refuse, and report the refusal with the path), and whether a worktree should be reported only when a claim in the state recorded it as its own (`worktree_path`), which would also close the `local`-layout case.

## A checkout whose directory name ends in a space is read under a cut-off path (PR #321)

**Status**: PARTLY RESOLVED (PR #329). Claim planning (`_git_value` in `bin/src/anvil/git_ops/worktree.py`), `repository_top` in `bin/src/anvil/git_ops/freshness.py` and the scan's `_git_list_worktrees` now cut only the line ending, in one change, so the recorded path and the scanned path are both the real one: a `--shared-tree` claim in a worktree whose name ends in a space is planned for that worktree, and `anvil sync --fix` removes a leftover in such a directory and not the worktree of the shorter name beside it (both covered by tests with the sibling pair). A claim made before this change recorded such a checkout under the cut name; the scan therefore also counts a listed worktree as the user's own when its path, cut the old way, is a recorded shared-tree target (covered by a test). The cost is the old behaviour for a leftover that stands beside one of the user's own checkouts under that checkout's name plus white space: with a shared-tree claim recorded for `own`, or with the main checkout at `own`, a leftover worktree in `own ` beside it is not reported (reproduced for both; the code before this change did not report it either). One more case concerns only a workspace that an earlier version is run on after this one: a claim this version makes in `own ` beside `own` records `own `, and after that claim was released the earlier version's `anvil sync --fix` removed the sibling `own` (reproduced; it is the earlier code's defect, met through a path it never recorded itself). Still open, on purpose: `_git_common_dir`, `_git_dir` and `canonical_git_root` keep cutting git's answer. Together they give the root that names the workspace the state lives in. For a main checkout whose own name ends in a space that root has always been the repository's common directory, and for a repository made with `git init --separate-git-dir` into a directory whose name ends in a space it has always been the cut path; reading either exactly would move such a project's state to another workspace (an earlier version of the change did that for the second layout, found in review; `tests/test_git_ops.py` now pins both roots). The price is that a claim made in such a main checkout is still refused: with `dirty_shared_tree` while it has uncommitted files and `worktree_topology_invalid` once it is clean, where it was `caller_dirty_unavailable` before (reproduced, with and without `--shared-tree`; with `--worktree` the code is `worktree_topology_invalid` whether or not there are uncommitted files). A claim in the `--separate-git-dir` layout is refused with `worktree_topology_invalid`, as it was before. `_git` in `bin/src/anvil/roots/registry.py` and the source-identity probe in `bin/src/anvil/build_identity.py` also still cut their answers; neither feeds a path comparison that removes anything. **Fix for the rest**: give the planner the exact root while the workspace key keeps the one it has, or migrate the workspace of such a project. As recorded before the fix: several places cut white space off the end of a path git prints. `_git_list_worktrees` in `bin/src/anvil/sync/reconciliation.py` strips each line of `git worktree list --porcelain`. Claim planning reads git's answers through `_git_value` in `bin/src/anvil/git_ops/worktree.py`, which strips both ends, and `_git_common_dir`, `_git_dir` and `canonical_git_root` in the same file strip git's path output as well. For a checkout whose directory name ends in a space, the path is read without the space. The effects below were reproduced. In the scan: a leftover worktree in such a directory is reported under the cut-off path; `anvil sync --fix` fails on it on every run when that path is no worktree, and when a sibling directory of the cut-off name is a worktree, the suggested `git worktree remove --force` names the sibling and `--fix` removes it, uncommitted files included. In claim planning, for `anvil claim --shared-tree` run in a linked worktree whose name ends in a space: the claim is refused with `caller_dirty_unavailable` ("Worktree dirtiness is unknown") when the cut-off path is absent or is a directory that is no git checkout, and with `worktree_topology_invalid` when it is an unrelated repository. When the cut-off path is a worktree of the same repository, the clean-tree rule is applied to that sibling and not to the caller: a sibling with an uncommitted file refuses the claim and names the sibling's file, and a clean sibling lets the claim through, with the sibling's path recorded as the target and the branch switched in the caller's checkout, even when the caller has an uncommitted file. Run in a main checkout whose name ends in a space, the claim is refused with `caller_dirty_unavailable` when the cut-off path is absent and with `worktree_topology_invalid` when it is a linked worktree of the same repository. The automated review of PR #321 pointed out the scan's stripping. Removing it was tried and taken out again within the PR: with the scan alone corrected, the clean-sibling claim case ends with `anvil sync --fix` removing the checkout the `--shared-tree` claim was made in, because the path recorded for it is the sibling's; with the scan and the planner cutting the same way, the recorded and the scanned path agree and neither checkout is reported. **Fix**: stop the stripping in all of these places in one change (remove only the line ending), so that the recorded path and the scanned path are both the real one, and cover the sibling pair with a test.

## A committed `local`-layout state checked out with line-ending conversion refuses claims (PR #321)

**Status**: DEFERRED. With the in-repository `local` state layout a project can commit its `.anvil/` directory. The claim gate compares the PRD source byte for byte with the bytes that were approved. When git converts line endings at checkout (`core.autocrlf=true`, the default of Git for Windows), a second worktree or clone of that repository gets a `prd.md` whose bytes differ, and `anvil claim` there is refused with `prd_source_unapproved` ("canonical PRD source changed after approval") until the PRD is parsed, reviewed and approved again. Seen on the Windows CI jobs in a test of PR #321, which commits the state and checks it out in a linked worktree, and reproduced on Linux by setting `core.autocrlf` to `true` in the test repository; the test now turns the conversion off. The default home-workspace layout keeps state outside the repository and is not affected. **Fix**: decide whether the approval hash should be taken over text with normalised line endings, or whether `anvil init` with the `local` layout should write a `.gitattributes` entry that stops git converting the state files.

## `anvil install`: what the hardening pass left (PR #331)

**Status**: DEFERRED. PR #331 made `anvil install` refuse a JSON config in which a key appears twice, turned these failures into one `Error:` line (a file that is not UTF-8 text, a config that cannot be read or whose directory cannot be searched, a directory at the config path, a failed write during the install or the rollback) and stopped the merge from escaping text outside ASCII. Four smaller points were left, and the review of the change added the four at the end. First, `--rollback` still reads the live config with the ordinary JSON reader: when the user adds a second key of the same name to the file after the install and the file counts as edited, rollback rewrites it with the last value only, as the merge used to. Refusing there needs the "left as it is" path to be worked through for the backup as well: a backup from an install made by an earlier version can itself hold a repeated key, and reading that one strictly would turn a byte-for-byte restore into a partial one. Second, an existing but empty `opencode.json` is filled with the server table alone, while a missing one also gets the `$schema` line; seeding the empty file the same way would make rollback see an edit where there is none. Third, the config is written in place: a write that fails part way leaves a cut-off file (the backup is kept, and the new error line names `--rollback` when the install was recorded). Fourth, the new error for a failed write names the path the operating system reports, which for a failed backup copy can be the backup's path and not the config's. From the review: backup copies are made before the install record is saved, so when the record cannot be saved (the directory that holds it is read-only, for example) the copy stays beside the config and no rollback knows about it; the error line says so, and the next install takes that copy for its backup. The refusals for a file that is not UTF-8 text, cannot be read or is a directory do not name the `anvil mcp-config` command the other refusals name. The dry run still reports "would write" for a directory at the `AGENTS.md` path (reproduced with `anvil install codex`). The merge writes text outside ASCII as that text even where the user's file had it as an escape, so an escaped invisible character (a line separator, for example) comes back as the raw character. **Fix**: give rollback its own strict read of the live file only; write through a temporary file and rename it; save the record before the first backup copy, or remove a copy this run made when the record fails.

## The tracked-config check: what the hardening pass left (PR #338)

**Status**: DEFERRED; the first point needs a maintainer decision. `_tracked_by_git` in `bin/src/anvil/config.py` names each enclosing repository to git explicitly (`--git-dir`, `--work-tree`) and takes only exit status 1 together with git's "did not match" message for the path as "not tracked". These points were left. **Ownership.** Git applies its ownership rule (`safe.directory`) only when it searches for a repository, so that rule no longer takes part in the check: an untracked project config in a checkout owned by another user is honoured, where git's refusal used to make it count as tracked (run as root against a checkout owned by another uid). Git then also reads that repository's own config and index, which its rule avoids; in the review, settings there that name a command did not run during the check. The earlier refusal was a side effect and held only while a `.git` entry was present; whether a project config in a directory another user owns should be trusted at all is a separate question, and it is open. **Failing closed.** It also reaches an untracked config: when git is not installed, or a `.git` entry above the file cannot be read as a repository (a worktree whose main repository is not there, a damaged or empty `.git` directory), the three settings are ignored and the note says git could not say. The way out is the global config or the environment. **Links.** A link is asked about by its path, and git also matches a path as the directory part of the files below it: an untracked config reached through an operator's own link counts as tracked when that link stands where the checkout tracks files (run with a checkout that tracks `.anvil/prd.md` and an operator link put at `.anvil`). A home directory that is itself a repository and tracks `~/.anvil` as a link makes the home-workspace config count as tracked, by the rule that a tracked link is repository content. Both err towards refusal. On Windows a directory junction is not a symbolic link to the check, so it is walked as a plain directory. **Platforms.** The change was run on Linux with git 2.43 only; the match without regard to case is covered by a stand-in file on a case-sensitive volume, and macOS and Windows volumes were not run. **Tests.** Part of `_GIT_REDIRECTING_ENV` is belt and braces: with the repository named on the command line, a test fails only when `GIT_INDEX_FILE` or `GIT_LITERAL_PATHSPECS` is left in the environment; the other names are removed without a test that depends on it. The 5-second timeout is covered by a simulated one only, and no test depends on the limit of 40 links. **Fix**: decide the ownership question (the cautious form is to treat a checkout git itself would refuse as tracked, at the cost of one more git call per enclosing checkout); for a link, read the listed entries and count only one that is the link itself; run `tests/test_config_repository_controlled.py` once on a macOS and a Windows volume; and pin or drop the list entries no test depends on.

## `migrate-workspace` and a tracked config: what the fix left (PR #339)

**Status**: PARTLY RESOLVED (PR #352). `anvil migrate-workspace` now writes the copy of a git-tracked legacy `config.yaml` without `llm_allow_api: true`, `custom_base_url` and `custom_api_key_env` (`strip_operator_only_settings` in `bin/src/anvil/config.py`), because the home workspace counts as the operator's own configuration. PR #352 resolved **The loader's own cost** by routing YAML config reads and event-storage config reads through the bounded loader with size/alias/nesting caps, and added the level-33 `{k: *a}` nesting test (closing the mutant noted in PR #342 review). These points remain open. **Earlier migrations.** A workspace migrated by a version before the fix keeps the settings that were copied then, and nothing detects it: the workspace holds no record of where its config came from. The CHANGELOG tells the operator to look. **The rewritten copy.** When settings are held back, the copy is written from the parsed mapping with `yaml.dump` using a custom safe dumper (`_ExactDumper`, not `yaml.safe_dump`), so comments, key layout, anchors nothing refers to and the `cross_prd_guard` spelling of that file are not kept; the legacy file keeps them. **A tracked config that cannot be checked.** A tracked config that is larger than 131072 characters, is nested deeper than 32 levels, uses a YAML alias or cannot be loaded as a YAML mapping stops the whole migration (`migration_failed`, the dry run included), and so does one that sets one of the settings and cannot be written back without them (a non-empty `!!omap` or `!!pairs` value, a `!!set` whatever it holds, more than 1048576 characters, or a write that fails, as for an integer longer than the interpreter's digit limit lets it print); the operator has to change the file or move it aside. Those three value types are the ones review and random testing found to read back changed; what is written is not compared with what was read. The limits are constants in `bin/src/anvil/config.py`. Size, nesting and aliases are refused also in a tracked config that sets none of the settings. Copying the rest of the directory without the config was not built. **Only these settings.** Every other setting of a tracked config is copied as before. The rule covers the settings the loader already refuses to take from a tracked file; whether further settings should stay behind was not looked at. **Windows.** The new refusal of a path that is still not absolute after the working directory is joined to it was reasoned with `PureWindowsPath` and not run on Windows, where it applies (a path relative to another drive's current directory); its test replaces `Path.is_absolute` on POSIX. **Fix**: if earlier migrations matter, have `anvil doctor` compare a home-workspace config that sets one of the settings with a tracked legacy config beside the project and say so; run the tracked-config tests once on Windows and add a case for the drive-relative path there.

## Worktree setup: what the first version left (PR #340)

**Status**: DEFERRED. The `worktree_setup` config block (`bin/src/anvil/git_ops/worktree_setup.py`) prepares a worktree that `anvil claim` creates and the throwaway worktree of `merge-check --run-checks`. These points were left. **No strict mode.** A failed setup never fails the claim, the answer issue #301 suggested; a flag or config key that refuses and releases the claim instead was not built, and nothing has asked for it. **Future approval hardening.** Requiring an explicit approval step before running `worktree_setup.commands` was noted as later hardening when PR #340 landed. **Fixed timeout.** Each command has a ceiling of 10 minutes that cannot be configured. **Not applied everywhere.** Worktrees made by `anvil roots claim` and claims made by `anvil run` get no setup; both are documented as limits. **Bare repos with linked worktrees.** `setup_source_root` documents support assumptions around bare repositories with linked worktrees, where claims cannot currently be made. **Separate Git dir source selection.** With a separate Git directory, `anvil merge-check --run-checks` executed inside a claim worktree reads its setup sources from that worktree (copies such as `.env` apply, while symlinks such as `node_modules` that resolve outside the source root are skipped), which is undocumented. **Signal restoration window.** Read from code, not triggered in tests: a `Ctrl-C` arriving between the two handler restores in `_signals_held` can leave `SIGTERM` bound to the holding handler when the host process had registered its own handler. **A second `worktree_setup` key.** In a tracked config that holds the key twice, the last one decides. When that one has no `commands`, `anvil migrate-workspace` holds nothing back and copies the file byte for byte, the text of the earlier block included; that text stays without effect as long as the file is read the same way. **`merge-check` prints no warning for a refused entry.** `anvil claim` prints a `Warning:` for a `copy` or `link` entry that was refused; `merge-check --run-checks` lists it under `skipped` in the record and nowhere else. **Processes that leave the group.** A timeout or an interruption kills the command's process group (on Windows, its process tree). A process that detached is not reached, and a kill of anvil that cannot be caught leaves the running command behind with nothing enforcing its timeout. Documented as limits. **`exit -N`.** A command ended by a signal is reported as `exit -N` with the signal's number, not its name. **What a command writes is not checked.** The reference says to keep it git-ignored. **Earlier migrations.** A workspace that a version before this change migrated from a tracked config keeps what was copied then, a `worktree_setup` block included, and it counts as the operator's own (see the entry for PR #339). The CHANGELOG tells the operator to look.

## Shared-claim guard and two-checkout shared claim test gaps (PR #341)

**Status**: DEFERRED. Follow-ups from the PR #341 separate-Git-dir claim review: the shared-claims-only guard (`not isolated and canonical_target.exists()`) on the recorded path has no unit test covering it directly, and two checkouts sharing one Git directory can each accept a `--shared-tree` claim.

## Release tooling checklist and tag/changelog checks (PR #336, PR #337)

**Status**: DEFERRED. Three maintenance gaps around release packaging: `scripts/release.py` (or a contract test beside it) should verify that a release tag and `CHANGELOG.md` heading date/version agree (`[0.6.25]` is dated one day before its release); `scripts/release.py`'s docstring omits `packaging/antigravity/plugin.json`, `docs/mcp.md`, and `describe.py`, while `CLAUDE.md`'s versioned-files list includes `docs/mcp.md` and omits `packaging/antigravity/plugin.json` and `describe.py`; `packaging/pi/anvil-pi/package.json` stays at `0.1.0` intentionally because it is versioned separately.

## Command contract, MCP, sync, planning, and evidence follow-ups (PR #345–#354)

**Status**: DEFERRED. Non-blocking findings recorded during the #305 audit and PRs #345–#354:

- **`anvil submit --prd` (#355):** Support `--prd` / `ANVIL_PRD` on `anvil submit` (deferred beyond the frozen `0.6.28` CLI contract when `anvil bundle create --prd` qualification landed in PR #354).
- **Hook dispatcher tests (PR #345):** `_has_any_anvil_state` delegates to `_resolve_state_dir`, but no unit test explicitly exercises the default home-workspace layout branch inside `_has_any_anvil_state`.
- **MCP `renew_claim` details (PR #346):** The pre-existing bundle branch of `renew_claim` in `bin/src/anvil/mcp_server.py` (and `docs/mcp.md`) clamps sub-minute `extend_seconds` values up to `1.0` min; parse-error warnings on corrupt project configs mention `"review tier derived from built-in defaults"` even when emitted during `renew_claim`; sub-minute / non-60s `extend_seconds` and corrupt-config fallbacks were verified by code inspection rather than parameterized tests.
- **Verification-profile separate-Git-dir path (PR #347):** `_check_live_profiles` in `bin/src/anvil/state/sqlite.py` accepts `canonical_root == selected.common_dir` on standard repositories too (harmless while `common_dir` and target validation still run); the separate-Git-dir end-to-end tests exercise `submit`/`apply` on non-bundle task routes only.
- **GitHub sync conflict states and docs (PR #349):** `tests/test_cli_sync.py` lacks an explicit unit test for `SyncState.conflict` when only one side moved; the `### Resolution token vocabulary` table in `docs/github-sync.md` omits `remote_wins_pending` and `conflict_pending`; pre-existing `_bump_mapping_state` and `_apply_remote_to_local` calls omit `prd_id=existing.prd_id`.
- **`anvil plan` re-plan score preservation tests (PR #350):** `tests/test_cli_plan.py` lacks explicit test cases covering incoming non-empty `Score` replacement, preservation of `*_confirmed` flags across unchanged re-plans, and `task.expanded` re-upsert behavior.
- **Observed changed files on evidence (PR #353):** `tests/test_observed_files.py` covers skipped observation collection on the CLI submission path, without a separate MCP-specific skipped-collection test over the shared helper.
- **Bundles `--prd` edges (PR #354):** Pre-existing `mcp_server.py` `create_bundle` forwards `prd_id` to `BundleCatalog.create` without `canonical_prd_id`; pre-existing `cli/bundle.py` does not catch `PrdAmbiguityError` in `--json` mode when a whitespace `--prd` falls back to an ambiguous multi-PRD database.

## Config safety and installer hardening follow-ups (PR #348, PR #351, PR #352)

**Status**: DEFERRED. Non-blocking findings from recent hardening passes:

- **`anvil install` symlink checks (PR #348):** `tests/test_install.py` tests leaf symlinks before dry-run/write, without a case for a symlinked parent directory; `install()` in `bin/src/anvil/cli/install.py` wraps `_plan_actions()` (which calls `_link_refusal`) in `except (OSError, ValueError)` rather than catching `RuntimeError` if a platform raises `RuntimeError` on symlink loops, and the `write=True` `_link_refusal` check runs outside that `try`/`except`; `bin/src/anvil/cli/install.py` has 2 pre-existing mypy errors; `--rollback` does not re-run `_link_refusal` on stored paths.
- **Repository-controlled config key filtering & cross-platform volumes (PR #351):** `tests/test_config_repository_controlled.py` does not parameterize `load_config` alongside `strip_operator_only_settings` or test non-string `durable_store` values; `_merge_jev` duplicates `_merge_worktree_setup`; an unstripped default `jev.api_key_env: TYPESAFE_API_KEY` in a tracked config can still override a custom global value back to default. Case-insensitivity coverage in `tests/test_config_repository_controlled.py` has been tested via stand-in files on Linux and still needs execution on real macOS APFS and Windows volumes.
- **Bounded YAML config loader (PR #352):** `_save_settings` in `bin/src/anvil/cli/jev.py` enforces `_MIGRATED_CONFIG_READ_LIMIT` against raw UTF-8 byte length rather than decoded character length as `_read_bounded_yaml_file` does, and literal `<<: {k: 1}` merges without YAML aliases remain linear under `SafeLoader`.

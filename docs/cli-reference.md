# CLI reference

> **Audience:** users running `anvil` day-to-day — flags, exit codes, and command behavior.

> CLI: 102 executable leaf commands.

> Single-page reference for the `anvil` CLI, including the milestone bundle and
> coordinated-root lifecycles. The most-used lifecycle
> commands get full Synopsis/Flags/Exit-codes treatment below;
> [Additional commands (index)](#additional-commands) covers the rest with a
> one-line entry each. For narrative context on common workflows, see
> [`how-to/getting-started.md`](how-to/getting-started.md),
> [`how-to/authoring-a-prd.md`](how-to/authoring-a-prd.md),
> [`how-to/claiming-and-shipping-a-task.md`](how-to/claiming-and-shipping-a-task.md),
> and [`how-to/syncing-with-github.md`](how-to/syncing-with-github.md).

## Table of contents

- [Conventions](#conventions)
- [Global flags](#global-flags)
- Project lifecycle
  - [`anvil init`](#init)
  - [`anvil status`](#status)
  - [`anvil project snapshot`](#project-snapshot)
  - [`anvil scan`](#scan)
- PRD authoring
  - [`anvil prd parse`](#prd-parse)
  - [`anvil prd show`](#prd-show)
  - [`anvil prd source-name`](#prd-source-name)
  - [`anvil prd assess`](#prd-assess)
  - [`anvil prd review`](#prd-review)
- Planning
  - [`anvil plan`](#plan)
  - [`anvil score`](#score)
  - [`anvil expand`](#expand)
  - [`anvil review tasks`](#review-tasks)
  - [`anvil list`](#list)
  - [`anvil show`](#show)
- Claims and work
  - [`anvil next`](#next)
  - [`anvil claim`](#claim)
  - [`anvil release`](#release)
  - [`anvil renew`](#renew)
  - [`anvil packet`](#packet)
  - [Coordinated roots](#coordinated-roots)
- [Execution bundles](#execution-bundles)
- Submit and apply
  - [`anvil submit`](#submit)
  - [`anvil apply`](#apply)
- Sync
  - [`anvil sync`](#sync)
  - [`anvil sync github`](#sync-github)
  - [`anvil sync provider`](#sync-provider)
- Cross-harness
  - [`anvil mcp-config`](#mcp-config)
- Hook subcommands (internal)
  - [`anvil hook check-claim`](#hook-check-claim)
  - [`anvil hook record-file-change`](#hook-record-file-change)
  - [`anvil hook capture-evidence`](#hook-capture-evidence)
- [Additional commands (index)](#additional-commands)

---

## Conventions

- Every command supports `--help`. Run `anvil <command> --help` to see
  the live Typer-generated output.
- Most commands that need a project directory accept a `--cwd PATH` override
  (hidden from `--help` except on `status` and `notify-digest`) — it points at
  your **project** directory, from which anvil derives the state location.
  Without it, the command uses `ANVIL_ROOT` when that is set, else the current
  working directory (the option lines below shorten this to "`ANVIL_ROOT`, then
  cwd"). Commands such as `submit`, `apply`, `merge-check`, and `run-workflow`
  resolve the project working directory from `--cwd`, else `ANVIL_ROOT`, else
  the current working directory. On `hook dispatch`, payload `cwd` (when
  supplied) takes precedence over `ANVIL_ROOT`, then cwd.
  `migrate-workspace` takes the project from
  `--cwd`, else the current working directory, and does not read `ANVIL_ROOT`.
  A relative `--file` on `prd parse`, `prd assess`, `prd find-decisions` and
  `prd resolve-decision` resolves against `--cwd` when given, else the current
  working directory. `init`, `migrate state`, and `migrate-events` have no
  `--cwd`: run them inside the project (or set `ANVIL_ROOT`).
- **There is no `--workspace` flag.** In the default HOME-workspace layout,
  state lives at `~/.anvil/workspaces/<key>/.anvil/` keyed by the project — you
  select it *by project* (run inside the project, or pass `--cwd <project-dir>`),
  never by pointing a flag at the workspace path directly. `anvil status` echoes
  the resolved `.anvil` directory on its `Path:` line, so `anvil status --cwd
  <project>` is how you inspect a specific project's state. (Passing a workspace
  path where a project is expected — e.g. `anvil status --workspace …` — fails
  with `No such option '--workspace'`.)
- In the path examples below, `.anvil/...` means a path relative to that
  resolved state directory unless the text explicitly says `<cwd>/.anvil/...`
  for local layout.
- Mutating commands use a locked, log-first critical section: append the event
  to `events.jsonl`, then apply it to `state.db` inside `BEGIN IMMEDIATE`. If
  SQLite fails after the append, it rolls back and the next initialization
  forward-catches up from the retained log line. The event log is the source
  of truth; `state.db` is a derived projection that can be rebuilt by replaying
  `events.jsonl`. See [`architecture.md`](architecture.md) for the replay
  contract.
- Actor identity for claims, submissions, heartbeats, and gates resolves as
  `--actor` > `ANVIL_ACTOR` > legacy `ANVIL_GATE_ACTOR` > a derived local
  identity: `$USER`, else the runner's signing-key fingerprint, else `agent`,
  with a session suffix appended when `ANVIL_SESSION_ID` or
  `CLAUDE_CODE_SESSION_ID` is set. `apply --reviewer` defaults to
  `$ANVIL_ACTOR`, `$USER`, then `human`.
- **`--json`** is near-universal: almost every command accepts it and, when
  passed, emits exactly one line of JSON to stdout —
  `{"ok": true, "command": "<name>", "data": {...}}` on success or
  `{"ok": false, "command": "<name>", "error": {"code": "...", "message":
  "..."}}` on failure (printed to stdout even on failure, so a consumer
  piping stdout always gets parseable JSON) — with no Rich tables, color, or
  warnings mixed in, so output is safe to pipe into `jq` / `json.load`.
  The commands without `--json` are `init`, `prd review`, `expand`, `packet`,
  bare `sync`, `sync github`, `sync provider`, `replay`, `run-workflow`,
  `backup`, `restore`, `migrate-events`, `repair projection`,
  `repair project`, bare `web`, and the six `hook` subcommands.
- **`--prd` / `ANVIL_PRD`** scope a command to one PRD partition on a
  multi-PRD project (most mutating PRD/planning/claim commands accept it —
  e.g. `prd review`, `score`, `review tasks`, `claim`, `next`). Precedence: the
  `--prd` flag > the `ANVIL_PRD` environment variable > the project's single
  PRD or marked default PRD. With several non-default PRDs and neither
  selecting one, the command errors rather than guessing. Single-PRD
  projects can omit it entirely for unchanged behaviour. `plan`, `prd parse`,
  `prd assess`, `prd source-name`, `bundle create`, and `bundle list` take
  `--prd` only; they do not read `ANVIL_PRD`.
- Exit codes (consistent across the CLI):
  - `0` — success (including informational no-op states like "no tasks to
    score" or `status --hook-format` on an uninitialised project).
  - `1` — state / gate / validation error (task not found, gate failed,
    `--use-llm` with an explicitly-pinned provider that can't be built, parse
    errors, mutually exclusive flag conflicts, missing required `--reason`,
    etc.).
  - `2` — meaning is command-specific: for `sync github` /
    `sync provider` it means one or more tasks parked awaiting
    `manual_merge` resolution (not reachable today: no mapping can be set to
    `manual_merge`); a handful of other commands (`mcp-config`,
    `install`, `deps`, `next --bundle` with task-only filters, the native-harness
    gates) reuse `2` for their own bad-request / block outcomes — see each
    command's own Exit codes. `deps` exits `2` for a bad request in both human
    and `--json` modes (the JSON `error.code` is `bad_request`, or
    `actor_invalid` when `--actor` is rejected).

### Global-config layer { #global-config-layer }

Configuration is resolved from up to four layers, lowest precedence to
highest:

1. **Built-in defaults** — the dataclass defaults baked into the engine (e.g.
   a 240-minute lease).
2. **Global config** — `~/.config/anvil/config.yaml`. User-wide
   defaults that every project on the machine inherits, so settings need not
   be copied into each project. The location honours `$XDG_CONFIG_HOME`
   (`$XDG_CONFIG_HOME/anvil/config.yaml`) and can be pinned outright
   with the `ANVIL_GLOBAL_CONFIG` environment variable. This file is
   optional — most projects never need one. When running `anvil web --allow-writes`,
   global defaults (`llm_provider`, `llm_model`, `llm_tier`,
   `llm_reasoning_effort`, `auto_expand`, `auto_expand_threshold`,
   `score_ceiling`, `default_actor`, and explicit API settings) can also be
   inspected via `GET /api/v2/settings`, checked against local subscription
   CLIs via `GET /api/v2/harnesses` (`agent-sdk` / `codex` / `agy`), and
   updated atomically via `POST /api/v2/settings/{preview,confirm}`.
3. **Project config** — `<resolved-state-dir>/config.yaml`. Per-project overrides.
   Any key set here wins over the same key in the global config. The project
   config is the one that must carry the required `project_name` /
   `project_id` (though the global layer *may* supply a default
   `project_name`). `db_path` / `events_path` always resolve next to the
   project config, never under `~/.config`.
4. **Explicit CLI flag** — e.g. `claim --lease 15`. Always wins.

So a global default lease of `45` is overridden to `30` by a project
`config.yaml` and to `15` by `claim --lease 15`. The same precedence applies
  to `ANVIL_ROOT` (which selects *which* project's resolved state the
merge reads) and every other config key. A broken or missing global config
never blocks a command: a missing/empty file means "no global defaults", and
a malformed one surfaces a warning while the command proceeds on the
remaining layers.

## Global flags

These appear on the root `anvil` invocation, before any subcommand.

- `--version`, `-V` — print the version (e.g. `anvil 0.6.35 (schema 28)`) and exit.
- `--help` — show root help and exit. Listing the registered commands and
  sub-apps; equivalent to `anvil` with no arguments
  (`no_args_is_help=True`).
- `--install-completion` — install shell completion for the current shell.
- `--show-completion` — print the completion script for the current shell, to
  copy or customise.

---

## Project lifecycle

### `anvil init` { #init }

**Synopsis:** Scaffold the resolved state directory for the project selected by
the current working directory (or `ANVIL_ROOT`). By default this is a
per-project HOME workspace; `ANVIL_STATE_LAYOUT=local` opts into
`<project>/.anvil/`. Creates `config.yaml`, `state.db` (SQLite, with the
canonical schema), an empty append-only `events.jsonl`, and an empty
`packets/` subdirectory. Emits `project.created` and `state.initialized` events
to seed the project row.

**Flags:**

- `--name TEXT` *(optional)* — human-readable project name. Defaults to the
  basename of the current directory.
- `--id TEXT` *(optional)* — project identifier slug (e.g. `my-project`).
  Defaults to a slug derived from `--name`.
- `--force` *(flag)* — overwrite existing local-format State after stopping
  other clients. Wipes `state.db` (including the `-wal` / `-shm` / `-journal`
  sidecars), `events.jsonl`,
  and `config.yaml`. Preserves `packets/` and `snapshots/` (user-generated).
  Refuses pending recovery or Git-backed State before deletion, including with
  either seeding flag. Local reset creates or reuses `.state-operation.lock`
  and holds it through bootstrap; preserve this permanent coordination file.
  Fresh initialization creates no token. This does not make destructive reset
  transactional or permit old clients to keep using a replaced database.
- `--with-sample` *(flag)* — seed a runnable toy project (sample `prd.md` +
  parsed/planned/scored task graph) so `anvil next` works immediately.
- `--from-repo` *(flag)* — brownfield ingest: after scaffolding, run
  [`anvil scan`](#scan) on the existing working tree to persist a
  re-scannable codebase model, write a draft `prd.md`, and seed an initial
  feature/task graph offline. Mutually exclusive with `--with-sample`.

**Exit codes:**

- `0` — initialisation succeeded.
- `1` — the resolved state directory already exists and `--force` was not
  passed; local layout would scaffold inside the anvil plugin root; or force
  initialization encounters unsafe paths, pending recovery, Git-backed State
  or a contended coordination boundary.

**Example:**

```bash
cd ~/projects/acme-api
anvil init --name "Acme API"
```

**See also:** [`how-to/getting-started.md`](how-to/getting-started.md) for the
end-to-end first-project walkthrough; [`anvil status`](#status) to
inspect the result.

### `anvil status` { #status }

**Synopsis:** Show the current `anvil` summary for this project.
Default output is a human-readable multi-line block (project name, id, path,
initialised-at, PRD status, task counts by status, active claim count, sync
configuration). Pass `--hook-format` for the single-line compact format
consumed by the SessionStart `detect-state.sh` hook.
Pass `--path-only` to print the absolute state-directory path without opening
the database. It works for uninitialised projects and incompatible schemas and
does not create state.

**Flags:**

- `--hook-format` *(flag)* — emit a single compact line for hook consumption
  (e.g. `active-claims:0 ready-tasks:5 blockers:0 prd-status:approved`).
  Exits 0 even when `anvil` is not initialised — hooks must never
  fail the session.
- `--path-only` *(flag)* — resolve and print the absolute state-directory path
  without opening or creating the database. Cannot be combined with
  `--hook-format`.
- `--prd TEXT` *(optional, `$ANVIL_PRD`)* — PRD partition to target on a
  multi-PRD project.
- `--json` *(flag)* — emit the standard machine-readable command envelope.
- `--cwd PATH` — project directory to inspect. Defaults to `ANVIL_ROOT`, then cwd.

**Exit codes:**

- `0` — status printed successfully; `--path-only` also exits 0 for an
  uninitialised project, and `--hook-format` prints `uninitialized` and exits 0.
- `1` — ordinary status could not open valid state, or a JSON request was
  rejected (including `--path-only --hook-format --json`).
- `2` — incompatible human-readable CLI flags, such as
  `--path-only --hook-format`.

**Example:**

```bash
anvil status
anvil status --path-only       # resolve state without opening its database
anvil status --hook-format     # for SessionStart hooks
```

**See also:** [`anvil init`](#init) to create the directory;
[`anvil list`](#list) for the per-task view.

### `anvil project snapshot` { #project-snapshot }

**Synopsis:** Return one atomic, bounded, allowlisted project hierarchy through
provider operation `state.project.snapshot` version 1. This command is
JSON-only and read-only: it never initializes, migrates, repairs, catches up, or
mutates state. The response includes exact PRD/feature/task references,
provider-owned verification summaries, the event frontier, applied limits, and
a deterministic payload digest. It excludes full PRD Markdown, source paths,
raw commands/manual steps, proof/evidence bodies, claims, and secrets.

**Flags:**

- `--json` *(required)* — emit the one-line success/error envelope.
- `--limit NAME=VALUE` *(repeatable)* — lower a published version-1 ceiling.
  Unknown names, malformed values, and attempts to raise a ceiling refuse.
- `--cwd PATH` *(hidden)* — project directory. Defaults to `ANVIL_ROOT`, then cwd.

**Exit codes:**

- `0` — a complete snapshot was returned with `truncated: false`.
- `1` — state/schema/convergence/hierarchy/limit validation refused; no partial
  snapshot is returned.

**Examples:**

```bash
anvil project snapshot --json
anvil project snapshot --json --limit max_tasks=1000 --limit max_dependency_edges=5000
```

Consumers must first pin describe API 26, operation version 1, and the exact
packaged schema resource. See [Provider read contracts](contracts/provider-reads-v1.md)
for limits, digest framing, fixtures, and the Workbench mapping.

### `anvil scan` { #scan }

**Synopsis:** Brownfield ingest of an existing repository. Walks the working
tree (preferring `git ls-files`, which honours `.gitignore`; falling back to a
pruned `os.walk`), persists a re-scannable **codebase model** in its own
`.anvil/scan.db` (kept separate from the event-sourced `state.db` so
replay is never touched), and — on the **first** scan of a project with no PRD
yet — synthesises a draft `prd.md` plus an initial feature/task graph by driving
the same offline parse → plan → score → review pipeline that
`init --with-sample` uses. Re-running `scan` reconciles against the persisted
model and reports the **delta** (added / removed / changed files) instead of
overwriting the seeded graph.

**Flags:**

- `--json` *(flag)* — emit the standard single-line envelope. `data` carries
  `files_scanned`, `components`, `languages`, `first_scan`, `delta`
  (`added` / `removed` / `changed` / `unchanged_count`), and `seeded`
  (feature/task/ready counts on the run that seeded, else `null`).
- `--force` *(flag)* — re-seed the draft PRD and task graph even when a PRD
  already exists. Without it, a re-scan never clobbers an authored PRD.
- `--cwd PATH` *(hidden)* — project directory. Defaults to `ANVIL_ROOT`, then cwd.

**Exit codes:**

- `0` — scan completed (first-seed or delta report).
- `1` — bounded refusal. JSON callers receive a stable code such as
  `scan_locked` (another scan owns the project), `scan_artifact_error` (unsafe or
  malformed scan/recovery storage), `scan_recovery_incomplete` (durable recovery
  could not finish), `path_identity_error`, or a seed/initialization refusal.

Before mutating `scan.db` or `prd.md`, scan creates an opaque
`.anvil/recovery/scan-<token>` record and holds a project-wide scan lock. A retry
automatically restores an uncommitted record or retires a state-bound committed
record. Treat the token as opaque: do not rename, edit, or manually copy its marker
files. If recovery cannot complete, preserve the directory and retry after removing
the external lock/contention; the command fails closed instead of guessing which
artifact is authoritative.

**Example:**

```bash
anvil init --from-repo     # scaffold + first scan in one step
# ... edit code ...
anvil scan                 # refresh the model, see what changed
anvil scan --json | jq .data.delta
```

**See also:** [`anvil init`](#init) (`--from-repo` runs scan for you);
`anvil drift` for intent↔state↔fs divergence on an active
project.

---

## PRD authoring

### `anvil prd parse` { #prd-parse }

**Synopsis:** Parse the managed default or named PRD source (or `--file PATH`).
A first parse emits a create-if-absent `prd.parsed` event; re-parsing an
existing partition emits the non-destructive `prd.revised` event. The resolver
normally selects
`~/.anvil/workspaces/<key>/.anvil/prd.md`, shared by the repository's
worktrees; `ANVIL_STATE_LAYOUT=local` opts into `<cwd>/.anvil/prd.md`. Calls
the template parser, validates the required sections, and persists the full
PRD payload (canonical title, summary, goals, non-goals, requirements,
acceptance criteria, risks, open questions, and typed assumptions).

**Flags:**

- `--file PATH` *(optional)* — explicit PRD markdown path. When omitted, uses
  the managed source under the resolver-selected state directory (normally the
  HOME workspace; `<cwd>/.anvil/prd.md` only with
  `ANVIL_STATE_LAYOUT=local`).
- `--prd ID` *(optional)* — named PRD identity; reads its portable managed
  source and scopes the parsed partition.
- `--json` *(optional)* — emit one standard Anvil JSON envelope. Failure codes
  include `source_not_found` and other `source_*` ingest refusals (e.g.
  `source_not_regular`, `source_unavailable`), `invalid_prd_id`,
  `invalid_encoding`, `parse_error`, `invalid_revision`, and `event_rejected`.
- `--cwd PATH` *(hidden)* — project directory. Defaults to `ANVIL_ROOT`, then cwd.

**Exit codes:**

- `0` — PRD parsed/revised and its event recorded. Human output prints the
  requirement, feature, and task counts plus the stable source identity
  (`default`, the named ID, or `custom`), never an absolute path. `--json`
  returns those counts plus the PRD id, lifecycle status, source, and event
  action.
- `1` — PRD file not found, unreadable/non-UTF-8, contains parse errors, or its
  optimistic create/revision precondition became stale. Human errors are
  bounded and traceback-free; `--json` writes one typed envelope to stdout.
  Public parser diagnostics show at most 20 entries (1,024 UTF-8 bytes per
  message), escape terminal-active controls, and report total/shown/omitted
  counts when the complete in-process error list is larger.

**Example:**

```bash
anvil prd parse
anvil prd parse --file ./drafts/v2-prd.md
anvil prd parse --prd v0.2 --json
```

**See also:** [`how-to/authoring-a-prd.md`](how-to/authoring-a-prd.md);
[`docs/prd-template.md`](prd-template.md) for the required section structure;
[`anvil prd review`](#prd-review) for the next step.

### `anvil prd show` { #prd-show }

**Synopsis:** Return exact revision-bound persisted PRD source through provider
operation `state.prd.content` version 1. This command is JSON-only and never
rereads the mutable authoring file. A full or selected read that exceeds its
limit refuses without returning a prefix and reports `truncated: false`.

**Arguments and flags:**

- `PRD_ID` *(required)* — exact default or named PRD partition identifier.
- `--json` *(required)* — emit the one-line success/error envelope.
- `--section PATH` *(repeatable)* — exact case-sensitive slash-delimited ATX
  heading path. Sections must be known, unique, and non-overlapping; output is
  returned in source order. JSON-Pointer escapes are `~0` for `~` and `~1` for
  `/`.
- `--expected-digest HEX` — require the exact lowercase 64-hex persisted source
  digest; mismatch returns `stale_digest` and no content.
- `--limit BYTES`, `--max-bytes BYTES` — lower the immutable 2 MiB content
  ceiling.
- `--cwd PATH` *(hidden)* — project directory. Defaults to `ANVIL_ROOT`, then cwd.

**Exit codes:**

- `0` — exact persisted UTF-8 bytes were returned in JSON with digests,
  revision, selector, sizes, applied limit, and `truncated: false`.
- `1` — invalid ID/digest/selector, missing or legacy-unbound content, source
  drift, schema/convergence failure, stale digest, or limit refusal; no content
  or prefix is returned.

**Examples:**

```bash
anvil prd show default --json
anvil prd show default --json --section Summary --section Goals
anvil prd show default --json --expected-digest 2b1b3fab185e4627f05131d808c1844c1a0b1ac908b5c2495a9a4f0afe323b49
```

See [Provider read contracts](contracts/provider-reads-v1.md) for exact selector
grammar, digest framing, schemas, fixtures, and refusal behavior.

### `anvil prd source-name` { #prd-source-name }

**Synopsis:** Print the portable relative source name used to author a default
or named PRD. Join this value with the `.anvil` directory from `anvil status`;
do not derive an editable path from `prd parse` output.

**Flags:**

- `--prd ID` *(optional)* — named PRD identity; omit for the default.
- `--json` *(optional)* — return `prd_source` plus `relative_name`.

**Example:**

```bash
anvil prd source-name
anvil prd source-name --prd CON
```

### `anvil prd assess` { #prd-assess }

**Synopsis:** Read and parse a PRD, then report deterministic,
location-aware behavioural-readiness findings. It is advisory and read-only:
it does not write events or block parsing, review, approval, planning, claims,
or autonomous execution.

**Flags:**

- `--file PATH` *(optional)* — PRD markdown to assess.
- `--prd ID` *(optional)* — named PRD source to assess; omit for the default.
- `--json` *(optional)* — emit the standard Anvil JSON envelope with ordered
  finding records and challenge questions.
- `--cwd PATH` *(hidden)* — project directory. Defaults to `ANVIL_ROOT`, then cwd.

**Example:**

```bash
anvil prd assess
anvil prd assess --prd v0.2 --json
```

**See also:** [`anvil prd parse`](#prd-parse) and
[`how-to/authoring-a-prd.md`](how-to/authoring-a-prd.md#behaviour-first-readiness-advisory).

### `anvil prd review` { #prd-review }

**Synopsis:** Transition the PRD through the review lifecycle. Without
`--approve`: `draft` → `reviewed` (emits `prd.reviewed`). With `--approve`:
`reviewed` → `approved` (emits `prd.approved`).

Both transitions bind the exact persisted revision, source digest, canonical
material digest, and content event. The command refuses if the selected source
file no longer matches that persisted content; run `anvil prd parse` first,
then repeat review and approval. A title-only revision may retain an existing
lifecycle binding because the canonical material is unchanged; any other
material change returns the PRD to `draft`.

**Flags:**

- `--approve` *(flag)* — approve the PRD (transition `reviewed` → `approved`).
  Without this flag the command performs the `draft` → `reviewed` transition.
- `--reviewer TEXT` *(default: `human`)* — identity of the reviewer recorded
  in the event payload.
- `--notes TEXT` *(optional)* — optional review notes (recorded on the
  `prd.reviewed` event).
- `--prd TEXT` *(optional, `$ANVIL_PRD`)* — PRD partition whose lifecycle to
  advance (multi-PRD); omit for the single or default PRD.
- `--cwd PATH` *(hidden)* — project directory. Defaults to `ANVIL_ROOT`, then cwd.

**Exit codes:**

- `0` — transition recorded successfully.
- `1` — no PRD in state (run `prd parse` first); or the PRD is in the wrong
  status for the requested transition (e.g. `--approve` invoked while the
  PRD is still `draft`); or a concurrent same-revision lifecycle transition
  made the optimistic status precondition stale; or the source file no longer
  matches the persisted revision. Refusals are atomic and use a bounded,
  traceback-free diagnostic.

**Example:**

```bash
anvil prd review --reviewer "alex" --notes "scope looks good"
anvil prd review --approve --reviewer "alex"
```

**See also:** [`anvil prd parse`](#prd-parse);
[`anvil plan`](#plan) for the next step.

---

## Planning

### `anvil plan` { #plan }

**Synopsis:** Generate features and tasks from the parsed PRD. Re-reads
`prd.md`, runs dependency and conflict-group inference, then persists the
complete canonical graph as one `planning.batch_applied` event and SQLite
transaction. The batch contains the ordered feature/task/status/conflict
operations and binds them to the exact persisted PRD source digest, so a later
refusal or stale sibling revision cannot expose a partial or mismatched graph. Freshly
`proposed` tasks advance to `drafted`; re-running does not duplicate tasks or
regress tasks that have already advanced past `drafted`.

**Flags:**

- `--use-llm` *(flag)* — augment planning with an LLM. Defaults to your Claude
  subscription via the Agent SDK (no API key; needs the `claude` CLI on PATH);
  pin `anthropic` / `bedrock` / `custom` via `llm_provider:` in
  `.anvil/config.yaml`. Deterministic output is always produced first; LLM
  enrichment is additive (it enriches task descriptions shorter than the
  50-character threshold). LLM failures fall back to the deterministic
  description with a stderr warning — `plan` never aborts on LLM failure.
- `--model NAME` *(default: unset)* — override the LLM model for this run
  (wins over `llm_model` / `llm_tier`); applies to both `--use-llm`
  augmentation and the no-tasks backstop. For agent-sdk a CLI name like
  `sonnet`/`opus` or a full id; for anthropic/bedrock a model id; for custom
  the route name your endpoint serves.
- `--prd TEXT` *(optional)* — named PRD to plan (multi-PRD). Reads its portable
  source under `.anvil/prds/` and scopes feature/task creation, orphan-prune,
  dependency inference, and `proposed` → `drafted` promotion to that PRD's
  partition (conflict-group inference still spans all PRDs). Omit for the
  default PRD (`.anvil/prd.md`).
- `--no-llm` *(flag)* — disable the LLM task-generation backstop. When the
  PRD has at least one feature and no `## Tasks` heading, the default
  behaviour calls the LLM to generate tasks and appends them to `prd.md`.
  With a heading already there and no task under it (empty, or holding only
  a comment) the LLM is not called: nothing is written, the plan ends with 0
  tasks and, in text mode, a note on stderr says to author tasks under the
  heading or remove it (`--json` prints no note). With
  `--no-llm` the command fails loudly instead so tasks can be authored
  manually.
- `--prune-force` *(flag)* — delete orphan tasks (removed from `prd.md`)
  that are past `ready` status and have no claim, evidence or bundle
  membership on record (a task closed before it was ever claimed, for
  example). Without it, such an orphan makes `plan` fail loudly. The task row
  is deleted, together with any sync mapping of the task; its events stay as
  audit history. The flag does not delete a task that has any claim, evidence
  or bundle membership on record, whatever its status: that history outlives
  the task, `plan` is refused with or without the flag, and releasing the
  claim or completing the work does not change that. Every `claimed`,
  `in_progress` or `needs_review` task has a claim on record, so the flag
  never applies to one. Put such a task back in the PRD source, then re-parse
  and plan again. An orphan that another task was closed as a duplicate of is
  refused as well, with or without the flag, for as long as that other task is
  still in state.
- `--bundles` *(flag)* — also report deterministic coordinator bundle
  proposals, review cost, checkpoints, and throughput-limit breaches.
- `--acknowledge-bundle-limits` *(flag)* — audit explicit acceptance of an
  oversized bundle wave. Has no effect unless `--bundles` reports a configured
  limit breach.
- `--json` *(flag)* — emit the standard single-line envelope.
- `--cwd PATH` *(hidden)* — project directory. Defaults to `ANVIL_ROOT`, then cwd.

**Exit codes:**

- `0` — planning succeeded. Prints `Planned N features, M tasks.` and any
  detected conflict-group count.
- `1` — `prd.md` not found or unreadable; an explicitly-pinned provider
  (`llm_provider: bedrock`/`custom`) could not be built (missing extra or
  config); the LLM task-generation backstop failed; `--no-llm` was passed and
  the PRD has features but no tasks; an orphan task past
  `ready` status was found without `--prune-force`; or an orphan task with a
  claim, evidence or bundle membership on record, or one that a task still
  in state was closed as a duplicate of, was found, with or without the flag.
  The default agent-sdk
  provider needs no key, so a missing `ANTHROPIC_API_KEY` is *not* an error.

**Example:**

```bash
anvil plan
anvil plan --use-llm        # default: your Claude subscription (no API key)
```

**See also:** [`anvil score`](#score) and
[`anvil review tasks`](#review-tasks) for the next steps in the
planning lifecycle; [`docs/llm.md`](llm.md) for the LLM augmentation
contract.

### `anvil score` { #score }

**Synopsis:** Score tasks across six rule-based dimensions (complexity,
parallelizability, context_load, blast_radius, review_risk,
agent_suitability). By default it resolves one PRD through `--prd`,
`ANVIL_PRD`, or the default/single partition and keeps scoring, skipped work,
and the expansion queue inside that partition. Pass `--all-prds` for an
explicit project-wide run. With a task id: scores that single task after
verifying it belongs to the selected PRD. Emits one `task.scored` event per
task and prints the effective scope plus a summary table.

**Positional arguments:**

- `TASK_ID` *(optional)* — task id to score. Omit to score all tasks whose
  scores are currently incomplete.

**Flags:**

- `--use-llm` *(flag)* — append the rule-based explanation with a 1-3
  sentence trade-off summary from the LLM. Defaults to your Claude
  subscription via the Agent SDK (no API key; needs the `claude` CLI); pin a
  different provider via `llm_provider:`. The numeric scores themselves are
  never modified by the LLM.
- `--model NAME` *(default: unset)* — override the LLM model for this run
  (wins over `llm_model` / `llm_tier`). See [`anvil plan`](#plan) for the
  per-provider name conventions.
- `--prd ID` — select one PRD partition. Precedence is the explicit flag,
  `ANVIL_PRD`, then default/single-PRD resolution.
- `--all-prds` — explicitly score every partition. Mutually exclusive with a
  command-line `--prd`; it overrides an environment-only `ANVIL_PRD`.
- `--json` *(flag)* — emit the standard single-line envelope.
- `--cwd PATH` *(hidden)* — project directory. Defaults to `ANVIL_ROOT`, then cwd.

**Exit codes:**

- `0` — scoring completed (including the "no tasks require scoring" no-op).
- `1` — specified `TASK_ID` not found; or an explicitly-pinned
  (`bedrock`/`custom`) provider could not be built. The default agent-sdk
  provider needs no key. A scoring implementation that returns an incomplete
  or out-of-range dimension also exits with `score_incomplete`; when scoring a
  batch, Anvil validates every result before appending any `task.scored` event.

**Example:**

```bash
anvil score                # score unscored tasks in the resolved PRD
anvil score T003 --prd default
anvil score --all-prds     # explicit project-wide pass
anvil score T003 --use-llm
```

**See also:** [`anvil show`](#show) for the per-task scores breakdown;
[`anvil expand`](#expand) to decompose high-complexity tasks.

### `anvil expand` { #expand }

**Synopsis:** Expand a high-complexity task into 2-5 sub-task proposals via
the LLM. **Requires `--use-llm`** — the deterministic engine never invents
sub-tasks; the deterministic path is manual authoring of `T001.1`, `T001.2`
entries in `prd.md`. Only tasks at or above the configured
`auto_expand_threshold` (default `4`) are decomposed;
lower-complexity tasks return no proposals. This command does **not** mutate
state — proposals are printed for the human to paste into `prd.md`.

**Positional arguments:**

- `TASK_ID` *(required)* — task id to expand into subtasks.

**Flags:**

- `--use-llm` *(required)* — without this flag, `expand` exits 1 with the
  message pointing at the manual-authoring fallback. With it, the LLM is
  asked for 2-5 independently-claimable sub-task proposals. Defaults to your
  Claude subscription via the Agent SDK (no API key; needs the `claude` CLI);
  pin a provider via `llm_provider:`.
- `--model NAME` *(default: unset)* — override the LLM model for this run
  (wins over `llm_model` / `llm_tier`). See [`anvil plan`](#plan) for the
  per-provider name conventions.
- `--format {text,prd}` *(default: `text`)* — `text` prints a human-readable
  per-subtask block; `prd` renders markdown blocks matching
  [`docs/prd-template.md`](prd-template.md) — paste-ready into the `## Tasks`
  section of `.anvil/prd.md`, inheriting the parent's `feature_id`
  and priority.
- `--cwd PATH` *(hidden)* — project directory. Defaults to `ANVIL_ROOT`, then cwd.

**Exit codes:**

- `0` — proposals printed (or the task is below the complexity threshold —
  this is a non-error no-op).
- `1` — `--use-llm` was not passed; or `--format` was not one of
  `text` / `prd`; or `TASK_ID` not found; or an explicitly-pinned
  (`bedrock`/`custom`) provider could not be built.

**Example:**

```bash
anvil expand T012 --use-llm
anvil expand T012 --use-llm --format prd >> .anvil/prd.md
```

**See also:** [`anvil score`](#score) (run first to populate the
complexity score); [`docs/llm.md`](llm.md);
[`anvil prd parse`](#prd-parse) to re-parse after pasting blocks.

### `anvil review tasks` { #review-tasks }

**Synopsis:** Promote tasks in one resolved PRD through the review lifecycle in two stages:
`drafted` → `reviewed`, then `reviewed` → `ready`. The `drafted` → `reviewed`
gate requires non-empty `acceptance_criteria` AND non-empty
`verification.commands`. Prints a summary of how many tasks were promoted at
each stage and lists any blocked tasks with the gate-failure reason. Selection
uses `--prd`, then `ANVIL_PRD`, then the single/default PRD. Project-wide
mutation requires the explicit `--all-prds` flag. Both promotion passes and
risk-score confirmation remain inside the reported scope.

**Flags:**

- `--prd ID` — review one PRD partition. Also reads `ANVIL_PRD`.
- `--all-prds` — explicitly review every PRD partition. This overrides an
  environment-only `ANVIL_PRD` but cannot be combined with a command-line
  `--prd`.
- `--json` *(flag)* — emit the standard single-line envelope.
- `--cwd PATH` *(hidden)* — project directory. Defaults to `ANVIL_ROOT`, then cwd.

**Exit codes:**

- `0` — pass completed. Tasks that failed the gate are listed in the output
  but do not change the exit code (this is a batch operation; per-task
  failures are informational).

**Example:**

```bash
anvil review tasks
anvil review tasks --prd v0.2
anvil review tasks --all-prds
```

**See also:** [`anvil list`](#list) to inspect the current statuses;
[`anvil plan`](#plan) for the prior step.

### `anvil list` { #list }

**Synopsis:** List tasks with optional status, feature, and type filters.
Prints a table with columns: TaskID, Title, Status, Priority, Type, Score
(`complexity/agent_suitability` or `unscored`), Feature.

**Flags:**

- `--status TEXT` *(optional)* — filter by task status (e.g. `ready`,
  `drafted`, `reviewed`, `in_progress`, `needs_review`, `done`).
- `--open` *(optional)* — show only unfinished tasks: hides the terminal
  statuses `done` and `accepted`. A task resting at `rejected` awaits rework,
  so it counts as open.
- `--summary` *(optional)* — roll tasks up per PRD instead of listing each
  one: table columns `PRD | Open | Total | Breakdown`, PRDs with open work
  first. `Total` is always the true per-PRD count; combining with `--open`
  only hides PRDs that have nothing open. With `--json` the `data` payload is
  `{"summary": [{"prd", "open", "total", "by_status"}, ...], "prd_count",
  "open", "total", "filters"}`.
- `--feature TEXT` *(optional)* — filter by feature id (e.g. `F001`).
- `--type TEXT` *(optional)* — filter by task type: `feature` (default),
  `bugfix`, `refactor`, or `modify`.
- `--prd TEXT` *(optional, `$ANVIL_PRD`)* — list only tasks in this PRD
  partition.
- `--json` *(flag)* — emit the standard single-line envelope.
- `--cwd PATH` *(hidden)* — project directory. Defaults to `ANVIL_ROOT`, then cwd.

**Exit codes:**

- `0` — table printed, or the friendly "No tasks found" message.

**Example:**

```bash
anvil list
anvil list --status ready
anvil list --open --summary   # "what's left, per PRD?" in one call
anvil list --feature F001 --status drafted
anvil list --type bugfix
```

**See also:** [`anvil show`](#show) for the per-task detail;
[`anvil next`](#next) for the recommendation.

### `anvil show` { #show }

**Synopsis:** Print full task detail in a human-readable multi-section
format. Sections: title, feature, status, priority, review tier, scores
breakdown (all six dimensions plus explanation), dependencies, conflict
groups, acceptance
criteria, verification commands, likely files, observed files (when recorded
on the latest evidence), active claim (if any), and the 10 most recent events
targeting this task (`--json` also includes `"observed_files"`).

**Positional arguments:**

- `TASK_ID` *(required)* — task id to display (e.g. `T001`).

**Flags:**

- `--prd TEXT` *(optional, `$ANVIL_PRD`)* — assert the task belongs to this
  PRD partition; a mismatch is an error.
- `--json` *(flag)* — emit the standard single-line envelope.
- `--cwd PATH` *(hidden)* — project directory. Defaults to `ANVIL_ROOT`, then cwd.

**Exit codes:**

- `0` — task printed.
- `1` — `TASK_ID` not found, or it belongs to a different PRD than `--prd`.

**Example:**

```bash
anvil show T001
```

**See also:** [`anvil list`](#list) for the table view;
[`anvil claim`](#claim) once you have decided to pick it up.

---

## Claims and work

### `anvil next` { #next }

**Synopsis:** Pick the highest-priority claimable task **without** claiming
it. Prints the recommended task id, title, priority, review tier, complexity,
and the complete accept-rate governor calculation. Run
`anvil claim TASK_ID` to acquire the lease after reviewing the
recommendation. Reaps any stale claims (expired leases) before recommending.

**Flags:**

- `--actor TEXT` *(optional)* — actor identity under claim's precedence
  (explicit flag > `ANVIL_ACTOR` > legacy `ANVIL_GATE_ACTOR` > derived local
  identity). Selects the finalized-review history used by the accept-rate
  governor.
- `--bundle` *(flag)* — recommend a claimable execution bundle instead of a
  task, and explain bundle refusals. Cannot be combined with `--type`,
  `--max-blast`, or `--max-review-risk`.
- `--type TEXT` *(optional)* — only recommend tasks of this type: `feature`,
  `bugfix`, `refactor`, or `modify`.
- `--max-blast INTEGER` *(optional, `$ANVIL_MAX_BLAST`)* — **[EXPERIMENTAL]**
  risk ceiling for a low-risk runner: only recommend tasks whose
  `blast_radius` is confirmed (via `anvil review tasks`) and `<= N`.
  Unconfirmed/unscored tasks are ineligible even below the ceiling, so the
  filter fails safe rather than open.
- `--max-review-risk INTEGER` *(optional, `$ANVIL_MAX_REVIEW_RISK`)* —
  **[EXPERIMENTAL]** same semantics as `--max-blast` for the confirmed
  `review_risk` dimension.
- `--prd TEXT` *(optional, `$ANVIL_PRD`)* — scope the candidate pool to one
  PRD partition; coordination (conflict-group checks) still spans all PRDs.
- `--json` *(flag)* — emit the standard single-line envelope.
- `-q`, `--quiet` *(flag)* — print nothing; use the exit code as the signal
  only (see Exit codes below). Loop seam for `jq`-less shells, e.g.
  `while anvil next -q; do ...; done`.
- `--cwd PATH` *(hidden)* — project directory. Defaults to `ANVIL_ROOT`, then cwd.

**Exit codes:**

- `0` — recommendation printed, or "No claimable tasks available." printed
  (human mode); or, with `--json` and no `--prd` scoping, the
  `{"task": null}` envelope is emitted — an empty queue is not an error here.
- `2` — `--bundle` was combined with a task-only filter (`--type`,
  `--max-blast`, `--max-review-risk`), in both human and `--json` modes (with
  `--json`, error code `invalid_bundle_filter`).
- `3` — with `-q`/`--quiet`: prints nothing and exits 3 whenever the queue is
  empty (the loop-seam signal). Also returned when `--prd` scopes the
  candidate pool and that PRD has no claimable task (both human and `--json`
  modes print/emit a PRD-specific message first).

**Governor output:** Human and JSON output report the calculation boundary
(`as_of`), inclusive window and `window_days`, accepted-review numerator,
counting-attempt denominator, rate (`null` when the denominator is zero),
configured or task-escalated floor, review-queue depth/cap, and whether an
empty result was actually throttled. One accepted finalized review contributes
`1/1`; one quality rejection contributes `0/1`; evidence-resubmission and
process rejections contribute neither. Decisions exactly at either window
boundary count, future decisions do not, and equal timestamps use event ID as
the stable tiebreak.

Clearing the review queue alone does **not** repair a low accept rate. Offer
eligibility recovers through accepted finalized reviews, expiry of older
reviews from the configured window, or a configured floor change. A direct
`anvil claim KNOWN_TASK_ID` bypasses only this offer throttle; ownership,
conflict, PRD, risk, and evidence gates still apply.

**Example:**

```bash
anvil next
anvil next --type bugfix
while anvil next -q; do anvil claim "$(anvil next --json | jq -r .data.task.id)"; done
```

**See also:** [`anvil claim`](#claim) to actually pick up the task;
[`anvil list`](#list) for the broader view.

### `anvil claim` { #claim }

**Synopsis:** Acquire an exclusive lease on `TASK_ID` and create an
`agent/<task>-<slug>` git branch. Reaps stale claims, runs the pre-claim
conflict check (file overlap with active claims and conflict-group
membership), and records a `claim.created` event. Optionally creates a git
worktree at `../wt-<task_id>/`, with the task id lowercased (e.g. `../wt-t001/`
for `T001`).

New task and bundle claims require the owning PRD to be `approved` for its
exact current persisted revision, source digest, canonical material digest,
and content event. If the source changed, run `anvil prd parse`, review, and
approve again before claiming. This gate does not revoke an existing active
claim.

New claims are also refused while the PRD's task graph predates its current
revision: `anvil prd parse` records a revision, but only `anvil plan` rebuilds
features and tasks. After a material PRD change, run `anvil plan` before
claiming. A title-only revision keeps the graph current, and a project whose
tasks were never written by a planning batch is not checked.

**Positional arguments:**

- `TASK_ID` *(required)* — task id to claim (e.g. `T001`).

**Flags:**

- `--worktree` *(flag)* — also create a git worktree at `../wt-<task_id>/`
  (task id lowercased).
  For a repository created with `--separate-git-dir`, invoke this flag from
  the main checkout so Anvil can preserve project-adjacent placement. A linked
  caller cannot reconstruct that unrecorded main-checkout path and refuses
  with `worktree_placement_unavailable`; use the main checkout or an explicit
  shared-tree claim instead.
- `--shared-tree` *(flag)* — claim into the shared checkout even under `worktree_isolation: require` (read-only/docs work); also silences the advisory shared-checkout warning.
  A compatible existing branch/worktree is revalidated and reused; an occupied,
  dirty, stale, or differently owned target is refused before mutation.
- `--force` *(flag)* — override the pre-claim conflict warnings. Without
  `--force`, file overlap or group conflicts cause the command to exit 1
  after listing every conflicting claim.
- A known task ID is not subject to the `next` accept-rate offer throttle.
  This is not a general override: all claim ownership, status, conflict, PRD,
  and risk checks remain active, and later evidence gates remain unchanged.
- `--actor TEXT` *(optional)* — local audit actor. Precedence: explicit flag >
  `ANVIL_ACTOR` > legacy `ANVIL_GATE_ACTOR` > derived local identity. Claim
  output includes structured continuation argv/environment data. Actor identity
  is not cryptographic authentication.
- `--lease FLOAT` *(optional)* — lease duration in minutes for this claim.
  Overrides `default_lease_minutes` from config. Lease precedence: this flag
  > project `config.yaml` > global `config.yaml` > built-in `240` (see
  [Global-config layer](#global-config-layer)).
- `--branch TEXT` *(optional)* — attach the claim to an existing or
  caller-named branch instead of generating the default
  `agent/<task>-<slug>` name. An existing branch is checked out; a new one
  is created. The resolved branch name is recorded on the claim. Omit for
  the default auto-generated branch (unchanged behaviour).
- `--bundle` *(flag)* — claim `TASK_ID` as an execution bundle using one
  coordinator lease.
- `--prd TEXT` *(optional, `$ANVIL_PRD`)* — session PRD. Claiming a task in a
  different PRD warns, or is refused under `crossPrdGuard: refuse`.
- `--json` *(flag)* — emit the standard single-line envelope.
- `--cwd PATH` *(hidden)* — project directory. Defaults to `ANVIL_ROOT`, then cwd.

**Exit codes:**

- `0` — claim acquired. Prints the claim id, lease expiry, branch name, and
  optional worktree path.
- `1` — `TASK_ID` not found, pre-claim conflicts detected without `--force`,
  or the `ClaimManager` rejected the claim (task in wrong status, already
  claimed by another actor, lease overlap, or its PRD lacks an exact current
  approval, etc.).

**Example:**

```bash
anvil claim T001
anvil claim T001 --worktree --actor "alex"
anvil claim T001 --force            # override conflict warnings
anvil claim T001 --lease 15         # 15-minute lease (overrides config)
anvil claim T001 --branch my-existing-branch
```

**Worktree setup.** A new worktree holds tracked files only: no `.env`, no
installed dependencies. The optional `worktree_setup` config block prepares
it once, right after a claim creates it (`--worktree`, or a claim under
`worktree_isolation: require` that does not pass `--shared-tree`).
Dependencies are either shared with the main checkout or installed in the
worktree, never both for the same directory:

```yaml
# Either: share what the main checkout already has installed.
worktree_setup:
  copy: [".env", ".env.local"]     # files copied from the main checkout
  link: ["node_modules"]           # symlinks pointing at the main checkout
```

```yaml
# Or: install into the worktree itself.
worktree_setup:
  copy:     [".env", ".env.local"]
  commands: ["npm ci"]             # run in the new worktree, in order
```

**A linked directory is the main checkout's directory, not a copy of it.** A
command that rewrites what is inside it does so for the main checkout and for
every other worktree linked to it: `npm ci` in the worktree empties the main
checkout's `node_modules` before it installs. (Removing the link itself, as
`rm -rf node_modules` does, leaves the main checkout's directory alone.) Never
`link` a directory that one of your `commands` reinstalls or clears. Do not
link a virtualenv either: a linked virtualenv with an editable install runs
the main checkout's source, not the worktree's.

Setup runs only after the claim is recorded; a claim that is refused or
rolled back never runs a step. Before the first step one line on stderr names
the claim and the worktree, so a long install cannot hide that the claim is
already held. `copy` and `link` are applied first, then `commands` from the
worktree root, stopping at the first command that fails. Nothing that goes
wrong in setup fails the claim: the exit code stays `0`, the lease is held,
the worktree is left in place, and the outcome is listed under
`Worktree setup:`. A `Warning:` goes to stderr for every step that failed or
timed out and for every `copy` or `link` entry that was refused; the one
`copy` or `link` skip without a warning is a source that does not exist in
the main checkout. With `--json` these warnings are collected in
`data.warnings` instead of being printed. Interrupting setup (Ctrl-C) kills
the running command together with its process group (on Windows, its process
tree), still prints the claim, and exits `130`; a `SIGTERM` does the same and
exits `143`. Either way the claim is held and has to be released like any
other.

With `--json` the same record is `data.worktree_setup`:

- `copied`, `linked`, `ran`: the entries that were applied.
- `skipped`: `step`, `entry`, `reason`. `step` is `copy`, `link`, `command`
  (a command that was not run) or `setup` (setup as a whole was not applied).
- `failed`: `command`, `status`, `exit_code`, `output`. `status` is `exit N`
  (on POSIX a negative `N` is the number of the signal that ended the
  command), `timeout`, `could not start`, `interrupted` (Ctrl-C), `terminated`
  (`SIGTERM`), `error` (an unexpected failure), or `could not copy` /
  `could not link` (an I/O error such as a full disk; `command` is then
  `copy <path>` or `link <path>`). An interruption or unexpected error
  before the first command starts, the `copy` and `link` phase included, is
  recorded with the command `(worktree setup)`. For `exit N` and `timeout`,
  `output` is the end of the command's output: at most 4000 characters, after
  a first line `[output truncated]` when earlier output was cut off. For
  `could not start`, `could not copy`, `could not link` and `error` it is the
  error text, and for `interrupted` and `terminated` it is empty.

A `copy` or `link` entry that is refused or fails does not stop the other
entries or the commands; a command that fails or is interrupted stops the
commands after it, which are then listed under `skipped`.

Command strings and command output are passed through secret redaction
before they are reported. Without the setting, claim output is unchanged and
carries no `worktree_setup` key.

Setup is applied only to a worktree the claim itself creates. In these two
cases nothing is copied, linked or run, and the record holds a single `setup`
entry under `skipped` that says why:

- The claim reuses a worktree that already exists (for example `--branch`
  naming a branch whose worktree is still there).
- The claim is made by `anvil run`. That command waits at most two minutes
  for its claim, less than one setup command may take, so prepare such a
  worktree by hand if the task needs it.

Trust rules:

- **`commands` is operator-only.** It is honoured from the global config, the
  home workspace, or an untracked project `config.yaml`. In a project
  `config.yaml` tracked by git it is ignored, with a note saying so: a
  repository must not be able to run commands on your machine when you claim
  a task. A tracked config can neither replace nor add to the commands in
  your global config, and [`anvil migrate-workspace`](migrations.md) does not
  carry them from a tracked config into the home workspace. A project config
  reached through a symbolic link that
  is itself tracked by git counts as tracked, and so does one for which git
  gives no answer (git is not installed, or a `.git` entry above the file
  cannot be read as a repository). `copy` and `link` may come
  from a tracked config. The block is merged per key, project over global: a
  project `copy` or `link` list replaces the global list, it does not extend
  it.
- **Entries are project-relative POSIX paths.** No absolute path, drive
  letter, backslash, or `.` / `..` component, and nothing under `.git` or
  `.anvil`. A malformed block (an unknown key such as `command`, a path
  that breaks these rules, or a command that cannot be written as UTF-8)
  fails the whole config load: anvil then runs with
  defaults, so every other setting in that file is ignored too until the
  block is fixed.
- **Sources stay inside the main checkout.** A missing source is skipped. A
  source whose real path (symbolic links resolved) lies outside the main
  checkout, or in Git metadata (`.git`, or the Git directory wherever
  `git init --separate-git-dir` put it) or the anvil state directory, is
  refused.
  `copy` takes regular files only and keeps the file mode; use `link` for a
  directory.
- **Destinations must be absent and git-ignored.** The destination is the
  same relative path in the worktree. Nothing is overwritten, nothing is
  written through a symlinked directory, and `git check-ignore` must report
  the path as ignored in the new worktree. `copy` and `link` therefore never
  add a diff or an untracked file to the task branch, and a plain
  `git worktree remove` keeps working. A `.gitignore` pattern ending in `/`
  (`node_modules/`) matches directories only, not a symbolic link of that
  name: write `node_modules` to be able to link it.
- **Commands** run through the shell with nothing to read on stdin (the null
  device, so no prompt can wait for an answer), each under a 10-minute
  timeout. What a command writes is not checked: keep its output
  git-ignored, or the files show up as untracked work on the task branch.
- **A linked directory is shared, not copied.** What one worktree writes into
  a linked `node_modules` is seen by the main checkout and every other
  worktree (see the warning above).

Limits:

- **Setup time comes out of the lease.** The lease starts when the claim is
  recorded and keeps running while commands run. With a short `--lease` it
  can expire during setup, and the claim is then reaped like any other stale
  claim. Keep the whole setup well under the lease.
- **Ignore status is checked once, when setup runs.** If `.gitignore` later
  stops ignoring a copied file or a link, it shows up as untracked in the
  worktree and `git add -A` would stage it.
- **A tool timeout interrupts setup.** A harness that kills the CLI when a
  tool call runs too long (for example after 120 seconds) interrupts setup:
  the claim stays held and the remaining commands are not run. A long install
  belongs in a command you run yourself in the worktree, or in a call with a
  raised timeout. A kill that cannot be caught (`SIGKILL`, or any forced
  termination on Windows) leaves no report beyond the stderr line printed
  before the first step.
- **A detached process outlives its command.** On POSIX each command runs in
  a session of its own, and a timeout or an interruption kills that process
  group. A process that has left the group (started with `setsid`, or a
  daemon that detaches itself) is not reached and keeps running. For the same
  reason a kill of anvil that cannot be caught leaves the running command
  behind, and nothing enforces its timeout any more.
- **Root-set claims get no setup.** `anvil roots claim` creates worktrees
  too; `worktree_setup` is not applied to them.
- Where symbolic links cannot be created (Windows without the privilege), a
  `link` entry fails with `could not link`.
- The MCP claim tools and `anvil bundle claim` never create worktrees, so
  they never run setup.

**See also:**
[`how-to/claiming-and-shipping-a-task.md`](how-to/claiming-and-shipping-a-task.md);
[`anvil release`](#release), [`anvil renew`](#renew),
[`anvil submit`](#submit).

### `anvil release` { #release }

**Synopsis:** Release a claim by `CLAIM_ID`, returning the task to `ready`.
Emits a `claim.released` event with the optional reason.

**Positional arguments:**

- `CLAIM_ID` *(required)* — claim id to release (e.g. `CFF1F8489`).

**Flags:**

- `--force` *(flag)* — force release even if the claim belongs to another
  actor. Without `--force`, releasing someone else's claim fails.
- `--reason TEXT` *(optional)* — human-readable reason for the release
  (recorded on the event).
- `--actor TEXT` *(optional)* — actor identity under claim's precedence. Without
  `--force`, it must exactly match the persisted owner.
- `--json` *(flag)* — emit the standard single-line envelope.
- `--cwd PATH` *(hidden)* — project directory. Defaults to `ANVIL_ROOT`, then cwd.

**Exit codes:**

- `0` — claim released. Also `0` for a bundle's coordinator claim that was
  already released, stale or force-released: the command says there was
  nothing left to release, and `--json` reports `"released": false`.
- `1` — `CLAIM_ID` not found, already released, or owned by another actor
  without `--force`; or the claim belongs to a bundle member, with or without
  `--force`. A member's claim is released with its bundle, by the coordinator:
  `anvil bundle release <bundle>`. Once the bundle's lease has expired the
  member claim has ended with it, and the refusal says there is nothing to
  release. Also `1` when the state checks refuse the release (`--json`: code
  `event_rejected`). One such case is a stale claim whose task another claim
  now holds: releasing it would take the task away from that holder.

**Example:**

```bash
anvil release CFF1F8489 --reason "blocked on upstream PR"
anvil release C4F2A7B91 --force --reason "actor abandoned"
```

**See also:** [`anvil claim`](#claim), [`anvil renew`](#renew).

### `anvil renew` { #renew }

**Synopsis:** Extend the lease heartbeat on `CLAIM_ID`. Prints the new lease
expiry and last-heartbeat timestamp. Use this from a long-running agent loop
to prevent the stale-claim reaper from reclaiming the task mid-flight.
Renewal is progress-gated: the lease is extended only when the claim shows
progress since the last heartbeat (a hook-recorded `file_changed` event on one
of the claim's expected files, or an accepted progress attestation; an edit made
without the file-change hook does not count). Otherwise the command prints "Renew declined" and
leaves the lease unchanged.

**Positional arguments:**

- `CLAIM_ID` *(required)* — claim id to renew (e.g. `CFF1F8489`).

**Flags:**

- `--actor TEXT` *(optional)* — actor identity under claim's precedence; it must
  exactly match the persisted owner.
- `--lease FLOAT` *(optional)* — lease extension in minutes. Overrides
  `default_lease_minutes` from config (same precedence as
  [`claim --lease`](#claim)).
- `--json` *(flag)* — emit the standard single-line envelope.
- `--cwd PATH` *(hidden)* — project directory. Defaults to `ANVIL_ROOT`, then cwd.

**Exit codes:**

- `0` — lease renewed, or renewal declined for lack of progress
  (`renewed: false` under `--json`).
- `1` — `CLAIM_ID` not found, already released, expired beyond recovery, or
  owned by another actor.

**Example:**

```bash
anvil renew CFF1F8489
anvil renew CFF1F8489 --lease 30   # extend by 30 minutes
```

**See also:** [`anvil claim`](#claim), [`anvil release`](#release).

### `anvil packet` { #packet }

**Synopsis:** Render a work packet for `TASK_ID` and write it to
`.anvil/packets/`. The packet bundles task definition, parent
feature, completed dependencies, open dependencies, related decisions, and
active claim metadata into a single self-contained artefact for an agent to
execute against.

**Positional arguments:**

- `TASK_ID` *(required)* — task id to render a work packet for (e.g.
  `T001`).

**Flags:**

- `--format {md,json}`, `-f` *(default: `md`)* — output format. `md` writes
  `packets/<TASK_ID>.md`; `json` writes `packets/<TASK_ID>.json`. Stdout
  echoes the rendered content matching the selected format: `md` after a
  `Wrote packet to <path>` line and a blank line, `json` alone (that line
  goes to stderr), so the JSON form can be piped to a parser.
- `--bundle` *(flag)* — render an aggregate execution-bundle packet. `TASK_ID`
  is then a bundle ID, and the output goes to `packets/<BUNDLE_ID>.md` or
  `.json`.
- `--prd TEXT` *(optional, `$ANVIL_PRD`)* — assert the task belongs to this PRD
  partition.
- `--attempt` — read bounded recorded attempt facts without writing a packet,
  reaping leases or appending an event. With `--bundle`, pass a bundle ID;
  all members share one frontier and cumulative limits.
- `--observation-at UTC` — explicit observation for advisory lease/timing facts;
  requires `--attempt`. Without it, current lease age remains unobserved.
- `--cwd PATH` *(hidden)* — project directory. Defaults to `ANVIL_ROOT`, then cwd.

Attempt output is JSON (`--format md` pretty-prints it). The shared reader caps
input at 32 MiB / 20,000 events, individual events at 1 MiB, row cells at 256 KiB,
and responses at 64 KiB. Overflow refuses. Raw output and private paths are absent;
runner stop, external waits and deployment remain unknown unless recorded.
Acceptance history and later invalidation remain distinct; execution sums and
wall-time overlap are separate. Reads grant no mutation or acceptance authority.

**Review tier.** Every packet carries a derived review tier —
`light` / `standard` / `max` — with one line of reviewer guidance
(markdown header + `review_tier` JSON key). The tier is a pure projection
over the six-dimension score plus the risk-confirmation flags, recomputed at
every read (never persisted): `max` when any dimension is unscored or
`review_risk`/`blast_radius` ≥ `review_tier_max_min`; `light` only when the
task passes the fast-lane gate AND `review_risk` ≤
`review_tier_light_risk_max` AND **both** the `blast_radius` and
`review_risk` scores are confirmed (via `anvil review tasks`); `standard`
otherwise. Two
`config.yaml` knobs move the boundaries (1–5 score scale, global-config
mergeable):

```yaml
review_tier_max_min: 4          # DEFAULT; review_risk/blast_radius at/above → max
review_tier_light_risk_max: 2   # DEFAULT; highest confirmed review_risk still light
```

The same tier appears on `anvil next`, `anvil show`, and the MCP
`get_task` / `get_next_task` responses.

**Exit codes:**

- `0` — packet written and echoed.
- `1` — `TASK_ID` not found.

**Example:**

```bash
anvil packet T001
anvil packet T001 --format json
```

**See also:** [`anvil claim`](#claim) (typically run before
generating the packet); the rendered packet feeds directly into Claude Code,
Cursor, or any MCP-aware agent.

---

### `anvil evidence-preflight` { #evidence-preflight }

`anvil evidence-preflight TASK_ID --json [--prd PRD_ID] [--observation-at UTC]`
reads advisory command-proof coverage for the current claim. It inspects the
complete buffer (at most 16 records / 1 MiB), retains failed captures, and reports
its digest, counts, skips, problems and required-proof coverage. The shared
attempt-reader limits also apply. It never initializes State, reaps leases,
writes a packet or submits evidence. Submission independently revalidates the
buffer at the append boundary. Overflow refuses rather than truncating proof input.

## Coordinated roots

`roots` is the CLI-only owner surface for one task that must reserve several
repositories. Enroll each exact checkout once, then submit a request file
whose roots and verification commands match the declared policy:

```bash
anvil roots enroll --repository-id app --path /work/app --origin https://example.test/org/app.git
anvil roots claim T001 --request-file root-set.json --actor agent --json
```

The request uses `anvil.root-set-request/v1` with a stable `request_id`, one
`primary_root_id`, and 1–16 roots. Each root declares `root_id`,
`repository_id`, absolute `path`, `expected_files`, and
`verification_commands`. The primary must be the State checkout and use the
task's declared verification commands; secondary commands come from enrollment.

Sequential tasks may need different secondary-root tests. After the previous
claim is terminal **and** its reservation has been reconciled with the runner
confirmed stopped, explicitly replace that owner's complete command list:

```bash
anvil roots enroll --repository-id library --path /work/library --origin https://example.test/org/library.git --replace-verification-policy --verification-command 'python -m unittest tests.test_next_change'
```

Replacement requires an existing exact alias and matching origin, a nonempty
bounded command list, no pending/bound/release-pending reservation, and no active
State claim across any enrolled alias. Expiration alone does not release those
guards. Identity checks, State reads and the policy write share the owner lock;
an unreadable alias refuses replacement. The flag never creates an enrollment or
adds an alias. A same-policy retry while idle is a no-op. Ordinary enrollment
still rejects a changed policy without the flag.

Each new claim freezes its exact list; accepted evidence, historical requests
and frozen facts remain unchanged. Do not enroll the union of future task tests
or execute later operational checks before their authority gates. This option
changes development verification policy, not live operational permission.

If a claim response is lost, derive its lookup identity from the retained
original inputs without reading the owner registry:

```bash
anvil roots request-digest T001 --request-file root-set.json --actor agent --json
```

`anvil roots status --request-id ID --request-digest SHA256 --actor ACTOR` and
`anvil roots reconcile` require that original actor and immutable digest. A
claim is `ready` only after every retained Git target and its canonical claim
facts match. Enrolled repositories reject ordinary and bundle claims, including
`--force`; use this surface to coordinate them. Root-set renew and release use
the existing `anvil renew` and `anvil release` commands. Release records a
`release_pending` global overhold until runner-stop reconciliation can prove no
write authority remains. MCP intentionally does not create, renew, or release
coordinated root-set claims.

`roots claim` also accepts `--lease MINUTES` (same meaning as
[`claim --lease`](#claim)). `roots reconcile` has two release flags:
`--confirm-runner-stopped` is required to release the owner reservation once
its claim is terminal (without it the command refuses with
`root_set_reconciliation_required`), and `--cancel-if-no-claim` releases a
`pending` reservation only when the owner journal proves no State append was
attempted; prepared Git targets are retained.

Per-root evidence remains root-qualified through the owner surface. Submit a
retained `anvil.root-set-evidence/v1` manifest, then use its read-only status
command after an interrupted response:

```bash
anvil roots submit-evidence T001 --request-file root-set.json --manifest-file evidence.json --actor agent --json
anvil roots evidence-status T001 --request-file root-set.json --manifest-file evidence.json --actor agent --json
```

When a frozen command is outside hook capture, pass its canonical claim-bound
artifact with `--command-proof-file proof.json` on `roots submit-evidence`.
The artifact is validated with the same claim, command, time, and repository
checks as ordinary `submit` before the single evidence event is appended.

This records evidence for the one frozen coordinated claim and leaves acceptance
to the existing independent review flow.

## Execution bundles

Bundle commands coordinate an ordered milestone through one coordinator claim, member
evidence, a bounded multi-angle review, and delivery reconciliation. All accept `--json`
and hidden `--cwd PATH`. Mutating commands accept `--actor`; when omitted, Anvil uses its
normal actor resolution. Errors default to the stable `bundle_error` code. An unready
completion uses `bundle_not_ready`, and `bundle claim` can also return `actor_mismatch`,
`prd_source_unapproved`, or a claim-plan or root-set code.

### `anvil bundle create` { #bundle-create }

`anvil bundle create B001 T001 T002 --prd release --coordinator lead`
creates a planned bundle with ordered member tasks; `--prd` qualifies bare
member ids in that named PRD, while cross-PRD members still require `<prd>:T001`.
Policy flags are `--max-tasks` (12),
`--max-serial-stages` (6), `--max-reviews` (3), `--max-rereviews` (1), and repeatable
`--required-angle`.

### `anvil bundle show` { #bundle-show }

`anvil bundle show B001` prints the bundle, coordinator claim, review count, checkpoint,
and supersession state. JSON mode returns `bundle`, `claim`, and `reviews`.

### `anvil bundle list` { #bundle-list }

`anvil bundle list [--prd PRD_ID]` lists bundles in stable ID order, optionally filtered
to one PRD.

### `anvil bundle claim` { #bundle-claim }

`anvil bundle claim B001` atomically creates the coordinator claim and member task
authorizations. `--shared-tree` explicitly accepts a shared checkout; required worktree
isolation otherwise directs callers to the top-level Git-aware bundle claim path.
The owning PRD must remain exactly approved for its canonical source at the pre-log
claim boundary; drift refuses without a claim, bundle-status change, or Git mutation.
JSON output includes the exact coordinator identity plus structured renew, release,
progress, and complete argv/environment continuations; no task-submit command is emitted.

`--expected-scope-digest SHA256` binds a claim to a previously inspected bundle
execution plan. Scoped grants require independent members; internal dependency
edges refuse before custody is acquired. Their member acceptance requires
finalized bundle review. Legacy unscoped sequential grants retain their existing
flow. Changes to the project, bundle, owning PRD lineage or selected members
refuse under the native claim lock. Unrelated task changes do not invalidate it.

### `anvil bundle execution-plan` { #bundle-execution-plan }

`anvil bundle execution-plan B001 --max-workers 8 --json` returns current member
custody, a scope digest, blockers, counts and an advisory conflict-free dispatch
wave. It does not spawn workers or accept evidence. Pending review frees worker
capacity; dependencies still require `done`. The native 500-member ceiling is a
planning limit, not a measured concurrency guarantee.

### `anvil bundle renew` { #bundle-renew }

`anvil bundle renew B001` renews the active coordinator lease after stale-claim reaping.

### `anvil bundle release` { #bundle-release }

While a bundle is `active`, `anvil bundle release B001 [--reason TEXT]` releases the
coordinator claim and marks the bundle `replan_required`. Only members with active
authorizations return to `ready`; already-submitted members remain `needs_review`.
Releasing after completion does not reset the review-state bundle or its submitted
members, and the public surface cannot reacquire that coordinator claim. A repeat, or a
release after the lease has expired, releases nothing: the command says there was nothing
left to release, and `--json` carries `"released": false` beside the bundle and the claim
(`true` when this call released the claim). Release is not
pause/resume; see the recovery guide below.

### `anvil bundle packet` { #bundle-packet }

`anvil bundle packet B001 [--format markdown|json]` renders the aggregate coordinator work
packet.

### `anvil bundle progress` { #bundle-progress }

`anvil bundle progress B001 PHASE [--detail TEXT] [--member-task TASK_ID ...]` records an
audited coordinator heartbeat for the active bundle.

### `anvil bundle complete` { #bundle-complete }

`anvil bundle complete B001` opens bundle review only when every member has completion
evidence bound to its current member claim and all enforceable evidence claims pass. It is
retry-safe. Failure returns `bundle_not_ready` with per-member blockers and does not append
a progress event.

### `anvil bundle status` { #bundle-status }

`anvil bundle status [BUNDLE_ID]` reports claimability, rollups, refusal codes, and concrete
remediation for one or all bundles.

### `anvil bundle review` { #bundle-review }

`anvil bundle review B001 --round 1 --angle security --decision approve` records one
independent adversarial verdict. `--decision` accepts `approve`, `reject`, or
`needs_changes`; `--notes` records reviewer context.

### `anvil bundle finalize-review` { #bundle-finalize-review }

`anvil bundle finalize-review B001` advances only after the configured number of unique
reviewers and required angles pass with no blocking verdict.

### `anvil bundle checkpoint` { #bundle-checkpoint }

`anvil bundle checkpoint B001 [--commit SHA] [--pr-url URL]` records canonical delivery
metadata; at least one delivery identifier is required.

### `anvil bundle reconcile` { #bundle-reconcile }

`anvil bundle reconcile B001 [--commit SHA] [--pr-url URL] [--merged]` idempotently
reconciles checkpoint and integration state. At least one of `--commit` or `--pr-url` is
required; `--merged` alone is not a delivery reference.

### `anvil bundle supersede` { #bundle-supersede }

`anvil bundle supersede B001 --replacement B002` marks `B001` superseded by replacement `B002` while
retaining the original audit history. A replacement created after the source reaches
`replan_required` may retain the same members; supersession reopens shared
`needs_review` tasks to `ready` while preserving their prior evidence.

The normal lifecycle is:

```text
create -> claim -> packet/progress -> member submit -> complete
       -> review (independent reviewers) -> finalize-review
       -> checkpoint/reconcile
```

### `anvil bundle withdraw` { #bundle-withdraw }

`anvil bundle withdraw B001 --reason "Plan is no longer needed" --actor lead`
withdraws a pristine planned bundle. Only its coordinator may withdraw it, and
any member claim/evidence history, bundle claim/review history, or delivery
checkpoint causes refusal. Withdrawal releases the unused reservation without
changing member tasks or deleting the bundle's immutable history. It does not
cancel active work; use the existing release/replan flow for claimed bundles.

See [Coordinating a milestone bundle](how-to/coordinating-a-bundle.md) for runnable
coordinator-only and bounded-delegation flows, replan recovery, adoption, and delivery
semantics.

---

## Submit and apply

### `anvil submit` { #submit }

**Synopsis:** Record completion evidence for `TASK_ID`; auto-releases the
active claim and transitions the task to `needs_review`. Emits an
`evidence.submitted` event with the commands run, files changed, optional
output excerpt (truncated to 8000 chars), PR url, commit SHA, and known
limitations. Prints separate gate diagnostics for descriptive
`required_evidence` and typed `required_proofs`.

**Positional arguments:**

- `TASK_ID` *(required)* — task id to submit evidence for (e.g. `T001`).

**Flags:**

- `--commands TEXT` *(required, repeatable)* — verification commands that
  were run, one per occurrence (embedded commas preserved). A single
  occurrence is still split on commas for backward compatibility.
- `--files-changed TEXT` *(required, repeatable)* — file paths modified, one
  per occurrence. A single occurrence is still split on commas.
- `--category TEXT` *(optional, default `completion`)* — the evidence role
  (evidence contracts, issue #153): `completion`, `diagnostic`, `blocked`,
  `advisory`, or `promotion_quality`. `diagnostic`/`advisory` evidence can
  never satisfy a completion claim; `blocked` records that the claim could
  not be proven (and refuses the claim gate). An invalid value exits 1 with
  code `invalid_category`. See the evidence-contract gate under
  [`anvil apply`](#apply).
- `--output-file PATH` *(optional)* — path to a file whose content is used
  as the output excerpt (read with `errors="replace"`, truncated to 8000
  chars). Descriptive only: it never creates a typed command proof or
  satisfies `required_proofs`.
- `--command-proof-file PATH` *(optional, repeatable)* — import a bounded,
  versioned claim-bound command-proof artifact. Every artifact in the batch
  must match the explicit active claim, exact actor, generation, task/PRD
  revision, repository and canonical cwd, and one exact `--commands` value.
  Validation is all-or-nothing before evidence is recorded. For signed proofs,
  current issuer membership in `ANVIL_TRUST_LIST` or `~/.anvil/trust.txt` is
  required at append and replay; preserve and restore that trust configuration
  with state or replay fails closed. Self-attested replay is trust-list
  independent.
- `--pr-url TEXT` *(optional)* — pull request URL.
- `--commit-sha TEXT` *(optional)* — commit SHA associated with this
  submission.
- `--known-limitations TEXT` *(optional)* — known limitations or caveats.
- `--screenshots TEXT` *(optional)* — comma-separated paths to screenshot
  files. Required when the task's `verification.required_evidence` includes
  an item matching "screenshot" (the gate checks `evidence.screenshots` is
  non-empty). Default: `[]`.
- `--actor TEXT` *(optional)* — actor submitting evidence under claim's
  precedence. An active claim requires its exact owner; mismatch refuses before
  evidence is appended.
- `--prd TEXT` *(optional, `$ANVIL_PRD`)* — PRD partition to target on a
  multi-PRD project; qualifies bare task IDs (e.g. `T001` → `<prd>:T001`) for
  non-default PRDs, scopes `next_ready`, and rejects explicit `<prd>:T001`
  references from another PRD (`prd_mismatch`).
- `--json` *(flag)* — emit the standard single-line envelope.
- `--cwd PATH` *(hidden)* — project directory (`ANVIL_ROOT`, then cwd).

**Exit codes:**

- `0` — evidence recorded and claim auto-released. The "evidence gate"
  summary may report INCOMPLETE without changing the exit code (gate
  feedback is informational; the human reviewer decides at `apply` time).
- `1` — no active claim found for `TASK_ID` (run `claim` first), PRD
  mismatch/ambiguity (`prd_mismatch` / `prd_ambiguous`), actor mismatch, or
  invalid submission/proof arguments.

With `--json`, additive proof receipts are returned as
`claim_bound_command_proofs` and `hook_command_proofs`. Hook receipts include
the exact claim ID, generation, actor, and semantic digest. Missing typed command
requirements are listed in `missing_claim_bound_proofs`; descriptive legacy
gaps remain separate in `missing_legacy_evidence` while the historical
`evidence_gate` envelope is preserved.

**Observed files.** `submit` also reads from git what the claim branch really
changed: the files committed on the task's branch since its merge base with
the base it started from. Three bases are tried: `origin/<default>` as last
fetched (the local default branch when there is no origin), the local default
branch, and the commit recorded as the start of the task's first claim on
that branch. The one the branch is the fewest commits ahead of is used, and
the first of them wins a tie, so commits that are on the local default branch
but not pushed yet, or on the branch the claim was started on, are not taken
for the task's. A branch is never measured from itself: a claim made on the
default branch is measured from the nearer of `origin/<default>` and that
start commit, or from the start commit alone when there is no origin. `submit`
compares the list of files with what was declared and with what was reported,
and names three things:

- **Outside the claim's expected files** — a changed file that the claim's
  `expected_files` does not list. Reported only when the claim declares a
  scope: an empty `expected_files` means the scope is unknown, not that
  nothing is allowed.
- **Reported but not changed** — a path given to `--files-changed` that the
  branch did not change.
- **Changed but not reported** — a file the branch changed that
  `--files-changed` does not list. When nothing was reported at all, the
  report says so once instead of listing every file.

Paths are compared the way the claim overlap check compares them: relative
spelling, separators and case are normalized. Files are named from the
project directory, as the PRD and `--files-changed` name them. With the
default home-workspace state the project is the whole checkout, wherever in
it the command is run, and the names are the ones git gives. When the project
and its state are in a subdirectory of a larger repository, git's names are
translated to that directory: `files` and the three lists are then relative
to the project, and a file elsewhere in the repository starts with `../`. A
reported absolute path inside the checkout is read as the file it points at,
and so is one inside the checkout the claim was made in (its own worktree, or
one added by hand), whichever checkout the report is read from.
An `expected_files` entry is one file path; a directory or a pattern covers
nothing but itself. A renamed file is listed under its old and its new path.

The report is advisory. It never changes the exit code or refuses the
submission. When `submit` observes changed files on the claim branch, it persists
the `files` list (`observed_files`, capped at 200 entries) on both the evidence
record and the `evidence.submitted` event (omitted/`null` when observation is
skipped), and `anvil show` surfaces it; binding the list into signed
`AcceptanceProof`s is not part of submission. `apply` re-reads the branch from
git rather than mutating stored evidence. Only committed changes count, so
work that is still uncommitted is not observed. `submit` does not fetch; the
base is read from the refs as they stand.

Text output is unchanged when there is nothing to say. Otherwise it adds a
short block with at most ten paths per list, then `+N more`. With `--json`
the block is always present as `data.observed_files`:

```json
{
  "branch": "agent/t001-login",
  "base_ref": "origin/main",
  "files": ["src/auth/login.py", "src/auth/session.py"],
  "files_count": 2,
  "outside_scope": ["src/auth/session.py"],
  "outside_scope_count": 1,
  "reported_not_changed": [],
  "reported_not_changed_count": 0,
  "changed_not_reported": ["src/auth/session.py"],
  "changed_not_reported_count": 1
}
```

`base_ref` names the base that was used: a ref name, or the full commit id
when a claim's start commit was the nearest. Text shows a commit id by its
first 12 characters. Each list holds at most 200 paths, and the `_count`
beside it is the real total. When nothing was reported,
`changed_not_reported` stays empty and its count equals `files_count`. When
the comparison cannot be made, the block is
`{"skipped": "<reason>"}` instead and text mode prints nothing. That happens
when no branch is recorded for the task, git is missing, the directory is not
a repository, no base resolves, git cannot diff the branch, the branch has no
committed change that the base lacks (nothing is committed yet, or the branch
is already merged), or the claim belongs to a bundle or a root set (one shared
branch, or several repositories, is not one task's work).

Four limits follow from reading the branch as a whole, from the nearest base
that can be found:

- **Stacked branches.** A claim made on a branch cut from another unmerged
  branch lists only its own files for as long as the stack is left as it was.
  Once the whole stack is rebased onto a newer default branch, the default
  branch is the nearest base and the parent branch's files are listed too.
  When the parent gains a commit and the claim branch is rebased onto it, the
  recorded start commit is still the nearest base, and only the files of that
  new commit are listed beside the task's own. A branch claimed from the
  default branch and later rebased onto an unmerged branch lists that
  branch's files.
- **Commits made before the first claim.** When a task's first claim is
  attached to a branch that already holds commits for the task, those commits
  are not listed: they cannot be told from the work of a parent branch.
- **A claim on the default branch.** A task claimed on the default branch
  itself has no branch of its own, so every commit made there since its first
  claim is listed, whichever task made it.
- **A committed event log.** In a project that commits its event log
  (`events_storage: git`), the log is a committed file and is listed like any
  other.

**Example:**

```bash
anvil submit T001 \
  --commands "pytest tests/test_auth.py, ruff check src/auth" \
  --files-changed "src/auth/login.py, tests/test_auth.py" \
  --pr-url "https://github.com/acme/api/pull/42" \
  --commit-sha "abc123def"
```

For a task whose `required_evidence` includes a "screenshots" item, attach
the captures with `--screenshots`:

```bash
anvil submit T002 \
  --commands "pytest tests/test_ui.py" \
  --files-changed "src/ui/login_page.py" \
  --screenshots "docs/images/login-before.png,docs/images/login-after.png"
```

**See also:** [`anvil claim`](#claim) for the prior step;
[`anvil apply`](#apply) for human review;
[`docs/evidence-buffer.md`](evidence-buffer.md) for the hook-captured evidence
buffer, descriptive `--output-file` behavior, and claim-bound proof import.

### `anvil apply` { #apply }

**Synopsis:** Human review gate. Without `--approve` / `--reject`: review-only
mode — prints the evidence-gate summary and the current status. With
`--approve`: transition `needs_review` → `accepted` → `done`. With
`--reject`: transition `needs_review` → `drafted` (rework path). Emits a
`task.applied` event with the reviewer, decision, notes, and immutable
engine-derived rejection provenance.

**Positional arguments:**

- `TASK_ID` *(required)* — task id to apply a review decision to (e.g.
  `T001`).

**Flags:**

- `--approve` *(flag)* — approve: transition `needs_review` → `accepted`
  → `done`.
- `--reject` *(flag)* — reject: transition `needs_review` → `drafted`.
  Requires `--reason`. Mutually exclusive with `--approve`.
- `--reason TEXT` *(required with `--reject`, optional with `--approve`)* —
  review notes.
- `--reason-code CODE` *(optional; `--reject` only)* — bounded reviewer
  assertion. The engine derives `quality`, `evidence_resubmission`, or
  `process` from persisted evidence and claim state; callers cannot select the
  category.
- `--quality-finding CODE` *(repeatable; `--reject` only)* — typed quality
  finding such as `correctness`, `security`, or `tests`. Any typed quality
  finding forces the rejection to count as quality.
- `--reviewer TEXT` *(optional)* — reviewer identity; defaults to `$ANVIL_ACTOR`,
  `$USER`, or `human`.
- `--strict` / `--no-strict` *(optional)* — enforce or waive the
  completion-evidence gate for this invocation. Precedence: this flag >
  `$ANVIL_STRICT_EVIDENCE` > `strict_evidence` in config > advisory. When
  strict, `--approve` refuses with code `evidence_incomplete` if required
  evidence is missing. `--reject` is never affected.
- `--invalidation-preview` *(flag)* — read the exact accepted-attempt binding
  without mutation (see
  [Accepted-attempt invalidation](#accepted-attempt-invalidation)).
- `--invalidate-accepted FILE` *(optional)* — apply a reviewed
  accepted-attempt invalidation JSON; requires `--reviewer`.
- `--json` *(flag)* — emit the standard single-line envelope.
- `--cwd PATH` *(hidden)* — project directory (`ANVIL_ROOT`, then cwd).

**Merge check.** Review-only mode and `--approve` also run a cheap
base-freshness probe against the task's claim branch (behind-count vs
`origin/<default>`, textual-conflict check; never the heavy merged-tree run
— that is [`anvil merge-check --run-checks`](#additional-commands)). The
`merge_check` config knob sets the mode:

```yaml
merge_check: advisory   # DEFAULT — report staleness, approval proceeds
# merge_check: strict   # refuse --approve (exit 1, code base_stale) when the
#                       # branch is VERIFIABLY behind its base or conflicted
# merge_check: "off"    # skip the probe entirely
```

**Worktree isolation.** The `worktree_isolation` config knob sets the claim
isolation mode:

```yaml
worktree_isolation: advisory   # DEFAULT — warn when a new claim would share
#                              # the working tree with another active claim
# worktree_isolation: require  # every claim isolates into a git worktree by
#                              # default (as if --worktree); --shared-tree is
#                              # the explicit opt-out. Fail-closed: if the
#                              # worktree cannot be created the claim is
#                              # released and refused.
# worktree_isolation: "off"    # flag-only (--worktree) behavior
```

The MCP `claim_task` tool honors the same policy: under `require` it refuses
unless `shared_tree=true` (the MCP server cannot create worktrees itself);
under `advisory` the shared-checkout warning is returned in the response
`warnings` list.

Local-first: offline / no-remote projects degrade to the local default
branch and are never refused; an unverifiable probe never gates (a probe
*error* under `strict` prints a stderr warning and skips the gate rather
than blocking). `--reject` is never affected. The JSON envelope carries the
report under `data.merge_check` (and inside `error.merge_check` on a strict
refusal).

> **Ordering caveat — apply before you merge.** The probe measures the
> task's *local* claim branch against the base. In a merge-first workflow
> (PR squash-merged, then `apply`), the surviving local branch is behind the
> base *by its own merge commit* and reads as `STALE` — a false positive
> (there is no reliable git signal for "already squash-merged"). Run
> `apply --approve` before merging the PR, or expect the advisory note; do
> not enable `merge_check: strict` in a merge-first workflow.

**Observed files.** `apply` repeats the observed-files report described under
[`anvil submit`](#submit), so the reviewer sees it without running anything
else. The comparison is made again from git at review time. The reported list
is the `files_changed` stored on the task's latest evidence, and the scope is
the `expected_files` of the claim that evidence was submitted under. The
branch is the one recorded on that claim. The base is chosen as in `submit`,
with the base the merge check just resolved in place of `origin/<default>` as
last fetched; with `merge_check: "off"`, and on `--reject`, the refs are read
as they stand and nothing is fetched.

The JSON envelope carries the block under `data.observed_files` in
review-only mode and with `--approve` or `--reject`, and under
`error.observed_files` on a strict merge refusal. Text mode prints it after
the merge-check line in review-only mode, on `--approve` and on a strict
merge refusal, and only when there is drift or a mismatch. It is advisory on
every path: it never refuses an approval and never changes the exit code, and
it covers committed changes only. Once the branch has been merged into the
base by a merge commit or a fast-forward, it holds nothing the base lacks and
the block is skipped. That is one more reason to run `apply` before merging.

**Evidence-contract gate (auto-strict).** A task that declares an evidence
contract — named `claims` and/or `Artifact assertions` in its PRD block (see
`docs/prd-template.md`) — is held to it at `--approve` **independent of
`strict_evidence`**. `apply` re-evaluates the artifacts at approval time and
prints a per-claim verdict (`claim_verdict` JSON key; human `Claim <id>:
<VERDICT>` lines). Per-claim verdict vocabulary:

| Verdict | Meaning |
|---|---|
| `passed` | every bound assertion/proof satisfied on completion-category evidence |
| `failed` | an artifact assertion **contradicted** the claim on an existing artifact |
| `incomplete` | a required proof is unmet, the artifact is not yet written, a named claim binds no contract, or no evidence was submitted |
| `blocked` | the evidence's `category` is `blocked` — the claim could not be proven |
| `diagnostic_only` | assertions pass but the evidence is `diagnostic`/`advisory` — excellent context, proves no completion claim |

The overall verdict is the worst per-claim one (`failed` > `blocked` >
`incomplete` > `diagnostic_only` > `passed`). When any **enforceable**
unproven claim remains, `--approve` refuses with exit 1 and error code
`claim_unproven`; the task stays in `needs_review`. Named claims always
enforce; on the implicit task-level claim, an unmet **command proof alone**
stays governed by `strict_evidence` — everything else on that claim (an
artifact-assertion contradiction, an unwritten or missing artifact, no
evidence submitted, or a `blocked`/`diagnostic_only` category) always
enforces regardless of `strict_evidence`. `--reject` is never gated. An advisory `Intent check` block
(`intent_warnings`) additionally flags task intents that no claim or
assertion covers — never blocking.

**Exit codes:**

- `0` — review decision recorded, **or** review-only mode (neither
  `--approve` nor `--reject`) printed the summary.
- `1` — `TASK_ID` not found; task is not in `needs_review` status; both
  `--approve` and `--reject` were passed; `--reject` was passed without
  `--reason`; `merge_check: strict` refused a stale/conflicted branch
  (code `base_stale`); strict evidence mode refused an approval with missing
  required evidence (code `evidence_incomplete`); or the **claim gate** refused
  a task whose evidence contract has an unproven claim (code `claim_unproven`,
  see below).

**Example:**

```bash
anvil apply T001                                      # review-only
anvil apply T001 --approve --reviewer "alex"
anvil apply T001 --reject --reason "missing tests for edge case X"
anvil apply T001 --reject --reason "security boundary" --quality-finding security
```

**See also:** [`anvil submit`](#submit) for the prior step;
[`anvil show`](#show) to inspect the submitted evidence.

---

## Sync

### `anvil sync` { #sync }

**Synopsis:** Run the `ReconciliationEngine` and print a report of any
discrepancies between local state, configured providers, and the event log.
With `--fix`, additionally apply each suggested fix; combine with `--yes` for
CI / non-interactive contexts. Named subcommands (`github`, `provider`) take
over when invoked — this bare form only runs when no subcommand is supplied.

**Flags:**

- `--fix` *(flag)* — after scanning, apply each suggested fix. Requires
  `--yes` in non-interactive mode (stdin/stdout not a tty).
- `--yes` *(flag)* — skip the confirmation prompt before applying fixes.
- `--cwd PATH` *(hidden)* — project directory. Defaults to `ANVIL_ROOT`, then cwd.

**Exit codes:**

- `0` — scan completed; or scan completed and operator declined the apply
  prompt; or `--fix --yes` applied all fixes successfully.
- `1` — `--fix` was passed without `--yes` in non-interactive mode.

**Example:**

```bash
anvil sync                # scan + print report
anvil sync --fix --yes    # scan + auto-apply
```

**See also:** [`anvil sync github`](#sync-github);
[`anvil sync provider`](#sync-provider);
[`docs/sync-providers.md`](sync-providers.md) for the provider contract.

### `anvil sync github` { #sync-github }

**Synopsis:** Sync tasks against GitHub Issues. Convenience alias for
`anvil sync provider github_issues`. Default (neither `--push` nor
`--pull`) runs both directions. Every mapping resolves conflicts through
`prompt` today: the strategy is set to `prompt` on first push and nothing
changes it afterwards, so the `local_wins` and `manual_merge` strategies
cannot be set on a mapping (a `prompt` conflict still resolves to local
under `--yes`, on a non-tty, or when you answer `local`). `--fix` forces the `remote_wins` decision on every conflict for
this run; it records the decision (`remote_ahead`, blocking `--push`
overwrite) without applying remote content to the local task (see
[Conflict resolution strategies](github-sync.md#conflict-resolution-strategies)).

**Flags:**

- `--push` *(flag)* — push local tasks to GitHub only (skip pull).
- `--pull` *(flag)* — pull remote issues to local only (skip push).
- `--watch` *(flag)* — long-running poll loop; Ctrl-C to exit. Each iteration
  is isolated (per-task failures do not kill the daemon).
- `--fix` *(flag)* — force the `remote_wins` decision on every conflict
  detected in this pull. Keeps the mapping at `remote_ahead` and blocks
  `--push` overwrite; remote content is not applied to the local task, and
  mappings already in the `conflict` state are not selected.
- `--task TEXT` *(optional)* — scope sync to a single task id (e.g. `T001`).
- `--prd TEXT` *(optional, `$ANVIL_PRD`)* — PRD partition to target on a
  multi-PRD project.
- `--yes` *(flag)* — auto-confirm conflict prompts; defaults to `local_wins`
  in non-interactive mode.
- `--health` *(flag)* — probe provider reachability and auth; print status;
  exit. Does not require an initialised project (useful for pre-init
  connectivity sanity checks).
- `--interval INTEGER` *(default: `60`)* — poll interval seconds with
  `--watch`. Use `0` for a single iteration (test seam).
- `--cwd PATH` *(hidden)* — project directory. Defaults to `ANVIL_ROOT`, then cwd.

**Exit codes:**

- `0` — sync iteration completed successfully.
- `1` — provider cannot be instantiated (e.g. missing `GITHUB_REPOSITORY` or
  `GITHUB_TOKEN`); audit emission catastrophic failure.
- `2` — one or more tasks parked awaiting `manual_merge` resolution. Not
  reachable today, because no mapping can be set to `manual_merge`.

**Example:**

```bash
anvil sync github --health
anvil sync github --push --task T001
anvil sync github --watch --interval 30
```

**See also:** [`how-to/syncing-with-github.md`](how-to/syncing-with-github.md);
[`docs/github-sync.md`](github-sync.md);
[`anvil sync provider`](#sync-provider) for the generic form.

### `anvil sync provider` { #sync-provider }

**Synopsis:** Push/pull against a registered sync provider by id. Same
mechanics as `sync github`, but the provider id is supplied as a positional
argument so contributor-registered providers (Monday, Linear, custom
trackers, etc.) can be invoked without a dedicated alias.

**Positional arguments:**

- `PROVIDER_ID` *(required)* — sync provider id (e.g. `github_issues`,
  `monday`, `linear`). On miss, prints the list of registered providers.

**Flags:**

- `--push` *(flag)* — push local tasks only (skip pull).
- `--pull` *(flag)* — pull remote tasks only (skip push).
- `--watch` *(flag)* — long-running poll loop; Ctrl-C to exit.
- `--fix` *(flag)* — force the `remote_wins` decision on every conflict
  detected in this pull (keeps mapping `remote_ahead` and blocks `--push`;
  remote content is not applied).
- `--task TEXT` *(optional)* — scope sync to a single task id.
- `--prd TEXT` *(optional, `$ANVIL_PRD`)* — PRD partition to target on a
  multi-PRD project.
- `--yes` *(flag)* — auto-confirm conflict prompts.
- `--health` *(flag)* — probe provider; print status; exit.
- `--interval INTEGER` *(default: `60`)* — poll interval seconds with
  `--watch`.
- `--cwd PATH` *(hidden)* — project directory. Defaults to `ANVIL_ROOT`, then cwd.

**Exit codes:**

- `0` — sync iteration completed.
- `1` — unknown `PROVIDER_ID`, provider instantiation failed, or audit
  emission catastrophic failure.
- `2` — one or more tasks parked awaiting `manual_merge` resolution (not
  reachable today).

**Example:**

```bash
anvil sync provider github_issues --health
anvil sync provider monday --push --task T015
```

**See also:** [`docs/sync-providers.md`](sync-providers.md) for the provider
registration contract; [`anvil sync github`](#sync-github) for the
GitHub-specific alias.

---

## Cross-harness

### `anvil mcp-config` { #mcp-config }

**Synopsis:** Print the paste-ready MCP server config block for a target MCP
client, with the `anvil` server pointed at this checkout's `bin/anvil-mcp` by
**absolute path** (not `${CLAUDE_PLUGIN_ROOT}`). Generated config exposes the
lean 27-tool execution surface by default. Add `ANVIL_MCP_PLANNING=1` to the
emitted server environment when the client needs all 39 tools. The command is
read-only and project-free (mirrors `anvil describe`):
it never opens a backend, runs from any directory, and only *prints* config — it
never mutates the client's own settings file. In text mode the config goes to
stdout (paste-clean) and a one-line `# paste into <file>` hint goes to stderr.

**Argument:**

- `CLIENT` *(required)* — one of `claude-code`, `antigravity`, `cursor`,
  `windsurf`, `cline`, `vscode`, `zed`, `codex`, `opencode`, `roo`, `amp`,
  `continue`, `goose` (13 clients). The envelope differs per client: top key
  `mcpServers` / `servers` / `context_servers` / `mcp` / `amp.mcpServers` / `extensions`,
  and the format is JSON for most clients, TOML for `codex`, and YAML for
  `continue` and `goose`. The inner server spec is usually
  `{command, args[, env]}`; `opencode`, `continue`, and `goose` have their
  own client-specific shapes (e.g. `opencode` nests env vars under
  `environment`, not `env`; `goose` uses `cmd`/`envs`).

**Flags:**

- `--uv-run` *(flag)* — emit the explicit `uv run --quiet --project <bin> python -P -m
  anvil.mcp_server` invocation instead of the `bash <bin>/anvil-mcp` wrapper
  (use on hosts without bash). Automatic on Windows, and always used for
  `codex` and `antigravity`.
- `--root PATH` *(option)* — inject `"env": {"ANVIL_ROOT": "<dir>"}` to pin the
  project root. Omitted by default (the client's cwd decides).
- `--json` *(flag)* — emit the standard single-line envelope; `data` carries
  `{client, target_file, format, config_text}` and nothing goes to stderr.

**Exit codes:**

- `0` — config printed.
- `2` — unknown client (under `--json`, `error.code` is `bad_request`).

**Example:**

```bash
anvil mcp-config cursor              # prints the mcpServers JSON block
anvil mcp-config codex               # prints the [mcp_servers.anvil] TOML block
anvil mcp-config continue            # prints the .continue/mcpServers/anvil.yaml block
anvil mcp-config --uv-run vscode     # explicit uv invocation (no bash)
anvil mcp-config --json cursor | jq -r .data.config_text
```

**See also:** [`AGENTS.md`](https://github.com/fakoli/anvil/blob/main/AGENTS.md) for the MCP-tool ⇄ CLI-command table;
[`docs/how-to/using-anvil-on-any-harness.md`](how-to/using-anvil-on-any-harness.md)
for the full cross-harness walkthrough.

---

## Hook subcommands (internal — invoked by `hooks.json`)

These commands are called by the shell-free Python dispatcher wired in
`hooks/hooks.json`; retained bash wrappers in `hooks/` call the same
subcommands for compatibility. They are not end-user commands. They are
documented here because contributors writing custom hooks need the flag list.
Every bundled hook subcommand **always exits 0**: hook
failures must never block the calling tool or session. The one exception is
the opt-in `hook stop-gate`, which exits 2 to block a turn that ends with a
claimed task and no submitted evidence.

### `anvil hook check-claim` { #hook-check-claim }

**Synopsis:** Used by `hook dispatch check-claim` (PreToolUse on Edit / Write /
NotebookEdit) and its legacy `hooks/check-claim.sh` wrapper. Checks whether
`FILE` is within the scope of an active claim.
If `FILE` is in the `expected_files` of a claim owned by a *different* actor,
warns to stderr. Silent in every other case.

**Flags:**

- `--file TEXT` *(required)* — path of the file about to be modified.
- `--actor TEXT` *(required)* — session actor / `session_id`.
- `--cwd PATH` *(hidden)* — project directory. Defaults to `ANVIL_ROOT`, then cwd.

**Exit codes:**

- `0` — always. Errors are silently swallowed; hooks must never block the
  tool.

**Example (equivalent legacy-wrapper call):**

```bash
anvil hook check-claim --file "src/auth/login.py" --actor "$SESSION_ID"
```

**See also:** [`docs/architecture.md`](architecture.md) for the hook contract;
`bin/src/anvil/cli/hooks.py` for the active dispatcher; `hooks/check-claim.sh`
for the legacy wrapper.

### `anvil hook record-file-change` { #hook-record-file-change }

**Synopsis:** Used by `hook dispatch record-file-change` (PostToolUse on Edit /
Write / NotebookEdit) and its legacy `hooks/record-file-change.sh` wrapper.
Appends a `file_changed` event to both the SQLite
events table and `events.jsonl` so the audit log has a record of every file
mutation made during a session.

**Flags:**

- `--file TEXT` *(required)* — path of the file that was modified.
- `--tool TEXT` *(required)* — tool name (e.g. `Edit`, `Write`,
  `NotebookEdit`).
- `--actor TEXT` *(required)* — session actor / `session_id`.
- `--cwd PATH` *(hidden)* — project directory. Defaults to `ANVIL_ROOT`, then cwd.

**Exit codes:**

- `0` — always. Errors are silently swallowed.

**Example (equivalent legacy-wrapper call):**

```bash
anvil hook record-file-change \
  --file "src/auth/login.py" --tool "Edit" --actor "$SESSION_ID"
```

**See also:** `bin/src/anvil/cli/hooks.py` for the active dispatcher;
`hooks/record-file-change.sh` for the legacy wrapper.

### `anvil hook capture-evidence` { #hook-capture-evidence }

**Synopsis:** Used by the shell-free PostToolUse dispatcher and the legacy
`hooks/capture-evidence.sh` wrapper. Appends an attributed JSON record of the
command, exit code, output digest/excerpts, actor, claim identity, and timestamp
to `.anvil/.evidence-buffer/<CLAIM_ID>.json`. The process must carry the work
packet's exact `ANVIL_CLAIM_ID` and `ANVIL_ACTOR`; the active claim owner and
persisted session must match. Missing, stale, or mismatched context writes only
to `.evidence-buffer/orphan.json`. Stdout/stderr excerpts are truncated to 4000
chars each, while the digest covers full output. Git claims bind their immutable
repository context; non-Git claims bind the current task/PRD snapshot and omit
repository identity.

**Flags:**

- `--command TEXT` *(required)* — full bash command string that was run.
- `--exit-code INTEGER` *(required)* — exit code of the command.
- `--stdout-file PATH` *(optional)* — path to a temp file containing the
  command's stdout.
- `--stderr-file PATH` *(optional)* — path to a temp file containing the
  command's stderr.
- `--actor TEXT` *(required)* — session actor / `session_id`.
- `--cwd PATH` *(hidden)* — project directory. Defaults to `ANVIL_ROOT`, then cwd.

**Exit codes:**

- `0` — always. Errors are silently swallowed.

**Example (legacy wrapper; the shipped manifest dispatches directly):**

```bash
anvil hook capture-evidence \
  --command "pytest tests/test_auth.py" \
  --exit-code 0 \
  --stdout-file "$STDOUT_TMP" \
  --stderr-file "$STDERR_TMP" \
  --actor "$SESSION_ID"
```

`ANVIL_CLAIM_ID` is intentionally inherited rather than accepted as a command
option: callers cannot select a claim by adding an untrusted argv value. The
subcommand resolves the persisted active claim and derives all durable
attribution from state.

**See also:** [`docs/evidence-buffer.md`](evidence-buffer.md) for the buffer
format, descriptive output attachment, and claim-bound proof import;
`hooks/capture-evidence.sh`.

---

## Additional commands (index) { #additional-commands }

The sections above give full Synopsis/Flags/Exit-codes treatment to the core
lifecycle commands. Anvil ships additional commands — every one real,
`--help`-documented, and exercised by the test suite — indexed here one line
at a time so this page's single-reference claim holds. Run
`anvil <command> --help` (or `anvil <group> <command> --help`) for the live
flag list; full prose treatment may follow in a later pass.

**Self-description and cross-harness delivery**

- `anvil describe` — Emit a machine-readable manifest of the CLI/MCP command
  surface: release and source-build identity, schema/API versions, the
  versioned provider-read operation catalog with packaged schema/fixture
  resources, every
  command/tool name, and the exact long options owned by the root, each group, and
  each leaf command (`--human`, `--json`); read-only, needs no project. Release
  tooling uses the node-level `cli.contracts` inventory to validate shipped
  skill invocations against an independently installed wheel.
- `anvil install <harness>` — Deliver anvil's MCP config and instructions to
  a target harness (codex/openclaw drive their own CLI; antigravity runs
  `agy plugin install`; pi installs the anvil-pi package via
  `pi install -l`; others get a merged MCP block)
  (`--write`, `--rollback`, `--uv-run`, `--root`, `--automations`,
  `--cron-recipes`, `--finish-gate`, `--json`); dry-run by default. For pi, set
  `ANVIL_PI_PACKAGE` to a pinned `npm:`/`git:` spec when no anvil checkout is
  present.
- `anvil repair projection` — Rebuild a diverged local projection from the
  immutable event log after an explicit `--yes`, retaining an online backup;
  it verifies the staged and published projections before reporting success.
- `anvil repair project` — Dry-run a missing project registration from unanimous
  immutable PRD-content ownership; with `--yes`, retain an online backup and
  append one current `project.created` event after replay verification. It
  refuses existing project history, malformed or divergent owners, and unsafe
  state artifacts.
- `anvil repair local-event --receipt recovery.json --json` — Preview restoring
  one interior local event omitted after an audited write failure. The original
  line must come from a matching historical backup. The live projection must
  equal baseline replay, apart from the precisely recognized legacy `root_set`
  default/column-placement representation. Recovery preserves the live schema
  and every existing row, including those legacy representations; only the
  missing event row is added. The strict reader remains unchanged.

  A reviewed receipt has exactly `schema_version` (integer `1`), `project_id`,
  `event_id`, `log_sha256`, `event_line_sha256`, `backup_path`, and
  `audit_record_sha256`. Digests are lowercase SHA-256: log/line digests cover
  their exact bytes (including the line ending); the audit digest covers Anvil's
  canonical JSON encoding of the matching `write_failed_after_log` record.
  Keep operator receipts and backups outside public Git. A supplied hash alone
  is not evidence of provenance; review the original backup and matching audit.

  After independent review, `--apply --exclusive-access` publishes the verified
  recovery. `--exclusive-access` attests that ALL other Anvil clients and
  operations, including backup/restore, are stopped for the entire operation;
  the command does not stop them. Upgrading a peer alone is insufficient.
  Keep peers stopped after an interruption until explicit resume finishes.
  Pending-marker guards reject newly started accesses; they do not cancel
  operations already in flight. Older MCP servers must be replaced before
  reconnecting. Unrelated serving processes do not need restarting.

  Publication retains the live log and database inodes and durable before/after
  copies. An interruption leaves `.local-event-recovery.json`; normal access
  refuses until `anvil repair local-event --resume --exclusive-access --json`
  safely completes the recorded operation. Do not delete the marker or run
  another repair around it. Unexpected state or unsafe artifacts cause refusal.
  Current bounds are 64 MiB per input artifact, 2 MiB per event/audit line, and
  64 KiB per receipt. No S3 upload, invented event, or PRD approval occurs.

**PRD authoring extras**

- `anvil prd list` — List every PRD in the project (the multi-PRD entry
  point), marking the default with `*` (`--json`). Human output omits an empty
  legacy title; JSON always includes `title` and returns `""` for such rows.
  Listing is read-only and never backfills title data from source; re-run
  `prd parse` explicitly to persist a canonical title.
- `anvil prd find-decisions` — Scan a PRD for `[NEEDS DECISION]` markers,
  open questions, and missing acceptance-criteria/verification fields
  (`--prd`/`ANVIL_PRD`, `--file`, `--json`); read-only, exits 0 whatever it
  finds (1 only when the project or PRD source cannot be read).
  `--file` selects markdown content while `--prd` remains the task/state
  partition used for missing-field detection and reported scope.
- `anvil prd resolve-decision DECISION_ID` — Back-propagate a resolved
  decision into the PRD source and record a `prd.decision_resolved` event
  bound to the effective partition (`--resolution`/`-r`, `--by`,
  `--prd`/`ANVIL_PRD`, `--file`, `--json`). The returned parse continuation
  repeats both the effective PRD and custom file selection.

**Planning extras**

- `anvil assumptions` — Rank PRD requirements by
  `blast_radius x uncertainty` so the riskiest, least-certain requirements
  surface before planning (`--limit`/`-n`, `--json`); advisory only, never
  mutates state. This is a requirement-uncertainty report, distinct from the
  typed `A###` records authored under a PRD's `## Assumptions` section.
- `anvil deps` — Validate a batch of dependency-edge edits before mutation,
  rejecting the whole request with no changes on any cycle, unknown task, or
  self-loop. Use repeatable `--add SOURCE->TARGET` / `--remove SOURCE->TARGET`;
  the arrow form is required when either scoped task ID contains `:`. The
  `SOURCE:TARGET` shorthand remains supported only where both IDs are unscoped
  and the separator is unambiguous. Select the source-task owner with
  `--prd <id>` (or `ANVIL_PRD`; a single/default PRD resolves when omitted).
  Sources must belong to that PRD; targets may belong to another PRD.
  `--actor` (default `anvil-cli`) sets the actor recorded on the event. After
  prevalidation, one `task.dependencies_batch_edited` event carries every
  changed task plus its exact prior ordered dependencies. State revalidates
  ownership, endpoints, stale preconditions, and the final graph under the
  append lock, then commits every edit together. A no-op batch emits no event.
  JSON success includes the resolved `prd_id` with `changed`, `added`, and
  `removed`. If the backend refuses the atomic append,
  `deps --json` returns the fixed `event_rejected` message `dependency update
  was rejected by state validation.`; human output uses the same text. Neither
  surface exposes the raw backend reason. Malformed edges, unknown tasks,
  self-loops, and cycles likewise return fixed, bounded diagnostics on both
  surfaces; raw edge and task values are never reflected in an error. A batch
  is capped at 10,000 total `--add` plus `--remove` edges; cap+1 is rejected
  with fixed `bad_request` output before state access.

  Dependency-batch refusals are bounded and do not expose raw payload or
  backend validation details. A rejected batch adds nothing to `events.jsonl`
  and leaves the complete dependency projection unchanged.

**Optional Jev assistance** (default off; never proof or action authority)

- `anvil jev status` — Inspect effective, non-secret policy without reading a
  credential or probing the provider (`--json`).
- `anvil jev enable CAPABILITY` — Enable one capability in project config;
  `--allow-api` explicitly grants API permission without changing the planner.
- `anvil jev disable [CAPABILITY]` — Disable all Jev calls or one capability;
  preserves the configured provider and unrelated settings.
- `anvil jev evaluate CAPABILITY --input FILE` — Evaluate deliberately selected
  JSON only with `--allow-export`; `--no-jev` overrides enablement. Results
  include typed answers, model/rubric/input provenance, and attempted-egress status.
- `anvil jev assess --file FILE` — Keep local PRD findings separate from
  optionally enabled, explicitly exported (`--allow-export`) semantic
  acceptance-criterion advice.
- `anvil jev audit --input FILE` — Evaluate up to 16 selected advisory items,
  preserving independent results, source/policy checks, and a request count
  (`--allow-export`, `--no-jev`).
- `anvil jev bridge` — Stateless bounded stdin/JSON contract for a trusted local
  consumer that owns authorization and export policy; not a network authorization
  service. No project initialization or state mutation.

All seven accept `--json`. See [Optional Jev advice](how-to/optional-jev.md)
for schemas, privacy, provenance, and explicit enable/disable workflows.

**Diagnostics and health** (read-only)

- `anvil doctor` — One-shot health diagnosis: schema/db reachability, config
  parse status, active/stale claims, replay integrity, reconciliation drift
  (`--json`); exits non-zero when any finding is ERROR-level. With
  `--preflight [--prd <id>]`, adds PRD-parse, unresolved-decision, and git
  tree-state probes plus a final `PREFLIGHT: GO`/`NO-GO` verdict line
  (JSON: `data.preflight`/`data.go`) — the GO/NO-GO gate to run before a
  long workflow.
- `anvil merge-check <task>` — Pre-merge freshness report for the task's
  claim branch: behind-count vs `origin/<default>` (offline degrades to the
  local base) and a `git merge-tree` textual-conflict probe; with
  `--run-checks`, runs the task's verification commands against the
  would-be merge result in a throwaway worktree (`--json`); exit 1 when
  stale, conflicted, or a merged-tree check fails. See also the
  `merge_check` config knob on [`anvil apply`](#apply).
  The same textual probe also runs against the branch recorded on every
  other active claim, once per distinct branch, and the branches that
  conflict are listed with their tasks, holders and conflicting files.
  JSON: `data.siblings` (`error.siblings` when the check fails) holds
  `probed` (branches that got a verdict), `truncated`, `conflicts` (`[]`
  when nothing collides) and `skipped`. Each entry has `branch`, a `tasks`
  list of `{task_id, claim_id, claimed_by}`, and either `files` or a
  `reason`. `files` are raw paths, not git-quoted (bytes that are not valid
  UTF-8 become U+FFFD); text mode escapes control characters and prints at
  most 10 paths per branch. The sibling list is advisory: it never changes
  the exit code, `anvil apply` does not read it, and a failure inside it is
  reported as a skipped entry, not an error. A probe that cannot run (branch
  missing or not a commit, git older than 2.38, timeout), or a merge git
  rejects without naming a conflicted path, appears under `skipped` with a
  `reason`, never as a conflict; claims with no recorded
  branch share one such entry with `branch: null`. At most 20 branches are
  probed, ordered by the lowest task id on each (`truncated` is `true` when
  more were left out), within a 60-second budget; branches not reached in
  time are listed as skipped.
  Each sibling that got a textual verdict also gets a second, weaker one:
  a shared surface. The files each branch changed since the base
  (`git diff <base>...<branch>`) are matched by name, ignoring case,
  against a fixed list. A file anywhere under a directory named
  `migrations`, `migrate` or `generated` belongs to that directory's
  surface, so two differently named files in one such directory share it.
  A file named `package.json`, `pyproject.toml`, `setup.py`, `setup.cfg`,
  `requirements*.txt`, `Pipfile`, `Cargo.toml`, `go.mod`, `Gemfile`,
  `pom.xml`, `build.gradle*`, `*.csproj`, `composer.json`, `*.lock`,
  `package-lock.json`, `npm-shrinkwrap.json`, `pnpm-lock.yaml`, `go.sum`,
  `bun.lockb`, `*.generated.*`, `.env.example`, `.env.sample` or
  `.env.template` is a surface of its own: it is shared only when both
  branches changed that same file. Two different files never share a file
  surface, so `poetry.lock` changed on one branch and `pyproject.toml` on
  another is not reported. A sibling that changed the same surface is
  listed even when the two branches merge cleanly, because the result can
  still be broken (two migrations with the same number, two dependency
  edits to one manifest that do not work together). A file that is
  identical on both branch tips is not reported: it reached both through
  history they share (commits the base does not have yet, one branch
  stacked on the other), not through two separate changes. JSON:
  `siblings.shared_surfaces` has one entry per such sibling, with
  `branch`, `tasks` and `surfaces`, a list of
  `{surface, files, sibling_files}` sorted by `surface` (`surface` is a
  case-folded key, not a path to open; `files` are the checked branch's
  paths, `sibling_files` the sibling's).
  `siblings.surface_skipped` lists `{branch, reason}` for a branch whose
  changed files could not be read, or that the 60-second budget did not
  reach; when it is the checked branch (for example, no base to compare
  against) it is listed once and no sibling gets this verdict. Both keys
  are always present. A path already listed under `conflicts` for a
  sibling is not repeated as a shared surface for it. Text mode prints one
  `SURFACE` line per sibling, with at most 10 surfaces and 10 paths per
  side. The check runs one `git diff` for the checked branch and at most
  two per sibling: none when the checked branch changed no surface, and a
  second one, comparing the two tips, only when both changed the same
  surface. This is a heuristic: a shared surface is a prompt to look by
  hand, not proof that anything is broken. It compares the files on the two
  branch tips, not their commits, so a file both branches inherited from
  history the base lacks is left out only when it is identical on both
  tips. A branch stacked on a sibling that changes such a file again, and
  two branches cut from a local default branch at different unpushed
  commits that both changed it, are still listed. The surface list is
  fixed, not configurable. Like the conflict list, it never changes the exit code.
  A configured `worktree_setup` (see [`anvil claim`](#claim)) is applied to
  the throwaway worktree before the checks; in a repository initialized with
  `git init --separate-git-dir`, running `anvil merge-check --run-checks` inside
  a claim worktree reads `worktree_setup` `copy` and `link` sources from that
  claim worktree (and symlinks resolving outside that source root are skipped).
  A failed setup step skips the checks and exits 1, and the record is reported
  as `worktree_setup`.
  Interrupting that setup (Ctrl-C or `SIGTERM`) counts as a failed step: the
  throwaway worktree is removed and the exit code is 1. When `config.yaml`
  does not load, no setup is applied.
  **Trust boundary (`--run-checks`):** A task's `Verification:` commands
  run via the shell inside the throwaway worktree. Running
  `anvil merge-check --run-checks` is equivalent to running that
  repository's CI — only pass `--run-checks` on checkouts you trust or
  inside an isolated sandbox.
- `anvil progress <task> <phase>` — Record a structured progress phase
  (`build`, `tests`, …) as a `progress.noted` audit event; task status
  never changes and no claim is required (`--detail`, `--actor`, `--json`).
  `--bundle` records coordinator progress for an execution bundle instead.
  For a context-bearing active claim, `--attestation-file <path>` instead
  verifies and records one canonical claim-bound progress artifact. An accepted
  artifact reports its digest, generation, and trust mode and is consumed once
  by the next renewal; free-text `progress.noted` events never authorize renewal.
  See [Attesting progress from an external writer](how-to/attesting-external-progress.md)
  for the exact canonical envelope and a reproducible generator.
  `--timing-file receipt.json` records a bounded canonical command timing
  observation (16 KiB), requiring the exact active ordinary claim owner and
  capture lifetime. It cannot accompany `--attestation-file` or `--bundle`.
  Timing is audit only and grants no command proof, renewal or completion authority.
  `anvil status` shows each active claim's latest phase, elapsed time, and
  lease-expiry countdown.
- `anvil drift` — Report intent/state/filesystem-git divergence (orphan
  branches, orphan worktrees, orphan packets, stale claims, vanished
  expected files) (`--json`); exits 0 whatever it finds — a report, not a
  gate (1 only when the project cannot be opened).
- `anvil graph` — Emit the task dependency/state graph as Mermaid, JSON, or
  a text summary (`--format text|mermaid|json`, `--scope all|feature|task`
  with `--target`, `--json`).
- `anvil conflicts` — List persisted conflict groups — tasks whose
  `likely_files` overlap (`--format text|json`, `--json`).
- `anvil notify-digest` — Print a one-line needs-review/blocked/
  leases-expiring-soon summary, staying silent when the queue is clean;
  built for cron `--announce` jobs (`--json`, incl. `expiring_soon`);
  always exits 0.

**Native-harness gates** (read-only, default-open; built for
OpenClaw/Codex-style `before_tool_call` / `before_agent_finalize` hooks)

- `anvil claim-guard` — Check whether an actor holds a claim covering the
  file(s) it is about to edit before a mutating tool runs (`--actor`,
  `--file` repeatable, `-q`/`--quiet`, `--json`; exit 2 = block, no claim
  held).
- `anvil gate-check` — Finish-gate: block an agent from ending its turn
  while any of its claimed tasks has incomplete verification evidence
  (`--actor`, `-q`/`--quiet`, `--json`; exit 2 = block).

**Dispatching a task to a configured harness**

Linux only. [Run a task with a configured harness](how-to/harness-execution.md)
covers the full flow.

- `anvil run-configure` — Register the coordination adapter once (`--script`,
  `--interpreter`, `--profile`, `--write`), or explicitly preview and confirm a
  pinned adapter upgrade (`--upgrade`, `--preview`, `--confirm`).
- `anvil run TASK_ID` — Preview a ready task, then confirm that exact request
  to dispatch it (`--preview`, `--confirm`, `--actor`). `--provider`, `--model`,
  `--thinking` and `--wall-seconds` choose how the run executes.
- `anvil continue RUN_ID` — Preview and confirm fresh work in an exact saved
  conversation (`--preview`, `--confirm`, `--actor`, optional `--task`); takes
  the same `--provider`, `--model`, `--thinking` and `--wall-seconds` as `run`.
- `anvil run-status RUN_ID | --preview PREVIEW` — Inspect retained execution
  status without changing task state. Requires either `RUN_ID` or
  `--preview PREVIEW` (mutually exclusive; optional `--actor` applies only to
  `--preview`).
- `anvil run-capabilities` — Read the verified model choices, or dispatch a
  no-prompt refresh with `--refresh` (`--provider`, `--model`).

All five accept `--json`.

**Data lifecycle and maintenance**

- `anvil replay --from-events PATH --into PATH` — Rebuild canonical state
  from an events log into a scratch SQLite database; refuses to target the
  live `state.db`.
- `anvil run-workflow NAME` — Run a declarative
  `.anvil/workflows/<name>.yaml` workflow to completion through anvil's
  governed create → claim → run → submit → apply transitions, then exit.
  The owning PRD must be exactly approved for its current canonical source
  before workflow task creation and at each task-claim pre-log boundary.
  **Trust boundary (`run-workflow`):** `.anvil/workflows/<name>.yaml` is a
  repository-committed execution spec whose step `proof` commands run via the
  shell. Running `anvil run-workflow` is equivalent to running that
  repository's CI — only run it on checkouts you trust or inside an isolated
  sandbox.
- `anvil backup` — Push `events.jsonl` (and, with `--include-db`,
  `state.db`) to the configured S3 `durable_store`.
- `anvil restore` — Pull `events.jsonl` from S3 and replay it into
  `state.db` (destructive; `--yes`/`-y` skips the confirmation prompt).
- `anvil migrate-events --to git` — Rewrite `events.jsonl` into hash-chained,
  merge-friendly git-backed storage (dry-run by default; `--yes` applies).
  Apply and resume are supported on POSIX hosts. Windows refuses both before
  accessing State because private backup/publication ACL enforcement is not yet
  qualified; dry-run inspection and schema-only `migrate state` remain available.
  Conversion requires idle task and bundle custody in both projection and event
  history. It also refuses histories with event-bound PRD lifecycle/lineage,
  bundle grants or accepted work, including legacy acceptance: changing IDs
  cannot preserve their frozen references or exported signed proof ranges.
  No payload references or signed authority are rewritten. Current engines
  coordinate through a permanent `.state-operation.lock`;
  retained local backends refuse after conversion and must reopen in Git mode.
  Stop older engine versions before applying: they do not implement this fence.
  The command retains the original log backup plus before/after projection and
  configuration artifacts in a private `.event-format-migration-*` directory.
  If interrupted, normal reads/writes refuse while `.event-format-migration.json`
  is present. Run `anvil migrate-events --to git --resume --yes` to validate the
  recorded identities/digests and complete that conversion. Preserve the marker,
  permanent token and all backups; do not remove them to bypass recovery. Keep
  the token, marker, recovery directories and backups out of Git; recovery copies
  include private configuration. Changed
  artifacts or unrecorded State changes refuse and require owner reconciliation.
  Resume also checks the retained original history for authority eligibility.
  An older pending conversion with unsupported authority remains fenced and
  intact until an explicitly reviewed migration/recovery can preserve it.
  Staged-file/projection integrity alone does not establish semantic authority
  continuity; reapproval or removing recovery artifacts is not a workaround.
  A failure before marker creation leaves authority unchanged and retains staging
  evidence; a pre-existing backup requires reconciliation before another apply.
  Schema-only upgrades remain a separate operation and never convert event bytes.
- `anvil migrate state` — Upgrade `.anvil/state.db` to the current engine
  schema version, backing it up first (dry-run by default; `--yes`
  applies; `--allow-active-claims` preserves active custody once older-engine
  writers have stopped; `--json`).
- `anvil migrate-workspace` — One-time copy of legacy in-repo `.anvil/`
  state into the HOME-workspace layout; never clobbers an existing
  workspace, copies rather than moves (dry-run by default; `--yes` applies;
  `--json`). `--adopt-legacy` instead binds an unclaimed bare-name HOME
  workspace (`~/.anvil/workspaces/<name>/`) to this project by writing its
  owner marker; such a workspace is never honored without one.

**Proof verification**

- `anvil proof verify PROOF_FILE` — Verify a signed `AcceptanceProof`
  off-host: detached Ed25519 signature, signer fingerprint, and trust-list
  membership (`--trust`, `--project`, `--json`).

**Additional hook subcommands** (internal — see
[Hook subcommands](#hook-check-claim) above for the contract)

- `anvil hook dispatch NAME` — Shell-free dispatcher for `hooks/hooks.json`
  (`detect-state`, `check-claim`, `record-file-change`, `capture-evidence`,
  `heartbeat`); parses the hook JSON payload from stdin and calls the
  matching subcommand. Always exits 0.
- `anvil hook stop-gate` — Opt-in Stop-hook evidence gate for Codex/Claude
  Code: blocks ending the turn (exit 2, `{"decision":"block",...}` on
  stdout) while a claimed task has no submitted evidence; not wired by
  default (`--actor`).
- `anvil hook heartbeat` — PostToolUse lease heartbeat: renews the actor's
  active claim lease(s) on tool activity so a lazy lease stays fresh
  (`--actor`); always exits 0.

### Accepted-attempt invalidation

`anvil apply TASK --invalidation-preview --json` reads the latest accepted event,
review attempt, original claim/generation/actor/session, supporting evidence digest,
root binding and complete `binding_digest`. It does not mutate state.

After independent evidence-gap review and explicit human authorization,
`anvil apply TASK --invalidate-accepted reviewed-decision.json --reviewer REVIEWER --json`
prospectively invalidates exactly that accepted attempt. The bounded JSON object contains
`accepted_event_id`, `binding_digest`, a stable `decision_id`, concrete `reason`,
`evidence_gap_reference`, `evidence_gap_sha256`, `evidence_gap_reviewed_by` and
`confirmed: true`. The explicit reviewer must match the recorded gap reviewer and
must differ from every persisted evidence producer for the task. Until a fresh
acceptance, the same gap reviewer cannot claim a new evidence-producing generation.

The original acceptance event, evidence, claim attribution and AcceptanceProof v1
remain historical bytes. A new rejected review atomically returns `done` to `drafted`;
normal review/promotion, a new claim generation and fresh verification are required.
The native rejection category remains engine-derived (normally quality); this is
not a fabricated source failure or an evidence-completeness override.

The operation refuses changed attempt/task/claim bindings, active task claims,
unreleased original owner reservations and active/completed transitive consumers.
It neither transfers reservations nor resets dependent tasks. An exact retained
retry is a no-op, including after a later accepted generation; a conflicting decision
refuses. Replay checks the same persisted CAS facts without consulting today's registry.
The reference records the independently reviewed gap; local reviewer labels and
`confirmed` record coordination attribution and authorization, not cryptographic identity.

Hook command import retains the existing 16-record/1 MiB bounds. A seventeenth valid
capture or byte overflow now yields `command_proof_import_overflow` before evidence
append on CLI, root-set and MCP submission. It preserves all captures, including
failed commands; it never chooses a successful prefix or trims the buffer.


## Web interface

`anvil web` (and the standalone `anvil-web` console script) starts the native
Kanban and Workbench Overseer server in read-only mode on loopback
(`http://127.0.0.1:8780/` by default) using owner-private persisted enrollment
(`~/.anvil/web/config.json`), independent of the launch directory. Because
`anvil-web` packages the server and embedded assets as its own entrypoint, it
can run from a scoped install alongside an older global `anvil` CLI without
changing project state.

- `anvil web enroll PATH [--label TEXT] [--reader-argv JSON] [--reader-label TEXT]` —
  enroll an existing initialized project (never initializes or migrates state).
- `anvil web list [--json]` — list enrolled repositories without opening state.
- `anvil web remove ID [--json]` — remove presentation enrollment only.
- `anvil web host-add HOST_ID BASE_URL [--label TEXT] [--json]` — register or update an explicit remote Anvil controller proxied under `/hosts/<id>/api/v2/...` (`https://` or `http://127.0.0.1` loopback only).
- `anvil web host-list [--json]` — list configured remote host proxies.
- `anvil web host-remove HOST_ID [--json]` — remove a configured remote host proxy entry.
- `--config PATH` — select an alternate enrollment catalog.
- `--port NUMBER` — override the configured loopback port.
- `--allow-writes --actor ACTOR` — enable confirmed human workflow and overseer
  mutations for repositories using this installation’s native reader; separate
  readers remain read-only.

### API v2 & Workbench Overseer capabilities

Both `apps/web` and the native GPUI desktop client (`anvil-desktop --base-url http://127.0.0.1:8780`,
or `ANVIL_WEB_URL` / `ANVIL_WEB_TOKEN`) target the versioned API v2 contract
(`contracts/api-v2.openapi.json`):

- **Host profiles & gateway remote proxies:** Switch between saved controller endpoints one host at a
  time. Only `http://127.0.0.1:<port>` loopback URLs and explicit `https://`
  origins (such as `https://board.example.test:8452`) are accepted; `localhost`
  is refused. A gateway controller configured with `remote_hosts` exposes
  `GET /api/v2/hosts` and forwards same-origin `/hosts/<host_id>/api/v2/...`
  HTTP and SSE requests upstream without leaking browser cookies, letting the Web
  UI discover and control fleet hosts automatically behind a single Connect origin.
  Desktop host profiles persist in `~/.config/anvil/workbench-hosts.json`
  (mode `0600`); Web UI profiles persist in browser `localStorage` with optional
  per-session bearer tokens kept in memory only.
- **Global settings & subscription harness checks:** `GET /api/v2/settings` and
  `POST /api/v2/settings/{preview,confirm}` inspect and atomically write
  `~/.config/anvil/config.yaml` with `expected_config_digest` optimistic
  concurrency and secret-literal rejection. `GET /api/v2/harnesses` checks
  local subscription CLIs on `PATH` without reading credentials — `agent-sdk`
  (`claude`), `codex` (`codex`), and `agy` (`agy`) — alongside API-token
  providers (`anthropic`, `openai`, `bedrock`, `custom`, gated by
  `llm_allow_api: true`). At CLI runtime, subscription checks use
  `claude --setting-sources "" auth status`, `codex login status`, and
  `agy usage --json` (refusing API-override model prefixes).
- **Claim telemetry & lease counters:** `GET /api/v2/repositories/{id}/snapshot`
  (`claim_telemetry`), `GET .../tasks/{prd_id}/{task_id}/inspection`, and
  `GET .../conflicts` (`active_claims`) expose `claim_id`, `claimed_by`,
  `session_id`, `created_at`, `lease_expires_at`, `last_heartbeat_at`,
  `renewal_count` (including bundle claim renewals), `last_renewed_at`, and
  `latest_progress_phase`. Confirmed `POST .../claim/renew/{preview,confirm}`
  extends active leases, and `GET .../merge-check` inspects branch freshness
  and sibling conflicts.
- **Host diagnostics (`GET /api/v2/host`):** Returns read-only machine
  identity, `anvil_version`, `schema_version`, `enrolled_repositories`,
  `write_policy` (`allow_writes`, `actor`, `mode`, `writable_repositories`,
  `read_only_repositories`, `allowed_origins_count`), and bounded,
  path- and secret-redacted `logs` across `frontier`, `score_job`, and
  `controller` sources.
- **Overseer actions:** Confirmed preview/confirm endpoints cover `Score`
  (`POST .../score/{preview,confirm}`, `GET .../score/jobs`), `Plan`
  (`POST .../plan/{preview,confirm}`), `Promote Ready`
  (`POST .../review-tasks/{preview,confirm}`), `Create PRD`
  (`POST .../prds/create/{preview,confirm}`), and `Bundles`
  (`POST .../bundles/create/{preview,confirm}`, `claim`, `checkpoint`).

See [web setup, reader compatibility and access limits](how-to/web-interface.md).

## `anvil task-action`

Apply a supported task move directly through the state engine, without a browser
session or preview. This is the short CLI path for agents and operators:

```sh
anvil task-action T001 ready --actor human
anvil task-action T002 close --actor human --resolution duplicate --duplicate-of T001 --reason "Covered by T001"
```

Actions: `ready`, `backlog`, `start`, `block`, `resume`, `close`. `--actor` is
required (no environment or derived fallback). Starting,
blocking and resuming require the actor’s current claim. Closure requires
`--reason` and `--resolution`; `duplicate` also requires `--duplicate-of`.
Resolutions are `duplicate`, `cancelled`, `wont_do`, `obsolete` and
`cannot_reproduce`. Named-campaign task IDs use `campaign:T001`.
`--json` returns the resulting task and status. Invalid transitions or custody
return `transition_refused` without a state change. Claim acquisition, evidence
submission and human acceptance still use `claim`, `submit` and `apply`.

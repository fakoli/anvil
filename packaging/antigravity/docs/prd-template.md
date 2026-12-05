# PRD Template

A PRD file is the authoritative source of truth for the plan it describes. It
spells out what that plan must do, why, and how to verify it. The parser reads it
deterministically — no LLM required — and writes the results into `state.db` as
`Requirement`, `Feature`, and `Task` rows owned by that PRD.

A project can hold **several release-scoped PRDs** in one `state.db` /
`events.jsonl` (see [Multi-PRD storage](#multi-prd-storage-and-the-default-prd)
below). The common single-PRD project is just the degenerate case: one `default`
PRD whose source lives at the bare `prd.md` in the state directory.

**Location**: the default PRD is `prd.md` inside the anvil state directory. By
default that directory is a per-project HOME workspace —
`~/.anvil/workspaces/<dirname>-<hash8>/.anvil` — **not** `./.anvil` inside your
project. `anvil init` prints the exact absolute PRD path in its next-step hint,
and `anvil status` shows the state directory on its `Path:` line. To author the
PRD elsewhere, pass `anvil prd parse --file <path>`; to keep state in the
project tree at `./.anvil`, set `ANVIL_STATE_LAYOUT=local` before `anvil init`
(`ANVIL_ROOT=<dir>` pins state to `<dir>/.anvil` literally). Each **named**
release PRD is a separate portable file under `<state dir>/prds/` and is parsed
with `anvil prd parse --prd <prd_id>`.

**Hard rule**: structure matters. The parser rejects the file with a `ParseError` if any
required section is missing or malformed. Edit `prd.md`, then run `anvil prd parse`
to refresh state.

**Hard rule — requirement IDs are strict `RNNN`** (`R001`, `R002`, … `R100` —
`R` + digits, no suffixes): canonical IDs are what feature `**Requirements:**`
references resolve against deterministically. A suffixed ID like `R003a` is
**not** a new ID; the parser refuses it (and any duplicate ID) with a clear
`ParseError` before anything is written to state. To split a requirement,
renumber (`R003`, `R004`) instead.

**Reference**: the current data model and CLI command set are defined in
[architecture](architecture.md) and the [CLI reference](cli-reference.md).

Execution bundles are a post-plan coordination choice, not PRD syntax. Author stable task
IDs, dependencies, acceptance criteria, and verification here; after tasks are approved
and ready, group eligible tasks with `anvil bundle create`. See
[Coordinating a milestone bundle](how-to/coordinating-a-bundle.md#adopting-existing-tasks-without-losing-history).

---

## Quick-Start Example

Copy this block into your `prd.md` (the absolute path `anvil init` prints) and edit it
for your project. Every required
and optional section is shown with realistic content. Delete optional sections you do not
need; do not delete required ones.

```markdown
# Project: JSON-to-YAML Converter

## Summary

A small CLI tool that reads one or more JSON files and writes equivalent YAML files.
Targets developers who need to convert configuration files or API fixtures between formats
without installing a full-featured transformation pipeline.

## Goals

- Convert a single JSON file to YAML with one command.
- Accept multiple input files and write each to a matching `.yaml` output path.
- Exit non-zero and print a descriptive message when the input is not valid JSON.
- Preserve key order so diffs are readable.

## Non-Goals

- Round-trip YAML back to JSON (out of scope for v1).
- Support JSON5 or JSONC comment extensions.
- Provide a library API; CLI only in v1.

## Requirements

- R001: The CLI accepts one or more file paths as positional arguments.
- R002: Each input file is parsed as UTF-8 JSON.
- R003: The output file path is derived by replacing the `.json` extension with `.yaml`.
- R004: If the output file already exists, the tool refuses unless `--overwrite` is passed.
- R005: Invalid JSON input exits with code 1 and prints the filename and parse error.
- R006: The tool preserves insertion order for JSON object keys in the YAML output.

## Acceptance Criteria

- Running `jy2yaml sample.json` produces `sample.yaml` with valid YAML content.
- Running `jy2yaml a.json b.json` produces `a.yaml` and `b.yaml` in a single invocation.
- Running `jy2yaml bad.json` exits 1 and prints a message containing the filename.
- Running `jy2yaml existing.yaml` without `--overwrite` exits 1 without overwriting.

## Risks

- PyYAML's default dumper may not preserve key order on Python < 3.7; pin Python ≥ 3.8.
- Very large JSON files (>100 MB) may exhaust memory; document the size limit for v1.

## Open Questions

- Should we support stdin as an input source (`-` as filename)?
- Is a `--in-place` flag (rename original to `.json.bak`) worth adding in v1?

## Assumptions

### A001: Converted files remain local to the machine that invokes the CLI.

**Rationale:** A local-only first release keeps the privacy model and failure modes bounded; remote storage can be introduced as a separately reviewed capability.

**Requirements:** R001, R002, R003

## Features

### F001: Single-file conversion

Converts one JSON file to YAML. Covers the basic happy path.

**Requirements:** R001, R002, R003, R006

### F002: Multi-file batch conversion

Accepts multiple positional arguments and converts each in sequence.

**Requirements:** R001, R002, R003, R004

### F003: Error handling

Validates inputs and produces actionable error messages on failure.

**Requirements:** R005, R004

## Tasks

### T001: Implement argument parsing and file-path resolution

**Feature:** F001
**Priority:** high
**Likely files:** src/jy2yaml/cli.py, src/jy2yaml/__main__.py

Parse positional arguments using `argparse`. Resolve each input path to an absolute path.
Derive the output path by swapping the `.json` extension for `.yaml`. Raise `ValueError`
with the input filename when the extension is not `.json`.

**Acceptance criteria:**

- `cli.parse_args(["sample.json"])` returns a list of `(input_path, output_path)` pairs.
- A non-`.json` filename raises `ValueError` containing the filename.
- Absolute and relative paths both resolve correctly.

**Verification:**

- `pytest tests/test_cli.py::test_parse_args -v`
- `python -m jy2yaml --help`

### T002: Implement JSON-to-YAML conversion core

**Feature:** F001
**Priority:** high
**Likely files:** src/jy2yaml/convert.py

Read the input file as UTF-8, parse with `json.loads`, dump with `yaml.dump` using
`default_flow_style=False` and `sort_keys=False`. Return the YAML string. Do not write
to disk — the caller owns the file write.

**Acceptance criteria:**

- `convert('{"b": 2, "a": 1}')` returns a YAML string with `b:` before `a:`.
- `convert('not json')` raises `json.JSONDecodeError`.
- Output round-trips: `json.loads(json.dumps(original)) == yaml.safe_load(convert(json.dumps(original)))`.

**Verification:**

- `pytest tests/test_convert.py -v`
- `python -c "from jy2yaml.convert import convert; print(convert('{\"x\": 1}'))"`

### T003: Wire CLI to conversion core and handle --overwrite

**Feature:** F002
**Priority:** medium
**Likely files:** src/jy2yaml/cli.py, src/jy2yaml/__main__.py
**Dependencies:** T001, T002

Call `convert()` for each `(input, output)` pair. Write output only when the output file
does not exist or `--overwrite` was passed. Exit 1 with a descriptive message on any
error. Exit 0 after all files are converted.

**Acceptance criteria:**

- `jy2yaml sample.json` writes `sample.yaml` and exits 0.
- `jy2yaml sample.json` (output exists, no flag) exits 1 without overwriting.
- `jy2yaml sample.json --overwrite` (output exists) overwrites and exits 0.
- `jy2yaml a.json b.json` converts both files in a single invocation.

**Verification:**

- `pytest tests/test_integration.py -v`
- `python -m jy2yaml tests/fixtures/simple.json && cat tests/fixtures/simple.yaml`

### T004: Error handling and exit codes

**Feature:** F003
**Priority:** medium
**Likely files:** src/jy2yaml/cli.py

Catch `json.JSONDecodeError` and `FileNotFoundError` per input file. Print a message to
stderr in the format `error: <filename>: <reason>`. Exit 1 after processing all files
(even if some succeed) when any file fails.

**Acceptance criteria:**

- `jy2yaml bad.json` prints a message containing `bad.json` to stderr and exits 1.
- `jy2yaml missing.json` prints a message containing `missing.json` and exits 1.
- `jy2yaml good.json bad.json` converts `good.json`, prints an error for `bad.json`, exits 1.

**Verification:**

- `pytest tests/test_errors.py -v`
- `python -m jy2yaml tests/fixtures/invalid.json; echo "exit: $?"`
```

---

## Required Sections

The parser rejects the PRD with a `ParseError` if any of these sections is absent. The
parse fails cleanly and existing state in `state.db` is preserved — no silent fallback.

### `# Project: <Project Name>` — H1

The first root-level ATX H1 in the document. It sets the canonical display title
stored on the PRD. H1-looking text inside blockquotes, lists, fenced code, or raw
HTML does not qualify.

**Format**: `# Project: ` followed by a non-empty name string.

**Canonical-title policy**: the title is limited to 512 UTF-8 bytes. Ordinary
Unicode—including RTL letters, combining marks, emoji, and the ZWNJ/ZWJ joiners
needed by legitimate scripts and emoji sequences—is preserved, as is inline
Markdown punctuation. C0/C1 terminal controls, DEL, surrogate code points,
Unicode line/paragraph separators, and other invisible Unicode format controls
(including bidi overrides and isolates) are rejected. These checks happen before
any parse event is written; errors use bounded messages that never echo rejected
title bytes, so existing PRD state and terminal output remain unchanged.

**Parser behavior**: if this heading is absent, empty, oversized, or contains an
unsafe control, parsing fails with a typed `ParseError` in the `# Project`
section.

---

### `## Summary`

A single paragraph describing what the project does and who it is for. The parser stores
this verbatim in `PRD.summary`.

**Format**: one or more sentences of prose. No subsections, no bullet lists.

**Parser behavior**: if the heading is absent, parse fails with
`Missing required '## Summary' section.` An empty body is accepted.

---

### `## Goals`

A bulleted list. Stored in `PRD.goals` as a list of strings with
the leading `- ` stripped.

**Format**:

```markdown
## Goals

- First goal statement.
- Second goal statement.
```

**Parser behavior**: if the heading is absent, parse fails with
`Missing required '## Goals' section.` An empty list is accepted.

---

### `## Requirements`

A bulleted list of requirements. Each item may carry an explicit ID in `RNNN:` format or
omit it — the parser assigns IDs in document order when they are absent.

**Format with explicit IDs** (recommended — stable on edits):

```markdown
## Requirements

- R001: The system does X.
- R002: The system does Y when Z.
```

**Format without IDs** (parser auto-assigns R001, R002, …):

```markdown
## Requirements

- The system does X.
- The system does Y when Z.
```

By convention IDs are zero-padded to three digits: `R001`, `R002`, ..., `R099`,
`R100` (the parser accepts any `R<digits>`). Suffixes are not allowed: `R003a` is not a
valid ID — the parser refuses it with a `ParseError` before any
state is written (see the hard rule at the top of this document).

**Parser behavior**: if the section is absent, parse fails. Each item becomes a
`Requirement` entity with `prd_section = "Requirements"`. If explicit IDs conflict
(a duplicate `RNNN`, or a suffixed ID like `R003a`), the parser refuses the whole file
with a `ParseError` before anything is written to state — so a bad ID can never leave a
half-written, un-replayable workspace behind.

---

## Optional Sections

If these sections are absent, the parser defaults to empty lists and continues. No
`ParseError` is raised for a missing optional section.

### `## Non-Goals`

A bulleted list of explicitly out-of-scope items. Stored in `PRD.non_goals`. Communicates
boundaries to the planner agent and to reviewers.

```markdown
## Non-Goals

- Round-trip conversion from YAML back to JSON.
- Support for JSON5 comment extensions.
```

---

### `## Acceptance Criteria`

A bulleted list of project-level acceptance criteria (distinct from per-task acceptance
criteria). Stored in `PRD.acceptance_criteria`. Used by the `prd review` gate.

```markdown
## Acceptance Criteria

- Running `tool input.json` produces a valid `input.yaml` in the same directory.
- Invalid JSON input exits 1 with a message naming the file.
```

---

### `## Risks`

A bulleted list of known risks. Stored in `PRD.risks`. Informs the planner's scoring
decisions and surfaces in the `prd review` checklist.

```markdown
## Risks

- PyYAML may not preserve key order on Python < 3.7; pin Python ≥ 3.8.
- Large files (>100 MB) may exhaust memory; document the limit.
```

---

### `## Open Questions`

A bulleted list of unresolved decisions. Stored in `PRD.open_questions`. Presence of
items here does not block parsing or approval — they are informational.

```markdown
## Open Questions

- Should stdin be supported as an input source?
- Is an --in-place flag worth adding in v1?
```

---

### `## Assumptions`

An optional, typed record of a bounded working premise. Each item has a stable
`A###` ID, a statement, a rationale, and optional requirement references. A
missing `**Requirements:**` field makes the assumption global; otherwise it is
included only in the planning context and work packets for features that touch
one of those requirements. Assumptions are context, not acceptance evidence.

```markdown
## Assumptions

### A001: First-release report visibility is private by default.

**Rationale:** Private-by-default is reversible and avoids a public-data rollout decision before the product team explicitly makes one.

**Requirements:** R001, R003
```

Each typed field must fit on one line: a wrapped continuation line is unlabelled
content and fails the parse. The parser rejects malformed assumption blocks,
duplicate IDs, a missing rationale, and references to unknown requirements. It does not infer
assumptions: autonomous workflow discipline records any bounded inference here
before planning continues. Assumption IDs are limited to 32 ASCII characters.
A PRD may contain at most 100 assumptions; each
statement is limited to 500 characters, each rationale to 1,000 characters,
and each assumption to 100 requirement references. Changing an assumption in a
revision changes the canonical PRD material and returns an approved PRD to
`draft` so the changed contract is reviewed.

Anvil binds review and approval to the exact persisted source revision,
source digest, canonical material digest, and content event. Canonical material
is the PRD source with only the H1 project title replaced by a fixed sentinel;
therefore a title-only revision can retain lifecycle status, while any other
byte-level material change requires a fresh review and approval. Historical
review/approval rows that predate this lineage remain auditable but migrate as
unbound `draft`; Anvil never guesses that the current file was reviewed.

These typed `A###` records are distinct from the read-only `anvil assumptions`
command, which ranks requirement uncertainty and does not write PRD state.

---

### `## Release` (or `**Release:**`)

Optional release marker. Parses into the `PRD.target_version` and
`PRD.target_tag` model fields, **persisted** to `state.db` and carried on the
`prd.parsed` event, so they survive a re-parse and show up in PRD rollups. Absent
→ both `None`. Two equivalent spellings:

**Inline field line** (conventionally placed in `## Summary`):

```markdown
## Summary

A short paragraph describing the project.
**Release:** v0.2.0 (tag: v0.2)
```

The leading token is the **version** (`target_version`); an optional
parenthetical `(tag: <tag>)` (or just `(<tag>)`) sets the **tag**
(`target_tag`). The `**Release:**` line is pulled out of the summary prose, so
`PRD.summary` stays clean.

**Dedicated section** with explicit sub-fields:

```markdown
## Release

**Version:** v0.2.0
**Tag:** v0.2
```

`target_tag` is the git milestone/release tag (intended to be unique per
project, 1:1 PRD ↔ release); `target_version` is the human-facing version
string. For the default PRD you usually omit the Release marker entirely;
named release PRDs use it to bind the tranche to a milestone.

---

### `## Features`

Defines logical groupings of tasks. Each feature is an H3 heading followed by a
description and a `**Requirements:**` field.

**Feature heading format**:

```markdown
### F001: <Feature Title>
```

Write IDs as `F` plus at least three digits: `F001`, `F002`, etc. (a shorter id such
as `### F1:` is read as part of the title and the feature gets the next automatic id).
Each feature produces a
`Feature` entity. The `**Requirements:**` field is a comma-separated list of requirement
IDs with no extra formatting.

**Full feature block**:

```markdown
## Features

### F001: Single-file conversion

Converts one JSON file to YAML. Covers the basic happy path.

**Requirements:** R001, R002, R003
```

**Parser behavior if absent**: no `Feature` entities are created. Tasks in the `## Tasks`
section still require a `**Feature:**` field naming a feature defined here; a task
without one, or naming an unknown feature, fails the parse.

**Parser behavior on ID conflicts**: duplicate `FNNN` in the same file produces a
`ParseError` naming the conflicting ID.

---

### `## Tasks`

Defines the concrete units of work. Each task is an H3 heading followed by a set of
structured fields and an optional free-form description paragraph.

**Task heading format**:

```markdown
### T001: <Task Title>
```

Write IDs as `T` plus at least three digits: `T001`, `T002`, etc. A shorter id
such as `### T1:` is not read as an id: the whole heading becomes the title and the
task gets the next automatic id (a separator form such as `### T-1:` is a parse
error). Subtasks are authored
the same way under their parent's ID (`### T001.1:`, `### T001.2:`); `anvil expand
T001 --use-llm` proposes them but does not write them.

**Task fields** (all optional except `**Feature:**`; order within the block does not matter):

| Field | Format | Default |
|---|---|---|
| `**Feature:**` | `F001` (bare ID) | required — omitting it fails the parse |
| `**Priority:**` | `low`, `medium`, `high`, or `critical` | `medium` |
| `**Type:**` | `feature`, `bugfix`, `refactor`, or `modify` | `feature` |
| `**Likely files:**` | comma-separated relative paths | empty list |
| `**Dependencies:**` | comma-separated TaskIDs (e.g. `T001, T002`) | empty list |
| `**Acceptance criteria:**` | bulleted list on subsequent lines | empty list |
| `**Verification:**` | bulleted list of shell commands, each wrapped in backticks | empty list |
| `**Verification profile:**` | `NAME PLATFORM MANIFEST_SHA256`, at most once; must resolve to a committed manifest (see [verification profiles](how-to/verification-profiles.md)) | none |

A free-form description paragraph may appear after the fields. It is stored in
`Task.description`.

**`**Dependencies:**`** is for SEMANTIC dependencies — Task B truly cannot
function until Task A is done. Examples: T002 tests `HttpTransport` in 2-process mode
→ T002 depends on T001 (the task that implements `HttpTransport`); T015 migrates data
to the new schema → T015 depends on T010 (the task that adds the schema). It is NOT
for "tasks I share files with" — file overlap is detected automatically as conflict
groups. The `anvil claim` command warns (but does not refuse) when claiming a
task whose dependencies aren't yet `done`; pass `--force` to silence the warning if
you're intentionally working a stacked-PR workflow.

**Full task block**:

```markdown
### T001: Implement argument parsing

**Feature:** F001
**Priority:** high
**Likely files:** src/tool/cli.py, src/tool/__main__.py

Parse positional arguments. Derive the output path by swapping `.json` for `.yaml`.

**Acceptance criteria:**

- `parse_args(["sample.json"])` returns a list of `(input, output)` pairs.
- A non-`.json` filename raises `ValueError` containing the filename.

**Verification:**

- `pytest tests/test_cli.py -v`
- `python -m tool --help`
```

**Parser behavior if absent**: no `Task` entities are created. With no tasks and at
least one feature, `anvil plan` asks the configured LLM to draft tasks (`--no-llm`
makes it fail instead). The draft is appended to the PRD file only when the section is
absent; a `## Tasks` heading that is there but holds no task (empty, or only a comment)
is left as it is and the plan ends with zero tasks. With no features either,
`anvil plan` plans zero tasks and exits 0. `## Tasks` is the direct way to provide
hand-authored tasks.

**Parser behavior on ID conflicts**: duplicate `TNNN` in the same file produces a
`ParseError` naming the conflicting ID.

---

## ID Conventions

IDs follow a consistent three-digit zero-padded format across all entity types:

| Entity | Format | Examples |
|---|---|---|
| Requirement | `R` + 3 digits | `R001`, `R012`, `R100` |
| Feature | `F` + 3 digits | `F001`, `F002` |
| Task | `T` + 3 digits | `T001`, `T015` |
| Subtask | `T` + 3 digits + `.` + integer | `T001.1`, `T001.2` |

**Provide IDs explicitly.** When IDs are omitted, the parser assigns them in document
order. If you later insert a new item before an existing one, auto-assigned IDs shift —
breaking cross-references and the event log's stable mapping to database rows. Explicit
IDs are stable across edits.

**Cross-references use bare IDs without backticks.** In `**Requirements:**` and
`**Feature:**` fields, write `R001, R002` — not `` `R001` `` or `[R001]`. The parser
looks for the bare ID pattern.

**Named-PRD ids are prefixed.** The default PRD keeps bare ids (`T001`). A named
release PRD (parsed with a `prd_id`, e.g. `v0.2`) gets every id prefixed with
`<prd_id>:` (`v0.2:T001`, `v0.2:F001`, `v0.2:R001`). Author your headings and
cross-refs either bare (`### F001:`, `**Feature:** F001`) — they are prefixed
for you — or already prefixed (`### v0.2:F001:`); both resolve to the same id
within that PRD. Keeping the default PRD's ids bare limits the blast radius of
prefixed ids to newly-named PRDs.

**Subtask IDs are authored in the PRD.** Add `### T001.1:`, `### T001.2:` blocks to
the `## Tasks` section, then re-run `prd parse` and `plan` to create them. `anvil
expand T001 --use-llm` proposes subtasks (`--format prd` prints paste-ready blocks) and
does not write state; without `--use-llm` it refuses.

---

## Multi-PRD storage and the default PRD

A project holds one or more release-scoped PRDs, all persisted in the same
`.anvil/state.db` and `.anvil/events.jsonl`, partitioned by an owning `prd_id`.
Each PRD has its own markdown source file:

| PRD | Source file | Parse command |
|---|---|---|
| Default | `.anvil/prd.md` | `anvil prd parse` |
| Named release (`<prd_id>`) | portable file under `.anvil/prds/` | `anvil prd parse --prd <prd_id>` |

The `.anvil/prds/` collection holds every named PRD; a fresh single-PRD project
has just the default PRD at `.anvil/prd.md`. The source path is resolved by the
CLI (`prd_source_path()`), never hardcoded — the default PRD keeps the bare
`.anvil/prd.md`; named PRDs live under the `.anvil/prds/` collection.

Lowercase IDs that are not Windows device names retain the familiar
`<prd_id>.md` filename. IDs containing uppercase characters, plus Windows
reserved stems such as `CON`, `NUL`, `COM1`, and `LPT9`, use
`_anvil-prd-<BASE32>.md`, where `BASE32` is the unpadded RFC 4648 Base32
encoding of the exact ASCII ID. This reversible mapping preserves distinct IDs
such as `A` and `a` on case-insensitive filesystems and remains within the
Windows component-length ceiling. Code integrations must call
`prd_source_path()` rather than construct filenames. Prefer lowercase IDs for
sources authored by hand; operators can run `anvil prd source-name --prd <id>`
to obtain the portable relative name. On Windows, an existing uppercase legacy filename
must be moved to its portable encoded name before it can be read; Anvil fails
closed rather than aliasing it to a different wire ID.

**Named-PRD ids are prefixed** (see [ID Conventions](#id-conventions)): the
`default` PRD keeps bare ids (`T001`), a PRD parsed with `--prd v0.2` gets every
id prefixed (`v0.2:T001`). The `**Release:**` marker binds a named PRD to its
milestone/version; the default PRD usually omits it.

**Single-PRD → default migration note.** Projects created before multi-PRD
support carry exactly one implicit PRD. The in-place schema migration backfills a
`default` PRD that **owns every existing requirement, feature, and task row** —
zero data loss, nothing to re-author. Conceptually the lone pre-multi-PRD PRD
becomes `.anvil/prds/default.md`; on disk its source stays at the bare
`.anvil/prd.md` (the `default` id resolves to that path), so existing
single-PRD workflows and `anvil prd parse` keep working with no edits. After the
migration the project still has one `default` PRD, and you can add named release
PRDs alongside it under `.anvil/prds/`.

---

## Parser Behavior at a Glance

**Preprocessing**: HTML comments (`<!-- ... -->`) are stripped before any section
matching. Trailing whitespace and extra blank lines are ignored.

**Re-parse is per-PRD and touches Requirements, not Features/Tasks**: `anvil prd
parse` writes the `Requirement` rows **owned by the PRD being parsed**. The first
parse of a PRD is a destructive create; a re-parse of an existing PRD emits a
non-destructive `prd.revised` that supersedes changed requirements (lineage
retained), not a merge. A requirement ID dropped in an earlier revision is retired:
re-adding it fails the parse, so use a new ID. `Feature` and `Task` rows are (re)generated by the
subsequent `anvil plan`, not by `prd parse`. The scope is one PRD: re-parsing the
`default` PRD (`anvil prd parse`) leaves a named PRD's rows untouched, and `anvil
prd parse --prd v0.2` touches only `v0.2`'s requirements. To refresh a PRD: edit
its source file, re-run `prd parse`, then `plan`. `plan` **fails loudly** rather
than pruning a `Task` that is `in_progress` or `claimed` — release the claim or
finish the work before re-planning a live PRD.

**Missing required sections**: the parse fails immediately with a `ParseError` that names
the missing section. The existing `state.db` content is preserved untouched.

**Missing optional sections**: silently default to empty lists. The parse continues.

**Duplicate IDs**: a `ParseError` is raised naming the first conflicting ID. Existing
state is preserved.

**Diagnostic ceiling**: `ParseResult.errors` remains complete for in-process
callers. CLI and MCP output is a bounded presentation: at most 20 sanitized
entries, each message at most 1,024 UTF-8 bytes, with explicit shown/omitted
metadata. This prevents malformed author input from producing unbounded or
terminal-active output without hiding that more errors exist.

**ID auto-assignment**: when a requirement bullet has no `RNNN:` prefix, the parser
assigns the next available ID in document order. The assigned ID is recorded in
`state.db`; the source `prd.md` is not rewritten. Consider providing explicit IDs to
avoid drift.

**Verification field**: each `- ` item under `**Verification:**` is stored as a shell
command string in `Task.verification.commands`. Backticks around the command are stripped
by the parser — write `` - `pytest tests/` `` or `- pytest tests/` ; both are accepted.

---

## After Parsing

Once `anvil prd parse` succeeds, the PRD status is `draft`. From there:

1. **Review and approve the PRD**: `anvil prd review` moves the PRD from `draft`
   to `reviewed`, and `anvil prd review --approve` moves it from `reviewed` to
   `approved`. They are two separate commands; `--approve` is refused on a draft.
   The claims manager enforces this gate — no task can be claimed while the PRD
   is in `draft` or `reviewed` status.

2. **Generate and promote tasks**: `anvil plan` turns the PRD's `## Features` and
   `## Tasks` into `drafted` tasks (with features but no `## Tasks` it drafts them
   with the LLM unless `--no-llm` is passed). `anvil score` populates the six-dimension scores
   (complexity, parallelizability, context load, blast radius, review risk, agent
   suitability). `anvil expand T001 --use-llm` proposes subtasks for tasks at or
   above `auto_expand_threshold` (default 4). `anvil review tasks` promotes drafted
   tasks to `reviewed` and then `ready`.

3. **Claim and work**: only tasks in `ready` status can be claimed. Run
   `anvil next` to find the highest-priority claimable task, then
   `anvil claim T001` to acquire an exclusive lease. The claim auto-creates an
   `agent/t001-<slug>` branch in your project's git repo (even in the default
   HOME-workspace layout). Evidence submitted via `anvil submit` releases the
   claim automatically.

The current workflow is described in
[Getting started](how-to/getting-started.md).

## Evidence contracts (optional): Claims and Artifact assertions

For tasks whose completion must be PROVEN by artifact content — benchmarks,
migrations, deployments — a task block may declare **claims** and bind
**artifact assertions** to them. A command exiting 0 only proves the command
exited 0; an artifact assertion proves the produced artifact contains the
result the task claims. Declaring assertions is the contract, and
`anvil apply --approve` enforces it: approval re-evaluates the artifacts and
is refused with code `claim_unproven` while any enforceable claim is
unproven, whatever `strict_evidence` is set to.

Syntax inside a `### Txxx:` task block:

- `**Claims:**` — comma-separated tokens: `id`, `id (kind)`, or
  `id (kind: subject)`. Kinds: `measurement`, `data_integrity`,
  `behavioral_validation`, `review_verdict`, `generic` (default).
- `**Artifact assertions:**` — followed by a fenced ` ```yaml ` block
  containing a LIST of assertion entries. Fields per entry: `artifact`
  (path relative to the project root), `claim` (a declared claim id),
  `assertions` (list of `{path, op, value}` predicates over the JSON
  artifact — ops: `exists`, `not_null`, `equals`, `not_equals`, `contains`,
  `not_contains`, `gt`, `gte`, `lt`, `lte`, `len_eq`, `len_gte`; paths are
  dotted with a single-level `[*]` wildcard), and optional phase
  predicates: `stage_order`, `stage_path`, `must_reach`,
  `must_not_fail_before`.

Worked example:

````markdown
### T005: Run candidate benchmark matrix

**Feature:** F002
**Priority:** high
**Claims:** candidate_benchmark_completed (measurement: gemma4-12b-it)

Run bounded benchmark probes for the baseline and each viable candidate.

**Acceptance criteria:**

- Each candidate artifact records identity, stage timings, and errors.

**Verification:**

- `anvil-serving voice benchmark --candidate gemma4-12b-it`

**Artifact assertions:**

```yaml
- artifact: .anvil/evidence/voice-gemma4-12b.json
  claim: candidate_benchmark_completed
  assertions:
    - path: candidate_identity.candidate_id
      op: equals
      value: gemma4-12b-it
    - path: status
      op: equals
      value: measured
    - path: stage_timings_ms.llm_ms
      op: not_null
    - path: errors[*].stage
      op: not_contains
      value: stt
  stage_order: [stt, llm, tts]
  stage_path: errors[*].stage
  must_not_fail_before: llm
```
````

A malformed block (missing/unclosed fence, invalid YAML, unknown op or
kind) is a loud `anvil prd parse` error naming the task — an evidence
contract is never silently dropped.

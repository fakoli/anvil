# Anvil State Web Workbench

Anvil State's web workbench navigates **host, repository, PRD, and task** directly over Anvil's canonical SQLite and JSONL ledger. It never scans task Markdown files or keeps a second task database. Every view, board move, and inspection reads and mutates the same State used by the `anvil` CLI and `anvil-mcp`.

## Quick start

Launch the local workbench from any directory:

```sh
anvil web
```

Open `http://127.0.0.1:8780/`. The dedicated `anvil-web` executable runs the same server and can live in an isolated tool environment alongside an older global `anvil` CLI.

- **Automatic workspace enrollment.** Whenever you run `anvil prd parse` or MCP `parse_prd` in a real project directory, Anvil automatically registers that repository in `~/.anvil/web/workspaces.json` so it appears in the workbench without restarting the server. Set `ANVIL_WEB_AUTO_ENROLL=0` to disable auto-enrollment.
- **Explicit CLI enrollment.** To add or inspect repositories manually from the terminal, use `anvil web enroll /path/to/repo --label "My repo"`, `anvil web list --json`, and `anvil web remove REPOSITORY_ID`.
- **Enable human workflow actions.** The default session is read-only. To edit specs, transition tasks, claim bundles, or dispatch runs from the browser, pass an explicit actor:

```sh
anvil web --allow-writes --actor human
```

## Product overview video

<video controls playsinline preload="metadata" poster="../../media/anvil-state-promo-v2-poster.webp">
  <source src="../../media/anvil-state-promo-v2.mp4" type="video/mp4">
  Your browser cannot play the embedded MP4 overview; <a href="../../media/anvil-state-promo-v2.mp4">download the video</a>.
</video>

An 83-second narrated overview covers the coordination model, live PRD authoring in Claude Code with `auto_prd` enrollment, Web Workbench v2 views and cross-repository lenses, `WebReadIndex` warm caching, SSE `Event Frontier`, and multi-host switching.

## From coding agent to Web Workbench

You can initialize a repository, draft a PRD, and move between a terminal coding agent such as Claude Code, Codex, or Pi and the browser workbench over the same State. Because `anvil prd parse` automatically registers non-temporary repositories into `~/.anvil/web/workspaces.json`, the project appears in the workbench sidebar as soon as the PRD is parsed:

<video controls playsinline preload="metadata" poster="../../media/anvil-harness-to-workbench-poster.webp">
  <source src="../../media/anvil-harness-to-workbench.mp4" type="video/mp4">
  Your browser cannot play the embedded MP4 walkthrough; <a href="../../media/anvil-harness-to-workbench.mp4">download the video</a>.
</video>

1. **Create and parse the PRD in your coding agent.** Run `anvil init`, write `prd.md` inside the echoed workspace directory, and run `anvil prd parse`, `anvil prd assess`, and `anvil prd review`. Parsing writes the `auto_prd` entry into `~/.anvil/web/workspaces.json` so `anvil web` picks up the repository over SSE with no server restart.

<figure markdown="1">
![Claude Code initializing Anvil in beacon-api, authoring prd.md, and running anvil prd parse, assess, and review](../img/web/12-claude-prd-harness.webp)
<figcaption>Live Claude Code session initializing Anvil in a repository, writing a PRD, and running parse, assess, and review from the CLI.</figcaption>
</figure>

2. **Approve and plan in either tool while watching SSE sync.** Select the newly enrolled repository in **Repository**, inspect the parsed document via **Edit PRD**, then run `anvil prd review --approve && anvil plan` in the CLI or click **Approve PRD** and **Plan** in the workbench. Expand **Proposed / Drafted / Reviewed** in **List** view to inspect planned tasks as they stream into the browser over `Event Frontier`.

<figure markdown="1">
![Side-by-side Claude Code approving and planning beacon-api while Web Workbench v2 displays drafted tasks live over SSE](../img/web/13-harness-workbench-split.webp)
<figcaption>Split-screen handoff: approving and planning tasks in Claude Code streams all four planned tasks live into Anvil Web Workbench v2 via SSE.</figcaption>
</figure>

3. **Score and promote tasks to Ready.** Click **Score** in the workbench toolbar, select `Active PRD`, click **Preview Score**, and click **Confirm**. Wait for the `Score: succeeded` SSE banner, then click **Promote Ready** and **Confirm**. Tasks move into **Ready Queue**, matching `anvil list` output in the CLI.

<figure markdown="1">
![Anvil State Web Workbench v2 showing Beacon API tasks scored and promoted to Ready Queue with Preview Run active](../img/web/14-workbench-score-promote.webp)
<figcaption>After Web Score and Promote Ready, all four tasks sit in Ready Queue with Preview Run enabled for bounded agent execution.</figcaption>
</figure>

## Workbench anatomy

The workbench layout stays consistent across every repository and host. A fixed **Navigation Rail** sits on the left, a **Titlebar** sits across the top, and a resizable **Split Pane** pairs a primary view on the left with a **Task & PRD Cockpit** on the right.

| Region | Controls | Purpose |
| --- | --- | --- |
| **Navigation Rail** | `Host` selector (`Manage`, `Logs`), `Review Inbox`, `Repository` selector (`Open...`, `Close`), `Lenses`, `Frontier`, `Settings`, `Theme` | Switch target hosts, browse or close workspaces, jump across global lenses, and inspect host diagnostics or agent settings. |
| **Titlebar** | Active repo and host subtitle, `Live` SSE badge, `Refresh`, active provider badge, `⌘K Jump`, mode badge (`read-only` or `write: <actor>`) | Shows live watcher health, triggers a manual snapshot reload, opens the command palette, and confirms write authority at a glance. |
| **Primary Pane** | PRD selector, `+ New PRD`, `Edit PRD`, `Plan`, `Score`, `Promote Ready`, `List` / `Board` / `Dependencies` tabs, task filter | Drives PRD lifecycle actions and switches between grouped stages, Kanban columns, and the dependency graph. |
| **Detail Cockpit** | `Details`, `Review & Evidence`, `Versions & Activity`, or `Edit PRD` with `Unresolved Decisions` | Inspects and edits task specs with optimistic CAS checks, reviews diffs and proofs, resolves PRD decisions, and previews agent runs. |

Drag the vertical divider between the primary and cockpit panes, or focus it and press `ArrowLeft` or `ArrowRight`, to resize the split. Your split ratio persists locally in browser storage (`anvil.ui.split_percent.v2`).

### Walkthrough of the full workbench tour

<video controls playsinline preload="metadata" poster="../../media/anvil-web-tour-poster.webp">
  <source src="../../media/anvil-web-tour.mp4" type="video/mp4">
  Your browser cannot play the embedded MP4 walkthrough; <a href="../../media/anvil-web-tour.mp4">download the video</a>.
</video>

- **0:00 to 0:12.** Inspect `Alpha App` in **List** view, step through **Task Cockpit** tabs (`Details`, `Review & Evidence`), and expand **Board** and **Dependencies**.
- **0:12 to 0:26.** Switch repositories to `Beta Service`, triage pending work in the cross-repository **Review Inbox**, and inspect **Claims & Conflicts** and **Execution Bundles**.
- **0:26 to 0:40.** Open the **Open Anvil Workspace** directory browser modal, then switch the **Host** selector to `Companion Node` to view `Gamma Worker`.

## Navigating workflows and views

### Workspace List and Task Cockpit

Use **List** when triaging a PRD backlog or stepping sequentially through tasks with `j` and `k` while keeping the **Task & PRD Cockpit** open beside the queue.

<figure markdown="1">
![Anvil State Web Workbench List view and Task Inspection Cockpit in Forge Dark theme](../img/web/01-workbench-list-cockpit.webp)
<figcaption>Workspace List groups tasks into collapsible lifecycle bands beside the three-tab Task Cockpit and Preview-First Agentic Execution panel.</figcaption>
</figure>

The **List** view groups the selected PRD's tasks into collapsible bands (`Needs Review`, `In Progress & Claimed`, `Ready Queue`, `Blocked`, `Proposed / Drafted / Reviewed`, and `Done & Closed`) and filters by task ID, title, or feature ID.

Selecting any task opens the **Task & PRD Cockpit**:

- **Details.** Edit `Title`, `Priority`, Markdown `Description` (`Write` or `Preview`), `Acceptance Criteria`, `Verification Commands`, and `Likely Files` when the task is editable, or inspect the read-only banner explaining why a claimed, under-review, or terminal task is locked. Beneath the form, **Agentic Execution (Preview-First)** lets you run **Inspect Capabilities**, **Preview Run**, or **Continue...** against an explicit provider, model, and wall-clock budget.
- **Review & Evidence.** Inspect the latest proof submission, command captures, recorded git diff summary, `Merge Check`, and `Approve` / `Request changes` actions when a task is in `needs_review`.
- **Versions & Activity.** Audit revision history, attempt events, and active lease metadata (`ClaimTelemetryStrip`) with one-click `Renew` or `Release` when owned by the session actor.

### Kanban Board

Use **Board** for visual flow control across workflow stages and single-confirmation status moves.

<figure markdown="1">
![Anvil State Web Workbench expanded Kanban Board across six columns](../img/web/02-workbench-board.webp)
<figcaption>Kanban Board columns map canonical Anvil statuses into six lanes. Click Expand Board for full-width triage or press Escape to restore the split cockpit.</figcaption>
</figure>

| Column | Canonical task statuses |
| --- | --- |
| `Backlog` | `proposed`, `drafted`, `reviewed`, `rejected` |
| `Ready` | `ready` |
| `In Progress` | `claimed`, `in_progress` |
| `Blocked` | `blocked` |
| `In Review` | `needs_review` |
| `Closed` | `accepted`, `done`, `closed` |

Drag a card to a highlighted destination column or choose **Move…** on the card for keyboard and touch parity. Every move opens a **Confirmation Preview** dialog; the card stays in place until Anvil validates custody and accepts the change. Click **Expand Board** to hide the right pane while managing wide boards, and press `Escape` to restore it. Large PRDs paginate at up to 500 cards per page using **Previous** and **Next** from a single bounded snapshot.

### Dependency Graph

Use **Dependencies** to spot blocked chains, fan-in gates, and unblocked parallel tracks before claiming or bundling work.

<figure markdown="1">
![Anvil State Web Workbench Dependencies DAG view with directed edges](../img/web/03-workbench-dependencies.webp)
<figcaption>Dependencies arranges tasks into topological layers with directed edges from prerequisite tasks to downstream dependents.</figcaption>
</figure>

Selecting any node in the graph opens its **Task Cockpit** on the right without leaving the diagram.

### Edit PRD and Open Decisions

Use **Edit PRD** when authoring requirements, resolving `[NEEDS DECISION]` markers, or advancing a PRD from `draft` through `reviewed` to `approved`.

<figure markdown="1">
![Anvil State Web Workbench Edit PRD Markdown editor and Unresolved Decisions panel](../img/web/04-prd-editor.webp)
<figcaption>Edit PRD pairs a Write/Preview Markdown editor with optimistic revision saves (Save New Version) and inline resolution of open PRD decisions.</figcaption>
</figure>

The PRD strip above the primary pane also provides `+ New PRD`, `Plan`, `Score` to launch and monitor background readiness scoring jobs, and `Promote Ready` to run `review tasks`. Unsaved edits persist as local drafts in browser storage and validate `expected_revision` on save. If another session updated the PRD first, the **CAS Conflict** dialog lets you reload server state, adopt the server copy, or retry cleanly.

### Cross-Repository Review Inbox

Use **Review Inbox** as your starting triage queue across every open repository on the active host.

<figure markdown="1">
![Anvil State Web Workbench cross-repository Review Inbox lens](../img/web/05-review-inbox.webp)
<figcaption>Review Inbox aggregates needs_review tasks with evidence readiness badges alongside unresolved PRD decisions across all enrolled repositories.</figcaption>
</figure>

The rail badge shows the combined count of pending reviews and open decisions (`inboxPendingCount`). Clicking any item jumps directly to that repository, PRD, and task or decision panel. Unavailable or locked repositories appear in a non-blocking **Unavailable Repositories** banner rather than hiding healthy repositories.

### Claims & Conflicts

Use **Claims & Conflicts** to monitor active agent leases, renew expiring heartbeats, run sibling `Merge Check` probes, and spot overlapping file edits.

<figure markdown="1">
![Anvil State Web Workbench Claims and Conflicts lens](../img/web/06-claims-conflicts.webp)
<figcaption>Claims and Conflicts displays active lease TTL, heartbeat counts, branch attribution, Merge Check diagnostics, and shared-file conflict groups.</figcaption>
</figure>

### Execution Bundles

Use **Execution Bundles** to group independent `ready` tasks into a coordinated cohort, authorize a scoped coordinator lease, or record a delivery checkpoint.

<figure markdown="1">
![Anvil State Web Workbench Execution Bundles lens](../img/web/07-execution-bundles.webp)
<figcaption>Execution Bundles lists planned and active cohorts with Create Bundle, scoped Claim Bundle, and Checkpoint actions.</figcaption>
</figure>

Bundles paginate 50 entries at a time by stable bundle ID. Claiming a planned bundle validates the exact `expected_scope_digest` over the native bundle path, refusing without partial custody if tasks or dependencies changed. See [concurrent execution journeys](concurrent-execution-journeys.md) for the full multi-worker coordinator protocol.

### Event Frontier and live workflow

Use **Event Frontier** to verify that the browser's server-sent event stream is watching `events.jsonl` and SQLite state revisions in real time across repositories.

<figure markdown="1">
![Anvil State Web Workbench Event Frontier live SSE lens](../img/web/08-event-frontier.webp)
<figcaption>Event Frontier streams lock-free state revision snapshots over GET /api/v2/events whenever a repository ledger advances.</figcaption>
</figure>

When the SSE stream (`GET /api/v2/events`) reports an advanced frontier hash or event count, the workbench automatically invalidates stale views and refreshes the active repository, inbox, and claims without manual polling.

#### Walkthrough of live workflow and Event Frontier sync

<video controls playsinline preload="metadata" poster="../../media/anvil-live-workflow-poster.webp">
  <source src="../../media/anvil-live-workflow.mp4" type="video/mp4">
  Your browser cannot play the embedded MP4 walkthrough; <a href="../../media/anvil-live-workflow.mp4">download the video</a>.
</video>

- **0:00 to 0:10.** Edit task `T004` in the **Details** cockpit and save `v2` cleanly with optimistic revision checking.
- **0:10 to 0:18.** Transition `T003` back to `Backlog` through the single-use **Confirmation Preview** modal.
- **0:18 to 0:25.** Save a follow-up revision (`v3`) and watch **Event Frontier** stream the new repository event counts and frontier digest live.

## Opening and managing workspaces dynamically

You do not need to stop `anvil web` or edit JSON files by hand to add or remove projects.

<figure markdown="1">
![Anvil State Web Workbench Open Anvil Workspace directory browser modal](../img/web/09-open-workspace-modal.webp)
<figcaption>Click Open... in the Navigation Rail to browse host directories, spot initialized Anvil repositories by badge, and open them into workspaces.json.</figcaption>
</figure>

- **Interactive browser (`Open...`).** Available whenever the session runs with `--allow-writes`. Click **Open...** in the **Repository** section to browse directories (`GET /api/v2/filesystem/browse`), filter entries, recognize initialized `.anvil` repositories via their project badge, or enter an absolute path directly (`POST /api/v2/repositories/open`).
- **Inline `Close`.** Repositories opened from the UI or auto-enrolled by `anvil prd parse` show an inline **Close** button (`POST /api/v2/repositories/{id}/close`). Closing removes the workspace from `~/.anvil/web/workspaces.json` without touching `.anvil/` state or source files on disk.
- **Persistence split.** Explicit CLI enrollments (`anvil web enroll`) live in `~/.anvil/web/config.json`; dynamic UI-opened and `anvil prd parse` workspaces live in `~/.anvil/web/workspaces.json` with schema `anvil.web.workspaces.v1`, `0600` permissions, and up to 64 merged workspaces. Config-file entries take precedence on duplicate IDs and cannot be closed from the browser.

## Multi-host switching, diagnostics, and global settings

One workbench browser tab can inspect and operate multiple Anvil controllers across machines.

<figure markdown="1">
![Anvil State Web Workbench multi-host switcher and Host Config and Logs modal](../img/web/10-host-switcher-diagnostics.webp)
<figcaption>Switch hosts from the Navigation Rail or click Logs to inspect controller version, schema, write policy, and path-scrubbed activity logs.</figcaption>
</figure>

- **Gateway proxy hosts (`anvil web host-add`).** Register remote Anvil controllers on a gateway server with `anvil web host-add HOST_ID https://node.example.test:8452 --label "Node Label"` (`host-list`, `host-remove`). The server exposes `GET /api/v2/hosts` and proxies `/hosts/<host_id>/api/v2/...` to explicit `https://` or `http://127.0.0.1` origins.
- **Browser Host Manager (`Manage`).** Add, switch, or remove host profiles in browser storage via **Host** and **Manage**, optionally attaching an in-memory-only bearer token never persisted to `localStorage` when connecting directly to a token-protected TLS reverse proxy.
- **Host Config & Logs (`Logs`).** Opens a read-only diagnostics modal (`GET /api/v2/host/diagnostics`) displaying controller version, schema version, write policy, enrolled repo counts, and path-scrubbed recent `controller`, `frontier`, and `score_job` log entries with source, level, and text filters.
- **Global Settings (`Settings / Harnesses`).** Inspect and update machine-wide defaults (`llm_provider`, `llm_model`, `llm_tier`, `llm_reasoning_effort`, `auto_expand`, `score_ceiling`, `default_actor`) via `GET/POST /api/v2/settings`, and probe local CLI and SDK readiness (`agent-sdk`, `codex`, `agy`) via `GET /api/v2/harnesses`.

## Keyboard shortcuts and themes

### Keyboard shortcuts

| Context | Shortcut | Action |
| --- | --- | --- |
| **Global** | `⌘K` / `Ctrl+K` | Open or close the **Command Palette** to jump to any repository, PRD, task, or lens. |
| **Workspace (`List` / `Board`)** | `j` / `k` | Select the next or previous task in the active PRD when focus is not inside an input. |
| **Workspace (`Board`)** | `Escape` | Collapse **Expand Board** back to the split view, or close an open modal. |
| **Task / PRD Cockpit** | `⌘S` / `Ctrl+S` | Save the current task revision or PRD version when dirty and editable. |
| **Split Pane Divider** | `ArrowLeft` / `ArrowRight` | Resize the left and right panes by 2% when the divider handle is focused (`Home` / `End` jump to bounds; `Enter` or `0` resets to 47%). |

### Themes

Click **Theme** in the footer of the **Navigation Rail** to toggle between **Forge Dark** and **Drafting Table** light mode. By default, the workbench follows your OS `prefers-color-scheme` and persists explicit selections in browser storage.

<figure markdown="1">
![Anvil State Web Workbench Drafting Table light theme](../img/web/11-workbench-light.webp)
<figcaption>Drafting Table light theme renders the full Navigation Rail, List view, and Task Inspection Cockpit with high-contrast ink tokens.</figcaption>
</figure>

## Safety, read caching, and authority boundaries

### Persistent read cache (`WebReadIndex`)

On large repositories, full snapshot extraction and multi-PRD scans can take multiple seconds if recomputed on every click. `anvil web` maintains a persistent stat-fingerprinted read cache (`WebReadIndex`) at `~/.anvil/web/read-cache.sqlite` pairing SQLite WAL storage, an in-memory LRU, and single-flight request coalescing:

- **Fingerprint invalidation.** Each cache entry keys on `state.db`, `events.jsonl`, `prd.md`, `prds/*.md`, and non-empty `state.db-wal` stat tokens. Transient zero-byte `state.db-wal` files created when SQLite opens a WAL database read-only are normalized identically to missing WAL files so read opens never self-invalidate cached payloads or emit spurious `frontier` events.
- **Snapshot lock hygiene.** Multi-second cross-repo scans such as `Review Inbox` slices acquire short `snapshot=True` captures rather than holding exclusive `events.jsonl` file locks across slow reads, preventing concurrent snapshot requests from hitting the 5-second flock timeout.
- **Coalesced cold reads.** Concurrent requests for the same uncached snapshot share one in-flight `single-flight` worker and map transient `SchemaProbeFailed` / `StateLocked` read contention to retryable HTTP `503` (`Retry-After: 1`) without caching errors.

### Authority and confirmation model

- **Read-only by default.** Without `--allow-writes --actor <name>`, all mutation endpoints return read-only refusals. When enabled, `--actor` is recorded audit attribution, not multi-user authentication; protect any reverse-proxied deployment at the TLS proxy layer.
- **Single-use previews and CAS.** Workflow transitions, bundle claims, PRD lifecycle actions, and execution dispatches require a server-issued confirmation preview token with a 5-minute lifetime, single-use consumption, and re-verification against live State on confirm. Task and PRD edits require exact `expected_revision` CAS tokens.
- **Loopback and origin safety.** The server binds `127.0.0.1` only (`localhost` is rejected). Browser API writes require exact same-origin or explicitly configured `allowed_https_origins` (`~/.anvil/web/config.json`) plus a session CSRF token. No external CDN assets, CORS wildcards, or arbitrary shell strings are ever accepted from the browser.
- **Reader identity and compatibility.** Default native readers run `python -I -m anvil.cli project snapshot --json` with inherited `ANVIL_ROOT`, `ANVIL_PRD`, `ANVIL_STATE_LAYOUT`, and `PYTHONPATH` stripped. Custom `--reader-argv` enrollments stay permanently read-only and require an absolute executable path.

### Bounded server limits

| Resource | Limit |
| --- | --- |
| Request threads / reader workers / writer slots | `8` HTTP threads · `4` concurrent reader workers · `2` writer slots |
| Child reader deadline & output cap | `20 s` timeout (`300 s` for background score jobs) · `17 MiB` stdout cap · `64 MiB` POSIX reader file-size cap |
| Config & workspace caps | `64 KiB` per config/workspace JSON · `64` merged repositories · `16` remote hosts · `4` HTTPS origins |
| Preview lifetime & run inspection cache | `300 s` (5 min) single-use preview TTL · `128` retained execution inspection references |

## Provenance

The initial Kanban layout, exact-origin controls, and read-only workflow derive from user-owned LayerSpeak deliveries ([PR20](https://github.com/fakoli/layerspeak/pull/20) and [PR21](https://github.com/fakoli/layerspeak/pull/21)). The native Anvil integration adds persisted independent enrollment, dynamic `workspaces.json`, `WebReadIndex` caching, multi-host gateway proxying, canonical payload validation, and packaged React/CLI assets under Anvil's MIT license. Column mapping and separate closure resolutions follow Jira's [status-to-column](https://support.atlassian.com/jira-software-cloud/docs/configure-columns/), [workflow transition](https://support.atlassian.com/jira-software-cloud/docs/transition-an-issue/), and [resolution](https://support.atlassian.com/jira-cloud-administration/docs/what-is-a-resolution-in-jira/) patterns while keeping Anvil's own State and evidence rules authoritative.

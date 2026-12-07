# CLAUDE.md — developing anvil

Golden rules for agents working **on** this repo. Keep this file tiny: if a fact
can be inferred from the code, it does not belong here.

## Golden rules

- **Python via `uv` only.** Run the default suite from the repository root:
  `uv run --project bin pytest`. Explicit paths from `bin/` remain valid as
  `cd bin && uv run pytest ../tests/<file>.py`. Never bare `pip`/`python`.
- **`gh` needs the token unset:** `env -u GITHUB_TOKEN gh …`. The ambient PAT
  lacks repo permissions; the keyring login works once it is unset.
- **Never commit secrets or anything confidential.** This is a public repo — no
  `.env`, keys, tokens, customer data, or internal-only paths in commits.
- **Bump the version with `scripts/release.py` — never by hand.** A version bump
  touches many files in lockstep and is easy to under-do; the helper does all of
  it from one command and works the same under Claude, Codex, or a bare shell
  (stdlib only, no `uv` needed):

  ```bash
  python3 scripts/release.py minor --dry-run   # preview every planned edit
  python3 scripts/release.py minor             # apply + auto-run the sync tests
  ```

  It rewrites the four core files (`tests/test_version_sync.py` enforces them:
  `.claude-plugin/plugin.json`, `bin/pyproject.toml`,
  `bin/src/anvil/__init__.py`, `bin/uv.lock`) **and** the per-harness packaging
  manifests (`tests/test_install_manifests.py` pins them to `anvil.__version__`:
  `plugin.json`, `packaging/antigravity/plugin.json`,
  `packaging/codex/.codex-plugin/plugin.json`,
  `packaging/codex/.agents/plugins/marketplace.json`,
  `packaging/gemini/gemini-extension.json`, and the OpenClaw manifests
  `packaging/openclaw/plugin/openclaw.plugin.json` +
  `.../package.json`; `packaging/pi/anvil-pi/package.json` stays at `0.1.0`
  intentionally because it is versioned separately), promotes the `CHANGELOG.md`
  `## [Unreleased]` block, and refreshes the **user-facing current-version
  docs**: the `README.md` badge and "Beta — vX.Y.Z" lines; the `anvil X.Y.Z
  (schema N)` examples in `docs/how-to/getting-started.md` and
  `docs/cli-reference.md`; the build-identity examples in `docs/mcp.md` and
  `bin/src/anvil/cli/describe.py`; and `docs/architecture.md`.
  `tests/test_release_helper.py` guards the dry-run file set, while
  `tests/test_version_sync.py` rejects stale current-version examples (and the
  schema number is re-synced to `state/schema.py`'s `SCHEMA_VERSION`). It leaves
  historical snapshots
  (`docs/archive/**`, `benchmarks/RESULTS.md`, old `CHANGELOG.md` entries)
  untouched, and the root `marketplace.json` inherits its version from
  `plugin.json`. The pinned set lives in the script (and `tests/test_release_helper.py`
  guards it) — when a manifest is added there, add it in both places.
- **Bump only for a release candidate, not per commit — with one mandatory
  compatibility exception.** Claude Code pins plugin pickups to the `version`
  string: an unchanged version means `/plugin marketplace update` is a no-op and
  users keep running stale code, however many commits landed. Day-to-day commits
  therefore change no version file. Because `scripts/check_release_contract.py`
  hashes the **entire** `anvil describe --json` CLI surface, **any** addition
  or change to a CLI command, option, or contract metadata against a
  tagged/frozen version requires bumping the candidate **patch version in the
  same PR** (`python3 scripts/release.py patch`) and freezing
  `release-contracts/<version>.json` from `anvil describe --json` (skill and CLI
  changes must never ship under different versions). Verify pre-push with CI's
  Python floor:
  `uv run --project bin --python 3.11 pytest tests/test_release_artifact_contract.py tests/test_version_sync.py tests/test_install_manifests.py -q`.
  Reserve
  **minor/major** for bigger releases. To publish, promote the `CHANGELOG.md`
  `## [Unreleased]` block to the new version.
- **One PR per item.** Merge only after CI is green **and** the automated
  reviewer — **GitHub Copilot** — has landed and been addressed (fix real
  findings; reply on the ones you defer and record them in
  `docs/tech-debt-backlog.md`). A PR can sit `BLOCKED` until the review posts.
  **Greptile is disabled** (turned off 2026-06-20 to avoid fees) — do **not** wait
  for it or post `@greptile review`; Copilot is the only bot gate now.
  **Re-reviews are not automatic** — a push does not re-trigger Copilot. A finding
  fixed with a small, direct change needs no re-review. For a **substantial or
  multi-line fix**, re-request Copilot's review on the PR (re-request review /
  `@copilot`) so it re-checks the changed code. If Copilot posts an
  insufficient-quota notice instead of reviewing, do not silently skip the gate:
  surface the notice and ask the user whether to merge with an independent
  review (e.g., `anvil-review` `Approve` + green CI) or hold the PR for a
  lower-effort retry.

## Map

- Engine: `bin/src/anvil/` — CLI in `cli/`, MCP server in `mcp_server.py`.
  Entrypoints: `bin/anvil`, `bin/anvil-mcp`.
- `AGENTS.md` is the **end-user usage doc** that `anvil install <harness>` ships
  to other harnesses. Keep it usage-focused — it is not the place for dev rules.
- Planning: `docs/backlog/roadmap.md` (live tracker; `docs/roadmap.md` is the
  public one-screen roadmap, keep them in step) · `docs/backlog/anvil-backlog.md` (product
  backlog) · `docs/tech-debt-backlog.md` (deferred review findings).
- Cross-harness distribution: `bin/src/anvil/cli/install.py` + `packaging/`.

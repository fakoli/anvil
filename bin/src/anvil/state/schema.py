"""DDL generation for anvil SQLite schema.

Derives the schema from the Pydantic models in models.py.  Rules:
- One table per top-level entity; embedded value objects (Score, Verification)
  are JSON columns on their parent table (tasks).
- Type mapping: str→TEXT, int→INTEGER, datetime→TEXT (ISO 8601 UTC),
  bool→INTEGER (0/1), list[X]→TEXT (JSON), dict→TEXT (JSON),
  Pydantic embedded→TEXT (JSON), StrEnum→TEXT.
- CREATE TABLE IF NOT EXISTS + CREATE INDEX IF NOT EXISTS — always idempotent.
- PRAGMA user_version = N at the end for schema-version tracking.

Version history
---------------
- v1: Phase 2-7 schema (projects, prds, requirements, features, tasks,
  claims, evidence, decisions, reviews, events, conflict_groups). No
  sync_mappings table.
- v2: Phase 8 prep — sync_mappings table introduced (composite PK only;
  no UNIQUE on external_id).
- v3: Phase 8 ship — sync_mappings adds UNIQUE(external_system, external_id),
  external_url column, provider_metadata_json column, FK CASCADE direction
  flip. Migration: see docs/migrations.md (auto-upgrade on initialize for
  purely-additive changes).
- v4: v1.22.0 git-backed events Phase A — events.id CHECK widened to accept
  hash-chained ids (E-<hex>) alongside monotonic E{N}; events gains a
  nullable ``seq`` column (replay-assigned display order in git mode; NULL
  in local mode where the monotonic id IS the order). Auto-upgrade is
  additive (ALTER ADD seq); pre-v4 tables keep their strict id CHECK, which
  is harmless because local mode never writes hash ids and git mode always
  enters via a full projection rebuild that recreates the table from this DDL.
- v5: non-feature task types (T015) — tasks gains a ``task_type`` column
  (TEXT, NOT NULL DEFAULT 'feature') so a brownfield PRD can describe
  bugfix / refactor / modify work alongside greenfield feature tasks.
  Auto-upgrade is purely additive (ALTER ADD task_type with a DEFAULT, which
  backfills every existing row to 'feature' — exactly the pre-v5 meaning).
- v6: SL-3 / B48 typed proofs — evidence gains a ``proofs`` column
  (TEXT NOT NULL DEFAULT '[]'). Purely additive; the DEFAULT backfills every
  existing evidence row to "no typed proofs," the correct pre-SL-3 meaning.
- v7: v0.3 multi-PRD persistence foundation (T002). The singleton ``prds``
  table becomes a multi-row table keyed on a single-column ``id`` PRIMARY KEY
  (NOT composite) and gains title/target_version/target_tag/is_default/
  created_at/updated_at; a partial unique index ``ux_prds_default``
  enforces at most one default PRD. ``requirements``/``features``/``tasks``
  each gain a
  ``prd_id`` partition column (TEXT NOT NULL DEFAULT 'default'); ``requirements``
  also gains nullable ``revision_introduced``/``revision_superseded`` lineage
  columns. ``sync_mappings`` gains ``prd_id``/``entity_kind`` partition columns.
  New indexes: idx_requirements_prd, idx_features_prd, idx_tasks_prd_status
  (prd_id, status). The v6->v7 in-place migration rebuilds ``prds`` (SQLite
  cannot ALTER a PRIMARY KEY) and ALTER-backfills every other column with a
  DEFAULT so existing rows adopt the default PRD with zero data loss. Every new
  column has a DEFAULT so the existing INSERT statements (which never mention
  the new columns) keep working unchanged — Phase 0 is purely additive at the
  write layer.
- v8: v0.3 multi-PRD revisions (T023). ``prds`` gains ``revision`` — the per-PRD
  monotonic revision counter (INTEGER NOT NULL DEFAULT 1) bumped by
  ``prd.revised``. Purely additive: the v7->v8 migration ALTER-adds the column
  with a DEFAULT, so every pre-existing v7 PRD row backfills to revision 1.
- v9: evidence contracts (issue #153) — ``tasks.claims`` (named TaskClaims,
  default ``'[]'``) and ``evidence.category`` (default ``'completion'``).
- v10: distinct-actor fail-fast (retro corpus, concurrency theme) —
  ``claims.session_id TEXT`` (nullable): the claiming loop's session
  discriminator, recorded independently of the actor string; NULL backfill
  means session-unknown and is skipped by the guard.
- v11: execution bundles (issue #171) — ``execution_bundles`` stores the
  coordinator-owned lifecycle and policy metadata; ``execution_bundle_members``
  stores ordered task membership with FK-protected history.
- v12: coordinator bundle claims (issue #171) — ``bundle_claims`` stores one
  public lease and ``claims.bundle_claim_id`` links internal member evidence
  authorizations without changing standalone task claims.
- v13: bundle review dispositions (issue #171) — review verdicts bind to the
  exact ``implemented_unreviewed`` transition that opened their review cycle.
- v14: bundle delivery lineage (issue #171) — bundles record a named
  superseding bundle while preserving the existing checkpoint JSON metadata.
- v15: authoritative bundle result time (issue #171) — the projection stores
  the timestamp of the last applied reviewed/integrated/merged/completed result.
- v16: typed PRD assumptions — canonical bounded assumptions are persisted on
  PRD projections and replay safely from old event logs that omit the field.
- v17: claim-bound progress attestations — monotonic per-task claim generations,
  immutable nullable claim attestation context, and semantic-digest keyed
  consume-once progress projections.
- v18: exact PRD source provenance — PRD projections persist revision-bound
  UTF-8 source bytes and their digest/size/encoding, while every legacy row is
  explicitly marked unavailable without changing lifecycle or task state.
- v19: task-rejection provenance — task review rows persist an engine-derived
  accounting category plus exact evidence/claim/attempt bindings.
- v20: transactional claim Git bindings — task and bundle claims retain the
  validated selected base, exact claim start, branch, and canonical target.
- v21: revision-bound PRD lifecycle — PRD projections retain a canonical
  material digest, exact content-event identity, and the complete source/
  material/content lineage reviewed or approved. Historical lifecycle state
  without that binding is demoted to draft instead of being guessed.
- v22: root-set claim bindings — root-set claims retain their immutable owner
  reservation/request/digest binding without changing legacy claim rows.
- v23: guarded pristine bundle withdrawal event semantics.
- v24: audited non-success task closure and guarded task actions.
- v25: persisted bundle execution scope on the winning coordinator claim.
  The nullable additive column preserves unscoped bundle history.
- v26: combined withdrawal and Kanban engine semantics; older readers fail closed.
- v27: persisted git-observed changed files on submitted evidence (#299).
- v28: versioned inline task revisions (task.revised) — tasks gains monotonic
  revision INTEGER NOT NULL DEFAULT 1 CHECK (revision >= 1).
"""

from __future__ import annotations

# Schema 27 readers lack tasks.revision and task.revised semantics.
SCHEMA_VERSION: int = 28


def get_schema_version() -> int:
    """Return the schema version this build of the code targets.

    T007/B11: a small public accessor over the existing ``SCHEMA_VERSION``
    constant so tooling (the ``status`` command, MCP hosts, external scripts)
    can read the version without importing the module-level constant directly.
    This is intentionally a thin getter — it does NOT introduce a new
    versioning scheme; ``SCHEMA_VERSION`` (and the ``PRAGMA user_version``
    stamped on the DB) remain the single source of truth.
    """
    return SCHEMA_VERSION


def generate_schema_sql() -> str:  # noqa: PLR0915  (acceptable length for DDL)
    """Return the full CREATE TABLE + CREATE INDEX script.

    The result is idempotent: safe to run against an existing database.
    Foreign-key constraints use RESTRICT only where cascade-delete would be
    data-loss dangerous (tasks, claims, evidence).  Lookup tables (decisions,
    reviews, events, conflict_groups) use no explicit ON DELETE clause,
    defaulting to RESTRICT, which is acceptable for Phase 2 where deletes
    are not yet implemented.  sync_mappings uses ON DELETE CASCADE so
    dropping a task automatically drops its external mappings (Phase 8
    direction flip — RESTRICT would have wedged any future task.deleted
    pathway against synced tasks).
    """
    return """\
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS projects (
    id          TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    description TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS prds (
    id                          TEXT PRIMARY KEY DEFAULT 'default',
    project_id                  TEXT NOT NULL DEFAULT '',
    title                       TEXT NOT NULL DEFAULT '',
    status                      TEXT NOT NULL DEFAULT 'draft',
    summary                     TEXT NOT NULL DEFAULT '',
    goals                       TEXT NOT NULL DEFAULT '[]',
    non_goals                   TEXT NOT NULL DEFAULT '[]',
    requirements                TEXT NOT NULL DEFAULT '[]',
    acceptance_criteria         TEXT NOT NULL DEFAULT '[]',
    risks                       TEXT NOT NULL DEFAULT '[]',
    open_questions              TEXT NOT NULL DEFAULT '[]',
    assumptions                 TEXT NOT NULL DEFAULT '[]',
    last_reviewed_at            TEXT,
    last_reviewed_by            TEXT,
    target_version              TEXT,
    target_tag                  TEXT,
    is_default                  INTEGER NOT NULL DEFAULT 0,
    revision                    INTEGER NOT NULL DEFAULT 1,
    source_bytes                BLOB,
    source_sha256               TEXT,
    material_sha256             TEXT,
    content_event_id            TEXT,
    lifecycle_revision          INTEGER CHECK (
                                    lifecycle_revision IS NULL
                                    OR lifecycle_revision >= 1
                                ),
    lifecycle_source_sha256     TEXT,
    lifecycle_material_sha256   TEXT,
    lifecycle_content_event_id  TEXT,
    review_event_id             TEXT,
    source_size_bytes           INTEGER CHECK (
                                    source_size_bytes IS NULL
                                    OR source_size_bytes BETWEEN 0 AND 2097152
                                ),
    source_encoding             TEXT CHECK (
                                    source_encoding IS NULL
                                    OR source_encoding = 'utf-8'
                                ),
    source_revision             INTEGER CHECK (
                                    source_revision IS NULL OR source_revision >= 1
                                ),
    provenance_state            TEXT NOT NULL DEFAULT 'legacy_unbound' CHECK (
                                    provenance_state IN ('available', 'legacy_unbound')
                                ),
    content_available           INTEGER NOT NULL DEFAULT 0 CHECK (
                                    content_available IN (0, 1)
                                ),
    created_at                  TEXT,
    updated_at                  TEXT
);

-- At most one default PRD per project (single-row today, partition-ready).
CREATE UNIQUE INDEX IF NOT EXISTS ux_prds_default ON prds (project_id)
    WHERE is_default = 1;

CREATE TABLE IF NOT EXISTS requirements (
    id                   TEXT PRIMARY KEY,
    prd_id               TEXT NOT NULL DEFAULT 'default',
    prd_section          TEXT NOT NULL,
    text                 TEXT NOT NULL,
    source_paragraph     TEXT,
    derived              INTEGER NOT NULL DEFAULT 0,
    revision_introduced  INTEGER,
    revision_superseded  INTEGER
);

CREATE INDEX IF NOT EXISTS idx_requirements_prd ON requirements (prd_id);

CREATE TABLE IF NOT EXISTS features (
    id           TEXT PRIMARY KEY,
    prd_id       TEXT NOT NULL DEFAULT 'default',
    title        TEXT NOT NULL,
    description  TEXT NOT NULL,
    status       TEXT NOT NULL DEFAULT 'proposed',
    requirements TEXT NOT NULL DEFAULT '[]',
    tasks        TEXT NOT NULL DEFAULT '[]'
);

CREATE INDEX IF NOT EXISTS idx_features_prd ON features (prd_id);

CREATE TABLE IF NOT EXISTS tasks (
    id                   TEXT PRIMARY KEY,
    feature_id           TEXT NOT NULL REFERENCES features(id) ON DELETE RESTRICT,
    prd_id               TEXT NOT NULL DEFAULT 'default',
    title                TEXT NOT NULL,
    description          TEXT NOT NULL,
    status               TEXT NOT NULL DEFAULT 'proposed',
    closure              TEXT,
    priority             TEXT NOT NULL DEFAULT 'medium',
    task_type            TEXT NOT NULL DEFAULT 'feature',
    dependencies         TEXT NOT NULL DEFAULT '[]',
    conflict_groups      TEXT NOT NULL DEFAULT '[]',
    scores               TEXT NOT NULL DEFAULT '{}',
    acceptance_criteria  TEXT NOT NULL DEFAULT '[]',
    implementation_notes TEXT NOT NULL DEFAULT '[]',
    verification         TEXT NOT NULL DEFAULT '{}',
    likely_files         TEXT NOT NULL DEFAULT '[]',
    claims               TEXT NOT NULL DEFAULT '[]',
    parent_task_id       TEXT REFERENCES tasks(id) ON DELETE SET NULL,
    revision             INTEGER NOT NULL DEFAULT 1 CHECK (revision >= 1),
    created_at           TEXT NOT NULL,
    updated_at           TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks (status);

CREATE INDEX IF NOT EXISTS idx_tasks_feature_status ON tasks (feature_id, status);

CREATE INDEX IF NOT EXISTS idx_tasks_prd_status ON tasks (prd_id, status);

CREATE TABLE IF NOT EXISTS execution_bundles (
    id                 TEXT PRIMARY KEY,
    creation_event_id  TEXT NOT NULL UNIQUE,
    prd_id             TEXT NOT NULL REFERENCES prds(id) ON DELETE RESTRICT,
    coordinator        TEXT NOT NULL,
    status             TEXT NOT NULL DEFAULT 'planned',
    review_disposition_event_id TEXT,
    superseded_by      TEXT REFERENCES execution_bundles(id) ON DELETE RESTRICT,
    last_result_at     TEXT,
    branch             TEXT,
    worktree_path      TEXT,
    review_policy      TEXT NOT NULL DEFAULT '{}',
    throughput_budget  TEXT NOT NULL DEFAULT '{}',
    delegated_agents   TEXT NOT NULL DEFAULT '[]',
    checkpoint         TEXT,
    created_at         TEXT NOT NULL,
    updated_at         TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_execution_bundles_status
    ON execution_bundles (status);

CREATE INDEX IF NOT EXISTS idx_execution_bundles_prd_status
    ON execution_bundles (prd_id, status);

CREATE TABLE IF NOT EXISTS execution_bundle_members (
    bundle_id  TEXT NOT NULL REFERENCES execution_bundles(id) ON DELETE RESTRICT,
    task_id    TEXT NOT NULL REFERENCES tasks(id) ON DELETE RESTRICT,
    position   INTEGER NOT NULL CHECK (position >= 0),
    PRIMARY KEY (bundle_id, task_id),
    UNIQUE (bundle_id, position)
);

CREATE INDEX IF NOT EXISTS idx_execution_bundle_members_task
    ON execution_bundle_members (task_id);

CREATE TABLE IF NOT EXISTS bundle_review_verdicts (
    id                 TEXT PRIMARY KEY,
    bundle_id          TEXT NOT NULL REFERENCES execution_bundles(id) ON DELETE RESTRICT,
    creation_event_id  TEXT NOT NULL,
    disposition_event_id TEXT NOT NULL,
    review_round       INTEGER NOT NULL CHECK (review_round >= 1),
    angle              TEXT NOT NULL,
    reviewed_by        TEXT NOT NULL,
    decision           TEXT NOT NULL,
    notes              TEXT,
    created_at         TEXT NOT NULL,
    UNIQUE (bundle_id, creation_event_id, disposition_event_id,
            review_round, angle, reviewed_by)
);

CREATE INDEX IF NOT EXISTS idx_bundle_review_verdicts_round
    ON bundle_review_verdicts
       (bundle_id, creation_event_id, disposition_event_id, review_round);

CREATE TABLE IF NOT EXISTS bundle_claims (
    id                 TEXT PRIMARY KEY,
    bundle_id          TEXT NOT NULL REFERENCES execution_bundles(id) ON DELETE RESTRICT,
    claimed_by         TEXT NOT NULL,
    status             TEXT NOT NULL DEFAULT 'active',
    branch             TEXT,
    worktree_path      TEXT,
    git_metadata       TEXT,
    session_id         TEXT,
    expected_files     TEXT NOT NULL DEFAULT '[]',
    member_claim_ids   TEXT NOT NULL DEFAULT '{}',
    expected_scope_digest TEXT,
    created_at         TEXT NOT NULL,
    lease_expires_at   TEXT NOT NULL,
    last_heartbeat_at  TEXT NOT NULL,
    released_at        TEXT,
    release_reason     TEXT
);

CREATE INDEX IF NOT EXISTS idx_bundle_claims_status ON bundle_claims (status);
CREATE UNIQUE INDEX IF NOT EXISTS idx_bundle_claims_active_bundle
    ON bundle_claims (bundle_id) WHERE status = 'active';

CREATE TABLE IF NOT EXISTS claims (
    id                 TEXT PRIMARY KEY,
    task_id            TEXT NOT NULL REFERENCES tasks(id) ON DELETE RESTRICT,
    claimed_by         TEXT NOT NULL,
    claim_type         TEXT NOT NULL DEFAULT 'task',
    status             TEXT NOT NULL DEFAULT 'active',
    branch             TEXT,
    worktree_path      TEXT,
    git_metadata       TEXT,
    root_set           TEXT,
    session_id         TEXT,
    bundle_claim_id    TEXT REFERENCES bundle_claims(id) ON DELETE RESTRICT,
    expected_files     TEXT NOT NULL DEFAULT '[]',
    generation         INTEGER NOT NULL DEFAULT 1 CHECK (generation >= 1),
    attestation_context TEXT,
    created_at         TEXT NOT NULL,
    lease_expires_at   TEXT NOT NULL,
    last_heartbeat_at  TEXT NOT NULL,
    released_at        TEXT,
    release_reason     TEXT
);

CREATE INDEX IF NOT EXISTS idx_claims_task_status ON claims (task_id, status);
CREATE UNIQUE INDEX IF NOT EXISTS ux_claims_task_generation
    ON claims (task_id, generation);

-- Internal replay quarantine for divergent branches that reused one claim ID
-- for different immutable creation facts. Claim child events lack a creation
-- lineage token in the legacy event contract, so quarantining descendants is
-- the only deterministic fail-closed projection.
CREATE TABLE IF NOT EXISTS claim_replay_lineages (
    claim_id              TEXT PRIMARY KEY REFERENCES claims(id) ON DELETE RESTRICT,
    creation_fingerprint  TEXT NOT NULL,
    collision_detected    INTEGER NOT NULL DEFAULT 0 CHECK (collision_detected IN (0, 1))
);

-- One immutable external progress fact, de-duplicated independently of its
-- event envelope id.  Consumption and lease renewal occur in one transaction.
CREATE TABLE IF NOT EXISTS claim_progress_attestations (
    semantic_digest        TEXT PRIMARY KEY,
    accepted_event_id      TEXT NOT NULL UNIQUE,
    envelope_id            TEXT,
    claim_id               TEXT NOT NULL REFERENCES claims(id) ON DELETE RESTRICT,
    task_id                TEXT NOT NULL REFERENCES tasks(id) ON DELETE RESTRICT,
    claimed_by             TEXT NOT NULL,
    generation             INTEGER NOT NULL CHECK (generation >= 1),
    repository_id          TEXT NOT NULL,
    claim_start_sha        TEXT NOT NULL,
    prd_id                 TEXT NOT NULL,
    prd_revision           INTEGER NOT NULL CHECK (prd_revision >= 1),
    task_revision          TEXT NOT NULL,
    kind                   TEXT NOT NULL CHECK (kind IN ('commit', 'file')),
    commit_sha             TEXT,
    changed_paths          TEXT NOT NULL DEFAULT '[]',
    path                   TEXT,
    file_sha256            TEXT,
    attested_at            TEXT NOT NULL,
    recorded_at            TEXT NOT NULL,
    trust_mode             TEXT NOT NULL CHECK (
        trust_mode IN ('claim_owner_self_attested', 'configured_issuer_verified')
    ),
    issuer_id              TEXT,
    consumed_by_event_id   TEXT,
    consumed_at            TEXT,
    invalidated_by_event_id TEXT,
    collision_detected      INTEGER NOT NULL DEFAULT 0
        CHECK (collision_detected IN (0, 1))
);

CREATE INDEX IF NOT EXISTS idx_claim_progress_attestations_claim_generation
    ON claim_progress_attestations (claim_id, generation);
CREATE UNIQUE INDEX IF NOT EXISTS ux_claim_progress_attestations_pending
    ON claim_progress_attestations (claim_id, generation)
    WHERE consumed_by_event_id IS NULL AND invalidated_by_event_id IS NULL
      AND collision_detected = 0;

CREATE TABLE IF NOT EXISTS evidence (
    id                  TEXT PRIMARY KEY,
    task_id             TEXT NOT NULL REFERENCES tasks(id) ON DELETE RESTRICT,
    claim_id            TEXT NOT NULL REFERENCES claims(id) ON DELETE RESTRICT,
    commands_run        TEXT NOT NULL DEFAULT '[]',
    output_excerpt      TEXT,
    files_changed       TEXT NOT NULL DEFAULT '[]',
    pr_url              TEXT,
    commit_sha          TEXT,
    screenshots         TEXT NOT NULL DEFAULT '[]',
    known_limitations   TEXT,
    proofs              TEXT NOT NULL DEFAULT '[]',
    category            TEXT NOT NULL DEFAULT 'completion',
    observed_files      TEXT,
    submitted_at        TEXT NOT NULL,
    submitted_by        TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS decisions (
    id               TEXT PRIMARY KEY,
    title            TEXT NOT NULL,
    context          TEXT NOT NULL,
    decision         TEXT NOT NULL,
    consequences     TEXT NOT NULL,
    created_at       TEXT NOT NULL,
    related_tasks    TEXT NOT NULL DEFAULT '[]',
    related_features TEXT NOT NULL DEFAULT '[]'
);

CREATE TABLE IF NOT EXISTS reviews (
    id                         TEXT PRIMARY KEY,
    target_kind                TEXT NOT NULL,
    target_id                  TEXT NOT NULL,
    reviewed_by                TEXT NOT NULL,
    decision                   TEXT NOT NULL,
    notes                      TEXT,
    rejection_category         TEXT CHECK (
        rejection_category IS NULL OR rejection_category IN
        ('quality', 'evidence_resubmission', 'process')
    ),
    rejection_reason_code      TEXT CHECK (
        rejection_reason_code IS NULL OR rejection_reason_code IN
        ('unspecified_quality', 'quality_findings', 'evidence_incomplete',
         'claim_stale', 'claim_force_released', 'bundle_review_required')
    ),
    claim_id                   TEXT,
    review_attempt_id          TEXT,
    supporting_evidence_digest TEXT CHECK (
        supporting_evidence_digest IS NULL OR
        length(supporting_evidence_digest) = 64
    ),
    quality_findings           TEXT NOT NULL DEFAULT '[]',
    matched_process_predicate  TEXT CHECK (
        matched_process_predicate IS NULL OR matched_process_predicate IN
        ('claim_status_stale', 'claim_status_force_released',
         'bundle_member_claim')
    ),
    counts_toward_accept_rate  INTEGER NOT NULL DEFAULT 1 CHECK (
        counts_toward_accept_rate IN (0, 1)
    ),
    created_at                 TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_reviews_target ON reviews (target_kind, target_id);

CREATE TABLE IF NOT EXISTS events (
    id           TEXT PRIMARY KEY CHECK (id GLOB 'E[0-9]*' OR id GLOB 'E-*'),
    timestamp    TEXT NOT NULL,
    actor        TEXT NOT NULL,
    action       TEXT NOT NULL,
    target_kind  TEXT NOT NULL,
    target_id    TEXT NOT NULL,
    payload_json TEXT NOT NULL DEFAULT '{}',
    seq          INTEGER
);

CREATE INDEX IF NOT EXISTS idx_events_timestamp ON events (timestamp);
CREATE INDEX IF NOT EXISTS idx_events_target_action ON events (target_id, action);

-- ``task_id`` is still NOT NULL: T026 is the data-only phase, so only task-kind
-- mappings persist. The SyncMapping model accepts an entity_kind='prd'
-- (milestone) shape with a NULL task_id, but that is rejected up front by
-- ``_check_sync_mapping_upserted`` until this column is relaxed in the milestone
-- phase — see that gate for the fail-fast rationale.
CREATE TABLE IF NOT EXISTS sync_mappings (
    task_id                      TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    external_system              TEXT NOT NULL,
    external_id                  TEXT NOT NULL,
    external_url                 TEXT,
    last_synced_at               TEXT NOT NULL,
    sync_state                   TEXT NOT NULL DEFAULT 'in_sync',
    conflict_resolution_strategy TEXT NOT NULL DEFAULT 'prompt',
    provider_metadata_json       TEXT,
    prd_id                       TEXT,
    entity_kind                  TEXT NOT NULL DEFAULT 'task',
    PRIMARY KEY (task_id, external_system),
    UNIQUE (external_system, external_id)
);

CREATE INDEX IF NOT EXISTS idx_sync_mappings_external
    ON sync_mappings (external_system, external_id);

CREATE TABLE IF NOT EXISTS conflict_groups (
    id       TEXT PRIMARY KEY,
    name     TEXT NOT NULL,
    task_ids TEXT NOT NULL DEFAULT '[]',
    reason   TEXT NOT NULL
);

-- Informational only: ``_apply_ddl`` strips this line and stamps the version
-- from ``SCHEMA_VERSION`` at runtime, but keep it in lockstep with the constant
-- so anyone running this DDL by hand gets the right version.
PRAGMA user_version = 28;
"""


# Module-level constant so other modules can import without re-invoking the function.
DDL: str = generate_schema_sql()

import { useCallback, useEffect, useMemo, useState } from "react";
import type {
  ClaimTelemetryV2,
  ExecutionOptions,
  ExecutionStatusResponseV2,
  MergeCheckResponseV2,
  TaskInspectionResponseV2,
  TaskReviseRequestV2,
} from "../api/schema.generated";
import { buildTaskDraftKey, useLocalDraft } from "../hooks/useLocalDraft";
import { AgenticStrip } from "./AgenticStrip";
import { ClaimTelemetryStrip } from "./ClaimTelemetryStrip";
import { MarkdownPreview } from "./MarkdownPreview";
import { ReviewCockpit } from "./ReviewCockpit";

export type TaskRightTab = "details" | "review" | "activity";

export interface TaskDraftFields {
  title: string;
  priority: "critical" | "high" | "medium" | "low";
  description: string;
  acceptance_criteria_text: string;
  verification_commands_text: string;
  likely_files_text: string;
  note: string;
}

export interface TaskEditorProps {
  repositoryId: string;
  inspection: TaskInspectionResponseV2;
  workflowEnabled: boolean;
  saving: boolean;
  executionBusy: boolean;
  shortcutDisabled?: boolean;
  executionStatus: ExecutionStatusResponseV2 | null;
  capabilitiesStatus?: ExecutionStatusResponseV2 | null;
  snapshotClaimTelemetry?: ClaimTelemetryV2 | null;
  mergeCheck?: MergeCheckResponseV2 | null;
  mergeCheckLoading?: boolean;
  mergeCheckError?: string | null;
  onSaveRevision: (
    request: TaskReviseRequestV2,
    onSaved: (updated: TaskInspectionResponseV2) => void,
    localSummary: string,
  ) => void;
  onRequestAction: (actionId: string) => void;
  onRenewClaim?: (claimId?: string) => void;
  onCheckMerge?: () => void;
  onPreviewRun: (options: ExecutionOptions, wallSeconds: number) => void;
  onPreviewContinue: (
    priorInspectionId: string,
    options: ExecutionOptions,
    wallSeconds: number,
  ) => void;
  onPreviewCapabilities: (options: ExecutionOptions) => void;
  onRegisterCasHandlers: (handlers: {
    getRetryRequest: (latest: TaskInspectionResponseV2) => {
      request: TaskReviseRequestV2;
      localSummary: string;
      applySaved: (updated: TaskInspectionResponseV2) => void;
    };
    adoptServer: (latest: TaskInspectionResponseV2) => void;
  } | null) => void;
}

function asString(val: unknown, fallback = ""): string {
  return typeof val === "string" ? val : fallback;
}

function asRecord(val: unknown): Record<string, unknown> | null {
  return val !== null && typeof val === "object" && !Array.isArray(val)
    ? (val as Record<string, unknown>)
    : null;
}

function asStringList(val: unknown): string[] {
  return Array.isArray(val) ? val.filter((item): item is string => typeof item === "string") : [];
}

function normalizePriority(val: unknown): "critical" | "high" | "medium" | "low" {
  const s = asString(val, "medium");
  if (s === "critical" || s === "high" || s === "medium" || s === "low") {
    return s;
  }
  return "medium";
}

function extractTaskDraft(task: Record<string, unknown>): TaskDraftFields {
  const verificationRec = asRecord(task.verification);
  const commands = verificationRec
    ? asStringList(verificationRec.commands)
    : asStringList(task.verification_commands);
  return {
    title: asString(task.title),
    priority: normalizePriority(task.priority),
    description: asString(task.description),
    acceptance_criteria_text: asStringList(task.acceptance_criteria).join("\n"),
    verification_commands_text: commands.join("\n"),
    likely_files_text: asStringList(task.likely_files).join("\n"),
    note: "",
  };
}

function splitNonEmptyLines(text: string): string[] {
  return text
    .split(/\r?\n/)
    .map((line) => line.trim())
    .filter((line) => line.length > 0);
}

export function formatTaskCasSummary(draft: TaskDraftFields): string {
  return [
    `Title: ${draft.title}`,
    `Priority: ${draft.priority}`,
    `Description:\n${draft.description}`,
    `Acceptance Criteria:\n${draft.acceptance_criteria_text}`,
    `Verification Commands:\n${draft.verification_commands_text}`,
    `Likely Files:\n${draft.likely_files_text}`,
  ].join("\n\n");
}

export function buildTaskRevisionPayload(
  inspection: TaskInspectionResponseV2,
  draft: TaskDraftFields,
): TaskReviseRequestV2 {
  const task = inspection.task;
  const baseline = extractTaskDraft(task);
  const nextTitle = draft.title.trim() || asString(task.title, inspection.task_id);
  const nextAc = splitNonEmptyLines(draft.acceptance_criteria_text);
  const nextCmds = splitNonEmptyLines(draft.verification_commands_text);
  const nextFiles = splitNonEmptyLines(draft.likely_files_text);

  const updates: Partial<TaskReviseRequestV2> = {};
  if (nextTitle !== baseline.title) {
    updates.title = nextTitle;
  }
  if (draft.priority !== baseline.priority) {
    updates.priority = draft.priority;
  }
  if (draft.description !== baseline.description) {
    updates.description = draft.description;
  }
  if (JSON.stringify(nextAc) !== JSON.stringify(splitNonEmptyLines(baseline.acceptance_criteria_text))) {
    updates.acceptance_criteria = nextAc;
  }
  if (
    JSON.stringify(nextCmds) !== JSON.stringify(splitNonEmptyLines(baseline.verification_commands_text))
  ) {
    updates.verification_commands = nextCmds;
  }
  if (JSON.stringify(nextFiles) !== JSON.stringify(splitNonEmptyLines(baseline.likely_files_text))) {
    updates.likely_files = nextFiles;
  }
  if (Object.keys(updates).length === 0) {
    updates.title = nextTitle;
  }

  return {
    expected_revision: inspection.revision,
    expected_status: asString(task.status, "drafted"),
    expected_updated_at: asString(task.updated_at, "1970-01-01T00:00:00Z"),
    ...updates,
    ...(draft.note.trim() ? { note: draft.note.trim() } : {}),
  };
}

export function TaskEditor({
  repositoryId,
  inspection,
  workflowEnabled,
  saving,
  executionBusy,
  shortcutDisabled = false,
  executionStatus,
  capabilitiesStatus = null,
  snapshotClaimTelemetry = null,
  mergeCheck = null,
  mergeCheckLoading = false,
  mergeCheckError = null,
  onSaveRevision,
  onRequestAction,
  onRenewClaim,
  onCheckMerge,
  onPreviewRun,
  onPreviewContinue,
  onPreviewCapabilities,
  onRegisterCasHandlers,
}: TaskEditorProps) {
  const [activeTab, setActiveTab] = useState<TaskRightTab>("details");
  const [descMode, setDescMode] = useState<"write" | "preview">("write");

  const storageKey = buildTaskDraftKey(repositoryId, inspection.prd_id, inspection.task_id);
  const serverDraft = useMemo(() => extractTaskDraft(inspection.task), [inspection.task]);

  const {
    value: draft,
    dirty,
    staleAgainstRevision,
    setValue: setDraft,
    discardDraft,
    markSavedRevision,
  } = useLocalDraft<TaskDraftFields>({
    storageKey,
    serverRevision: inspection.revision,
    serverValue: serverDraft,
  });

  const canEdit = workflowEnabled && inspection.editable;
  const canRunExecution = inspection.execution?.run === true;

  const triggerSave = useCallback(() => {
    if (!canEdit || !dirty || saving) {
      return;
    }
    const payload = buildTaskRevisionPayload(inspection, draft);
    onSaveRevision(
      payload,
      (updated) => {
        markSavedRevision(updated.revision, extractTaskDraft(updated.task));
      },
      formatTaskCasSummary(draft),
    );
  }, [canEdit, dirty, saving, inspection, draft, onSaveRevision, markSavedRevision]);

  useEffect(() => {
    onRegisterCasHandlers({
      getRetryRequest: (latest) => ({
        request: buildTaskRevisionPayload(latest, draft),
        localSummary: formatTaskCasSummary(draft),
        applySaved: (updated) => {
          markSavedRevision(updated.revision, extractTaskDraft(updated.task));
        },
      }),
      adoptServer: (latest) => {
        markSavedRevision(latest.revision, extractTaskDraft(latest.task));
      },
    });
    return () => onRegisterCasHandlers(null);
  }, [draft, markSavedRevision, onRegisterCasHandlers]);

  useEffect(() => {
    if (shortcutDisabled) {
      return;
    }
    const handleKeyDown = (event: KeyboardEvent) => {
      if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === "s") {
        event.preventDefault();
        triggerSave();
      }
    };
    window.addEventListener("keydown", handleKeyDown);
    return () => window.removeEventListener("keydown", handleKeyDown);
  }, [triggerSave, shortcutDisabled]);

  const attemptCurrent = asRecord(inspection.attempt_view.current);
  const attemptHistory = asRecord(inspection.attempt_view.history);
  const activeClaim = asRecord(attemptCurrent?.claim);
  const historyEvents = Array.isArray(attemptHistory?.events)
    ? attemptHistory.events.map(asRecord).filter((r): r is Record<string, unknown> => r !== null)
    : [];

  const effectiveClaimTelemetry = useMemo(() => {
    const fromInspection = inspection.claim_telemetry ?? null;
    if (!fromInspection) {
      return snapshotClaimTelemetry ?? null;
    }
    if (
      snapshotClaimTelemetry &&
      snapshotClaimTelemetry.claim_id === fromInspection.claim_id &&
      (snapshotClaimTelemetry.renewal_count > fromInspection.renewal_count ||
        Date.parse(snapshotClaimTelemetry.last_heartbeat_at) >
          Date.parse(fromInspection.last_heartbeat_at))
    ) {
      return snapshotClaimTelemetry;
    }
    return fromInspection;
  }, [inspection.claim_telemetry, snapshotClaimTelemetry]);

  const canReleaseClaim =
    workflowEnabled && inspection.actions.some((action) => asString(action.id) === "release");

  return (
    <div className="right-editor-shell">
      <div className="right-editor-header">
        <div className="right-preview-header">
          <span className="task-id-pill">
            {inspection.prd_id}:{inspection.task_id}
          </span>
          <span className="prd-status-pill">{asString(inspection.task.status, "unknown")}</span>
          <span className="rev-pill">v{inspection.revision}</span>
          {dirty && <span className="draft-pill">Unsaved draft</span>}
        </div>

        <div className="right-tab-row" role="tablist" aria-label="Task inspection tabs">
          {(
            [
              { id: "details", label: "Details" },
              { id: "review", label: "Review & Evidence" },
              { id: "activity", label: "Versions & Activity" },
            ] as const
          ).map((tab) => (
            <button
              key={tab.id}
              type="button"
              role="tab"
              aria-selected={activeTab === tab.id}
              className={`segmented-tab ${activeTab === tab.id ? "is-active" : ""}`}
              onClick={() => setActiveTab(tab.id)}
            >
              {tab.label}
            </button>
          ))}
        </div>
      </div>

      {effectiveClaimTelemetry && (
        <ClaimTelemetryStrip
          telemetry={effectiveClaimTelemetry}
          variant="detail"
          workflowEnabled={workflowEnabled}
          onRenew={onRenewClaim ? () => onRenewClaim(effectiveClaimTelemetry.claim_id) : undefined}
          onRelease={canReleaseClaim ? () => onRequestAction("release") : undefined}
        />
      )}

      {!canEdit && (
        <div className="notice-banner" role="status">
          <span>
            Locked read-only:{" "}
            {inspection.editability_reason ?? "Task is not editable in current state."}
          </span>
        </div>
      )}

      {staleAgainstRevision !== null && (
        <div className="inbox-error-card" role="status">
          Local draft is based on v{staleAgainstRevision}, while canonical server state is now v
          {inspection.revision}.{" "}
          <button type="button" className="btn-secondary" onClick={discardDraft}>
            Load Server v{inspection.revision}
          </button>
        </div>
      )}

      <div className="right-editor-scroll">
        {activeTab === "details" && (
          <div className="editor-form-stack">
            <div className="editor-row-grid">
              <div className="modal-field">
                <label htmlFor="task-title-input" className="modal-label">
                  Title
                </label>
                <input
                  id="task-title-input"
                  type="text"
                  className="modal-input"
                  value={draft.title}
                  disabled={!canEdit || saving}
                  onChange={(e) => setDraft((prev) => ({ ...prev, title: e.target.value }))}
                />
              </div>

              <div className="modal-field">
                <label htmlFor="task-priority-select" className="modal-label">
                  Priority
                </label>
                <select
                  id="task-priority-select"
                  className="modal-input"
                  value={draft.priority}
                  disabled={!canEdit || saving}
                  onChange={(e) =>
                    setDraft((prev) => ({
                      ...prev,
                      priority: normalizePriority(e.target.value),
                    }))
                  }
                >
                  <option value="critical">critical</option>
                  <option value="high">high</option>
                  <option value="medium">medium</option>
                  <option value="low">low</option>
                </select>
              </div>
            </div>

            <div className="modal-field">
              <div className="editor-field-header">
                <label htmlFor="task-desc-input" className="modal-label">
                  Description (Markdown)
                </label>
                <div className="segmented-tabs" role="tablist" aria-label="Description mode">
                  <button
                    type="button"
                    role="tab"
                    aria-selected={descMode === "write"}
                    className={`segmented-tab ${descMode === "write" ? "is-active" : ""}`}
                    onClick={() => setDescMode("write")}
                  >
                    Write
                  </button>
                  <button
                    type="button"
                    role="tab"
                    aria-selected={descMode === "preview"}
                    className={`segmented-tab ${descMode === "preview" ? "is-active" : ""}`}
                    onClick={() => setDescMode("preview")}
                  >
                    Preview
                  </button>
                </div>
              </div>

              {descMode === "write" ? (
                <textarea
                  id="task-desc-input"
                  className="modal-input editor-textarea"
                  rows={8}
                  value={draft.description}
                  disabled={!canEdit || saving}
                  onChange={(e) =>
                    setDraft((prev) => ({ ...prev, description: e.target.value }))
                  }
                />
              ) : (
                <div className="editor-preview-box">
                  <MarkdownPreview
                    markdown={draft.description}
                    emptyText="No description written."
                  />
                </div>
              )}
            </div>

            <div className="modal-field">
              <label htmlFor="task-ac-input" className="modal-label">
                Acceptance Criteria (one per line)
              </label>
              <textarea
                id="task-ac-input"
                className="modal-input editor-mono"
                rows={4}
                value={draft.acceptance_criteria_text}
                disabled={!canEdit || saving}
                onChange={(e) =>
                  setDraft((prev) => ({ ...prev, acceptance_criteria_text: e.target.value }))
                }
              />
            </div>

            <div className="editor-row-grid">
              <div className="modal-field">
                <label htmlFor="task-verify-input" className="modal-label">
                  Verification Commands (one per line)
                </label>
                <textarea
                  id="task-verify-input"
                  className="modal-input editor-mono"
                  rows={3}
                  value={draft.verification_commands_text}
                  disabled={!canEdit || saving}
                  onChange={(e) =>
                    setDraft((prev) => ({
                      ...prev,
                      verification_commands_text: e.target.value,
                    }))
                  }
                />
              </div>

              <div className="modal-field">
                <label htmlFor="task-files-input" className="modal-label">
                  Likely Files (one per line)
                </label>
                <textarea
                  id="task-files-input"
                  className="modal-input editor-mono"
                  rows={3}
                  value={draft.likely_files_text}
                  disabled={!canEdit || saving}
                  onChange={(e) =>
                    setDraft((prev) => ({ ...prev, likely_files_text: e.target.value }))
                  }
                />
              </div>
            </div>

            {canEdit && (
              <div className="modal-field">
                <label htmlFor="task-note-input" className="modal-label">
                  Revision Note (optional)
                </label>
                <input
                  id="task-note-input"
                  type="text"
                  className="modal-input"
                  placeholder="Summarize why this revision is changing..."
                  value={draft.note}
                  disabled={saving}
                  onChange={(e) => setDraft((prev) => ({ ...prev, note: e.target.value }))}
                />
              </div>
            )}

            <div className="editor-save-bar">
              <button
                type="button"
                className="btn-secondary"
                disabled={!dirty || saving}
                onClick={discardDraft}
              >
                Discard Draft
              </button>
              <button
                type="button"
                className="btn-primary"
                disabled={!canEdit || !dirty || saving}
                onClick={triggerSave}
              >
                {saving ? "Saving..." : `Save New Version (v${inspection.revision + 1})`}
              </button>
            </div>
          </div>
        )}

        {activeTab === "review" && (
          <ReviewCockpit
            reviews={inspection.reviews}
            attemptView={inspection.attempt_view}
            claimTelemetry={effectiveClaimTelemetry}
            mergeCheck={mergeCheck}
            mergeCheckLoading={mergeCheckLoading}
            mergeCheckError={mergeCheckError}
            evidence={inspection.evidence}
            evidencePreflight={inspection.evidence_preflight}
            gitDiff={inspection.git_diff}
            workflowEnabled={workflowEnabled}
            actions={inspection.actions}
            onRequestAction={onRequestAction}
            onCheckMerge={onCheckMerge}
            onRenewClaim={
              onRenewClaim && effectiveClaimTelemetry
                ? () => onRenewClaim(effectiveClaimTelemetry.claim_id)
                : undefined
            }
            onReleaseClaim={canReleaseClaim ? () => onRequestAction("release") : undefined}
          />
        )}

        {activeTab === "activity" && (
          <div className="cockpit-stack">
            <section className="cockpit-section" aria-label="Revision Metadata">
              <h3 className="inbox-section-title">Canonical State</h3>
              <div className="cockpit-card">
                <div>
                  <strong>Revision:</strong> v{inspection.revision}
                </div>
                <div>
                  <strong>Status:</strong> {asString(inspection.task.status, "unknown")}
                </div>
                <div>
                  <strong>Updated:</strong> {asString(inspection.task.updated_at, "unknown")}
                </div>
                {effectiveClaimTelemetry ? (
                  <div>
                    <strong>Active Claim:</strong>{" "}
                    <code>{effectiveClaimTelemetry.claim_id}</code> by{" "}
                    {effectiveClaimTelemetry.claimed_by} ({effectiveClaimTelemetry.renewal_count}x
                    renewed)
                  </div>
                ) : (
                  activeClaim && (
                    <div>
                      <strong>Active Claim:</strong>{" "}
                      <code>{asString(activeClaim.id, "claimed")}</code> by{" "}
                      {asString(activeClaim.claimed_by, "operator")}
                    </div>
                  )
                )}
              </div>
            </section>

            {workflowEnabled && inspection.actions.length > 0 && (
              <section className="cockpit-section" aria-label="Workflow Transitions">
                <h3 className="inbox-section-title">Available Workflow Transitions</h3>
                <div className="cockpit-action-row">
                  {inspection.actions.map((action) => {
                    const id = asString(action.id);
                    const label = asString(action.label, id);
                    return (
                      <button
                        key={id}
                        type="button"
                        className="btn-secondary"
                        onClick={() => onRequestAction(id)}
                      >
                        {label}
                      </button>
                    );
                  })}
                </div>
              </section>
            )}

            <section className="cockpit-section" aria-label="Activity History">
              <h3 className="inbox-section-title">Recent Activity</h3>
              {historyEvents.length === 0 ? (
                <p className="pane-muted">No recent transition events recorded in attempt view.</p>
              ) : (
                <ul className="proof-list">
                  {historyEvents.map((evt, idx) => (
                    <li key={idx} className="proof-row">
                      <span>{asString(evt.action, "event")}</span>
                      <span className="pane-muted">
                        {asString(evt.actor, "")} {asString(evt.timestamp, "")}
                      </span>
                    </li>
                  ))}
                </ul>
              )}
            </section>
          </div>
        )}
      </div>

      <AgenticStrip
        workflowEnabled={workflowEnabled}
        canRun={canRunExecution}
        executionStatus={executionStatus}
        capabilitiesStatus={capabilitiesStatus}
        busy={executionBusy}
        onPreviewRun={onPreviewRun}
        onPreviewContinue={onPreviewContinue}
        onPreviewCapabilities={onPreviewCapabilities}
      />
    </div>
  );
}

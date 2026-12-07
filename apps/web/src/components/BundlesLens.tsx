import { useEffect, useState } from "react";
import type { FormEvent } from "react";
import type {
  BundleCheckpointOutcomeV2,
  BundleCheckpointPreviewRequestV2,
  BundleCreatePreviewRequestV2,
  BundlesResponseV2,
} from "../api/schema.generated";
import type { TaskEntry } from "../api/snapshotTypes";

export interface BundlesLensProps {
  bundles: BundlesResponseV2 | null;
  loading: boolean;
  workflowEnabled: boolean;
  activePrdId?: string | null;
  tasks?: TaskEntry[];
  checkpointsByBundleId?: Record<string, BundleCheckpointOutcomeV2>;
  onRefresh: () => void;
  onLoadNextPage: (afterBundleId: string) => void;
  onClaimBundle: (bundleId: string) => void;
  onPreviewCreateBundle?: (request: BundleCreatePreviewRequestV2) => void;
  onPreviewCheckpointBundle?: (
    bundleId: string,
    request: BundleCheckpointPreviewRequestV2,
  ) => void;
}

function getString(rec: Record<string, unknown>, key: string, fallback = ""): string {
  const val = rec[key];
  return typeof val === "string" ? val : fallback;
}

function getRecord(rec: Record<string, unknown>, key: string): Record<string, unknown> {
  const val = rec[key];
  return val !== null && typeof val === "object" && !Array.isArray(val)
    ? (val as Record<string, unknown>)
    : {};
}

export function BundlesLens({
  bundles,
  loading,
  workflowEnabled,
  activePrdId = null,
  tasks = [],
  checkpointsByBundleId = {},
  onRefresh,
  onLoadNextPage,
  onClaimBundle,
  onPreviewCreateBundle,
  onPreviewCheckpointBundle,
}: BundlesLensProps) {
  const [createOpen, setCreateOpen] = useState(false);
  const [bundleIdInput, setBundleIdInput] = useState("");
  const [prdIdInput, setPrdIdInput] = useState(activePrdId ?? "default");
  const [taskIdsInput, setTaskIdsInput] = useState("");
  const [coordinatorInput, setCoordinatorInput] = useState("");
  const [createError, setCreateError] = useState<string | null>(null);

  const [checkpointBundleId, setCheckpointBundleId] = useState<string | null>(null);
  const [commitShaInput, setCommitShaInput] = useState("");
  const [prUrlInput, setPrUrlInput] = useState("");
  const [checkpointError, setCheckpointError] = useState<string | null>(null);

  useEffect(() => {
    setPrdIdInput(activePrdId ?? "default");
  }, [activePrdId]);

  if (loading && !bundles) {
    return (
      <div className="pane-card">
        <p className="pane-muted">Loading execution bundles...</p>
      </div>
    );
  }

  if (!bundles) {
    return (
      <div className="pane-card">
        <div className="lens-header">
          <p className="pane-muted">Select an enrolled repository to inspect execution bundles.</p>
          <button type="button" className="btn-secondary" onClick={onRefresh}>
            Refresh
          </button>
        </div>
      </div>
    );
  }

  const nextCursor =
    typeof bundles.pagination.next_after_bundle_id === "string"
      ? bundles.pagination.next_after_bundle_id
      : null;

  const prdTasks = tasks.filter((t) => t.prd_id === (prdIdInput.trim() || "default"));

  const toggleTaskId = (taskId: string) => {
    const existing = taskIdsInput
      .split(/[\s,]+/)
      .map((item) => item.trim())
      .filter(Boolean);
    const next = existing.includes(taskId)
      ? existing.filter((item) => item !== taskId)
      : [...existing, taskId];
    setTaskIdsInput(next.join(", "));
    setCreateError(null);
  };

  const handleCreateSubmit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (!onPreviewCreateBundle) {
      return;
    }
    const cleanBundleId = bundleIdInput.trim();
    const cleanPrdId = prdIdInput.trim() || "default";
    const parsedTasks = taskIdsInput
      .split(/[\s,]+/)
      .map((item) => item.trim())
      .filter(Boolean);
    const cleanCoordinator = coordinatorInput.trim();

    if (!cleanBundleId) {
      setCreateError("Bundle ID is required.");
      return;
    }
    if (parsedTasks.length === 0) {
      setCreateError("Select or enter at least one task ID.");
      return;
    }
    setCreateError(null);
    onPreviewCreateBundle({
      bundle_id: cleanBundleId,
      prd_id: cleanPrdId,
      task_ids: parsedTasks,
      ...(cleanCoordinator ? { coordinator: cleanCoordinator } : {}),
    });
    setCreateOpen(false);
    setBundleIdInput("");
    setTaskIdsInput("");
    setCoordinatorInput("");
  };

  const handleCheckpointSubmit = (event: FormEvent<HTMLFormElement>, targetBundleId: string) => {
    event.preventDefault();
    if (!onPreviewCheckpointBundle) {
      return;
    }
    const sha = commitShaInput.trim();
    const prUrl = prUrlInput.trim();
    if (!sha && !prUrl) {
      setCheckpointError("Provide a Commit SHA or a PR URL to checkpoint.");
      return;
    }
    setCheckpointError(null);
    onPreviewCheckpointBundle(targetBundleId, {
      bundle_id: targetBundleId,
      ...(sha ? { commit_sha: sha } : {}),
      ...(prUrl ? { pr_url: prUrl } : {}),
    });
    setCheckpointBundleId(null);
    setCommitShaInput("");
    setPrUrlInput("");
  };

  return (
    <div className="inbox-lens" role="region" aria-label="Execution Bundles">
      <div className="lens-header">
        <div>
          <h2 className="pane-heading">Execution Bundles</h2>
          <p className="pane-muted">
            Group related ready tasks into one coordinated agent milestone (
            <code>anvil bundle create</code>). {bundles.plans.length} plan(s) loaded for{" "}
            {bundles.project_id}.
          </p>
        </div>
        <div className="cockpit-action-row">
          {workflowEnabled && onPreviewCreateBundle && (
            <button
              type="button"
              className="btn-primary"
              onClick={() => setCreateOpen((prev) => !prev)}
            >
              {createOpen ? "Cancel Create" : "Create Bundle"}
            </button>
          )}
          <button type="button" className="btn-secondary" onClick={onRefresh}>
            Refresh
          </button>
        </div>
      </div>

      {createOpen && workflowEnabled && onPreviewCreateBundle && (
        <form
          className="pane-card editor-form-stack"
          aria-label="Create execution bundle form"
          onSubmit={handleCreateSubmit}
        >
          <h3 className="inbox-section-title">Create Execution Bundle</h3>
          {createError && (
            <div className="modal-error" role="alert">
              {createError}
            </div>
          )}

          <div className="settings-fields-grid">
            <label className="modal-field">
              <span className="modal-label">Bundle ID</span>
              <input
                id="bundle-create-id-input"
                type="text"
                className="modal-input"
                placeholder="e.g. B001"
                value={bundleIdInput}
                onChange={(e) => {
                  setBundleIdInput(e.target.value);
                  setCreateError(null);
                }}
              />
            </label>

            <label className="modal-field">
              <span className="modal-label">PRD ID</span>
              <input
                id="bundle-create-prd-input"
                type="text"
                className="modal-input"
                value={prdIdInput}
                onChange={(e) => setPrdIdInput(e.target.value)}
              />
            </label>

            <label className="modal-field">
              <span className="modal-label">Coordinator (optional)</span>
              <input
                id="bundle-create-coord-input"
                type="text"
                className="modal-input"
                placeholder="defaults to active actor"
                value={coordinatorInput}
                onChange={(e) => setCoordinatorInput(e.target.value)}
              />
            </label>
          </div>

          <label className="modal-field">
            <span className="modal-label">Task IDs (comma-separated)</span>
            <input
              id="bundle-create-tasks-input"
              type="text"
              className="modal-input"
              placeholder="e.g. T003, T004"
              value={taskIdsInput}
              onChange={(e) => {
                setTaskIdsInput(e.target.value);
                setCreateError(null);
              }}
            />
          </label>

          {prdTasks.length > 0 && (
            <div className="claim-detail-badges" aria-label="Quick task picker">
              {prdTasks.slice(0, 12).map((task) => {
                const selected = taskIdsInput
                  .split(/[\s,]+/)
                  .map((s) => s.trim())
                  .includes(task.task_id);
                return (
                  <button
                    key={task.key}
                    type="button"
                    className={`rail-inline-btn ${selected ? "is-selected-chip" : ""}`}
                    onClick={() => toggleTaskId(task.task_id)}
                  >
                    {task.task_id} ({task.status})
                  </button>
                );
              })}
            </div>
          )}

          <div className="modal-actions">
            <button type="submit" className="btn-primary">
              Preview Create Bundle
            </button>
          </div>
        </form>
      )}

      {bundles.plans.length === 0 ? (
        <div className="pane-card">
          <p className="pane-muted">No planned or active bundles in this repository.</p>
        </div>
      ) : (
        <div className="inbox-cards">
          {bundles.plans.map((plan, idx) => {
            const bundleId = getString(plan, "bundle_id", `bundle-${idx}`);
            const status = getString(plan, "status", "planned");
            const counts = getRecord(plan, "counts");
            const coordinator = getRecord(plan, "coordinator");
            const serverCheckpoint = getRecord(plan, "checkpoint");
            const recordedCheckpoint = checkpointsByBundleId[bundleId];
            const checkpointStatus =
              recordedCheckpoint?.status ?? getString(serverCheckpoint, "status", "recorded");
            const checkpointCommitSha =
              recordedCheckpoint?.commit_sha ??
              (getString(serverCheckpoint, "commit_sha") || null);
            const checkpointPrUrl =
              recordedCheckpoint?.pr_url ?? (getString(serverCheckpoint, "pr_url") || null);
            const hasCheckpoint = Boolean(
              recordedCheckpoint || getString(serverCheckpoint, "recorded_at"),
            );
            const claimStatus = getString(coordinator, "claim_status");
            const total = typeof counts.total === "number" ? counts.total : 0;
            const runnable = typeof counts.runnable === "number" ? counts.runnable : 0;
            const pendingReview =
              typeof counts.pending_review === "number" ? counts.pending_review : 0;
            const completed = typeof counts.completed === "number" ? counts.completed : 0;
            const isCheckpointing = checkpointBundleId === bundleId;

            return (
              <div key={bundleId} className="bundle-card">
                <div className="bundle-card-top">
                  <div>
                    <span className="task-id-pill">{bundleId}</span>{" "}
                    <span className="prd-status-pill">{status}</span>
                  </div>
                  <div className="cockpit-action-row">
                    {workflowEnabled && status === "planned" && !claimStatus && (
                      <button
                        type="button"
                        className="btn-secondary"
                        onClick={() => onClaimBundle(bundleId)}
                      >
                        Claim Bundle
                      </button>
                    )}
                    {workflowEnabled && onPreviewCheckpointBundle && (
                      <button
                        type="button"
                        className="btn-secondary"
                        aria-label={`Checkpoint ${bundleId}`}
                        onClick={() => {
                          setCheckpointBundleId(isCheckpointing ? null : bundleId);
                          setCommitShaInput("");
                          setPrUrlInput("");
                          setCheckpointError(null);
                        }}
                      >
                        Checkpoint
                      </button>
                    )}
                  </div>
                </div>
                <p className="pane-muted">
                  Members: {total} &middot; Runnable: {runnable} &middot; In Review:{" "}
                  {pendingReview} &middot; Done: {completed}
                </p>

                {hasCheckpoint && (
                  <p className="harness-detail">
                    Checkpoint: {checkpointStatus}
                    {checkpointCommitSha ? ` · ${checkpointCommitSha}` : ""}
                    {checkpointPrUrl ? ` · ${checkpointPrUrl}` : ""}
                  </p>
                )}

                {isCheckpointing && workflowEnabled && onPreviewCheckpointBundle && (
                  <form
                    className="editor-form-stack"
                    onSubmit={(e) => handleCheckpointSubmit(e, bundleId)}
                  >
                    {checkpointError && (
                      <div className="modal-error" role="alert">
                        {checkpointError}
                      </div>
                    )}
                    <div className="settings-fields-grid">
                      <label className="modal-field">
                        <span className="modal-label">Commit SHA (optional)</span>
                        <input
                          type="text"
                          className="modal-input"
                          placeholder="optional commit SHA"
                          value={commitShaInput}
                          onChange={(e) => {
                            setCommitShaInput(e.target.value);
                            setCheckpointError(null);
                          }}
                        />
                      </label>
                      <label className="modal-field">
                        <span className="modal-label">PR URL (optional)</span>
                        <input
                          type="url"
                          className="modal-input"
                          placeholder="https://example.test/pull/1"
                          value={prUrlInput}
                          onChange={(e) => {
                            setPrUrlInput(e.target.value);
                            setCheckpointError(null);
                          }}
                        />
                      </label>
                    </div>
                    <div className="modal-actions">
                      <button
                        type="button"
                        className="btn-ghost"
                        onClick={() => setCheckpointBundleId(null)}
                      >
                        Cancel
                      </button>
                      <button type="submit" className="btn-primary">
                        Preview Checkpoint
                      </button>
                    </div>
                  </form>
                )}
              </div>
            );
          })}
        </div>
      )}

      {bundles.truncated && nextCursor && (
        <div className="bundle-pagination">
          <button
            type="button"
            className="btn-secondary"
            onClick={() => onLoadNextPage(nextCursor)}
          >
            Load Next Page
          </button>
        </div>
      )}
    </div>
  );
}

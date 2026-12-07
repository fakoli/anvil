import type { ConflictsResponseV2, MergeCheckResponseV2 } from "../api/schema.generated";
import { ClaimTelemetryStrip } from "./ClaimTelemetryStrip";
import { MergeCheckPanel } from "./MergeCheckPanel";

export interface ClaimsLensProps {
  repositoryId: string | null;
  selectedPrdId: string | null;
  conflicts: ConflictsResponseV2 | null;
  loading: boolean;
  workflowEnabled: boolean;
  releasableTaskKeys: Set<string>;
  mergeCheckByTaskKey: Record<string, MergeCheckResponseV2>;
  mergeCheckLoadingByTaskKey: Record<string, boolean>;
  mergeCheckErrorByTaskKey: Record<string, string>;
  onRefresh: () => void;
  onOpenTask: (prdId: string, taskId: string) => void;
  onRenewClaim: (prdId: string, taskId: string, claimId: string) => void;
  onReleaseClaim: (prdId: string, taskId: string) => void;
  onCheckMerge: (prdId: string, taskId: string) => void;
}

export function ClaimsLens({
  repositoryId,
  selectedPrdId,
  conflicts,
  loading,
  workflowEnabled,
  releasableTaskKeys,
  mergeCheckByTaskKey,
  mergeCheckLoadingByTaskKey,
  mergeCheckErrorByTaskKey,
  onRefresh,
  onOpenTask,
  onRenewClaim,
  onReleaseClaim,
  onCheckMerge,
}: ClaimsLensProps) {
  const activeClaims = conflicts?.active_claims ?? [];
  const conflictGroups = conflicts?.conflict_groups ?? [];

  return (
    <div className="inbox-lens" role="region" aria-label="Active Claims and Conflicts">
      <div className="lens-header">
        <div>
          <h2 className="pane-heading">Active Claims &amp; Conflicts</h2>
          <p className="pane-muted">
            Scope: {selectedPrdId ? `PRD ${selectedPrdId}` : "All PRDs"} &middot;{" "}
            {activeClaims.length} active claim(s) &middot; {conflictGroups.length} conflict
            group(s)
          </p>
        </div>
        <button
          type="button"
          className="btn-secondary"
          disabled={!repositoryId || loading}
          onClick={onRefresh}
        >
          {loading ? "Refreshing..." : "Refresh"}
        </button>
      </div>

      {!repositoryId ? (
        <div className="pane-card">
          <p className="pane-muted">Select an enrolled repository to inspect active claims.</p>
        </div>
      ) : loading && !conflicts ? (
        <div className="pane-card">
          <p className="pane-muted">Loading active claims and conflict groups...</p>
        </div>
      ) : (
        <>
          <section className="inbox-section" aria-label="Active claims">
            <h3 className="inbox-section-title">Active Claims ({activeClaims.length})</h3>
            {activeClaims.length === 0 ? (
              <div className="pane-card">
                <p className="pane-muted">No active claims in the current scope.</p>
              </div>
            ) : (
              <div className="inbox-cards">
                {activeClaims.map((claim) => {
                  const taskKey = `${claim.prd_id}:${claim.local_task_id}`;
                  const scopedKey = `${repositoryId}:${taskKey}`;
                  const canRelease = workflowEnabled && releasableTaskKeys.has(taskKey);

                  return (
                    <div key={claim.claim_id} className="bundle-card">
                      <div className="bundle-card-top">
                        <div className="claim-detail-badges">
                          <span className="task-id-pill">{taskKey}</span>
                          {claim.branch && (
                            <span className="rev-pill" title={claim.branch}>
                              {claim.branch}
                            </span>
                          )}
                        </div>
                        <button
                          type="button"
                          className="btn-ghost"
                          onClick={() => onOpenTask(claim.prd_id, claim.local_task_id)}
                        >
                          Open Task
                        </button>
                      </div>

                      <ClaimTelemetryStrip
                        telemetry={claim}
                        variant="detail"
                        workflowEnabled={workflowEnabled}
                        onRenew={() =>
                          onRenewClaim(claim.prd_id, claim.local_task_id, claim.claim_id)
                        }
                        onRelease={
                          canRelease
                            ? () => onReleaseClaim(claim.prd_id, claim.local_task_id)
                            : undefined
                        }
                      />

                      <MergeCheckPanel
                        result={mergeCheckByTaskKey[scopedKey] ?? null}
                        loading={Boolean(mergeCheckLoadingByTaskKey[scopedKey])}
                        error={mergeCheckErrorByTaskKey[scopedKey] ?? null}
                        onRunCheck={() => onCheckMerge(claim.prd_id, claim.local_task_id)}
                      />
                    </div>
                  );
                })}
              </div>
            )}
          </section>

          <section className="inbox-section" aria-label="Conflict groups">
            <h3 className="inbox-section-title">Conflict Groups ({conflictGroups.length})</h3>
            {conflictGroups.length === 0 ? (
              <div className="pane-card">
                <p className="pane-muted">No conflict groups declared.</p>
              </div>
            ) : (
              <div className="inbox-cards">
                {conflictGroups.map((group) => {
                  const activeTasks = group.active_task_ids ?? [];
                  return (
                    <div key={group.id} className="bundle-card">
                      <div className="bundle-card-top">
                        <strong>{group.name}</strong>
                        <span className={`rev-pill ${activeTasks.length > 0 ? "is-alert" : ""}`}>
                          {activeTasks.length > 0
                            ? `${activeTasks.length} active`
                            : `${group.task_ids.length} task(s)`}
                        </span>
                      </div>
                      <p className="cockpit-card-body">{group.reason}</p>
                      <div className="claim-detail-meta">
                        <span>
                          Tasks: <code>{group.task_ids.join(", ")}</code>
                        </span>
                        {activeTasks.length > 0 && (
                          <span>
                            Active: <code>{activeTasks.join(", ")}</code>
                          </span>
                        )}
                      </div>
                    </div>
                  );
                })}
              </div>
            )}
          </section>
        </>
      )}
    </div>
  );
}

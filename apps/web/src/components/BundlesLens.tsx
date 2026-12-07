import type { BundlesResponseV2 } from "../api/schema.generated";

export interface BundlesLensProps {
  bundles: BundlesResponseV2 | null;
  loading: boolean;
  workflowEnabled: boolean;
  onRefresh: () => void;
  onLoadNextPage: (afterBundleId: string) => void;
  onClaimBundle: (bundleId: string) => void;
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
  onRefresh,
  onLoadNextPage,
  onClaimBundle,
}: BundlesLensProps) {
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

  return (
    <div className="inbox-lens" role="region" aria-label="Execution Bundles">
      <div className="lens-header">
        <div>
          <h2 className="pane-heading">Execution Bundles</h2>
          <p className="pane-muted">
            Group related ready tasks into one coordinated agent milestone (<code>anvil bundle create</code>).{" "}
            {bundles.plans.length} plan(s) loaded for {bundles.project_id}.
          </p>
        </div>
        <button type="button" className="btn-secondary" onClick={onRefresh}>
          Refresh
        </button>
      </div>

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
            const claimStatus = getString(coordinator, "claim_status");
            const total = typeof counts.total === "number" ? counts.total : 0;
            const runnable = typeof counts.runnable === "number" ? counts.runnable : 0;
            const pendingReview =
              typeof counts.pending_review === "number" ? counts.pending_review : 0;
            const completed = typeof counts.completed === "number" ? counts.completed : 0;

            return (
              <div key={bundleId} className="bundle-card">
                <div className="bundle-card-top">
                  <div>
                    <span className="task-id-pill">{bundleId}</span>{" "}
                    <span className="prd-status-pill">{status}</span>
                  </div>
                  {workflowEnabled && status === "planned" && !claimStatus && (
                    <button
                      type="button"
                      className="btn-secondary"
                      onClick={() => onClaimBundle(bundleId)}
                    >
                      Claim Bundle
                    </button>
                  )}
                </div>
                <p className="pane-muted">
                  Members: {total} &middot; Runnable: {runnable} &middot; In Review:{" "}
                  {pendingReview} &middot; Done: {completed}
                </p>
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

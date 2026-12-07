import type { MergeCheckResponseV2 } from "../api/schema.generated";

export interface MergeCheckPanelProps {
  result: MergeCheckResponseV2 | null;
  loading?: boolean;
  error?: string | null;
  onRunCheck?: () => void;
}

export function MergeCheckPanel({
  result,
  loading = false,
  error = null,
  onRunCheck,
}: MergeCheckPanelProps) {
  const conflicts = result?.siblings?.conflicts ?? [];
  const sharedSurfaces = result?.siblings?.shared_surfaces ?? [];
  const skipped = result?.siblings?.skipped ?? [];
  const surfaceSkipped = result?.siblings?.surface_skipped ?? [];

  const statusBadge = !result
    ? null
    : !result.available
      ? { label: "UNAVAILABLE", cls: "is-warn" }
      : result.ok
        ? { label: "MERGE READY", cls: "is-pass" }
        : result.has_conflicts
          ? { label: "CONFLICTS", cls: "is-danger" }
          : { label: "NOT READY", cls: "is-warn" };

  return (
    <div className="merge-check-panel" data-testid="merge-check-panel">
      <div className="cockpit-section-header">
        <div className="claim-detail-badges">
          <strong>Merge Check</strong>
          {statusBadge && (
            <span className={`verdict-pill ${statusBadge.cls}`}>{statusBadge.label}</span>
          )}
          {result && result.behind_count !== null && result.behind_count !== undefined && (
            <span className="rev-pill">{result.behind_count} behind</span>
          )}
        </div>

        {onRunCheck && (
          <button
            type="button"
            className="btn-secondary"
            disabled={loading}
            onClick={onRunCheck}
          >
            {loading ? "Checking..." : result ? "Re-check Merge" : "Check Merge"}
          </button>
        )}
      </div>

      {error && (
        <div className="inbox-error-card" role="alert">
          {error}
        </div>
      )}

      {!result && !loading && !error && (
        <p className="pane-muted">Run a read-only merge check against base and active siblings.</p>
      )}

      {result && (
        <div className="cockpit-card">
          <div className="claim-detail-meta">
            {result.branch && (
              <span>
                Branch: <code>{result.branch}</code>
              </span>
            )}
            {result.base_ref && (
              <span>
                Base: <code>{result.base_ref}</code>
              </span>
            )}
            {result.conflict_probe && <span>Probe: {result.conflict_probe}</span>}
          </div>

          {result.reason && <p className="cockpit-card-body">{result.reason}</p>}
          {!result.reason && result.base_reason && (
            <p className="cockpit-card-body">{result.base_reason}</p>
          )}

          {conflicts.length > 0 && (
            <div className="cockpit-meta-block">
              <div className="cas-compare-label">Sibling Conflicts ({conflicts.length})</div>
              <ul className="proof-list">
                {conflicts.map((item) => (
                  <li key={item.branch}>
                    <code>{item.branch}</code> — {item.files.join(", ")} (
                    {item.tasks.map((t) => `${t.task_id}@${t.claimed_by}`).join(", ")})
                  </li>
                ))}
              </ul>
            </div>
          )}

          {sharedSurfaces.length > 0 && (
            <div className="cockpit-meta-block">
              <div className="cas-compare-label">
                Shared Surfaces ({sharedSurfaces.length})
              </div>
              <ul className="proof-list">
                {sharedSurfaces.map((item) => (
                  <li key={item.branch}>
                    <code>{item.branch}</code>:{" "}
                    {item.surfaces
                      .map((hit) => `${hit.surface} (${hit.files.join(", ")})`)
                      .join("; ")}{" "}
                    [{item.tasks.map((t) => `${t.task_id}@${t.claimed_by}`).join(", ")}]
                  </li>
                ))}
              </ul>
            </div>
          )}

          {(skipped.length > 0 || surfaceSkipped.length > 0) && (
            <div className="cockpit-meta-block">
              <div className="cas-compare-label">Skipped Sibling Probes</div>
              <ul className="proof-list">
                {skipped.map((item, idx) => (
                  <li key={`skip-${idx}`}>
                    {item.branch ? <code>{item.branch}</code> : "branchless"}: {item.reason}
                  </li>
                ))}
                {surfaceSkipped.map((item, idx) => (
                  <li key={`sskip-${idx}`}>
                    <code>{item.branch}</code>: {item.reason}
                  </li>
                ))}
              </ul>
            </div>
          )}
        </div>
      )}
    </div>
  );
}

import {
  buildClaimTooltip,
  formatRemainingLease,
  formatShortTimestamp,
  inferHarnessLabel,
} from "../utils/claimTelemetry";
import type { ClaimTelemetryFields } from "../utils/claimTelemetry";

export interface ClaimTelemetryStripProps {
  telemetry: ClaimTelemetryFields;
  variant: "board" | "list" | "detail";
  nowMs?: number;
  workflowEnabled?: boolean;
  onRenew?: () => void;
  onRelease?: () => void;
}

export function ClaimTelemetryStrip({
  telemetry,
  variant,
  nowMs,
  workflowEnabled = false,
  onRenew,
  onRelease,
}: ClaimTelemetryStripProps) {
  const lease = formatRemainingLease(telemetry.lease_expires_at, nowMs);
  const harness = inferHarnessLabel(telemetry.claimed_by, telemetry.session_id);
  const tooltip = buildClaimTooltip(telemetry, nowMs);
  const activityTimestamp = telemetry.last_renewed_at ?? telemetry.last_heartbeat_at;
  const activityLabel = telemetry.last_renewed_at ? "Renewed" : "Heartbeat";

  if (variant === "board" || variant === "list") {
    return (
      <span
        className={`claim-strip claim-strip-${variant}`}
        title={tooltip}
        data-testid={`claim-telemetry-${variant}`}
      >
        <span className="claim-chip claim-chip-actor">{telemetry.claimed_by}</span>
        {harness && <span className="claim-chip claim-chip-harness">{harness}</span>}
        <span
          className={`claim-chip claim-chip-ttl ${lease.isExpiring ? "is-expiring" : ""} ${lease.isExpired ? "is-expired" : ""}`}
        >
          {lease.label}
        </span>
        {telemetry.renewal_count > 0 && (
          <span className="claim-chip claim-chip-renewed">
            {telemetry.renewal_count}x renewed
          </span>
        )}
        {telemetry.latest_progress_phase && (
          <span className="claim-chip claim-chip-phase" title={telemetry.latest_progress_phase}>
            {telemetry.latest_progress_phase}
          </span>
        )}
      </span>
    );
  }

  return (
    <div
      className="claim-detail-card"
      data-testid="claim-telemetry-detail"
      aria-label="Active claim telemetry"
    >
      <div className="claim-detail-top">
        <div className="claim-detail-badges">
          <span className="claim-chip claim-chip-actor">{telemetry.claimed_by}</span>
          {harness && <span className="claim-chip claim-chip-harness">{harness}</span>}
          <span
            className={`claim-chip claim-chip-ttl ${lease.isExpiring ? "is-expiring" : ""} ${lease.isExpired ? "is-expired" : ""}`}
          >
            {lease.label}
          </span>
          <span className="claim-chip claim-chip-renewed">{telemetry.renewal_count}x renewed</span>
          {telemetry.latest_progress_phase && (
            <span className="claim-chip claim-chip-phase">{telemetry.latest_progress_phase}</span>
          )}
        </div>

        {workflowEnabled && (onRenew || onRelease) && (
          <div className="cockpit-action-row">
            {onRenew && (
              <button
                type="button"
                className="btn-secondary"
                onClick={onRenew}
                aria-label="Renew claim lease"
              >
                Renew
              </button>
            )}
            {onRelease && (
              <button
                type="button"
                className="btn-ghost"
                onClick={onRelease}
                aria-label="Release claim"
              >
                Release
              </button>
            )}
          </div>
        )}
      </div>

      <div className="claim-detail-meta">
        <span>
          Claim <code>{telemetry.claim_id}</code>
        </span>
        {telemetry.session_id && (
          <span>
            Session <code>{telemetry.session_id}</code>
          </span>
        )}
        <span title={activityTimestamp}>
          {activityLabel}: {formatShortTimestamp(activityTimestamp)}
        </span>
      </div>
    </div>
  );
}

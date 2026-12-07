import type { ActiveClaimSummaryV2, ClaimTelemetryV2 } from "../api/schema.generated";

export const LEASE_EXPIRING_SOON_MS = 15 * 60 * 1000;

export type ClaimTelemetryFields = Pick<
  ClaimTelemetryV2 | ActiveClaimSummaryV2,
  | "claim_id"
  | "claimed_by"
  | "session_id"
  | "lease_expires_at"
  | "last_heartbeat_at"
  | "last_renewed_at"
  | "renewal_count"
  | "latest_progress_phase"
>;

export interface LeaseCountdown {
  label: string;
  isExpiring: boolean;
  isExpired: boolean;
  remainingMs: number | null;
}

const KNOWN_HARNESS_RE = /\b(claude|codex|agy|antigravity|pi|opencode|agent-sdk)\b/i;

export function inferHarnessLabel(
  claimedBy: string,
  sessionId?: string | null,
): string | null {
  const sources = [sessionId ?? "", claimedBy];
  for (const raw of sources) {
    const match = KNOWN_HARNESS_RE.exec(raw);
    if (match?.[1]) {
      return match[1].toLowerCase();
    }
  }
  if (sessionId) {
    const trimmed = sessionId.trim();
    if (trimmed) {
      return trimmed.length > 14 ? `${trimmed.slice(0, 12)}…` : trimmed;
    }
  }
  return null;
}

export function formatRemainingLease(
  leaseExpiresAt: string,
  nowMs = Date.now(),
): LeaseCountdown {
  const expiresMs = Date.parse(leaseExpiresAt);
  if (!Number.isFinite(expiresMs)) {
    return { label: "TTL ?", isExpiring: false, isExpired: false, remainingMs: null };
  }
  const remainingMs = expiresMs - nowMs;
  if (remainingMs <= 0) {
    return { label: "Expired", isExpiring: true, isExpired: true, remainingMs: 0 };
  }
  if (remainingMs < 60_000) {
    return {
      label: "<1m left",
      isExpiring: true,
      isExpired: false,
      remainingMs,
    };
  }
  const totalMinutes = Math.ceil(remainingMs / 60_000);
  if (totalMinutes < 60) {
    return {
      label: `${totalMinutes}m left`,
      isExpiring: remainingMs <= LEASE_EXPIRING_SOON_MS,
      isExpired: false,
      remainingMs,
    };
  }
  const hours = Math.floor(totalMinutes / 60);
  const mins = totalMinutes % 60;
  return {
    label: mins > 0 ? `${hours}h ${mins}m left` : `${hours}h left`,
    isExpiring: remainingMs <= LEASE_EXPIRING_SOON_MS,
    isExpired: false,
    remainingMs,
  };
}

export function formatShortTimestamp(iso?: string | null): string {
  if (!iso) {
    return "—";
  }
  const ms = Date.parse(iso);
  if (!Number.isFinite(ms)) {
    return iso;
  }
  const d = new Date(ms);
  const isoStr = d.toISOString();
  return `${isoStr.slice(11, 16)} UTC`;
}

export function buildClaimTooltip(telemetry: ClaimTelemetryFields, nowMs = Date.now()): string {
  const lease = formatRemainingLease(telemetry.lease_expires_at, nowMs);
  const parts = [
    `Claim ${telemetry.claim_id} by ${telemetry.claimed_by}`,
    telemetry.session_id ? `session: ${telemetry.session_id}` : null,
    `lease: ${lease.label}`,
    `renewed: ${telemetry.renewal_count}x`,
    telemetry.last_renewed_at
      ? `last renewed: ${telemetry.last_renewed_at}`
      : `last heartbeat: ${telemetry.last_heartbeat_at}`,
    telemetry.latest_progress_phase ? `phase: ${telemetry.latest_progress_phase}` : null,
  ].filter((part): part is string => Boolean(part));
  return parts.join(" · ");
}

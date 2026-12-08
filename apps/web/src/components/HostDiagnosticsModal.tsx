import { useEffect, useMemo, useRef, useState } from "react";
import { ApiV2ClientError } from "../api/client";
import type { AnvilApiClient } from "../api/client";
import type { HostDiagnosticsResponseV2, HostLogEntryV2 } from "../api/schema.generated";
import type { HostProfile } from "../state/hosts";

export interface HostDiagnosticsModalProps {
  open: boolean;
  client: AnvilApiClient;
  activeHost: HostProfile;
  activeHostHasToken: boolean;
  onClose: () => void;
}

type LogSourceFilter = "all" | "controller" | "frontier" | "score_job";
type LogLevelFilter = "all" | "info" | "warn" | "error";

function formatDiagnosticsError(err: unknown): string {
  if (err instanceof ApiV2ClientError) {
    return `${err.code}: ${err.message}`;
  }
  return err instanceof Error ? err.message : "Failed to load host diagnostics.";
}

export function HostDiagnosticsModal({
  open,
  client,
  activeHost,
  activeHostHasToken,
  onClose,
}: HostDiagnosticsModalProps) {
  const [diagnostics, setDiagnostics] = useState<HostDiagnosticsResponseV2 | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [sourceFilter, setSourceFilter] = useState<LogSourceFilter>("all");
  const [levelFilter, setLevelFilter] = useState<LogLevelFilter>("all");
  const [queryFilter, setQueryFilter] = useState("");
  const [refreshTick, setRefreshTick] = useState(0);

  const dialogRef = useRef<HTMLDivElement | null>(null);
  const closeButtonRef = useRef<HTMLButtonElement | null>(null);
  const loadSeqRef = useRef(0);
  const onCloseRef = useRef(onClose);
  onCloseRef.current = onClose;

  useEffect(() => {
    if (!open) {
      return;
    }
    const previousFocus =
      document.activeElement instanceof HTMLElement ? document.activeElement : null;
    queueMicrotask(() => closeButtonRef.current?.focus());

    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        event.preventDefault();
        onCloseRef.current();
        return;
      }
      if (event.key === "Tab" && dialogRef.current) {
        const focusable = Array.from(
          dialogRef.current.querySelectorAll<HTMLElement>(
            'button:not(:disabled), [href], input:not(:disabled), select:not(:disabled), [tabindex]:not([tabindex="-1"])',
          ),
        );
        if (focusable.length === 0) {
          event.preventDefault();
          return;
        }
        const first = focusable[0]!;
        const last = focusable[focusable.length - 1]!;
        const active = document.activeElement as HTMLElement | null;
        if (!active || active === dialogRef.current || !dialogRef.current.contains(active)) {
          event.preventDefault();
          (event.shiftKey ? last : first).focus();
        } else if (event.shiftKey && active === first) {
          event.preventDefault();
          last.focus();
        } else if (!event.shiftKey && active === last) {
          event.preventDefault();
          first.focus();
        }
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => {
      window.removeEventListener("keydown", onKeyDown);
      if (previousFocus && previousFocus.isConnected) {
        previousFocus.focus();
      }
    };
  }, [open]);

  useEffect(() => {
    if (!open) {
      setDiagnostics(null);
      setError(null);
      return;
    }
    const seq = ++loadSeqRef.current;
    const controller = new AbortController();
    setDiagnostics(null);
    setError(null);
    setLoading(true);

    void client
      .getHostDiagnostics({ signal: controller.signal })
      .then((payload) => {
        if (controller.signal.aborted || seq !== loadSeqRef.current) {
          return;
        }
        setDiagnostics(payload);
        setLoading(false);
      })
      .catch((err) => {
        if (
          controller.signal.aborted ||
          seq !== loadSeqRef.current ||
          (err as { name?: string })?.name === "AbortError"
        ) {
          return;
        }
        setError(formatDiagnosticsError(err));
        setLoading(false);
      });

    return () => controller.abort();
  }, [open, client, activeHost.id, refreshTick]);

  const logs = useMemo<HostLogEntryV2[]>(() => {
    const entries = Array.isArray(diagnostics?.logs) ? diagnostics.logs : [];
    const normalizedQuery = queryFilter.trim().toLowerCase();
    return entries.filter((entry) => {
      if (sourceFilter !== "all" && entry.source !== sourceFilter) {
        return false;
      }
      const entryLevel = entry.level ?? "info";
      if (levelFilter !== "all" && entryLevel !== levelFilter) {
        return false;
      }
      if (!normalizedQuery) {
        return true;
      }
      const haystack = [
        entry.action,
        entry.message,
        entry.source,
        entry.actor ?? "",
        entry.repository_label ?? "",
        entry.target ?? "",
      ]
        .join(" ")
        .toLowerCase();
      return haystack.includes(normalizedQuery);
    });
  }, [diagnostics, sourceFilter, levelFilter, queryFilter]);

  if (!open) {
    return null;
  }

  return (
    <div className="modal-backdrop" role="presentation">
      <div
        ref={dialogRef}
        tabIndex={-1}
        className="modal-card modal-card-settings"
        role="dialog"
        aria-modal="true"
        aria-label="Host Config and Logs"
      >
        <div className="settings-modal-header">
          <div>
            <h2 className="modal-title">Host Config &amp; Logs</h2>
            <p className="pane-muted">
              Active target: <strong>{activeHost.label}</strong> (<code>{activeHost.baseUrl}</code>)
              {activeHostHasToken ? " · Memory token active" : ""}
            </p>
          </div>
          <div className="cockpit-action-row">
            <button
              type="button"
              className="btn-secondary"
              disabled={loading}
              onClick={() => setRefreshTick((tick) => tick + 1)}
              aria-label="Refresh host diagnostics"
            >
              {loading ? "Refreshing..." : "Refresh"}
            </button>
            <button
              ref={closeButtonRef}
              type="button"
              className="btn-ghost"
              onClick={() => onCloseRef.current()}
              aria-label="Close host diagnostics"
            >
              Close
            </button>
          </div>
        </div>

        <div className="settings-body">
          {error && (
            <div className="modal-error" role="alert">
              {error}
            </div>
          )}

          {loading && !diagnostics ? (
            <p className="pane-muted">Loading host diagnostics and redacted logs...</p>
          ) : diagnostics ? (
            <>
              <section className="settings-section" aria-label="Host Configuration">
                <h3 className="inbox-section-title">Controller Configuration</h3>
                <div className="host-diag-grid">
                  <div className="host-diag-card">
                    <span className="host-diag-label">Host Identity</span>
                    <strong className="host-diag-value">{diagnostics.host_label}</strong>
                    <span className="harness-detail">
                      {diagnostics.machine.label} ({diagnostics.machine.kind})
                    </span>
                  </div>
                  <div className="host-diag-card">
                    <span className="host-diag-label">Anvil &amp; Schema</span>
                    <strong className="host-diag-value">v{diagnostics.anvil_version}</strong>
                    <span className="harness-detail">
                      Schema v{diagnostics.schema_version} &middot; Observed{" "}
                      {diagnostics.observed_at}
                    </span>
                  </div>
                  <div className="host-diag-card">
                    <span className="host-diag-label">Enrolled Repositories</span>
                    <strong className="host-diag-value">
                      {diagnostics.enrolled_repositories} enrolled
                    </strong>
                    <span className="harness-detail">
                      {diagnostics.write_policy.writable_repositories} writable &middot;{" "}
                      {diagnostics.write_policy.read_only_repositories} read-only
                    </span>
                  </div>
                  <div className="host-diag-card">
                    <span className="host-diag-label">Write Policy &amp; Origins</span>
                    <strong className="host-diag-value">
                      {diagnostics.write_policy.mode === "read_write"
                        ? "Read / Write"
                        : "Read-Only"}
                    </strong>
                    <span className="harness-detail">
                      Actor: {diagnostics.write_policy.actor ?? "none"} &middot; HTTPS origins:{" "}
                      {diagnostics.write_policy.allowed_origins_count}
                    </span>
                  </div>
                </div>
              </section>

              <section className="settings-section" aria-label="Host Activity Logs">
                <div className="host-diag-logs-header">
                  <h3 className="inbox-section-title">
                    Redacted Activity Logs ({logs.length}
                    {Array.isArray(diagnostics.logs) && logs.length !== diagnostics.logs.length
                      ? ` / ${diagnostics.logs.length}`
                      : ""}
                    )
                  </h3>
                  {diagnostics.logs_truncated && (
                    <span className="rev-pill">Newest entries (truncated)</span>
                  )}
                </div>

                <div className="host-diag-filters">
                  <label className="host-diag-filter-field">
                    <span className="sr-only">Filter logs by source</span>
                    <select
                      aria-label="Filter logs by source"
                      className="modal-input"
                      value={sourceFilter}
                      onChange={(e) => setSourceFilter(e.target.value as LogSourceFilter)}
                    >
                      <option value="all">All sources</option>
                      <option value="controller">controller</option>
                      <option value="frontier">frontier</option>
                      <option value="score_job">score_job</option>
                    </select>
                  </label>
                  <label className="host-diag-filter-field">
                    <span className="sr-only">Filter logs by level</span>
                    <select
                      aria-label="Filter logs by level"
                      className="modal-input"
                      value={levelFilter}
                      onChange={(e) => setLevelFilter(e.target.value as LogLevelFilter)}
                    >
                      <option value="all">All levels</option>
                      <option value="info">info</option>
                      <option value="warn">warn</option>
                      <option value="error">error</option>
                    </select>
                  </label>
                  <label className="host-diag-filter-search">
                    <span className="sr-only">Search redacted logs</span>
                    <input
                      type="search"
                      aria-label="Search redacted logs"
                      className="modal-input"
                      placeholder="Filter action, repository, or message..."
                      value={queryFilter}
                      onChange={(e) => setQueryFilter(e.target.value)}
                    />
                  </label>
                </div>

                {logs.length === 0 ? (
                  <p className="pane-muted">No host activity logs match the current filter.</p>
                ) : (
                  <div className="host-log-list" role="list">
                    {logs.map((entry, idx) => {
                      const level = entry.level ?? "info";
                      return (
                        <div
                          key={`${entry.timestamp}-${entry.source}-${entry.action}-${idx}`}
                          className="host-log-row"
                          role="listitem"
                        >
                          <div className="host-log-meta">
                            <span className={`host-log-level host-log-level-${level}`}>
                              {level}
                            </span>
                            <span className="rev-pill">{entry.source}</span>
                            <code className="host-log-action">{entry.action}</code>
                            {entry.repository_label && (
                              <span className="host-log-tag">{entry.repository_label}</span>
                            )}
                            {entry.actor && <span className="host-log-tag">by {entry.actor}</span>}
                            <span className="host-log-time">{entry.timestamp}</span>
                          </div>
                          <div className="host-log-message">{entry.message}</div>
                        </div>
                      );
                    })}
                  </div>
                )}

                <p className="pane-muted">
                  Activity logs are server-bounded and scrubbed of local filesystem paths and
                  credentials before leaving the controller.
                </p>
              </section>
            </>
          ) : null}
        </div>
      </div>
    </div>
  );
}

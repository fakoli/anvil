import type { FrontierConnectionStatus } from "../api/useFrontierEvents";
import type { RepositorySummaryV2 } from "../api/schema.generated";
import type { HostProfile } from "../state/hosts";
import type { ThemeId } from "../theme/useTheme";

export type WorkbenchLens = "workbench" | "inbox" | "claims" | "bundles" | "events";

export interface NavigationRailProps {
  hosts?: HostProfile[];
  activeHostId?: string;
  activeHostHasToken?: boolean;
  repositories: RepositorySummaryV2[];
  selectedRepoId: string | null;
  activeLens: WorkbenchLens;
  inboxPendingCount: number;
  frontierStatus: FrontierConnectionStatus;
  theme: ThemeId;
  canWrite?: boolean;
  onSelectHost?: (hostId: string) => void;
  onOpenHostManager?: () => void;
  onOpenHostDiagnostics?: () => void;
  onOpenWorkspaceModal?: () => void;
  onCloseRepository?: (repository: RepositorySummaryV2) => void;
  onSelectInbox: () => void;
  onSelectRepository: (repositoryId: string) => void;
  onSelectLens: (lens: WorkbenchLens) => void;
  onToggleTheme: () => void;
  onOpenSettings?: () => void;
}

const LENS_ITEMS: Array<{ id: WorkbenchLens; label: string }> = [
  { id: "workbench", label: "Workspace" },
  { id: "claims", label: "Claims & Conflicts" },
  { id: "bundles", label: "Bundles" },
  { id: "events", label: "Event Frontier" },
];

export function NavigationRail({
  hosts,
  activeHostId,
  activeHostHasToken,
  repositories,
  selectedRepoId,
  activeLens,
  inboxPendingCount,
  frontierStatus,
  theme,
  canWrite = false,
  onSelectHost,
  onOpenHostManager,
  onOpenHostDiagnostics,
  onOpenWorkspaceModal,
  onCloseRepository,
  onSelectInbox,
  onSelectRepository,
  onSelectLens,
  onToggleTheme,
  onOpenSettings,
}: NavigationRailProps) {
  const currentHost =
    hosts && hosts.length > 0
      ? (hosts.find((host) => host.id === activeHostId) ?? hosts[0])
      : undefined;

  return (
    <aside className="nav-rail" aria-label="Primary navigation">
      <div>
        <div className="rail-header">
          <div className="rail-brand">
            <span className="rail-mark" aria-hidden="true">
              A
            </span>
            <span>Anvil</span>
          </div>
        </div>

        {hosts && hosts.length > 0 && currentHost && (
          <div className="rail-section">
            <div className="rail-section-label">Host</div>
            <div className="rail-repo-picker">
              <label htmlFor="host-selector" className="sr-only">
                Select host controller
              </label>
              <select
                id="host-selector"
                aria-label="Select host controller"
                className="rail-repo-select"
                value={currentHost.id}
                onChange={(e) => {
                  if (e.target.value && onSelectHost) {
                    onSelectHost(e.target.value);
                  }
                }}
              >
                {hosts.map((host) => (
                  <option key={host.id} value={host.id}>
                    {host.label}
                  </option>
                ))}
              </select>
              <div className="rail-repo-meta">
                <span className="rail-repo-sub" title={currentHost.baseUrl}>
                  {currentHost.baseUrl}
                </span>
                <span className="rail-meta-actions">
                  {activeHostHasToken && (
                    <span className="rail-badge" title="Memory-only bearer token active">
                      auth
                    </span>
                  )}
                  {onOpenHostManager && (
                    <button
                      type="button"
                      className="rail-inline-btn"
                      onClick={onOpenHostManager}
                      aria-label="Manage host profiles"
                    >
                      Manage
                    </button>
                  )}
                  {onOpenHostDiagnostics && (
                    <button
                      type="button"
                      className="rail-inline-btn"
                      onClick={onOpenHostDiagnostics}
                      aria-label="Inspect host config and logs"
                    >
                      Logs
                    </button>
                  )}
                </span>
              </div>
            </div>
          </div>
        )}

        <div className="rail-section">
          <div className="rail-section-label">Inbox</div>
          <button
            type="button"
            className={`rail-item ${activeLens === "inbox" ? "is-active" : ""}`}
            aria-current={activeLens === "inbox" ? "page" : undefined}
            onClick={onSelectInbox}
          >
            <span>Review Inbox</span>
            <span
              className={`rail-badge ${inboxPendingCount > 0 ? "is-alert" : ""}`}
              aria-label={`${inboxPendingCount} pending items`}
            >
              {inboxPendingCount}
            </span>
          </button>
        </div>

        <div className="rail-section">
          <div className="rail-section-header">
            <div className="rail-section-label">Repository</div>
            {canWrite && onOpenWorkspaceModal && (
              <button
                type="button"
                className="rail-inline-btn"
                onClick={onOpenWorkspaceModal}
                aria-label="Open repository directory"
              >
                Open...
              </button>
            )}
          </div>
          {repositories.length === 0 ? (
            <div className="rail-empty-repo">
              <p className="pane-muted">No repositories enrolled.</p>
              {canWrite && onOpenWorkspaceModal && (
                <button
                  type="button"
                  className="btn-secondary"
                  onClick={onOpenWorkspaceModal}
                >
                  Open Repository...
                </button>
              )}
            </div>
          ) : (
            (() => {
              const currentRepo =
                repositories.find((repo) => repo.id === selectedRepoId) ?? repositories[0];
              return (
                <div className="rail-repo-picker">
                  <label htmlFor="repo-selector" className="sr-only">
                    Select repository
                  </label>
                  <select
                    id="repo-selector"
                    aria-label="Select repository"
                    className="rail-repo-select"
                    value={currentRepo?.id ?? ""}
                    onChange={(e) => {
                      if (e.target.value) {
                        onSelectRepository(e.target.value);
                      }
                    }}
                  >
                    {repositories.map((repo) => (
                      <option key={repo.id} value={repo.id}>
                        {repo.label}
                      </option>
                    ))}
                  </select>
                  {currentRepo && (
                    <div className="rail-repo-meta">
                      <span className="rail-repo-sub" title={currentRepo.project_id}>
                        {currentRepo.project_id}
                      </span>
                      <span className="rail-meta-actions">
                        {!currentRepo.writable && (
                          <span className="rail-badge" title="Read-only repository">
                            ro
                          </span>
                        )}
                        {canWrite && currentRepo.removable && onCloseRepository && (
                          <button
                            type="button"
                            className="rail-inline-btn"
                            onClick={() => onCloseRepository(currentRepo)}
                            aria-label={`Close ${currentRepo.label}`}
                            title="Remove from web workspaces (keeps files on disk)"
                          >
                            Close
                          </button>
                        )}
                      </span>
                    </div>
                  )}
                </div>
              );
            })()
          )}
        </div>

        <div className="rail-section">
          <div className="rail-section-label">Lenses</div>
          {LENS_ITEMS.map((lens) => {
            const isActive = activeLens === lens.id;
            return (
              <button
                key={lens.id}
                type="button"
                className={`rail-item ${isActive ? "is-active" : ""}`}
                aria-current={isActive ? "page" : undefined}
                onClick={() => onSelectLens(lens.id)}
              >
                <span>{lens.label}</span>
              </button>
            );
          })}
        </div>
      </div>

      <div className="rail-footer">
        <div className="frontier-pill" role="status" aria-live="polite">
          <span className="frontier-dot" data-status={frontierStatus} aria-hidden="true" />
          <span>Frontier: {frontierStatus}</span>
        </div>

        {onOpenSettings && (
          <button
            type="button"
            className="theme-toggle"
            onClick={onOpenSettings}
            aria-label="Open global settings"
          >
            <span>Settings</span>
            <span>Harnesses</span>
          </button>
        )}

        <button
          type="button"
          className="theme-toggle"
          onClick={onToggleTheme}
          aria-label={`Switch theme (current: ${theme === "forge_dark" ? "Forge Dark" : "Drafting Table"})`}
        >
          <span>Theme</span>
          <span>{theme === "forge_dark" ? "Forge Dark" : "Drafting Table"}</span>
        </button>
      </div>
    </aside>
  );
}

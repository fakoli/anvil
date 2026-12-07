import type { FrontierConnectionStatus } from "../api/useFrontierEvents";
import type { RepositorySummaryV2 } from "../api/schema.generated";
import type { ThemeId } from "../theme/useTheme";

export type WorkbenchLens = "workbench" | "inbox" | "bundles" | "events";

export interface NavigationRailProps {
  repositories: RepositorySummaryV2[];
  selectedRepoId: string | null;
  activeLens: WorkbenchLens;
  inboxPendingCount: number;
  frontierStatus: FrontierConnectionStatus;
  theme: ThemeId;
  onSelectInbox: () => void;
  onSelectRepository: (repositoryId: string) => void;
  onSelectLens: (lens: WorkbenchLens) => void;
  onToggleTheme: () => void;
  onOpenSettings?: () => void;
}

const LENS_ITEMS: Array<{ id: WorkbenchLens; label: string }> = [
  { id: "workbench", label: "Workspace" },
  { id: "bundles", label: "Bundles" },
  { id: "events", label: "Event Frontier" },
];

export function NavigationRail({
  repositories,
  selectedRepoId,
  activeLens,
  inboxPendingCount,
  frontierStatus,
  theme,
  onSelectInbox,
  onSelectRepository,
  onSelectLens,
  onToggleTheme,
  onOpenSettings,
}: NavigationRailProps) {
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
          <div className="rail-section-label">Repository</div>
          {repositories.length === 0 ? (
            <p className="pane-muted">No repositories enrolled.</p>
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
                      {!currentRepo.writable && (
                        <span className="rail-badge" title="Read-only repository">
                          ro
                        </span>
                      )}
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

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import type { FormEvent } from "react";
import { ApiV2ClientError } from "../api/client";
import type { AnvilApiClient } from "../api/client";
import type {
  FilesystemBrowseResponseV2,
  RepositoryOpenResponseV2,
} from "../api/schema.generated";

export interface OpenRepositoryModalProps {
  open: boolean;
  client: AnvilApiClient;
  activeHostLabel?: string;
  onClose: () => void;
  onOpened: (response: RepositoryOpenResponseV2) => void;
}

export function OpenRepositoryModal({
  open,
  client,
  activeHostLabel,
  onClose,
  onOpened,
}: OpenRepositoryModalProps) {
  const [pathInput, setPathInput] = useState("");
  const [labelInput, setLabelInput] = useState("");
  const [filterInput, setFilterInput] = useState("");
  const [browseData, setBrowseData] = useState<FilesystemBrowseResponseV2 | null>(null);
  const [browsing, setBrowsing] = useState(false);
  const [opening, setOpening] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const dialogRef = useRef<HTMLDivElement | null>(null);
  const pathInputRef = useRef<HTMLInputElement | null>(null);
  const browseSeqRef = useRef(0);

  const loadDirectory = useCallback(
    async (targetPath?: string | null, signal?: AbortSignal) => {
      const seq = ++browseSeqRef.current;
      setBrowsing(true);
      setError(null);
      try {
        const result = await client.browseFilesystem(targetPath, { signal });
        if (signal?.aborted || seq !== browseSeqRef.current) {
          return;
        }
        setBrowseData(result);
        setPathInput(result.current_path);
        setFilterInput("");
      } catch (err) {
        if (
          signal?.aborted ||
          seq !== browseSeqRef.current ||
          (err as { name?: string })?.name === "AbortError"
        ) {
          return;
        }
        if (err instanceof ApiV2ClientError) {
          setError(`${err.message} (${err.code})`);
        } else if (err instanceof Error && err.message) {
          setError(err.message);
        } else {
          setError("Failed to browse directories on this host.");
        }
      } finally {
        if (!signal?.aborted && seq === browseSeqRef.current) {
          setBrowsing(false);
        }
      }
    },
    [client],
  );

  useEffect(() => {
    if (!open) {
      return;
    }
    setLabelInput("");
    setFilterInput("");
    setError(null);
    const controller = new AbortController();
    void loadDirectory(undefined, controller.signal);
    const previousFocus =
      document.activeElement instanceof HTMLElement ? document.activeElement : null;
    queueMicrotask(() => pathInputRef.current?.focus());
    return () => {
      controller.abort();
      if (previousFocus && previousFocus.isConnected) {
        previousFocus.focus();
      }
    };
  }, [open, loadDirectory]);

  useEffect(() => {
    if (!open) {
      return;
    }
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape" && !opening) {
        event.preventDefault();
        onClose();
        return;
      }
      if (event.key === "Tab" && dialogRef.current) {
        const focusable = Array.from(
          dialogRef.current.querySelectorAll<HTMLElement>(
            'button:not(:disabled), input:not(:disabled), [tabindex]:not([tabindex="-1"])',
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
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [open, opening, onClose]);

  const filteredEntries = useMemo(() => {
    const entries = browseData?.entries ?? [];
    const needle = filterInput.trim().toLowerCase();
    if (!needle) {
      return entries;
    }
    return entries.filter((entry) => {
      const name = entry.name.toLowerCase();
      const projName = (entry.project_name ?? "").toLowerCase();
      const projId = (entry.project_id ?? "").toLowerCase();
      return name.includes(needle) || projName.includes(needle) || projId.includes(needle);
    });
  }, [browseData?.entries, filterInput]);

  if (!open) {
    return null;
  }

  const handleOpenPath = async (targetPath: string) => {
    const trimmedRoot = targetPath.trim();
    if (!trimmedRoot) {
      setError("Enter a workspace directory path to open.");
      return;
    }
    setOpening(true);
    setError(null);
    try {
      const trimmedLabel = labelInput.trim();
      const response = await client.openRepository({
        root: trimmedRoot,
        label: trimmedLabel.length > 0 ? trimmedLabel : undefined,
      });
      onOpened(response);
    } catch (err) {
      if (err instanceof ApiV2ClientError) {
        setError(`${err.message} (${err.code})`);
      } else if (err instanceof Error && err.message) {
        setError(err.message);
      } else {
        setError("Failed to open workspace directory.");
      }
    } finally {
      setOpening(false);
    }
  };

  const handleSubmit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    void handleOpenPath(pathInput);
  };

  return (
    <div className="modal-backdrop" role="presentation">
      <div
        ref={dialogRef}
        tabIndex={-1}
        className="modal-card modal-card-settings"
        role="dialog"
        aria-modal="true"
        aria-label="Open Workspace Directory"
      >
        <div className="settings-modal-header">
          <div>
            <h2 className="modal-title">Open Anvil Workspace</h2>
            <p className="pane-muted">
              Browse directories on {activeHostLabel ?? "the active host"} or type an absolute
              path to enroll an initialized Anvil repository into web workspaces.
            </p>
          </div>
          <button
            type="button"
            className="btn-ghost"
            onClick={onClose}
            disabled={opening}
            aria-label="Close workspace browser"
          >
            Close
          </button>
        </div>

        <div className="settings-body">
          {error && (
            <div className="modal-error" role="alert">
              {error}
            </div>
          )}

          <form className="editor-form-stack" onSubmit={handleSubmit}>
            <div className="modal-field">
              <label className="modal-label" htmlFor="open-repo-path-input">
                Workspace Path
              </label>
              <div className="browse-path-row">
                <input
                  ref={pathInputRef}
                  id="open-repo-path-input"
                  aria-label="Workspace path"
                  type="text"
                  className="modal-input browse-path-input"
                  placeholder="/path/to/workspace"
                  value={pathInput}
                  disabled={opening}
                  onChange={(e) => {
                    setPathInput(e.target.value);
                    setError(null);
                  }}
                />
                <button
                  type="button"
                  className="btn-secondary"
                  disabled={browsing || opening}
                  onClick={() => void loadDirectory(pathInput.trim() || undefined)}
                >
                  Browse
                </button>
                <button
                  type="submit"
                  className="btn-primary"
                  disabled={opening || pathInput.trim().length === 0}
                >
                  {opening ? "Opening..." : "Open Path"}
                </button>
              </div>
            </div>

            <div className="modal-field">
              <label className="modal-label" htmlFor="open-repo-label-input">
                Display Label (optional)
              </label>
              <input
                id="open-repo-label-input"
                aria-label="Optional display label"
                type="text"
                className="modal-input"
                placeholder="Defaults to Anvil project name"
                value={labelInput}
                disabled={opening}
                onChange={(e) => setLabelInput(e.target.value)}
              />
            </div>
          </form>

          {browseData?.roots && browseData.roots.length > 0 && (
            <div className="browse-roots" aria-label="Quick directory roots">
              {browseData.roots.map((root) => (
                <button
                  key={root.path}
                  type="button"
                  className="rail-inline-btn"
                  title={root.path}
                  disabled={browsing || opening}
                  onClick={() => void loadDirectory(root.path)}
                >
                  {root.label}
                </button>
              ))}
            </div>
          )}

          {browseData?.current_has_anvil_state && (
            <div className="browse-current-banner">
              <div className="browse-entry-meta">
                <span className="mode-badge is-writable">Anvil</span>
                <span className="browse-current-name">
                  {browseData.current_project_name ?? browseData.current_project_id ?? "Initialized"}
                </span>
                {browseData.current_already_open && (
                  <span className="rail-badge">Already open</span>
                )}
              </div>
              <button
                type="button"
                className="btn-primary"
                disabled={opening}
                onClick={() => void handleOpenPath(browseData.current_path)}
              >
                {browseData.current_already_open ? "Select Current" : "Open Current Folder"}
              </button>
            </div>
          )}

          <div className="browse-toolbar">
            <button
              type="button"
              className="btn-secondary"
              disabled={!browseData?.parent_path || browsing || opening}
              onClick={() => {
                if (browseData?.parent_path) {
                  void loadDirectory(browseData.parent_path);
                }
              }}
            >
              ↑ Up
            </button>
            <input
              type="text"
              className="modal-input browse-filter-input"
              aria-label="Filter directories"
              placeholder="Filter subdirectories..."
              value={filterInput}
              disabled={browsing || opening}
              onChange={(e) => setFilterInput(e.target.value)}
            />
          </div>

          {browseData?.entries_truncated && (
            <p className="pane-muted">
              Showing first {browseData.entries?.length ?? 0} subdirectories; filter or type the
              path directly above.
            </p>
          )}

          <div className="browse-list" role="region" aria-label="Subdirectories">
            {browsing && !browseData ? (
              <p className="pane-muted">Loading directories...</p>
            ) : filteredEntries.length === 0 ? (
              <p className="pane-muted">
                {browsing ? "Refreshing directory..." : "No matching subdirectories found."}
              </p>
            ) : (
              filteredEntries.map((entry) => (
                <div key={entry.path} className="browse-entry">
                  <button
                    type="button"
                    className="browse-entry-nav"
                    disabled={browsing || opening}
                    title={entry.path}
                    onClick={() => void loadDirectory(entry.path)}
                  >
                    <span className="browse-entry-name">{entry.name}/</span>
                    <span className="browse-entry-badges">
                      {entry.has_anvil_state && (
                        <span className="mode-badge is-writable">
                          Anvil{entry.project_name ? ` · ${entry.project_name}` : ""}
                        </span>
                      )}
                      {!entry.has_anvil_state && entry.is_git_repo && (
                        <span className="mode-badge">Git</span>
                      )}
                      {entry.already_open && <span className="rail-badge">Already open</span>}
                    </span>
                  </button>
                  {entry.has_anvil_state && (
                    <button
                      type="button"
                      className={entry.already_open ? "btn-secondary" : "btn-primary"}
                      disabled={opening}
                      onClick={() => void handleOpenPath(entry.path)}
                    >
                      {entry.already_open ? "Select" : "Open"}
                    </button>
                  )}
                </div>
              ))
            )}
          </div>
        </div>
      </div>
    </div>
  );
}

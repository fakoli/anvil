import { useEffect, useRef, useState } from "react";
import type { FormEvent } from "react";
import { validateBearerToken, validateHostLabel, validateHostUrl } from "../state/hosts";
import type { HostProfile, HostTokenMap } from "../state/hosts";

export interface HostSaveInput {
  id?: string;
  label: string;
  baseUrl: string;
  bearerToken: string | null;
  keepExistingToken?: boolean;
  activate?: boolean;
}

export interface HostManagerModalProps {
  open: boolean;
  hosts: HostProfile[];
  activeHostId: string;
  tokens: HostTokenMap;
  onClose: () => void;
  onSelectHost: (hostId: string) => void;
  onSaveHost: (input: HostSaveInput) => { ok: true } | { ok: false; error: string };
  onRemoveHost: (hostId: string) => { ok: true } | { ok: false; error: string };
}

export function HostManagerModal({
  open,
  hosts,
  activeHostId,
  tokens,
  onClose,
  onSelectHost,
  onSaveHost,
  onRemoveHost,
}: HostManagerModalProps) {
  const [editingId, setEditingId] = useState<string | null>(null);
  const [label, setLabel] = useState("");
  const [baseUrl, setBaseUrl] = useState("");
  const [tokenInput, setTokenInput] = useState("");
  const [clearExistingToken, setClearExistingToken] = useState(false);
  const [formError, setFormError] = useState<string | null>(null);

  const dialogRef = useRef<HTMLDivElement | null>(null);
  const closeButtonRef = useRef<HTMLButtonElement | null>(null);

  const resetForm = () => {
    setEditingId(null);
    setLabel("");
    setBaseUrl("");
    setTokenInput("");
    setClearExistingToken(false);
    setFormError(null);
  };

  useEffect(() => {
    if (!open) {
      return;
    }
    resetForm();
    const previousFocus =
      document.activeElement instanceof HTMLElement ? document.activeElement : null;
    queueMicrotask(() => closeButtonRef.current?.focus());
    return () => {
      if (previousFocus && previousFocus.isConnected) {
        previousFocus.focus();
      }
    };
  }, [open]);

  useEffect(() => {
    if (!open) {
      return;
    }
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        event.preventDefault();
        onClose();
        return;
      }
      if (event.key === "Tab" && dialogRef.current) {
        const focusable = Array.from(
          dialogRef.current.querySelectorAll<HTMLElement>(
            'button:not(:disabled), input:not(:disabled), select:not(:disabled), [tabindex]:not([tabindex="-1"])',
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
  }, [open, onClose]);

  if (!open) {
    return null;
  }

  const editingHostHasToken = editingId ? Boolean(tokens[editingId]) : false;

  const handleStartEdit = (host: HostProfile) => {
    setEditingId(host.id);
    setLabel(host.label);
    setBaseUrl(host.baseUrl);
    setTokenInput("");
    setClearExistingToken(false);
    setFormError(null);
  };

  const handleSubmit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const labelCheck = validateHostLabel(label);
    if (!labelCheck.ok) {
      setFormError(labelCheck.error);
      return;
    }
    const urlCheck = validateHostUrl(baseUrl);
    if (!urlCheck.ok) {
      setFormError(urlCheck.error);
      return;
    }
    const tokenCheck = validateBearerToken(tokenInput);
    if (!tokenCheck.ok) {
      setFormError(tokenCheck.error);
      return;
    }

    const keepExistingToken =
      Boolean(editingId) &&
      editingHostHasToken &&
      !clearExistingToken &&
      tokenCheck.value === null;

    const result = onSaveHost({
      id: editingId ?? undefined,
      label: labelCheck.value,
      baseUrl: urlCheck.value,
      bearerToken: tokenCheck.value,
      keepExistingToken,
      activate: editingId === null,
    });
    if (!result.ok) {
      setFormError(result.error);
      return;
    }
    const wasAdding = editingId === null;
    resetForm();
    if (wasAdding) {
      onClose();
    }
  };

  return (
    <div className="modal-backdrop" role="presentation">
      <div
        ref={dialogRef}
        tabIndex={-1}
        className="modal-card modal-card-settings"
        role="dialog"
        aria-modal="true"
        aria-label="Manage Workbench Host Profiles"
      >
        <div className="settings-modal-header">
          <div>
            <h2 className="modal-title">Workbench Host Controllers</h2>
            <p className="pane-muted">
              Switch between saved Anvil controllers one host at a time. Fleet hosts configured
              on the controller appear automatically in the Host selector. Custom entries accept{" "}
              <code>http://127.0.0.1</code> loopback and explicit <code>https://</code> origins.
            </p>
          </div>
          <button
            ref={closeButtonRef}
            type="button"
            className="btn-ghost"
            onClick={onClose}
            aria-label="Close host manager"
          >
            Close
          </button>
        </div>

        <div className="settings-body">
          <section className="settings-section" aria-label="Saved host profiles">
            <h3 className="inbox-section-title">Saved Profiles ({hosts.length})</h3>
            <div className="host-list">
              {hosts.map((host) => {
                const isActive = host.id === activeHostId;
                const isGateway = host.source === "gateway";
                const hasToken = Boolean(tokens[host.id]);
                return (
                  <div
                    key={host.id}
                    className={`host-card ${isActive ? "is-active" : ""}`}
                    data-host-id={host.id}
                  >
                    <div className="host-card-info">
                      <div className="host-card-title-row">
                        <strong>{host.label}</strong>
                        {isActive && <span className="mode-badge is-writable">Active</span>}
                        {isGateway && <span className="rev-pill">Gateway</span>}
                        {hasToken && <span className="rev-pill">Memory token</span>}
                      </div>
                      <span className="rail-repo-sub">{host.baseUrl}</span>
                    </div>
                    <div className="host-card-actions">
                      <button
                        type="button"
                        className="btn-secondary"
                        disabled={isActive}
                        onClick={() => {
                          onSelectHost(host.id);
                          onClose();
                        }}
                      >
                        {isActive ? "Connected" : "Connect"}
                      </button>
                      {!isGateway && (
                        <>
                          <button
                            type="button"
                            className="btn-ghost"
                            onClick={() => handleStartEdit(host)}
                          >
                            Edit
                          </button>
                          <button
                            type="button"
                            className="btn-ghost"
                            disabled={hosts.length <= 1}
                            title={
                              hosts.length <= 1
                                ? "At least one host profile must remain."
                                : `Remove ${host.label}`
                            }
                            onClick={() => {
                              const removed = onRemoveHost(host.id);
                              if (!removed.ok) {
                                setFormError(removed.error);
                                return;
                              }
                              if (editingId === host.id) {
                                resetForm();
                              }
                            }}
                          >
                            Remove
                          </button>
                        </>
                      )}
                    </div>
                  </div>
                );
              })}
            </div>
          </section>

          <hr className="settings-divider" />

          <section className="settings-section" aria-label="Host profile editor">
            <h3 className="inbox-section-title">
              {editingId ? "Edit Host Profile" : "Add Host Profile"}
            </h3>

            {formError && (
              <div className="modal-error" role="alert">
                {formError}
              </div>
            )}

            <form className="editor-form-stack" onSubmit={handleSubmit}>
              <div className="settings-fields-grid">
                <div className="modal-field">
                  <label className="modal-label" htmlFor="host-label-input">
                    Host Label
                  </label>
                  <input
                    id="host-label-input"
                    type="text"
                    className="modal-input"
                    placeholder="Primary Node (example)"
                    value={label}
                    onChange={(e) => {
                      setLabel(e.target.value);
                      setFormError(null);
                    }}
                  />
                </div>

                <div className="modal-field">
                  <label className="modal-label" htmlFor="host-url-input">
                    Controller URL
                  </label>
                  <input
                    id="host-url-input"
                    type="url"
                    className="modal-input"
                    placeholder="https://primary.example.test"
                    value={baseUrl}
                    onChange={(e) => {
                      setBaseUrl(e.target.value);
                      setFormError(null);
                    }}
                  />
                </div>
              </div>

              <div className="modal-field">
                <label className="modal-label" htmlFor="host-token-input">
                  Bearer Token (optional, memory-only)
                </label>
                <input
                  id="host-token-input"
                  type="password"
                  autoComplete="off"
                  className="modal-input"
                  placeholder={
                    editingHostHasToken && !clearExistingToken
                      ? "Leave blank to keep current in-memory token"
                      : "Optional bearer token"
                  }
                  value={tokenInput}
                  onChange={(e) => {
                    setTokenInput(e.target.value);
                    setClearExistingToken(false);
                    setFormError(null);
                  }}
                />
                <p className="harness-detail">
                  Kept in tab memory only — never written to <code>localStorage</code> or URLs.
                </p>
                {editingId && editingHostHasToken && !clearExistingToken && !tokenInput && (
                  <div>
                    <button
                      type="button"
                      className="btn-ghost"
                      onClick={() => setClearExistingToken(true)}
                    >
                      Clear memory token
                    </button>
                  </div>
                )}
                {clearExistingToken && (
                  <p className="harness-detail">
                    Existing in-memory token will be cleared when you save.
                  </p>
                )}
              </div>

              <div className="modal-actions">
                {editingId && (
                  <button type="button" className="btn-ghost" onClick={resetForm}>
                    Cancel Edit
                  </button>
                )}
                <button type="submit" className="btn-primary">
                  {editingId ? "Save Changes" : "Add & Connect"}
                </button>
              </div>
            </form>
          </section>
        </div>
      </div>
    </div>
  );
}

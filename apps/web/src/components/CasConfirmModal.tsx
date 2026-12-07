import { useEffect, useRef } from "react";

export interface CasConflictState {
  targetKind: "task" | "prd";
  targetLabel: string;
  code: string;
  message: string;
  attemptedRevision: number;
  latestRevision?: number;
  reloaded?: boolean;
  serverEditable?: boolean;
  localPreview: string;
  serverPreview?: string;
}

export interface CasConfirmModalProps {
  conflict: CasConflictState | null;
  busy?: boolean;
  onReloadServer: () => void;
  onAdoptServer: () => void;
  onRetrySave: () => void;
  onClose: () => void;
}

export function CasConfirmModal({
  conflict,
  busy = false,
  onReloadServer,
  onAdoptServer,
  onRetrySave,
  onClose,
}: CasConfirmModalProps) {
  const dialogRef = useRef<HTMLDivElement | null>(null);
  const primaryRef = useRef<HTMLButtonElement | null>(null);
  const isOpen = conflict !== null;

  useEffect(() => {
    if (!isOpen) {
      return;
    }
    const previousFocus =
      document.activeElement instanceof HTMLElement ? document.activeElement : null;
    return () => {
      if (previousFocus && previousFocus.isConnected) {
        previousFocus.focus();
      }
    };
  }, [isOpen]);

  useEffect(() => {
    if (!conflict) {
      return;
    }
    primaryRef.current?.focus();
    const handleKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape" && !busy) {
        event.preventDefault();
        onClose();
        return;
      }
      if (event.key === "Tab" && dialogRef.current) {
        const focusable = Array.from(
          dialogRef.current.querySelectorAll<HTMLElement>(
            'button:not(:disabled), [tabindex]:not([tabindex="-1"])',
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
    window.addEventListener("keydown", handleKeyDown);
    return () => window.removeEventListener("keydown", handleKeyDown);
  }, [conflict, busy, onClose]);

  if (!conflict) {
    return null;
  }

  const hasReloadedLatest = conflict.reloaded === true;
  const canRetryOver = hasReloadedLatest && conflict.serverEditable !== false;

  return (
    <div className="modal-backdrop" role="presentation">
      <div
        ref={dialogRef}
        tabIndex={-1}
        className="modal-card modal-card-wide"
        role="dialog"
        aria-modal="true"
        aria-labelledby="cas-conflict-title"
      >
        <div className="modal-header">
          <h3 id="cas-conflict-title" className="modal-title">
            Version Conflict ({conflict.targetLabel})
          </h3>
          <button
            type="button"
            className="btn-ghost"
            disabled={busy}
            onClick={onClose}
            aria-label="Close conflict dialog"
          >
            Esc
          </button>
        </div>

        <div className="modal-error" role="alert">
          {conflict.code}: {conflict.message}
        </div>

        <p className="pane-muted">
          Your local draft was preserved cleanly in browser storage (attempted base{" "}
          <code>v{conflict.attemptedRevision}</code>
          {typeof conflict.latestRevision === "number" && (
            <>
              ; canonical server version is now <code>v{conflict.latestRevision}</code>
            </>
          )}
          ).
        </p>

        <div className="cas-compare-grid">
          <div className="cas-compare-col">
            <div className="cas-compare-label">Your Local Draft</div>
            <pre className="prd-preview-excerpt">{conflict.localPreview.slice(0, 600)}</pre>
          </div>
          {conflict.serverPreview !== undefined && (
            <div className="cas-compare-col">
              <div className="cas-compare-label">
                Latest Server Version
                {typeof conflict.latestRevision === "number"
                  ? ` (v${conflict.latestRevision})`
                  : ""}
              </div>
              <pre className="prd-preview-excerpt">{conflict.serverPreview.slice(0, 600)}</pre>
            </div>
          )}
        </div>

        <div className="modal-actions cas-actions">
          <button type="button" className="btn-secondary" disabled={busy} onClick={onClose}>
            Keep Editing Locally
          </button>
          {!hasReloadedLatest ? (
            <button
              ref={primaryRef}
              type="button"
              className="btn-primary"
              disabled={busy}
              onClick={onReloadServer}
            >
              {busy ? "Refreshing..." : "Reload Latest Server Version"}
            </button>
          ) : (
            <>
              <button
                ref={!canRetryOver ? primaryRef : undefined}
                type="button"
                className={canRetryOver ? "btn-secondary" : "btn-primary"}
                disabled={busy}
                onClick={onAdoptServer}
              >
                Discard Draft &amp; Use Server
              </button>
              {canRetryOver && typeof conflict.latestRevision === "number" && (
                <button
                  ref={primaryRef}
                  type="button"
                  className="btn-primary"
                  disabled={busy}
                  onClick={onRetrySave}
                >
                  {busy ? "Saving..." : `Save Over as v${conflict.latestRevision + 1}`}
                </button>
              )}
            </>
          )}
        </div>
      </div>
    </div>
  );
}

import { useEffect, useRef, useState } from "react";
import type { FormEvent } from "react";
import type { ActionConfirmation, PreviewResolutionV2 } from "../api/schema.generated";

export interface ConfirmModalPreview {
  preview_id: string;
  title: string;
  details: string[];
  requires_reason?: boolean;
  resolutions?: PreviewResolutionV2[];
}

export interface ActionConfirmModalProps {
  preview: ConfirmModalPreview | null;
  busy?: boolean;
  confirmDisabled?: boolean;
  error?: string | null;
  onCancel: () => void;
  onConfirm: (payload: {
    preview_id: string;
    confirmed: true;
    reason?: string;
    resolution?: ActionConfirmation["resolution"];
    duplicate_of?: string;
  }) => void;
}

export function ActionConfirmModal({
  preview,
  busy = false,
  confirmDisabled = false,
  error = null,
  onCancel,
  onConfirm,
}: ActionConfirmModalProps) {
  const [reason, setReason] = useState("");
  const [resolution, setResolution] = useState<string>("");
  const [duplicateOf, setDuplicateOf] = useState("");
  const [validationError, setValidationError] = useState<string | null>(null);
  const reasonRef = useRef<HTMLTextAreaElement | null>(null);
  const resolutionRef = useRef<HTMLSelectElement | null>(null);
  const confirmButtonRef = useRef<HTMLButtonElement | null>(null);
  const dialogRef = useRef<HTMLDivElement | null>(null);
  const isOpen = preview !== null;

  useEffect(() => {
    setReason("");
    setResolution(preview?.resolutions?.[0]?.id ?? "");
    setDuplicateOf("");
    setValidationError(null);
  }, [preview]);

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
    if (!preview) {
      return;
    }
    if (preview.resolutions && preview.resolutions.length > 0 && resolutionRef.current) {
      resolutionRef.current.focus();
    } else if (preview.requires_reason && reasonRef.current) {
      reasonRef.current.focus();
    } else {
      confirmButtonRef.current?.focus();
    }
  }, [preview]);

  useEffect(() => {
    if (!preview) {
      return;
    }
    const handleKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape" && !busy) {
        event.preventDefault();
        onCancel();
        return;
      }
      if (event.key === "Tab" && dialogRef.current) {
        const focusable = Array.from(
          dialogRef.current.querySelectorAll<HTMLElement>(
            'button:not(:disabled), [href], input:not(:disabled), select:not(:disabled), textarea:not(:disabled), [tabindex]:not([tabindex="-1"])',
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
  }, [preview, busy, onCancel]);

  if (!preview) {
    return null;
  }

  const requiresReason = preview.requires_reason === true;
  const resolutions = preview.resolutions ?? [];
  const isDuplicateResolution = resolutions.length > 0 && resolution === "duplicate";
  const isFormDisabled = busy || confirmDisabled;

  const handleSubmit = (event: FormEvent) => {
    event.preventDefault();
    if (busy || confirmDisabled) {
      return;
    }
    const trimmedReason = reason.trim();
    if (requiresReason && !trimmedReason) {
      setValidationError("Please enter a concise reason before confirming.");
      return;
    }
    const trimmedDuplicate = duplicateOf.trim();
    if (isDuplicateResolution && !trimmedDuplicate) {
      setValidationError("Please enter the task ID that this task duplicates.");
      return;
    }
    setValidationError(null);
    onConfirm({
      preview_id: preview.preview_id,
      confirmed: true,
      ...(trimmedReason ? { reason: trimmedReason } : {}),
      ...(resolutions.length > 0 && resolution
        ? { resolution: resolution as ActionConfirmation["resolution"] }
        : {}),
      ...(isDuplicateResolution && trimmedDuplicate ? { duplicate_of: trimmedDuplicate } : {}),
    });
  };

  return (
    <div className="modal-backdrop" role="presentation">
      <div
        ref={dialogRef}
        tabIndex={-1}
        className="modal-card"
        role="dialog"
        aria-modal="true"
        aria-labelledby="action-confirm-title"
      >
        <form onSubmit={handleSubmit}>
          <div className="modal-header">
            <h3 id="action-confirm-title" className="modal-title">
              {preview.title}
            </h3>
            <button
              type="button"
              className="btn-ghost"
              disabled={busy}
              onClick={onCancel}
              aria-label="Close confirmation dialog"
            >
              Esc
            </button>
          </div>

          <ul className="modal-details">
            {preview.details.map((line, index) => (
              <li key={index}>{line}</li>
            ))}
          </ul>

          {resolutions.length > 0 && (
            <div className="modal-field">
              <label htmlFor="modal-resolution-select" className="modal-label">
                Resolution
              </label>
              <select
                ref={resolutionRef}
                id="modal-resolution-select"
                className="modal-input"
                value={resolution}
                disabled={isFormDisabled}
                onChange={(e) => {
                  setResolution(e.target.value);
                  if (e.target.value !== "duplicate") {
                    setDuplicateOf("");
                  }
                  if (validationError) {
                    setValidationError(null);
                  }
                }}
              >
                {resolutions.map((item) => (
                  <option key={item.id} value={item.id}>
                    {item.label}
                  </option>
                ))}
              </select>
            </div>
          )}

          {isDuplicateResolution && (
            <div className="modal-field">
              <label htmlFor="modal-duplicate-input" className="modal-label">
                Duplicate of task ID (required)
              </label>
              <input
                id="modal-duplicate-input"
                type="text"
                className="modal-input"
                value={duplicateOf}
                disabled={isFormDisabled}
                placeholder="e.g. T001"
                onChange={(e) => {
                  setDuplicateOf(e.target.value);
                  if (validationError) {
                    setValidationError(null);
                  }
                }}
              />
            </div>
          )}

          {requiresReason && (
            <div className="modal-field">
              <label htmlFor="modal-reason-input" className="modal-label">
                Reason (required)
              </label>
              <textarea
                ref={reasonRef}
                id="modal-reason-input"
                className="modal-input"
                rows={3}
                value={reason}
                disabled={isFormDisabled}
                placeholder="Explain why this change should be applied..."
                onChange={(e) => {
                  setReason(e.target.value);
                  if (validationError) {
                    setValidationError(null);
                  }
                }}
              />
            </div>
          )}

          {(validationError || error) && (
            <div className="modal-error" role="alert">
              {validationError ?? error}
            </div>
          )}

          <div className="modal-actions">
            <button type="button" className="btn-secondary" disabled={busy} onClick={onCancel}>
              Cancel
            </button>
            <button
              ref={confirmButtonRef}
              type="submit"
              className="btn-primary"
              disabled={isFormDisabled}
            >
              {busy ? "Applying..." : "Confirm"}
            </button>
          </div>
        </form>
      </div>
    </div>
  );
}

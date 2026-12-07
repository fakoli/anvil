import { useEffect, useState } from "react";
import type { FormEvent } from "react";
import type { ActionConfirmation, PreviewResponseV2 } from "../api/schema.generated";

export interface ActionConfirmModalProps {
  preview: PreviewResponseV2 | null;
  busy?: boolean;
  error?: string | null;
  onCancel: () => void;
  onConfirm: (payload: {
    preview_id: string;
    confirmed: true;
    reason?: string;
    resolution?: ActionConfirmation["resolution"];
  }) => void;
}

export function ActionConfirmModal({
  preview,
  busy = false,
  error = null,
  onCancel,
  onConfirm,
}: ActionConfirmModalProps) {
  const [reason, setReason] = useState("");
  const [resolution, setResolution] = useState<string>("");
  const [validationError, setValidationError] = useState<string | null>(null);

  useEffect(() => {
    setReason("");
    setResolution(preview?.resolutions?.[0]?.id ?? "");
    setValidationError(null);
  }, [preview]);

  useEffect(() => {
    if (!preview) {
      return;
    }
    const handleKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape" && !busy) {
        event.preventDefault();
        onCancel();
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

  const handleSubmit = (event: FormEvent) => {
    event.preventDefault();
    if (busy) {
      return;
    }
    const trimmedReason = reason.trim();
    if (requiresReason && !trimmedReason) {
      setValidationError("Please enter a concise reason before confirming.");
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
    });
  };

  return (
    <div className="modal-backdrop" role="presentation">
      <div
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
                id="modal-resolution-select"
                className="modal-input"
                value={resolution}
                disabled={busy}
                onChange={(e) => setResolution(e.target.value)}
              >
                {resolutions.map((item) => (
                  <option key={item.id} value={item.id}>
                    {item.label}
                  </option>
                ))}
              </select>
            </div>
          )}

          {requiresReason && (
            <div className="modal-field">
              <label htmlFor="modal-reason-input" className="modal-label">
                Reason (required)
              </label>
              <textarea
                id="modal-reason-input"
                className="modal-input"
                rows={3}
                value={reason}
                disabled={busy}
                placeholder="Explain why this change should be applied..."
                onChange={(e) => {
                  setReason(e.target.value);
                  if (validationError) {
                    setValidationError(null);
                  }
                }}
                autoFocus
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
            <button type="submit" className="btn-primary" disabled={busy}>
              {busy ? "Applying..." : "Confirm"}
            </button>
          </div>
        </form>
      </div>
    </div>
  );
}

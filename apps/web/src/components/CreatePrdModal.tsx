import { useEffect, useRef, useState } from "react";
import type { FormEvent } from "react";
import type { PrdCreatePreviewRequestV2 } from "../api/schema.generated";

export interface CreatePrdModalProps {
  open: boolean;
  onClose: () => void;
  onPreviewCreatePrd: (request: PrdCreatePreviewRequestV2) => void;
}

const SAFE_PRD_ID_RE = /^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/;

export function CreatePrdModal({ open, onClose, onPreviewCreatePrd }: CreatePrdModalProps) {
  const [prdId, setPrdId] = useState("");
  const [title, setTitle] = useState("");
  const [summary, setSummary] = useState("");
  const [markdown, setMarkdown] = useState("");
  const [formError, setFormError] = useState<string | null>(null);

  const prdIdRef = useRef<HTMLInputElement | null>(null);

  useEffect(() => {
    if (!open) {
      return;
    }
    setPrdId("");
    setTitle("");
    setSummary("");
    setMarkdown("");
    setFormError(null);
    const previousFocus =
      document.activeElement instanceof HTMLElement ? document.activeElement : null;
    queueMicrotask(() => prdIdRef.current?.focus());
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
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [open, onClose]);

  if (!open) {
    return null;
  }

  const handleSubmit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const trimmedId = prdId.trim();
    const trimmedTitle = title.trim();
    const trimmedSummary = summary.trim();
    const trimmedMarkdown = markdown.trim();

    if (!SAFE_PRD_ID_RE.test(trimmedId) || trimmedId.includes("..")) {
      setFormError(
        "PRD ID must start with a letter/digit and contain only letters, digits, '.', '_', or '-'.",
      );
      return;
    }
    if (trimmedId === "prd" || trimmedId === "create") {
      setFormError("Reserved PRD ID ('prd' or 'create'); choose a descriptive slug.");
      return;
    }
    if (!trimmedTitle && !trimmedMarkdown) {
      setFormError("Provide a PRD title or full Markdown document.");
      return;
    }

    const request: PrdCreatePreviewRequestV2 = {
      prd_id: trimmedId,
      ...(trimmedTitle ? { title: trimmedTitle } : {}),
      ...(trimmedSummary ? { summary: trimmedSummary } : {}),
      ...(trimmedMarkdown ? { markdown: markdown } : {}),
    };

    setFormError(null);
    onClose();
    onPreviewCreatePrd(request);
  };

  return (
    <div className="modal-backdrop" role="presentation">
      <div
        className="modal-card modal-card-wide"
        role="dialog"
        aria-modal="true"
        aria-label="Create New PRD"
      >
        <div className="modal-header">
          <h2 className="modal-title">Create Named PRD</h2>
          <button
            type="button"
            className="btn-ghost"
            onClick={onClose}
            aria-label="Close create PRD dialog"
          >
            Esc
          </button>
        </div>

        <form className="editor-form-stack" onSubmit={handleSubmit}>
          {formError && (
            <div className="modal-error" role="alert">
              {formError}
            </div>
          )}

          <div className="editor-row-grid">
            <label className="modal-field">
              <span className="modal-label">PRD ID</span>
              <input
                ref={prdIdRef}
                id="create-prd-id-input"
                type="text"
                className="modal-input"
                placeholder="e.g. feature-campaign"
                value={prdId}
                onChange={(e) => {
                  setPrdId(e.target.value);
                  setFormError(null);
                }}
              />
            </label>

            <label className="modal-field">
              <span className="modal-label">Title</span>
              <input
                id="create-prd-title-input"
                type="text"
                className="modal-input"
                placeholder="e.g. Feature Campaign"
                value={title}
                onChange={(e) => {
                  setTitle(e.target.value);
                  setFormError(null);
                }}
              />
            </label>
          </div>

          <label className="modal-field">
            <span className="modal-label">Summary (optional)</span>
            <input
              id="create-prd-summary-input"
              type="text"
              className="modal-input"
              placeholder="Concise scope and goals..."
              value={summary}
              onChange={(e) => setSummary(e.target.value)}
            />
          </label>

          <label className="modal-field">
            <span className="modal-label">Initial Markdown (optional — scaffolded if blank)</span>
            <textarea
              id="create-prd-markdown-input"
              className="modal-input editor-mono"
              rows={6}
              placeholder="# Project: ..."
              value={markdown}
              onChange={(e) => {
                setMarkdown(e.target.value);
                setFormError(null);
              }}
            />
          </label>

          <div className="modal-actions">
            <button type="button" className="btn-secondary" onClick={onClose}>
              Cancel
            </button>
            <button type="submit" className="btn-primary">
              Preview Create PRD
            </button>
          </div>
        </form>
      </div>
    </div>
  );
}

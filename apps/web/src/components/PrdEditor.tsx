import { useCallback, useEffect, useState } from "react";
import type {
  PrdActionPreviewRequestV2,
  PrdDocumentResponseV2,
  PrdReviseRequestV2,
} from "../api/schema.generated";
import { buildPrdDraftKey, useLocalDraft } from "../hooks/useLocalDraft";
import { MarkdownPreview } from "./MarkdownPreview";

export interface PrdEditorProps {
  repositoryId: string;
  prd: PrdDocumentResponseV2;
  workflowEnabled: boolean;
  saving: boolean;
  shortcutDisabled?: boolean;
  onSavePrd: (
    request: PrdReviseRequestV2,
    onSaved: (updated: PrdDocumentResponseV2) => void,
    localSummary: string,
  ) => void;
  onRequestPrdAction: (request: PrdActionPreviewRequestV2) => void;
  onRegisterCasHandlers: (handlers: {
    getRetryRequest: (latest: PrdDocumentResponseV2) => {
      request: PrdReviseRequestV2;
      localSummary: string;
      applySaved: (updated: PrdDocumentResponseV2) => void;
    };
    adoptServer: (latest: PrdDocumentResponseV2) => void;
  } | null) => void;
}

export function PrdEditor({
  repositoryId,
  prd,
  workflowEnabled,
  saving,
  shortcutDisabled = false,
  onSavePrd,
  onRequestPrdAction,
  onRegisterCasHandlers,
}: PrdEditorProps) {
  const [mode, setMode] = useState<"write" | "preview">("write");
  const [resolutionDrafts, setResolutionDrafts] = useState<Record<string, string>>({});

  const storageKey = buildPrdDraftKey(repositoryId, prd.prd_id);
  const serverMarkdown = prd.markdown ?? "";

  const {
    value: markdown,
    dirty,
    staleAgainstRevision,
    setValue: setMarkdown,
    discardDraft,
    markSavedRevision,
  } = useLocalDraft<string>({
    storageKey,
    serverRevision: prd.revision,
    serverValue: serverMarkdown,
  });

  const canEdit = workflowEnabled && prd.content_available;

  const triggerSave = useCallback(() => {
    if (!canEdit || !dirty || saving || !markdown.trim()) {
      return;
    }
    const request: PrdReviseRequestV2 = {
      expected_revision: prd.revision,
      ...(prd.source_digest ? { expected_source_digest: prd.source_digest } : {}),
      markdown,
    };
    onSavePrd(
      request,
      (updated) => {
        markSavedRevision(updated.revision, updated.markdown ?? "");
      },
      markdown,
    );
  }, [canEdit, dirty, saving, markdown, prd, onSavePrd, markSavedRevision]);

  useEffect(() => {
    onRegisterCasHandlers({
      getRetryRequest: (latest) => ({
        request: {
          expected_revision: latest.revision,
          ...(latest.source_digest ? { expected_source_digest: latest.source_digest } : {}),
          markdown,
        },
        localSummary: markdown,
        applySaved: (updated) => {
          markSavedRevision(updated.revision, updated.markdown ?? "");
        },
      }),
      adoptServer: (latest) => {
        markSavedRevision(latest.revision, latest.markdown ?? "");
      },
    });
    return () => onRegisterCasHandlers(null);
  }, [markdown, discardDraft, markSavedRevision, onRegisterCasHandlers]);

  useEffect(() => {
    if (shortcutDisabled) {
      return;
    }
    const handleKeyDown = (event: KeyboardEvent) => {
      if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === "s") {
        event.preventDefault();
        triggerSave();
      }
    };
    window.addEventListener("keydown", handleKeyDown);
    return () => window.removeEventListener("keydown", handleKeyDown);
  }, [triggerSave, shortcutDisabled]);

  return (
    <div className="right-editor-shell">
      <div className="right-editor-header">
        <div className="right-preview-header">
          <span className="task-id-pill">PRD: {prd.prd_id}</span>
          <span className="prd-status-pill">{prd.status}</span>
          <span className="rev-pill">v{prd.revision}</span>
          {dirty && <span className="draft-pill">Unsaved draft</span>}
        </div>

        <div className="cockpit-action-row">
          {workflowEnabled && prd.status === "draft" && (
            <button
              type="button"
              className="btn-secondary"
              onClick={() =>
                onRequestPrdAction({
                  action: "review",
                  expected_revision: prd.revision,
                  expected_status: "draft",
                })
              }
            >
              Mark Reviewed
            </button>
          )}
          {workflowEnabled && prd.status === "reviewed" && (
            <button
              type="button"
              className="btn-primary"
              onClick={() =>
                onRequestPrdAction({
                  action: "approve",
                  expected_revision: prd.revision,
                  expected_status: "reviewed",
                })
              }
            >
              Approve PRD
            </button>
          )}
        </div>
      </div>

      {!prd.content_available && (
        <div className="notice-banner" role="status">
          <span>PRD source content is not available for inline editing.</span>
        </div>
      )}

      {staleAgainstRevision !== null && (
        <div className="inbox-error-card" role="status">
          Local PRD draft is based on v{staleAgainstRevision}, while server is now v{prd.revision}.{" "}
          <button type="button" className="btn-secondary" onClick={discardDraft}>
            Load Server v{prd.revision}
          </button>
        </div>
      )}

      <div className="right-editor-scroll">
        <div className="editor-form-stack">
          <div className="editor-field-header">
            <h2 className="pane-heading">{prd.title}</h2>
            <div className="segmented-tabs" role="tablist" aria-label="PRD view mode">
              <button
                type="button"
                role="tab"
                aria-selected={mode === "write"}
                className={`segmented-tab ${mode === "write" ? "is-active" : ""}`}
                onClick={() => setMode("write")}
              >
                Write
              </button>
              <button
                type="button"
                role="tab"
                aria-selected={mode === "preview"}
                className={`segmented-tab ${mode === "preview" ? "is-active" : ""}`}
                onClick={() => setMode("preview")}
              >
                Preview
              </button>
            </div>
          </div>

          {mode === "write" ? (
            <textarea
              aria-label="PRD markdown document"
              className="modal-input editor-textarea editor-prd-textarea"
              rows={14}
              value={markdown}
              disabled={!canEdit || saving}
              onChange={(e) => setMarkdown(e.target.value)}
            />
          ) : (
            <div className="editor-preview-box">
              <MarkdownPreview markdown={markdown} emptyText="Empty PRD document." />
            </div>
          )}

          <div className="editor-save-bar">
            <button
              type="button"
              className="btn-secondary"
              disabled={!dirty || saving}
              onClick={discardDraft}
            >
              Discard Draft
            </button>
            <button
              type="button"
              className="btn-primary"
              disabled={!canEdit || !dirty || saving || !markdown.trim()}
              onClick={triggerSave}
            >
              {saving ? "Saving..." : `Save New Version (v${prd.revision + 1})`}
            </button>
          </div>

          <section className="cockpit-section" aria-label="Unresolved PRD Decisions">
            <h3 className="inbox-section-title">
              Unresolved Decisions ({prd.decisions.length})
            </h3>
            {prd.decisions.length === 0 ? (
              <p className="pane-muted">All PRD decisions are resolved.</p>
            ) : (
              <div className="cockpit-list">
                {prd.decisions.map((decision) => {
                  const draftKey = `${prd.prd_id}:${prd.revision}:${decision.id}`;
                  const resValue = resolutionDrafts[draftKey] ?? "";
                  const expectedStatus =
                    prd.status === "draft" || prd.status === "reviewed" || prd.status === "approved"
                      ? prd.status
                      : null;
                  const canResolveDecision =
                    workflowEnabled && prd.content_available && prd.status !== "rejected";
                  return (
                    <div key={decision.id} className="cockpit-card">
                      <div className="cockpit-card-top">
                        <span>
                          <strong>{decision.id}</strong> ({decision.kind}) &middot;{" "}
                          {decision.location}
                        </span>
                      </div>
                      <p className="cockpit-card-body">{decision.text}</p>
                      {decision.context_paragraph && (
                        <p className="pane-muted">{decision.context_paragraph}</p>
                      )}
                      {canResolveDecision && (
                        <div className="decision-resolve-row">
                          <input
                            type="text"
                            className="modal-input"
                            aria-label={`Resolution for ${decision.id}`}
                            placeholder="Enter chosen decision resolution..."
                            value={resValue}
                            onChange={(e) =>
                              setResolutionDrafts((prev) => ({
                                ...prev,
                                [draftKey]: e.target.value,
                              }))
                            }
                          />
                          <button
                            type="button"
                            className="btn-secondary"
                            disabled={!resValue.trim()}
                            onClick={() =>
                              onRequestPrdAction({
                                action: "resolve_decision",
                                expected_revision: prd.revision,
                                expected_status: expectedStatus,
                                decision_id: decision.id,
                                resolution: resValue.trim(),
                              })
                            }
                          >
                            Resolve
                          </button>
                        </div>
                      )}
                    </div>
                  );
                })}
              </div>
            )}
          </section>
        </div>
      </div>
    </div>
  );
}

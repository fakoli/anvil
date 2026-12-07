import { useState } from "react";
import type { ExecutionOptions, ExecutionStatusResponseV2 } from "../api/schema.generated";

export interface AgenticStripProps {
  workflowEnabled: boolean;
  canRun: boolean;
  executionStatus: ExecutionStatusResponseV2 | null;
  capabilitiesStatus?: ExecutionStatusResponseV2 | null;
  busy?: boolean;
  onPreviewRun: (options: ExecutionOptions, wallSeconds: number) => void;
  onPreviewContinue: (
    priorInspectionId: string,
    options: ExecutionOptions,
    wallSeconds: number,
  ) => void;
  onPreviewCapabilities: (options: ExecutionOptions) => void;
}

export function AgenticStrip({
  workflowEnabled,
  canRun,
  executionStatus,
  capabilitiesStatus = null,
  busy = false,
  onPreviewRun,
  onPreviewContinue,
  onPreviewCapabilities,
}: AgenticStripProps) {
  const [provider, setProvider] = useState("");
  const [model, setModel] = useState("");
  const [wallSeconds, setWallSeconds] = useState(600);

  const trimmedProvider = provider.trim();
  const trimmedModel = model.trim();
  const optionsPairInvalid = Boolean(trimmedProvider) !== Boolean(trimmedModel);
  const options: ExecutionOptions =
    trimmedProvider && trimmedModel
      ? { provider: trimmedProvider, model: trimmedModel }
      : {};

  const canContinue =
    workflowEnabled &&
    !optionsPairInvalid &&
    executionStatus?.continuation.state === "requires_preview" &&
    typeof executionStatus.inspection_id === "string" &&
    executionStatus.inspection_id.length > 0;

  return (
    <section className="agentic-strip" aria-label="Agentic Execution Strip">
      <div className="agentic-strip-header">
        <div>
          <strong className="agentic-strip-title">Agentic Execution (Preview-First)</strong>
          <div className="pane-muted">
            {executionStatus ? (
              <>
                State: <code>{executionStatus.state}</code>
                {executionStatus.run_id && (
                  <>
                    {" "}
                    &middot; Run: <code>{executionStatus.run_id}</code>
                  </>
                )}{" "}
                &middot; Acceptance: <code>{executionStatus.acceptance ?? "not_granted"}</code>
              </>
            ) : canRun ? (
              "Ready to preview bounded agent execution. Human approval remains separate."
            ) : workflowEnabled ? (
              "Run requires task to be ready or claimed by the current actor with a worktree."
            ) : (
              "Execution disabled in read-only session."
            )}
            {capabilitiesStatus && (
              <>
                {" "}
                &middot; Capabilities: <code>{capabilitiesStatus.state}</code>
              </>
            )}
          </div>
          {optionsPairInvalid && (
            <div className="pane-muted">
              Provide both provider and model together, or leave both blank.
            </div>
          )}
        </div>

        <div className="agentic-strip-buttons">
          <button
            type="button"
            className="btn-secondary"
            disabled={!workflowEnabled || busy || optionsPairInvalid}
            onClick={() => onPreviewCapabilities(options)}
          >
            Inspect Capabilities
          </button>
          {canContinue && executionStatus && (
            <button
              type="button"
              className="btn-secondary"
              disabled={busy || optionsPairInvalid}
              onClick={() =>
                onPreviewContinue(executionStatus.inspection_id, options, wallSeconds)
              }
            >
              Preview Continue
            </button>
          )}
          <button
            type="button"
            className="btn-primary"
            disabled={!workflowEnabled || !canRun || busy || optionsPairInvalid}
            onClick={() => onPreviewRun(options, wallSeconds)}
          >
            Preview Run
          </button>
        </div>
      </div>

      <div className="agentic-strip-options">
        <label className="agentic-opt-field">
          <span className="modal-label">Provider</span>
          <input
            type="text"
            className="modal-input"
            value={provider}
            disabled={!workflowEnabled || busy}
            placeholder="inherited"
            onChange={(e) => setProvider(e.target.value)}
          />
        </label>
        <label className="agentic-opt-field">
          <span className="modal-label">Model</span>
          <input
            type="text"
            className="modal-input"
            value={model}
            disabled={!workflowEnabled || busy}
            placeholder="inherited"
            onChange={(e) => setModel(e.target.value)}
          />
        </label>
        <label className="agentic-opt-field agentic-opt-budget">
          <span className="modal-label">Wall (s)</span>
          <input
            type="number"
            min={1}
            max={1800}
            className="modal-input"
            value={wallSeconds}
            disabled={!workflowEnabled || busy}
            onChange={(e) => {
              const parsed = Number.parseInt(e.target.value, 10);
              if (Number.isFinite(parsed)) {
                setWallSeconds(Math.min(1800, Math.max(1, parsed)));
              }
            }}
          />
        </label>
      </div>
    </section>
  );
}

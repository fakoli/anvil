import { useEffect, useMemo, useState } from "react";
import type { ClaimTelemetryV2, ScoreJobStatusV2 } from "../api/schema.generated";
import type { ParsedSnapshot, TaskEntry, WorkflowActionEntry } from "../api/snapshotTypes";
import { ColumnsView } from "./ColumnsView";
import { DependencyGraph } from "./DependencyGraph";
import { StagesView } from "./StagesView";

export type LeftViewMode = "stages" | "columns" | "graph";

export interface LeftPaneProps {
  repositoryId: string | null;
  repositoryLabel: string;
  parsedSnapshot: ParsedSnapshot | null;
  taskRevisions: Record<string, number>;
  claimTelemetry?: Record<string, ClaimTelemetryV2>;
  latestScoreJob?: ScoreJobStatusV2 | null;
  loading: boolean;
  selectedPrdId: string | null;
  selectedTaskKey: string | null;
  boardExpanded?: boolean;
  onToggleBoardExpanded?: () => void;
  onViewModeChange?: (mode: LeftViewMode) => void;
  onSelectPrd: (prdId: string) => void;
  onOpenPrdEditor: (prdId: string) => void;
  onOpenCreatePrd?: () => void;
  onOpenScoreModal?: () => void;
  onRequestPlan?: (prdId: string) => void;
  onRequestPromoteReady?: (prdId: string) => void;
  onSelectTask: (task: TaskEntry) => void;
  onRequestTransition: (
    task: TaskEntry,
    action: WorkflowActionEntry,
    taskVersion: string,
  ) => void;
  onRefuseTransition: (message: string) => void;
}

export function LeftPane({
  repositoryId,
  repositoryLabel,
  parsedSnapshot,
  taskRevisions,
  claimTelemetry = {},
  latestScoreJob = null,
  loading,
  selectedPrdId,
  selectedTaskKey,
  boardExpanded = false,
  onToggleBoardExpanded,
  onViewModeChange,
  onSelectPrd,
  onOpenPrdEditor,
  onOpenCreatePrd,
  onOpenScoreModal,
  onRequestPlan,
  onRequestPromoteReady,
  onSelectTask,
  onRequestTransition,
  onRefuseTransition,
}: LeftPaneProps) {
  const [viewMode, setViewMode] = useState<LeftViewMode>("stages");
  const [query, setQuery] = useState("");

  useEffect(() => {
    setQuery("");
  }, [repositoryId, selectedPrdId]);

  const prds = parsedSnapshot?.prds ?? [];
  const activePrd = prds.find((item) => item.prd_id === selectedPrdId) ?? prds[0] ?? null;

  const visibleTasks = useMemo(() => {
    const allTasks = parsedSnapshot?.tasks ?? [];
    const prdFiltered = activePrd
      ? allTasks.filter((task) => task.prd_id === activePrd.prd_id)
      : allTasks;
    const trimmed = query.trim().toLowerCase();
    if (!trimmed) {
      return prdFiltered;
    }
    return prdFiltered.filter(
      (task) =>
        task.task_id.toLowerCase().includes(trimmed) ||
        task.title.toLowerCase().includes(trimmed) ||
        (task.feature_id?.toLowerCase().includes(trimmed) ?? false),
    );
  }, [parsedSnapshot, activePrd, query]);

  return (
    <div className="left-pane-shell">
      <div className="prd-strip">
        <div className="prd-strip-row">
          <div className="prd-selector-group">
            <label htmlFor="prd-selector" className="sr-only">
              Active PRD
            </label>
            <select
              id="prd-selector"
              className="prd-select"
              value={activePrd?.prd_id ?? ""}
              disabled={prds.length === 0}
              onChange={(e) => onSelectPrd(e.target.value)}
            >
              {prds.length === 0 ? (
                <option value="">No PRDs</option>
              ) : (
                prds.map((prd) => (
                  <option key={prd.prd_id} value={prd.prd_id}>
                    {prd.title} ({prd.prd_id})
                  </option>
                ))
              )}
            </select>
            {activePrd && <span className="prd-status-pill">{activePrd.status}</span>}
          </div>

          <div className="prd-view-actions">
            {parsedSnapshot?.workflowEnabled && onOpenCreatePrd && (
              <button
                type="button"
                className="btn-secondary"
                onClick={onOpenCreatePrd}
                aria-label="Create PRD"
              >
                + New PRD
              </button>
            )}
            {activePrd && (
              <button
                type="button"
                className="btn-secondary"
                onClick={() => onOpenPrdEditor(activePrd.prd_id)}
              >
                Edit PRD
              </button>
            )}
            {parsedSnapshot?.workflowEnabled && activePrd && onRequestPlan && (
              <button
                type="button"
                className="btn-secondary"
                onClick={() => onRequestPlan(activePrd.prd_id)}
              >
                Plan
              </button>
            )}
            {parsedSnapshot?.workflowEnabled && onOpenScoreModal && (
              <button type="button" className="btn-secondary" onClick={onOpenScoreModal}>
                Score
              </button>
            )}
            {parsedSnapshot?.workflowEnabled && activePrd && onRequestPromoteReady && (
              <button
                type="button"
                className="btn-secondary"
                onClick={() => onRequestPromoteReady(activePrd.prd_id)}
              >
                Promote Ready
              </button>
            )}
          </div>
        </div>

        <div className="prd-controls-row">
          <div className="prd-view-actions">
            <div className="segmented-tabs" role="tablist" aria-label="Left pane visualization">
              {(
                [
                  { id: "stages", label: "List" },
                  { id: "columns", label: "Board" },
                  { id: "graph", label: "Dependencies" },
                ] as const
              ).map((tab) => (
                <button
                  key={tab.id}
                  type="button"
                  role="tab"
                  aria-selected={viewMode === tab.id}
                  className={`segmented-tab ${viewMode === tab.id ? "is-active" : ""}`}
                  onClick={() => {
                    setViewMode(tab.id);
                    onViewModeChange?.(tab.id);
                  }}
                >
                  {tab.label}
                </button>
              ))}
            </div>

            {viewMode === "columns" && onToggleBoardExpanded && (
              <button
                type="button"
                data-testid="board-expand-toggle"
                className={`btn-secondary ${boardExpanded ? "is-active" : ""}`}
                aria-pressed={boardExpanded}
                onClick={onToggleBoardExpanded}
              >
                {boardExpanded ? "Collapse Board" : "Expand Board"}
              </button>
            )}
          </div>

          <input
            type="search"
            className="task-filter-input"
            aria-label={`Filter tasks in ${repositoryLabel}`}
            placeholder="Filter tasks..."
            value={query}
            onChange={(e) => setQuery(e.target.value)}
          />
        </div>

        {latestScoreJob && (
          <div className="score-job-banner" data-testid="score-job-banner" role="status">
            <div className="claim-detail-badges">
              <span
                className={`verdict-pill ${
                  latestScoreJob.state === "succeeded"
                    ? "is-pass"
                    : latestScoreJob.state === "failed"
                      ? "is-danger"
                      : "is-warn"
                }`}
              >
                Score: {latestScoreJob.state}
              </span>
              {typeof latestScoreJob.scored_count === "number" && (
                <span className="rev-pill">{latestScoreJob.scored_count} scored</span>
              )}
              {Array.isArray(latestScoreJob.expansion_queue) &&
                latestScoreJob.expansion_queue.length > 0 && (
                  <span className="rev-pill is-alert">
                    {latestScoreJob.expansion_queue.length} expansion candidate(s)
                  </span>
                )}
            </div>
            {onOpenScoreModal && (
              <button type="button" className="btn-ghost" onClick={onOpenScoreModal}>
                Score Details
              </button>
            )}
          </div>
        )}
      </div>

      <div className="left-pane-content">
        {loading && !parsedSnapshot ? (
          <div className="pane-card">
            <p className="pane-muted">Loading snapshot for {repositoryLabel}...</p>
          </div>
        ) : !parsedSnapshot ? (
          <div className="pane-card">
            <p className="pane-muted">Select an enrolled repository to inspect PRDs and tasks.</p>
          </div>
        ) : viewMode === "stages" ? (
          <StagesView
            tasks={visibleTasks}
            taskRevisions={taskRevisions}
            claimTelemetry={claimTelemetry}
            selectedTaskKey={selectedTaskKey}
            onSelectTask={onSelectTask}
          />
        ) : viewMode === "columns" ? (
          <ColumnsView
            tasks={visibleTasks}
            taskRevisions={taskRevisions}
            claimTelemetry={claimTelemetry}
            selectedTaskKey={selectedTaskKey}
            workflowEnabled={parsedSnapshot.workflowEnabled}
            actionsByTask={parsedSnapshot.actionsByTask}
            versions={parsedSnapshot.versions}
            onSelectTask={onSelectTask}
            onRequestTransition={onRequestTransition}
            onRefuseTransition={onRefuseTransition}
          />
        ) : (
          <DependencyGraph
            tasks={visibleTasks}
            selectedTaskKey={selectedTaskKey}
            onSelectTask={onSelectTask}
          />
        )}
      </div>
    </div>
  );
}

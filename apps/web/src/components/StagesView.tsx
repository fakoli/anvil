import { useMemo, useState } from "react";
import type { ClaimTelemetryV2 } from "../api/schema.generated";
import { STAGE_BANDS, statusToColumn } from "../api/snapshotTypes";
import type { KanbanColumnId, TaskEntry } from "../api/snapshotTypes";
import { ClaimTelemetryStrip } from "./ClaimTelemetryStrip";

export interface StagesViewProps {
  tasks: TaskEntry[];
  taskRevisions: Record<string, number>;
  claimTelemetry?: Record<string, ClaimTelemetryV2>;
  selectedTaskKey: string | null;
  onSelectTask: (task: TaskEntry) => void;
}

export function StagesView({
  tasks,
  taskRevisions,
  claimTelemetry = {},
  selectedTaskKey,
  onSelectTask,
}: StagesViewProps) {
  const [expanded, setExpanded] = useState<Record<KanbanColumnId, boolean>>(() => {
    const init = {} as Record<KanbanColumnId, boolean>;
    for (const band of STAGE_BANDS) {
      init[band.id] = band.defaultExpanded;
    }
    return init;
  });

  const grouped = useMemo(() => {
    const map = new Map<KanbanColumnId, TaskEntry[]>();
    for (const band of STAGE_BANDS) {
      map.set(band.id, []);
    }
    for (const task of tasks) {
      const col = statusToColumn(task.status);
      map.get(col)?.push(task);
    }
    return map;
  }, [tasks]);

  const toggleBand = (id: KanbanColumnId) => {
    setExpanded((prev) => ({ ...prev, [id]: !prev[id] }));
  };

  if (tasks.length === 0) {
    return (
      <div className="empty-state">
        <p className="pane-muted">No tasks match the current PRD or filter.</p>
      </div>
    );
  }

  return (
    <div className="stages-list" role="region" aria-label="Agile stages">
      {STAGE_BANDS.map((band) => {
        const bandTasks = grouped.get(band.id) ?? [];
        const isOpen = expanded[band.id];
        return (
          <section key={band.id} className="stage-band">
            <button
              type="button"
              className="stage-band-header"
              aria-expanded={isOpen}
              onClick={() => toggleBand(band.id)}
            >
              <span className="stage-band-title">
                <span className="stage-chevron" aria-hidden="true">
                  {isOpen ? "▾" : "▸"}
                </span>
                <span>{band.label}</span>
              </span>
              <span className={`stage-count ${band.id === "needs_review" && bandTasks.length > 0 ? "is-alert" : ""}`}>
                {bandTasks.length}
              </span>
            </button>

            {isOpen && (
              <div className="stage-band-body">
                {bandTasks.length === 0 ? (
                  <p className="stage-empty-note">None</p>
                ) : (
                  bandTasks.map((task) => {
                    const isSelected = task.key === selectedTaskKey;
                    const rev = taskRevisions[task.key] ?? 1;
                    const telemetry = claimTelemetry[task.key];
                    return (
                      <button
                        key={task.key}
                        type="button"
                        className={`task-row ${isSelected ? "is-selected" : ""}`}
                        aria-pressed={isSelected}
                        onClick={() => onSelectTask(task)}
                      >
                        <span className="task-row-content">
                          <span className="task-row-top">
                            <span className="task-row-main">
                              <span className="task-id-pill">{task.task_id}</span>
                              <span className="task-row-title">{task.title}</span>
                            </span>
                            <span className="task-row-meta">
                              <span className={`priority-pill is-${task.priority}`}>
                                {task.priority}
                              </span>
                              <span className="rev-pill">v{rev}</span>
                            </span>
                          </span>
                          {telemetry && <ClaimTelemetryStrip telemetry={telemetry} variant="list" />}
                        </span>
                      </button>
                    );
                  })
                )}
              </div>
            )}
          </section>
        );
      })}
    </div>
  );
}

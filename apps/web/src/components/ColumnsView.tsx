import { useMemo, useState } from "react";
import type { DragEvent } from "react";
import type { ClaimTelemetryV2 } from "../api/schema.generated";
import { KANBAN_COLUMNS, statusToColumn } from "../api/snapshotTypes";
import type {
  KanbanColumnId,
  TaskEntry,
  WorkflowActionEntry,
} from "../api/snapshotTypes";
import { ClaimTelemetryStrip } from "./ClaimTelemetryStrip";

export interface ColumnsViewProps {
  tasks: TaskEntry[];
  taskRevisions: Record<string, number>;
  claimTelemetry?: Record<string, ClaimTelemetryV2>;
  selectedTaskKey: string | null;
  workflowEnabled: boolean;
  actionsByTask: Record<string, WorkflowActionEntry[]>;
  versions: Record<string, string>;
  onSelectTask: (task: TaskEntry) => void;
  onRequestTransition: (
    task: TaskEntry,
    action: WorkflowActionEntry,
    taskVersion: string,
  ) => void;
  onRefuseTransition: (message: string) => void;
}

function pickActionForColumn(
  actions: WorkflowActionEntry[],
  targetColumn: KanbanColumnId,
): WorkflowActionEntry | null {
  const candidates = actions.filter((action) => action.column === targetColumn);
  if (candidates.length === 0) {
    return null;
  }
  if (targetColumn === "closed") {
    return candidates.find((item) => item.id === "approve") ?? candidates[0] ?? null;
  }
  return candidates[0] ?? null;
}

export function ColumnsView({
  tasks,
  taskRevisions,
  claimTelemetry = {},
  selectedTaskKey,
  workflowEnabled,
  actionsByTask,
  versions,
  onSelectTask,
  onRequestTransition,
  onRefuseTransition,
}: ColumnsViewProps) {
  const [draggedKey, setDraggedKey] = useState<string | null>(null);
  const [dragOverCol, setDragOverCol] = useState<KanbanColumnId | null>(null);

  const byColumn = useMemo(() => {
    const map = new Map<KanbanColumnId, TaskEntry[]>();
    for (const col of KANBAN_COLUMNS) {
      map.set(col.id, []);
    }
    for (const task of tasks) {
      map.get(statusToColumn(task.status))?.push(task);
    }
    return map;
  }, [tasks]);

  const attemptMoveToColumn = (taskKey: string, targetColumn: KanbanColumnId) => {
    const task = tasks.find((item) => item.key === taskKey);
    if (!task) {
      return;
    }
    const sourceCol = statusToColumn(task.status);
    if (sourceCol === targetColumn) {
      return;
    }
    if (!workflowEnabled) {
      onRefuseTransition("Workflow mutations are unavailable on this read-only session.");
      return;
    }
    const actions = actionsByTask[task.key] ?? [];
    const matching = pickActionForColumn(actions, targetColumn);
    if (!matching) {
      onRefuseTransition(
        `Task ${task.task_id} (${task.status}) cannot move directly to ${targetColumn}.`,
      );
      return;
    }
    const taskVersion = versions[task.key];
    if (!taskVersion) {
      onRefuseTransition(`Task ${task.task_id} is missing a current workflow version token.`);
      return;
    }
    onRequestTransition(task, matching, taskVersion);
  };

  const handleDragStart = (event: DragEvent<HTMLDivElement>, taskKey: string) => {
    setDraggedKey(taskKey);
    event.dataTransfer.setData("text/plain", taskKey);
    event.dataTransfer.effectAllowed = "move";
  };

  const handleDragOver = (event: DragEvent<HTMLDivElement>, colId: KanbanColumnId) => {
    event.preventDefault();
    event.dataTransfer.dropEffect = "move";
    if (dragOverCol !== colId) {
      setDragOverCol(colId);
    }
  };

  const handleDrop = (event: DragEvent<HTMLDivElement>, targetColumn: KanbanColumnId) => {
    event.preventDefault();
    const taskKey = draggedKey || event.dataTransfer.getData("text/plain");
    setDraggedKey(null);
    setDragOverCol(null);
    if (taskKey) {
      attemptMoveToColumn(taskKey, targetColumn);
    }
  };

  return (
    <div className="kanban-board" role="region" aria-label="Kanban columns">
      {KANBAN_COLUMNS.map((column) => {
        const colTasks = byColumn.get(column.id) ?? [];
        const isOver = dragOverCol === column.id;
        return (
          <div
            key={column.id}
            data-column-id={column.id}
            className={`kanban-column ${isOver ? "is-drop-target" : ""}`}
            aria-label={`${column.label} column`}
            onDragOver={(e) => handleDragOver(e, column.id)}
            onDragLeave={(e) => {
              if (
                dragOverCol === column.id &&
                !e.currentTarget.contains(e.relatedTarget as Node | null)
              ) {
                setDragOverCol(null);
              }
            }}
            onDrop={(e) => handleDrop(e, column.id)}
          >
            <div className="kanban-column-header">
              <span className="kanban-column-title">{column.label}</span>
              <span className="stage-count">{colTasks.length}</span>
            </div>

            <div className="kanban-cards">
              {colTasks.map((task) => {
                const isSelected = task.key === selectedTaskKey;
                const actions = actionsByTask[task.key] ?? [];
                const rev = taskRevisions[task.key] ?? 1;
                const taskVersion = versions[task.key];
                const telemetry = claimTelemetry[task.key];

                return (
                  <div
                    key={task.key}
                    draggable
                    data-testid={`kanban-card-${task.task_id}`}
                    className={`kanban-card ${isSelected ? "is-selected" : ""}`}
                    onDragStart={(e) => handleDragStart(e, task.key)}
                    onDragEnd={() => {
                      setDraggedKey(null);
                      setDragOverCol(null);
                    }}
                  >
                    <button
                      type="button"
                      className="kanban-card-select"
                      aria-pressed={isSelected}
                      onClick={() => onSelectTask(task)}
                    >
                      <span className="kanban-card-top">
                        <span className="task-id-pill">{task.task_id}</span>
                        <span className={`priority-pill is-${task.priority}`}>{task.priority}</span>
                      </span>
                      <span className="kanban-card-title">{task.title}</span>
                      {telemetry && <ClaimTelemetryStrip telemetry={telemetry} variant="board" />}
                      <span className="kanban-card-footer">
                        <span>{task.status}</span>
                        <span className="rev-pill">v{rev}</span>
                      </span>
                    </button>

                    {workflowEnabled && actions.length > 0 && taskVersion && (
                      <div className="kanban-card-actions">
                        <select
                          aria-label={`Move ${task.task_id}`}
                          className="move-select"
                          value=""
                          onChange={(e) => {
                            const picked = actions.find((a) => a.id === e.target.value);
                            if (picked) {
                              onRequestTransition(task, picked, taskVersion);
                            }
                          }}
                        >
                          <option value="">Move...</option>
                          {actions.map((action) => (
                            <option key={action.id} value={action.id}>
                              {action.label}
                            </option>
                          ))}
                        </select>
                      </div>
                    )}
                  </div>
                );
              })}
            </div>
          </div>
        );
      })}
    </div>
  );
}

import { useMemo } from "react";
import { statusToColumn } from "../api/snapshotTypes";
import type { TaskEntry } from "../api/snapshotTypes";

export interface DependencyGraphProps {
  tasks: TaskEntry[];
  selectedTaskKey: string | null;
  onSelectTask: (task: TaskEntry) => void;
}

const COL_WIDTH = 200;
const COL_GAP = 56;
const NODE_HEIGHT = 74;
const ROW_GAP = 16;
const PAD = 20;

interface PositionedNode {
  task: TaskEntry;
  layer: number;
  x: number;
  y: number;
}

interface GraphEdge {
  id: string;
  fromKey: string;
  toKey: string;
  x1: number;
  y1: number;
  x2: number;
  y2: number;
}

function buildLayout(tasks: TaskEntry[]): {
  nodes: PositionedNode[];
  edges: GraphEdge[];
  externalDepsByKey: Map<string, string[]>;
  width: number;
  height: number;
} {
  const byKey = new Map(tasks.map((t) => [t.key, t]));
  const inDegree = new Map<string, number>();
  const children = new Map<string, string[]>();

  for (const task of tasks) {
    inDegree.set(task.key, 0);
    children.set(task.key, []);
  }

  for (const task of tasks) {
    for (const dep of task.dependencies) {
      if (byKey.has(dep.key) && dep.key !== task.key) {
        inDegree.set(task.key, (inDegree.get(task.key) ?? 0) + 1);
        children.get(dep.key)?.push(task.key);
      }
    }
  }

  const layerByKey = new Map<string, number>();
  const queue: string[] = [];
  for (const task of tasks) {
    if ((inDegree.get(task.key) ?? 0) === 0) {
      queue.push(task.key);
      layerByKey.set(task.key, 0);
    }
  }

  let head = 0;
  while (head < queue.length) {
    const cur = queue[head++]!;
    const curLayer = layerByKey.get(cur) ?? 0;
    for (const next of children.get(cur) ?? []) {
      layerByKey.set(next, Math.max(layerByKey.get(next) ?? 0, curLayer + 1));
      const rem = (inDegree.get(next) ?? 1) - 1;
      inDegree.set(next, rem);
      if (rem === 0) {
        queue.push(next);
      }
    }
  }

  // Fallback for any cycle members
  for (const task of tasks) {
    if (!layerByKey.has(task.key)) {
      layerByKey.set(task.key, 0);
    }
  }

  const columns = new Map<number, TaskEntry[]>();
  let maxLayer = 0;
  for (const task of tasks) {
    const layer = layerByKey.get(task.key) ?? 0;
    maxLayer = Math.max(maxLayer, layer);
    const bucket = columns.get(layer) ?? [];
    bucket.push(task);
    columns.set(layer, bucket);
  }

  const nodes: PositionedNode[] = [];
  const posByKey = new Map<string, PositionedNode>();
  let maxRows = 1;

  for (let layer = 0; layer <= maxLayer; layer += 1) {
    const colTasks = columns.get(layer) ?? [];
    maxRows = Math.max(maxRows, colTasks.length);
    colTasks.forEach((task, rowIdx) => {
      const node: PositionedNode = {
        task,
        layer,
        x: PAD + layer * (COL_WIDTH + COL_GAP),
        y: PAD + rowIdx * (NODE_HEIGHT + ROW_GAP),
      };
      nodes.push(node);
      posByKey.set(task.key, node);
    });
  }

  const edges: GraphEdge[] = [];
  const externalDepsByKey = new Map<string, string[]>();
  for (const task of tasks) {
    const toNode = posByKey.get(task.key);
    if (!toNode) {
      continue;
    }
    const extLabels: string[] = [];
    for (const dep of task.dependencies) {
      const fromNode = posByKey.get(dep.key);
      if (!fromNode) {
        extLabels.push(dep.prd_id === task.prd_id ? dep.task_id : `${dep.prd_id}:${dep.task_id}`);
        continue;
      }
      if (fromNode.task.key === toNode.task.key) {
        continue;
      }
      edges.push({
        id: `${fromNode.task.key}->${toNode.task.key}`,
        fromKey: fromNode.task.key,
        toKey: toNode.task.key,
        x1: fromNode.x + COL_WIDTH,
        y1: fromNode.y + NODE_HEIGHT / 2,
        x2: toNode.x,
        y2: toNode.y + NODE_HEIGHT / 2,
      });
    }
    if (extLabels.length > 0) {
      externalDepsByKey.set(task.key, extLabels);
    }
  }

  return {
    nodes,
    edges,
    externalDepsByKey,
    width: Math.max(360, PAD * 2 + (maxLayer + 1) * COL_WIDTH + maxLayer * COL_GAP),
    height: Math.max(200, PAD * 2 + maxRows * NODE_HEIGHT + Math.max(0, maxRows - 1) * ROW_GAP),
  };
}

export function DependencyGraph({
  tasks,
  selectedTaskKey,
  onSelectTask,
}: DependencyGraphProps) {
  const layout = useMemo(() => buildLayout(tasks), [tasks]);

  if (tasks.length === 0) {
    return (
      <div className="empty-state">
        <p className="pane-muted">No tasks in the selected PRD to graph.</p>
      </div>
    );
  }

  return (
    <div className="dag-scroll" role="region" aria-label="Task dependency graph">
      <div
        className="dag-canvas"
        style={{ width: `${layout.width}px`, height: `${layout.height}px` }}
      >
        <svg
          className="dag-edges"
          width={layout.width}
          height={layout.height}
          aria-hidden="true"
        >
          <defs>
            <marker
              id="anvil-dag-arrow"
              markerWidth="8"
              markerHeight="8"
              refX="7"
              refY="4"
              orient="auto"
            >
              <path d="M 0 1 L 7 4 L 0 7 z" fill="currentColor" />
            </marker>
            <marker
              id="anvil-dag-arrow-active"
              markerWidth="8"
              markerHeight="8"
              refX="7"
              refY="4"
              orient="auto"
              className="dag-arrow-active"
            >
              <path d="M 0 1 L 7 4 L 0 7 z" fill="currentColor" />
            </marker>
          </defs>
          {layout.edges.map((edge) => {
            const highlighted =
              selectedTaskKey === edge.fromKey || selectedTaskKey === edge.toKey;
            const midX = (edge.x1 + edge.x2) / 2;
            const d = `M ${edge.x1} ${edge.y1} C ${midX} ${edge.y1}, ${midX} ${edge.y2}, ${edge.x2} ${edge.y2}`;
            return (
              <path
                key={edge.id}
                d={d}
                className={`dag-edge ${highlighted ? "is-highlighted" : ""}`}
                markerEnd={
                  highlighted ? "url(#anvil-dag-arrow-active)" : "url(#anvil-dag-arrow)"
                }
              />
            );
          })}
        </svg>

        {layout.nodes.map((node) => {
          const isSelected = node.task.key === selectedTaskKey;
          const colClass = statusToColumn(node.task.status);
          const externalDeps = layout.externalDepsByKey.get(node.task.key) ?? [];
          return (
            <button
              key={node.task.key}
              type="button"
              className={`dag-node is-${colClass} ${isSelected ? "is-selected" : ""}`}
              style={{
                left: `${node.x}px`,
                top: `${node.y}px`,
                width: `${COL_WIDTH}px`,
                height: `${NODE_HEIGHT}px`,
              }}
              aria-pressed={isSelected}
              onClick={() => onSelectTask(node.task)}
            >
              <span className="dag-node-top">
                <span className="task-id-pill">{node.task.task_id}</span>
                <span className="dag-node-status">{node.task.status}</span>
              </span>
              <span className="dag-node-title">{node.task.title}</span>
              {externalDeps.length > 0 && (
                <span className="dag-node-ext" title={`External dependencies: ${externalDeps.join(", ")}`}>
                  ext: {externalDeps.join(", ")}
                </span>
              )}
            </button>
          );
        })}
      </div>
    </div>
  );
}

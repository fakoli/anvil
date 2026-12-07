import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import type { TaskEntry } from "../api/snapshotTypes";
import { DependencyGraph } from "../components/DependencyGraph";

function makeTask(id: string, deps: string[], status = "ready"): TaskEntry {
  return {
    key: `default:${id}`,
    prd_id: "default",
    task_id: id,
    feature_id: "F001",
    title: `Task ${id}`,
    status,
    priority: "medium",
    dependencies: deps.map((d) => ({ prd_id: "default", task_id: d, key: `default:${d}` })),
    acceptance_criteria: [],
    closure_resolution: null,
  };
}

describe("DependencyGraph", () => {
  it("lays out layered nodes, renders directed dependency edges, highlights selection, and tolerates cycles", () => {
    const onSelect = vi.fn();
    const tasks: TaskEntry[] = [
      makeTask("T001", [], "done"),
      makeTask("T002", ["T001"], "ready"),
      makeTask("T003", ["T002"], "drafted"),
      // Cycle pair must render cleanly without infinite loops
      makeTask("TCYCLE1", ["TCYCLE2"]),
      makeTask("TCYCLE2", ["TCYCLE1"]),
      {
        ...makeTask("T004", ["T001"], "drafted"),
        dependencies: [
          { prd_id: "default", task_id: "T001", key: "default:T001" },
          { prd_id: "other", task_id: "T099", key: "other:T099" },
        ],
      },
    ];

    const { container } = render(
      <DependencyGraph
        tasks={tasks}
        selectedTaskKey="default:T002"
        onSelectTask={onSelect}
      />,
    );

    expect(screen.getByRole("region", { name: "Task dependency graph" })).toBeTruthy();
    const edges = container.querySelectorAll("path.dag-edge");
    expect(edges.length).toBe(5);
    const highlighted = container.querySelectorAll("path.dag-edge.is-highlighted");
    expect(highlighted.length).toBe(2);
    expect(screen.getByText("ext: other:T099")).toBeTruthy();

    const t1 = screen.getByRole("button", { name: /T001/ });
    const t3 = screen.getByRole("button", { name: /T003/ });
    expect(Number.parseInt(t3.style.left, 10)).toBeGreaterThan(Number.parseInt(t1.style.left, 10));

    fireEvent.click(t3);
    expect(onSelect).toHaveBeenCalledWith(expect.objectContaining({ task_id: "T003" }));
  });
});

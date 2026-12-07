import { useCallback, useEffect, useRef, useState } from "react";
import type { KeyboardEvent as ReactKeyboardEvent, PointerEvent as ReactPointerEvent, ReactNode } from "react";

const SPLIT_STORAGE_KEY = "anvil.ui.split_percent.v2";
const DEFAULT_PERCENT = 47;
const LEFT_MIN_PX = 320;
const RIGHT_MIN_PX = 360;
const HANDLE_WIDTH_PX = 6;

function readInitialSplitPercent(): number {
  if (typeof window === "undefined") {
    return DEFAULT_PERCENT;
  }
  try {
    const raw = window.localStorage.getItem(SPLIT_STORAGE_KEY);
    if (raw) {
      const parsed = Number(raw);
      if (Number.isFinite(parsed) && parsed >= 20 && parsed <= 80) {
        return parsed;
      }
    }
  } catch {
    // Ignore denied storage cleanly.
  }
  return DEFAULT_PERCENT;
}

export interface SplitPaneProps {
  left: ReactNode;
  right: ReactNode;
  hideRight?: boolean;
  leftMinPx?: number;
  rightMinPx?: number;
}

export function SplitPane({
  left,
  right,
  hideRight = false,
  leftMinPx = LEFT_MIN_PX,
  rightMinPx = RIGHT_MIN_PX,
}: SplitPaneProps) {
  const containerRef = useRef<HTMLDivElement | null>(null);
  const [leftPercent, setLeftPercent] = useState<number>(() => readInitialSplitPercent());
  const [dragging, setDragging] = useState(false);

  const clampPercent = useCallback(
    (candidatePercent: number): number => {
      const width = containerRef.current?.getBoundingClientRect().width ?? 0;
      const availableWidth = Math.max(0, width - HANDLE_WIDTH_PX);
      if (width <= 0 || availableWidth <= leftMinPx + rightMinPx) {
        return Math.min(75, Math.max(25, candidatePercent));
      }
      const minPct = (leftMinPx / width) * 100;
      const maxPct = ((availableWidth - rightMinPx) / width) * 100;
      return Math.min(maxPct, Math.max(minPct, candidatePercent));
    },
    [leftMinPx, rightMinPx],
  );

  const updatePercent = useCallback(
    (next: number) => {
      if (!Number.isFinite(next)) {
        return;
      }
      const clamped = Math.round(clampPercent(next) * 10) / 10;
      if (!Number.isFinite(clamped)) {
        return;
      }
      setLeftPercent(clamped);
      try {
        window.localStorage.setItem(SPLIT_STORAGE_KEY, String(clamped));
      } catch {
        // Ignore storage errors cleanly.
      }
    },
    [clampPercent],
  );

  useEffect(() => {
    if (!dragging) {
      return;
    }
    const handleMove = (event: PointerEvent) => {
      const rect = containerRef.current?.getBoundingClientRect();
      if (!rect || rect.width <= 0 || !Number.isFinite(event.clientX)) {
        return;
      }
      const nextPercent = ((event.clientX - rect.left) / rect.width) * 100;
      updatePercent(nextPercent);
    };
    const stopDragging = () => setDragging(false);

    window.addEventListener("pointermove", handleMove);
    window.addEventListener("pointerup", stopDragging);
    window.addEventListener("pointercancel", stopDragging);
    return () => {
      window.removeEventListener("pointermove", handleMove);
      window.removeEventListener("pointerup", stopDragging);
      window.removeEventListener("pointercancel", stopDragging);
    };
  }, [dragging, updatePercent]);

  const handlePointerDown = (event: ReactPointerEvent<HTMLButtonElement>) => {
    event.preventDefault();
    setDragging(true);
  };

  const handleKeyDown = (event: ReactKeyboardEvent<HTMLButtonElement>) => {
    if (event.key === "ArrowLeft") {
      event.preventDefault();
      updatePercent(leftPercent - 2);
    } else if (event.key === "ArrowRight") {
      event.preventDefault();
      updatePercent(leftPercent + 2);
    } else if (event.key === "Home") {
      event.preventDefault();
      updatePercent(20);
    } else if (event.key === "End") {
      event.preventDefault();
      updatePercent(80);
    } else if (event.key === "Enter" || event.key === "0") {
      event.preventDefault();
      updatePercent(DEFAULT_PERCENT);
    }
  };

  if (hideRight) {
    return (
      <div ref={containerRef} className="split-container">
        <section
          className="split-pane"
          aria-label="Workbench left pane"
          style={{ flex: "1 1 100%" }}
        >
          {left}
        </section>
      </div>
    );
  }

  return (
    <div ref={containerRef} className="split-container">
      <section
        className="split-pane"
        aria-label="Workbench left pane"
        style={{ flexBasis: `${leftPercent}%`, flexGrow: 0, flexShrink: 0 }}
      >
        {left}
      </section>
      <button
        type="button"
        role="separator"
        aria-orientation="vertical"
        aria-label="Resize workspace panes"
        aria-valuemin={25}
        aria-valuemax={75}
        aria-valuenow={Math.round(leftPercent)}
        className={`split-handle ${dragging ? "is-dragging" : ""}`}
        onPointerDown={handlePointerDown}
        onKeyDown={handleKeyDown}
      />
      <section
        className="split-pane"
        aria-label="Workbench right pane"
        style={{ flex: "1 1 0%" }}
      >
        {right}
      </section>
    </div>
  );
}

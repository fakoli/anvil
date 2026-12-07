import { act, renderHook } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { useFrontierEvents } from "../api/useFrontierEvents";
import type { FrontierEventSourceLike } from "../api/useFrontierEvents";

class MockEventSource implements FrontierEventSourceLike {
  onopen: ((event: Event) => void) | null = null;
  onmessage: ((event: MessageEvent<string>) => void) | null = null;
  onerror: ((event: Event) => void) | null = null;
  closed = false;
  private listeners = new Map<string, Set<EventListener>>();

  constructor(readonly url: string) {}

  addEventListener(type: string, listener: EventListener): void {
    const bucket = this.listeners.get(type) ?? new Set<EventListener>();
    bucket.add(listener);
    this.listeners.set(type, bucket);
  }

  removeEventListener(type: string, listener: EventListener): void {
    this.listeners.get(type)?.delete(listener);
  }

  emitOpen(): void {
    this.onopen?.(new Event("open"));
  }

  emitFrontier(payload: unknown): void {
    const event = new MessageEvent("frontier", { data: JSON.stringify(payload) });
    for (const listener of this.listeners.get("frontier") ?? []) {
      listener(event);
    }
  }

  emitError(): void {
    this.onerror?.(new Event("error"));
  }

  close(): void {
    this.closed = true;
  }
}

describe("useFrontierEvents", () => {
  it("subscribes to frontier SSE events, backs off on errors, and closes on unmount", () => {
    vi.useFakeTimers();
    const sources: MockEventSource[] = [];
    const onFrontier = vi.fn();

    const { result, unmount } = renderHook(() =>
      useFrontierEvents({
        eventsUrl: "/api/v2/events",
        enabled: true,
        onFrontier,
        baseBackoffMs: 500,
        maxBackoffMs: 4000,
        createEventSource: (url) => {
          const src = new MockEventSource(url);
          sources.push(src);
          return src;
        },
      }),
    );

    expect(sources).toHaveLength(1);
    expect(result.current.status).toBe("connecting");

    act(() => {
      sources[0]?.emitOpen();
    });
    expect(result.current.status).toBe("connected");

    act(() => {
      sources[0]?.emitFrontier({
        api_version: "2.0",
        observed_at: "2026-12-07T15:00:00Z",
        repositories: [
          {
            repository_id: "0123456789abcdef01234567",
            available: true,
            event_count: 5,
            frontier_sha256: "a".repeat(64),
            size_bytes: 512,
          },
        ],
      });
    });
    expect(onFrontier).toHaveBeenCalledTimes(1);
    expect(result.current.lastEvent?.repositories[0]?.event_count).toBe(5);

    act(() => {
      sources[0]?.emitError();
    });
    expect(sources[0]?.closed).toBe(true);
    expect(result.current.status).toBe("reconnecting");
    expect(result.current.reconnectAttempt).toBe(1);

    act(() => {
      vi.advanceTimersByTime(500);
    });
    expect(sources).toHaveLength(2);

    act(() => {
      sources[1]?.emitOpen();
    });
    expect(result.current.status).toBe("connected");
    expect(result.current.reconnectAttempt).toBe(0);

    unmount();
    expect(sources[1]?.closed).toBe(true);
    expect(sources[1]?.onopen).toBeNull();
    vi.useRealTimers();
  });
});

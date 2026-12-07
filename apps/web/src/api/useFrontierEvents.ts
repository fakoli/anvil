import { useEffect, useRef, useState } from "react";
import type { FrontierEventV2 } from "./schema.generated";

export type FrontierConnectionStatus =
  | "idle"
  | "connecting"
  | "connected"
  | "reconnecting"
  | "offline";

export interface FrontierEventSourceLike {
  onopen: ((event: Event) => void) | null;
  onmessage: ((event: MessageEvent<string>) => void) | null;
  onerror: ((event: Event) => void) | null;
  addEventListener(type: string, listener: EventListener): void;
  removeEventListener(type: string, listener: EventListener): void;
  close(): void;
}

export interface UseFrontierEventsOptions {
  eventsUrl: string;
  enabled?: boolean;
  onFrontier?: (event: FrontierEventV2) => void;
  createEventSource?: (url: string) => FrontierEventSourceLike;
  baseBackoffMs?: number;
  maxBackoffMs?: number;
}

export interface UseFrontierEventsResult {
  status: FrontierConnectionStatus;
  lastEvent: FrontierEventV2 | null;
  lastEventAt: number | null;
  reconnectAttempt: number;
}

export function useFrontierEvents({
  eventsUrl,
  enabled = true,
  onFrontier,
  createEventSource,
  baseBackoffMs = 1000,
  maxBackoffMs = 15000,
}: UseFrontierEventsOptions): UseFrontierEventsResult {
  const [status, setStatus] = useState<FrontierConnectionStatus>(
    enabled ? "connecting" : "idle",
  );
  const [lastEvent, setLastEvent] = useState<FrontierEventV2 | null>(null);
  const [lastEventAt, setLastEventAt] = useState<number | null>(null);
  const [reconnectAttempt, setReconnectAttempt] = useState(0);

  const onFrontierRef = useRef(onFrontier);
  onFrontierRef.current = onFrontier;

  const factoryRef = useRef(createEventSource);
  factoryRef.current = createEventSource;

  useEffect(() => {
    if (!enabled) {
      setStatus("idle");
      setReconnectAttempt(0);
      return;
    }

    if (!factoryRef.current && typeof globalThis.EventSource === "undefined") {
      setStatus("offline");
      return;
    }

    let disposed = false;
    let attempt = 0;
    let activeSource: FrontierEventSourceLike | null = null;
    let reconnectTimer: ReturnType<typeof globalThis.setTimeout> | null = null;

    const handlePayload = (rawData: string) => {
      if (disposed || !rawData) {
        return;
      }
      try {
        const parsed = JSON.parse(rawData) as FrontierEventV2;
        if (!Array.isArray(parsed?.repositories)) {
          return;
        }
        setLastEvent(parsed);
        setLastEventAt(Date.now());
        onFrontierRef.current?.(parsed);
      } catch {
        // Ignore malformed or heartbeat comments safely.
      }
    };

    const connect = () => {
      if (disposed) {
        return;
      }
      setStatus(attempt === 0 ? "connecting" : "reconnecting");
      const source = factoryRef.current
        ? factoryRef.current(eventsUrl)
        : (new globalThis.EventSource(eventsUrl) as unknown as FrontierEventSourceLike);
      activeSource = source;

      const onNamedFrontier: EventListener = (evt) => {
        const messageEvent = evt as MessageEvent<string>;
        if (typeof messageEvent.data === "string") {
          handlePayload(messageEvent.data);
        }
      };

      source.addEventListener("frontier", onNamedFrontier);

      source.onopen = () => {
        if (disposed) {
          return;
        }
        attempt = 0;
        setReconnectAttempt(0);
        setStatus("connected");
      };

      source.onmessage = (evt) => {
        if (typeof evt.data === "string") {
          handlePayload(evt.data);
        }
      };

      source.onerror = () => {
        if (disposed) {
          return;
        }
        source.removeEventListener("frontier", onNamedFrontier);
        source.close();
        activeSource = null;
        attempt += 1;
        setReconnectAttempt(attempt);
        setStatus("reconnecting");
        const delayMs = Math.min(maxBackoffMs, baseBackoffMs * 2 ** (attempt - 1));
        reconnectTimer = globalThis.setTimeout(connect, delayMs);
      };
    };

    connect();

    return () => {
      disposed = true;
      if (reconnectTimer !== null) {
        globalThis.clearTimeout(reconnectTimer);
      }
      if (activeSource) {
        activeSource.close();
        activeSource = null;
      }
    };
  }, [eventsUrl, enabled, baseBackoffMs, maxBackoffMs]);

  return { status, lastEvent, lastEventAt, reconnectAttempt };
}

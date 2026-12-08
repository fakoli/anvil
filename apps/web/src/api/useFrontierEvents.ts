import { useEffect, useRef, useState } from "react";
import type { FrontierEventV2, ScoreJobStatusV2 } from "./schema.generated";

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

export type FrontierEventType = "hello" | "frontier" | "message";

export interface UseFrontierEventsOptions {
  eventsUrl: string;
  enabled?: boolean;
  onFrontier?: (event: FrontierEventV2, meta?: { eventType: FrontierEventType }) => void;
  onScoreJob?: (job: ScoreJobStatusV2) => void;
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
  onScoreJob,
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

  const onScoreJobRef = useRef(onScoreJob);
  onScoreJobRef.current = onScoreJob;

  const factoryRef = useRef(createEventSource);
  factoryRef.current = createEventSource;

  useEffect(() => {
    setLastEvent(null);
    setLastEventAt(null);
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
    let detachActive: (() => void) | null = null;
    let reconnectTimer: ReturnType<typeof globalThis.setTimeout> | null = null;

    const handlePayload = (rawData: string, eventType: FrontierEventType) => {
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
        onFrontierRef.current?.(parsed, { eventType });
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

      const onNamedHello: EventListener = (evt) => {
        if (disposed || activeSource !== source) {
          return;
        }
        const messageEvent = evt as MessageEvent<string>;
        if (typeof messageEvent.data === "string") {
          handlePayload(messageEvent.data, "hello");
        }
      };

      const onNamedFrontier: EventListener = (evt) => {
        if (disposed || activeSource !== source) {
          return;
        }
        const messageEvent = evt as MessageEvent<string>;
        if (typeof messageEvent.data === "string") {
          handlePayload(messageEvent.data, "frontier");
        }
      };

      const onNamedScoreJob: EventListener = (evt) => {
        if (disposed || activeSource !== source) {
          return;
        }
        const messageEvent = evt as MessageEvent<string>;
        if (typeof messageEvent.data !== "string" || !messageEvent.data) {
          return;
        }
        try {
          const parsed = JSON.parse(messageEvent.data) as ScoreJobStatusV2;
          if (typeof parsed?.job_id === "string" && typeof parsed?.state === "string") {
            onScoreJobRef.current?.(parsed);
          }
        } catch {
          // Ignore malformed score_job frames safely.
        }
      };

      let cleaned = false;
      const detachSource = (target: FrontierEventSourceLike) => {
        if (cleaned) {
          return;
        }
        cleaned = true;
        target.removeEventListener("hello", onNamedHello);
        target.removeEventListener("frontier", onNamedFrontier);
        target.removeEventListener("score_job", onNamedScoreJob);
        target.onopen = null;
        target.onmessage = null;
        target.onerror = null;
        target.close();
      };

      source.addEventListener("hello", onNamedHello);
      source.addEventListener("frontier", onNamedFrontier);
      source.addEventListener("score_job", onNamedScoreJob);

      source.onopen = () => {
        if (disposed || activeSource !== source) {
          return;
        }
        attempt = 0;
        setReconnectAttempt(0);
        setStatus("connected");
      };

      source.onmessage = (evt) => {
        if (disposed || activeSource !== source) {
          return;
        }
        if (typeof evt.data === "string") {
          handlePayload(evt.data, "message");
        }
      };

      source.onerror = () => {
        if (disposed || activeSource !== source) {
          return;
        }
        detachSource(source);
        activeSource = null;
        if (reconnectTimer !== null) {
          globalThis.clearTimeout(reconnectTimer);
          reconnectTimer = null;
        }
        attempt += 1;
        setReconnectAttempt(attempt);
        setStatus("reconnecting");
        const exponent = Math.min(30, attempt - 1);
        const delayMs = Math.min(maxBackoffMs, baseBackoffMs * 2 ** exponent);
        reconnectTimer = globalThis.setTimeout(connect, delayMs);
      };

      detachActive = () => detachSource(source);
    };

    connect();

    return () => {
      disposed = true;
      if (reconnectTimer !== null) {
        globalThis.clearTimeout(reconnectTimer);
        reconnectTimer = null;
      }
      if (detachActive) {
        detachActive();
        detachActive = null;
      }
      activeSource = null;
    };
  }, [eventsUrl, enabled, baseBackoffMs, maxBackoffMs]);

  return { status, lastEvent, lastEventAt, reconnectAttempt };
}

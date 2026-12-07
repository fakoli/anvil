import { useCallback, useEffect, useMemo, useRef, useState } from "react";

interface StoredDraftEnvelope<T> {
  baseRevision: number;
  updatedAt: string;
  value: T;
}

export function buildTaskDraftKey(repositoryId: string, prdId: string, taskId: string): string {
  return `anvil:draft:task:${repositoryId}:${prdId}:${taskId}`;
}

export function buildPrdDraftKey(repositoryId: string, prdId: string): string {
  return `anvil:draft:prd:${repositoryId}:${prdId}`;
}

function readStoredDraft<T>(key: string): StoredDraftEnvelope<T> | null {
  if (typeof window === "undefined") {
    return null;
  }
  try {
    const raw = window.localStorage.getItem(key);
    if (!raw) {
      return null;
    }
    const parsed = JSON.parse(raw) as Partial<StoredDraftEnvelope<T>>;
    if (
      parsed &&
      typeof parsed.baseRevision === "number" &&
      Number.isFinite(parsed.baseRevision) &&
      "value" in parsed
    ) {
      return {
        baseRevision: parsed.baseRevision,
        updatedAt: typeof parsed.updatedAt === "string" ? parsed.updatedAt : "",
        value: parsed.value as T,
      };
    }
  } catch {
    // Ignore storage read/JSON errors gracefully.
  }
  return null;
}

function writeStoredDraft<T>(key: string, envelope: StoredDraftEnvelope<T>): void {
  if (typeof window === "undefined") {
    return;
  }
  try {
    window.localStorage.setItem(key, JSON.stringify(envelope));
  } catch {
    // Ignore storage quota or private-mode errors gracefully.
  }
}

function removeStoredDraft(key: string): void {
  if (typeof window === "undefined") {
    return;
  }
  try {
    window.localStorage.removeItem(key);
  } catch {
    // Ignore storage errors gracefully.
  }
}

export interface UseLocalDraftOptions<T> {
  storageKey: string;
  serverRevision: number;
  serverValue: T;
  isEqual?: (a: T, b: T) => boolean;
}

export interface UseLocalDraftResult<T> {
  value: T;
  dirty: boolean;
  hasSavedDraft: boolean;
  draftBaseRevision: number;
  staleAgainstRevision: number | null;
  setValue: (next: T | ((prev: T) => T)) => void;
  discardDraft: () => void;
  markSavedRevision: (newRevision: number, savedValue: T) => void;
}

function defaultEqual<T>(a: T, b: T): boolean {
  return JSON.stringify(a) === JSON.stringify(b);
}

export function useLocalDraft<T>({
  storageKey,
  serverRevision,
  serverValue,
  isEqual = defaultEqual,
}: UseLocalDraftOptions<T>): UseLocalDraftResult<T> {
  const initialStored = useMemo(() => readStoredDraft<T>(storageKey), [storageKey]);

  const [value, setLocalValue] = useState<T>(() =>
    initialStored ? initialStored.value : serverValue,
  );
  const [hasSavedDraft, setHasSavedDraft] = useState<boolean>(() => initialStored !== null);
  const [draftBaseRevision, setDraftBaseRevision] = useState<number>(() =>
    initialStored ? initialStored.baseRevision : serverRevision,
  );

  const prevKeyRef = useRef<string>(storageKey);
  const prevServerRevisionRef = useRef<number>(serverRevision);
  const valueRef = useRef<T>(value);
  valueRef.current = value;
  const serverValueRef = useRef<T>(serverValue);
  serverValueRef.current = serverValue;
  const baseRevisionRef = useRef<number>(draftBaseRevision);
  baseRevisionRef.current = draftBaseRevision;

  useEffect(() => {
    const stored = readStoredDraft<T>(storageKey);
    if (prevKeyRef.current !== storageKey) {
      prevKeyRef.current = storageKey;
      prevServerRevisionRef.current = serverRevision;
      if (stored) {
        valueRef.current = stored.value;
        baseRevisionRef.current = stored.baseRevision;
        setLocalValue(stored.value);
        setHasSavedDraft(true);
        setDraftBaseRevision(stored.baseRevision);
      } else {
        valueRef.current = serverValue;
        baseRevisionRef.current = serverRevision;
        setLocalValue(serverValue);
        setHasSavedDraft(false);
        setDraftBaseRevision(serverRevision);
      }
      return;
    }

    if (prevServerRevisionRef.current !== serverRevision || !stored) {
      prevServerRevisionRef.current = serverRevision;
      if (!stored) {
        valueRef.current = serverValue;
        baseRevisionRef.current = serverRevision;
        setLocalValue(serverValue);
        setHasSavedDraft(false);
        setDraftBaseRevision(serverRevision);
      }
    }
  }, [storageKey, serverRevision, serverValue]);

  const setValue = useCallback(
    (next: T | ((prev: T) => T)) => {
      const resolved =
        typeof next === "function" ? (next as (p: T) => T)(valueRef.current) : next;
      valueRef.current = resolved;
      setLocalValue(resolved);

      if (isEqual(resolved, serverValueRef.current)) {
        removeStoredDraft(storageKey);
        baseRevisionRef.current = serverRevision;
        setHasSavedDraft(false);
        setDraftBaseRevision(serverRevision);
      } else {
        const nextBaseRevision = hasSavedDraft ? baseRevisionRef.current : serverRevision;
        baseRevisionRef.current = nextBaseRevision;
        writeStoredDraft(storageKey, {
          baseRevision: nextBaseRevision,
          updatedAt: new Date().toISOString(),
          value: resolved,
        });
        setHasSavedDraft(true);
        setDraftBaseRevision(nextBaseRevision);
      }
    },
    [storageKey, serverRevision, hasSavedDraft, isEqual],
  );

  const discardDraft = useCallback(() => {
    removeStoredDraft(storageKey);
    valueRef.current = serverValueRef.current;
    baseRevisionRef.current = serverRevision;
    setLocalValue(serverValueRef.current);
    setHasSavedDraft(false);
    setDraftBaseRevision(serverRevision);
  }, [storageKey, serverRevision]);

  const markSavedRevision = useCallback(
    (newRevision: number, savedValue: T) => {
      removeStoredDraft(storageKey);
      valueRef.current = savedValue;
      baseRevisionRef.current = newRevision;
      prevServerRevisionRef.current = newRevision;
      setLocalValue(savedValue);
      setHasSavedDraft(false);
      setDraftBaseRevision(newRevision);
    },
    [storageKey],
  );

  const dirty = hasSavedDraft || !isEqual(value, serverValue);
  const staleAgainstRevision =
    hasSavedDraft && draftBaseRevision !== serverRevision ? draftBaseRevision : null;

  return {
    value,
    dirty,
    hasSavedDraft,
    draftBaseRevision,
    staleAgainstRevision,
    setValue,
    discardDraft,
    markSavedRevision,
  };
}

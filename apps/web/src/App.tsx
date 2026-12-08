import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { AnvilApiClient, ApiV2ClientError } from "./api/client";
import type {
  ActionConfirmation,
  BundleCheckpointOutcomeV2,
  BundleCheckpointPreviewRequestV2,
  BundleCreatePreviewRequestV2,
  BundlesResponseV2,
  CatalogResponseV2,
  ConflictsResponseV2,
  ExecutionOptions,
  ExecutionPreviewResponseV2,
  ExecutionStatusResponseV2,
  FrontierEventV2,
  GlobalSettingsResponseV2,
  InboxResponseV2,
  MergeCheckResponseV2,
  PrdActionPreviewRequestV2,
  PrdCreatePreviewRequestV2,
  PrdDocumentResponseV2,
  PrdReviseRequestV2,
  RepositoryOpenResponseV2,
  RepositorySnapshotResponseV2,
  RepositorySummaryV2,
  ScoreJobStatusV2,
  ScorePreviewRequestV2,
  TaskInspectionResponseV2,
  TaskReviseRequestV2,
} from "./api/schema.generated";
import { parseSnapshotData } from "./api/snapshotTypes";
import type { TaskEntry, WorkflowActionEntry } from "./api/snapshotTypes";
import { useFrontierEvents } from "./api/useFrontierEvents";
import type { UseFrontierEventsOptions } from "./api/useFrontierEvents";
import { ActionConfirmModal } from "./components/ActionConfirmModal";
import type { ConfirmModalPreview } from "./components/ActionConfirmModal";
import { BundlesLens } from "./components/BundlesLens";
import { CasConfirmModal } from "./components/CasConfirmModal";
import type { CasConflictState } from "./components/CasConfirmModal";
import { ClaimsLens } from "./components/ClaimsLens";
import { CommandPalette } from "./components/CommandPalette";
import type { CommandPaletteItem } from "./components/CommandPalette";
import { CreatePrdModal } from "./components/CreatePrdModal";
import { EventFrontierLens } from "./components/EventFrontierLens";
import { HostDiagnosticsModal } from "./components/HostDiagnosticsModal";
import { HostManagerModal } from "./components/HostManagerModal";
import type { HostSaveInput } from "./components/HostManagerModal";
import { LeftPane } from "./components/LeftPane";
import { NavigationRail } from "./components/NavigationRail";
import type { WorkbenchLens } from "./components/NavigationRail";
import { OpenRepositoryModal } from "./components/OpenRepositoryModal";
import { PrdEditor } from "./components/PrdEditor";
import { ReviewInbox } from "./components/ReviewInbox";
import { ScoreModal } from "./components/ScoreModal";
import { SettingsModal } from "./components/SettingsModal";
import { SplitPane } from "./components/SplitPane";
import { TaskEditor } from "./components/TaskEditor";
import {
  getActiveHost,
  loadHostStore,
  mergeGatewayHosts,
  removeHostProfile,
  saveHostStore,
  selectActiveHost,
  upsertHostProfile,
} from "./state/hosts";
import type { HostStoreState, HostTokenMap } from "./state/hosts";
import { useTheme } from "./theme/useTheme";

export interface AppProps {
  client?: AnvilApiClient;
  createEventSource?: UseFrontierEventsOptions["createEventSource"];
}

type RightMode =
  | { kind: "task"; prdId: string; taskId: string }
  | { kind: "prd"; prdId: string }
  | null;

type PendingModal =
  | { kind: "task"; repoId: string; prdId: string; taskId: string; preview: ConfirmModalPreview }
  | {
      kind: "prd_action";
      repoId: string;
      prdId: string;
      action: PrdActionPreviewRequestV2;
      preview: ConfirmModalPreview;
    }
  | { kind: "bundle"; repoId: string; bundleId: string; preview: ConfirmModalPreview }
  | { kind: "bundle_create"; repoId: string; bundleId: string; preview: ConfirmModalPreview }
  | { kind: "bundle_checkpoint"; repoId: string; bundleId: string; preview: ConfirmModalPreview }
  | { kind: "prd_create"; repoId: string; prdId: string; preview: ConfirmModalPreview }
  | { kind: "score"; repoId: string; preview: ConfirmModalPreview }
  | { kind: "plan"; repoId: string; prdId: string; preview: ConfirmModalPreview }
  | { kind: "review_tasks"; repoId: string; prdId: string; preview: ConfirmModalPreview }
  | {
      kind: "claim_renew";
      repoId: string;
      prdId: string;
      taskId: string;
      preview: ConfirmModalPreview;
    }
  | {
      kind: "execution";
      repoId: string;
      prdId: string;
      taskId: string;
      preview: ExecutionPreviewResponseV2;
    }
  | {
      kind: "execution_metadata";
      repoId: string;
      prdId: string;
      taskId: string;
      preview: ExecutionPreviewResponseV2;
    };

interface PendingJump {
  repoId: string;
  prdId: string;
  taskId?: string;
}

function formatError(err: unknown, fallback: string): string {
  if (err instanceof ApiV2ClientError) {
    return `${err.code}: ${err.message}`;
  }
  return err instanceof Error ? err.message : fallback;
}

export function App({ client: providedClient, createEventSource }: AppProps) {
  const [hostStore, setHostStore] = useState<HostStoreState>(() => loadHostStore());
  const [hostTokens, setHostTokens] = useState<HostTokenMap>({});
  const [hasSwitchedHost, setHasSwitchedHost] = useState<boolean>(false);
  const [hostSwitchEpoch, setHostSwitchEpoch] = useState<number>(0);
  const [hostManagerOpen, setHostManagerOpen] = useState<boolean>(false);
  const [hostDiagnosticsOpen, setHostDiagnosticsOpen] = useState<boolean>(false);

  const activeHost = useMemo(() => getActiveHost(hostStore), [hostStore]);
  const activeHostToken = hostTokens[activeHost.id] ?? null;

  const client = useMemo(() => {
    if (providedClient && !hasSwitchedHost) {
      return providedClient;
    }
    return new AnvilApiClient({
      baseUrl: activeHost.baseUrl,
      bearerToken: activeHostToken,
      fetchImpl: providedClient?.getFetchImpl(),
    });
  }, [providedClient, hasSwitchedHost, activeHost.baseUrl, activeHostToken, hostSwitchEpoch]);
  const { resolvedTheme, toggleTheme } = useTheme();

  const [catalog, setCatalog] = useState<CatalogResponseV2 | null>(null);
  const [inbox, setInbox] = useState<InboxResponseV2 | null>(null);
  const [hostSettings, setHostSettings] = useState<GlobalSettingsResponseV2 | null>(null);
  const [selectedRepoId, setSelectedRepoId] = useState<string | null>(null);
  const [selectedPrdId, setSelectedPrdId] = useState<string | null>(null);
  const [rightMode, setRightMode] = useState<RightMode>(null);
  const [activeLens, setActiveLens] = useState<WorkbenchLens>("workbench");
  const [boardExpanded, setBoardExpanded] = useState<boolean>(false);

  const [snapshot, setSnapshot] = useState<RepositorySnapshotResponseV2 | null>(null);
  const [taskInspection, setTaskInspection] = useState<TaskInspectionResponseV2 | null>(null);
  const [prdDocument, setPrdDocument] = useState<PrdDocumentResponseV2 | null>(null);
  const [bundles, setBundles] = useState<BundlesResponseV2 | null>(null);
  const [conflicts, setConflicts] = useState<ConflictsResponseV2 | null>(null);
  const [frontierLog, setFrontierLog] = useState<FrontierEventV2[]>([]);

  const [loading, setLoading] = useState<boolean>(true);
  const [snapshotLoading, setSnapshotLoading] = useState<boolean>(false);
  const [bundlesLoading, setBundlesLoading] = useState<boolean>(false);
  const [conflictsLoading, setConflictsLoading] = useState<boolean>(false);
  const [rightLoading, setRightLoading] = useState<boolean>(false);
  const [noticeBanner, setNoticeBanner] = useState<string | null>(null);

  const [pendingModal, setPendingModal] = useState<PendingModal | null>(null);
  const [modalBusy, setModalBusy] = useState<boolean>(false);
  const [modalRetryBlocked, setModalRetryBlocked] = useState<boolean>(false);
  const [modalError, setModalError] = useState<string | null>(null);
  const [savingRevision, setSavingRevision] = useState<boolean>(false);
  const [casConflict, setCasConflict] = useState<CasConflictState | null>(null);
  const [casLoading, setCasLoading] = useState<boolean>(false);
  const [paletteOpen, setPaletteOpen] = useState<boolean>(false);
  const [settingsOpen, setSettingsOpen] = useState<boolean>(false);
  const [scoreModalOpen, setScoreModalOpen] = useState<boolean>(false);
  const [createPrdModalOpen, setCreatePrdModalOpen] = useState<boolean>(false);
  const [openRepoModalOpen, setOpenRepoModalOpen] = useState<boolean>(false);
  const [scoreJobsByRepoId, setScoreJobsByRepoId] = useState<Record<string, ScoreJobStatusV2[]>>(
    {},
  );
  const [bundleCheckpointsByRepoId, setBundleCheckpointsByRepoId] = useState<
    Record<string, Record<string, BundleCheckpointOutcomeV2>>
  >({});
  const [executionByTaskKey, setExecutionByTaskKey] = useState<
    Record<string, ExecutionStatusResponseV2>
  >({});
  const [executionMetadataByRepoId, setExecutionMetadataByRepoId] = useState<
    Record<string, ExecutionStatusResponseV2>
  >({});
  const [mergeCheckByTaskKey, setMergeCheckByTaskKey] = useState<
    Record<string, MergeCheckResponseV2>
  >({});
  const [mergeCheckLoadingByTaskKey, setMergeCheckLoadingByTaskKey] = useState<
    Record<string, boolean>
  >({});
  const [mergeCheckErrorByTaskKey, setMergeCheckErrorByTaskKey] = useState<
    Record<string, string>
  >({});

  const [errors, setErrors] = useState<{
    catalog?: string;
    inbox?: string;
    snapshot?: string;
    right?: string;
    bundles?: string;
    conflicts?: string;
  }>({});
  const [refreshTick, setRefreshTick] = useState(0);
  const [bundlesAfterCursor, setBundlesAfterCursor] = useState<string | undefined>(undefined);

  const bootstrapSeqRef = useRef(0);
  const selectionSeqRef = useRef(0);
  const inboxSeqRef = useRef(0);
  const settingsSeqRef = useRef(0);
  const rightSeqRef = useRef(0);
  const bundlesSeqRef = useRef(0);
  const conflictsSeqRef = useRef(0);
  const mergeCheckSeqRef = useRef(0);
  const scoreJobsSeqRef = useRef(0);
  const scoreJobsByRepoRef = useRef<Record<string, ScoreJobStatusV2[]>>({});
  scoreJobsByRepoRef.current = scoreJobsByRepoId;
  const previewSeqRef = useRef(0);
  const saveSeqRef = useRef(0);
  const casEpochRef = useRef(0);
  const modalEpochRef = useRef(0);
  const modalBusyRef = useRef(false);
  const savingRevisionRef = useRef(false);
  const loadedSnapshotRepoIdRef = useRef<string | null>(null);
  const loadedRightKeyRef = useRef<string | null>(null);
  const lastRepoSigsRef = useRef<Record<string, string> | null>(null);
  const catalogRepoIdsRef = useRef<string>("");
  const selectedRepoIdRef = useRef<string | null>(null);
  selectedRepoIdRef.current = selectedRepoId;
  catalogRepoIdsRef.current = (catalog?.repositories ?? [])
    .map((repo) => repo.id)
    .sort()
    .join(",");
  const hiddenAtRef = useRef<number | null>(null);
  const pendingJumpRef = useRef<PendingJump | null>(null);
  const casLatestTaskRef = useRef<TaskInspectionResponseV2 | null>(null);
  const casLatestPrdRef = useRef<PrdDocumentResponseV2 | null>(null);
  const taskCasHandlersRef = useRef<{
    getRetryRequest: (latest: TaskInspectionResponseV2) => {
      request: TaskReviseRequestV2;
      localSummary: string;
      applySaved: (updated: TaskInspectionResponseV2) => void;
    };
    adoptServer: (latest: TaskInspectionResponseV2) => void;
  } | null>(null);
  const prdCasHandlersRef = useRef<{
    getRetryRequest: (latest: PrdDocumentResponseV2) => {
      request: PrdReviseRequestV2;
      localSummary: string;
      applySaved: (updated: PrdDocumentResponseV2) => void;
    };
    adoptServer: (latest: PrdDocumentResponseV2) => void;
  } | null>(null);

  const errorMessage =
    errors.catalog ?? errors.snapshot ?? errors.right ?? errors.bundles ?? errors.inbox ?? null;

  const refreshInbox = useCallback(
    async (signal?: AbortSignal) => {
      const seq = ++inboxSeqRef.current;
      try {
        const nextInbox = await client.getInbox({ signal });
        if (!signal?.aborted && seq === inboxSeqRef.current) {
          setInbox(nextInbox);
          setErrors((prev) => (prev.inbox === undefined ? prev : { ...prev, inbox: undefined }));
        }
      } catch (err) {
        if (
          signal?.aborted ||
          seq !== inboxSeqRef.current ||
          (err as { name?: string })?.name === "AbortError"
        ) {
          return;
        }
        const message = formatError(err, "Failed to load review inbox.");
        setErrors((prev) => ({ ...prev, inbox: message }));
      }
    },
    [client],
  );

  const refreshHostSettings = useCallback(
    async (signal?: AbortSignal) => {
      const seq = ++settingsSeqRef.current;
      try {
        const nextSettings = await client.getSettings({ signal });
        if (
          !signal?.aborted &&
          seq === settingsSeqRef.current &&
          nextSettings &&
          typeof nextSettings === "object" &&
          typeof nextSettings.config_digest === "string"
        ) {
          setHostSettings(nextSettings);
        }
      } catch {
        // Best-effort preload; SettingsModal displays explicit errors if opened.
      }
    },
    [client],
  );

  const loadBootstrap = useCallback(
    async (signal?: AbortSignal) => {
      const seq = ++bootstrapSeqRef.current;
      try {
        const nextCatalog = await client.getCatalog({ signal });
        if (signal?.aborted || seq !== bootstrapSeqRef.current) {
          return;
        }
        setCatalog(nextCatalog);
        setSelectedRepoId((current) => {
          if (current && nextCatalog.repositories.some((repo) => repo.id === current)) {
            return current;
          }
          const firstWritable = nextCatalog.repositories.find((repo) => repo.writable);
          return firstWritable?.id ?? nextCatalog.repositories[0]?.id ?? null;
        });
        setErrors((prev) => (prev.catalog === undefined ? prev : { ...prev, catalog: undefined }));
      } catch (err) {
        if (
          signal?.aborted ||
          seq !== bootstrapSeqRef.current ||
          (err as { name?: string })?.name === "AbortError"
        ) {
          return;
        }
        const message = formatError(err, "Failed to load Anvil catalog.");
        setErrors((prev) => ({ ...prev, catalog: message }));
        return;
      } finally {
        if (!signal?.aborted && seq === bootstrapSeqRef.current) {
          setLoading(false);
        }
      }
      await Promise.all([refreshInbox(signal), refreshHostSettings(signal)]);
    },
    [client, refreshInbox, refreshHostSettings],
  );

  useEffect(() => {
    const controller = new AbortController();
    const originClient = new AnvilApiClient({
      baseUrl: "",
      fetchImpl: providedClient?.getFetchImpl(),
    });
    void originClient
      .getHosts({ signal: controller.signal })
      .then((directory) => {
        if (
          controller.signal.aborted ||
          !directory ||
          directory.schema_id !== "anvil.api.v2.hosts" ||
          !directory.local ||
          typeof directory.local.label !== "string" ||
          (directory.remote_hosts !== undefined && !Array.isArray(directory.remote_hosts))
        ) {
          return;
        }
        setHostStore((prev) => {
          const merged = mergeGatewayHosts(prev, directory);
          if (merged === prev) {
            return prev;
          }
          return saveHostStore(merged);
        });
      })
      .catch(() => {
        // Optional gateway discovery; standalone/older controllers omit /api/v2/hosts.
      });
    return () => controller.abort();
  }, [providedClient]);

  useEffect(() => {
    const controller = new AbortController();
    void loadBootstrap(controller.signal);
    return () => controller.abort();
  }, [loadBootstrap]);

  useEffect(() => {
    if (refreshTick === 0) {
      return;
    }
    const controller = new AbortController();
    void refreshInbox(controller.signal);
    return () => controller.abort();
  }, [refreshTick, refreshInbox]);

  const parsedSnapshot = useMemo(
    () => (snapshot ? parseSnapshotData(snapshot.snapshot, snapshot.workflow) : null),
    [snapshot],
  );

  useEffect(() => {
    if (!selectedRepoId) {
      loadedSnapshotRepoIdRef.current = null;
      setSnapshot(null);
      setSnapshotLoading(false);
      return;
    }
    const seq = ++selectionSeqRef.current;
    const controller = new AbortController();
    const isInitialRepoLoad = loadedSnapshotRepoIdRef.current !== selectedRepoId;
    if (isInitialRepoLoad) {
      loadedSnapshotRepoIdRef.current = null;
      setSnapshot(null);
      setSnapshotLoading(true);
    }

    void client
      .getRepositorySnapshot(selectedRepoId, { signal: controller.signal })
      .then((nextSnapshot) => {
        if (controller.signal.aborted || seq !== selectionSeqRef.current) {
          return;
        }
        loadedSnapshotRepoIdRef.current = selectedRepoId;
        setSnapshot(nextSnapshot);
        setSnapshotLoading(false);
        setErrors((prev) => (prev.snapshot === undefined ? prev : { ...prev, snapshot: undefined }));

        const parsed = parseSnapshotData(nextSnapshot.snapshot, nextSnapshot.workflow);
        const jump = pendingJumpRef.current;
        if (jump && jump.repoId === selectedRepoId) {
          pendingJumpRef.current = null;
          setSelectedPrdId(jump.prdId);
          setRightMode(
            jump.taskId
              ? { kind: "task", prdId: jump.prdId, taskId: jump.taskId }
              : { kind: "prd", prdId: jump.prdId },
          );
          return;
        }

        setSelectedPrdId((cur) => {
          if (cur && parsed.prds.some((prd) => prd.prd_id === cur)) {
            return cur;
          }
          return (
            parsed.prds.find((prd) => prd.prd_id === "default")?.prd_id ??
            parsed.prds[0]?.prd_id ??
            null
          );
        });
      })
      .catch((err) => {
        if (controller.signal.aborted || seq !== selectionSeqRef.current) {
          return;
        }
        if (pendingJumpRef.current?.repoId === selectedRepoId) {
          pendingJumpRef.current = null;
        }
        if (isInitialRepoLoad) {
          loadedSnapshotRepoIdRef.current = null;
          setSnapshot(null);
        }
        setSnapshotLoading(false);
        const message = formatError(err, "Failed to load repository snapshot.");
        setErrors((prev) => ({ ...prev, snapshot: message }));
      });

    return () => controller.abort();
  }, [client, selectedRepoId, refreshTick]);

  // Right-pane inspection / PRD fetch
  useEffect(() => {
    if (!selectedRepoId || !rightMode) {
      loadedRightKeyRef.current = null;
      setTaskInspection(null);
      setPrdDocument(null);
      setRightLoading(false);
      return;
    }
    const targetKey =
      rightMode.kind === "task"
        ? `${selectedRepoId}:task:${rightMode.prdId}:${rightMode.taskId}`
        : `${selectedRepoId}:prd:${rightMode.prdId}`;
    const isSameTargetRefresh = loadedRightKeyRef.current === targetKey;

    const seq = ++rightSeqRef.current;
    const controller = new AbortController();
    if (!isSameTargetRefresh) {
      loadedRightKeyRef.current = null;
      setTaskInspection(null);
      setPrdDocument(null);
      setRightLoading(true);
    }

    if (rightMode.kind === "task") {
      void client
        .getTaskInspection(selectedRepoId, rightMode.prdId, rightMode.taskId, {
          signal: controller.signal,
        })
        .then((nextInspection) => {
          if (controller.signal.aborted || seq !== rightSeqRef.current) {
            return;
          }
          loadedRightKeyRef.current = targetKey;
          setPrdDocument(null);
          setTaskInspection(nextInspection);
          setRightLoading(false);
          setErrors((prev) => (prev.right === undefined ? prev : { ...prev, right: undefined }));
        })
        .catch((err) => {
          if (controller.signal.aborted || seq !== rightSeqRef.current) {
            return;
          }
          if (!isSameTargetRefresh) {
            loadedRightKeyRef.current = null;
            setTaskInspection(null);
            setPrdDocument(null);
          }
          setRightLoading(false);
          setErrors((prev) => ({ ...prev, right: formatError(err, "Failed to load task.") }));
        });
    } else {
      void client
        .getPrdDocument(selectedRepoId, rightMode.prdId, { signal: controller.signal })
        .then((nextPrd) => {
          if (controller.signal.aborted || seq !== rightSeqRef.current) {
            return;
          }
          loadedRightKeyRef.current = targetKey;
          setTaskInspection(null);
          setPrdDocument(nextPrd);
          setRightLoading(false);
          setErrors((prev) => (prev.right === undefined ? prev : { ...prev, right: undefined }));
        })
        .catch((err) => {
          if (controller.signal.aborted || seq !== rightSeqRef.current) {
            return;
          }
          if (!isSameTargetRefresh) {
            loadedRightKeyRef.current = null;
            setTaskInspection(null);
            setPrdDocument(null);
          }
          setRightLoading(false);
          setErrors((prev) => ({ ...prev, right: formatError(err, "Failed to load PRD.") }));
        });
    }

    return () => controller.abort();
  }, [client, selectedRepoId, rightMode, refreshTick]);

  // Bundles lens fetch
  useEffect(() => {
    if (activeLens !== "bundles" || !selectedRepoId) {
      return;
    }
    const seq = ++bundlesSeqRef.current;
    const controller = new AbortController();
    setBundlesLoading(true);
    void client
      .listBundles(
        selectedRepoId,
        bundlesAfterCursor ? { after_bundle_id: bundlesAfterCursor } : undefined,
        { signal: controller.signal },
      )
      .then((nextBundles) => {
        if (controller.signal.aborted || seq !== bundlesSeqRef.current) {
          return;
        }
        setBundles(nextBundles);
        setBundlesLoading(false);
        setErrors((prev) => (prev.bundles === undefined ? prev : { ...prev, bundles: undefined }));
      })
      .catch((err) => {
        if (controller.signal.aborted || seq !== bundlesSeqRef.current) {
          return;
        }
        setBundlesLoading(false);
        setErrors((prev) => ({ ...prev, bundles: formatError(err, "Failed to load bundles.") }));
      });
    return () => controller.abort();
  }, [client, activeLens, selectedRepoId, bundlesAfterCursor, refreshTick]);

  // Claims & Conflicts lens fetch
  useEffect(() => {
    if (activeLens !== "claims" || !selectedRepoId) {
      return;
    }
    const seq = ++conflictsSeqRef.current;
    const controller = new AbortController();
    setConflictsLoading(true);
    void client
      .getConflicts(
        selectedRepoId,
        selectedPrdId ? { prd_id: selectedPrdId } : undefined,
        { signal: controller.signal },
      )
      .then((nextConflicts) => {
        if (controller.signal.aborted || seq !== conflictsSeqRef.current) {
          return;
        }
        setConflicts(nextConflicts);
        setConflictsLoading(false);
        setErrors((prev) =>
          prev.conflicts === undefined ? prev : { ...prev, conflicts: undefined },
        );
      })
      .catch((err) => {
        if (controller.signal.aborted || seq !== conflictsSeqRef.current) {
          return;
        }
        setConflictsLoading(false);
        setErrors((prev) => ({
          ...prev,
          conflicts: formatError(err, "Failed to load active claims and conflicts."),
        }));
      });
    return () => controller.abort();
  }, [client, activeLens, selectedRepoId, selectedPrdId, refreshTick]);

  const upsertScoreJob = useCallback((repoId: string, job: ScoreJobStatusV2) => {
    const existingList = scoreJobsByRepoRef.current[repoId] ?? [];
    const prior = existingList.find((item) => item.job_id === job.job_id);
    const nextList = [job, ...existingList.filter((item) => item.job_id !== job.job_id)].slice(0, 20);
    setScoreJobsByRepoId((prev) => ({
      ...prev,
      [repoId]: [job, ...(prev[repoId] ?? []).filter((item) => item.job_id !== job.job_id)].slice(
        0,
        20,
      ),
    }));
    if (prior?.state !== job.state) {
      if (job.state === "succeeded") {
        setRefreshTick((t) => t + 1);
        setNoticeBanner(
          `Score job ${job.job_id} finished (${job.scored_count ?? 0} task(s) scored).`,
        );
      } else if (job.state === "failed") {
        setNoticeBanner(
          `Score job ${job.job_id} failed: ${job.error_message ?? job.error_code ?? "error"}`,
        );
      }
    }
    scoreJobsByRepoRef.current = { ...scoreJobsByRepoRef.current, [repoId]: nextList };
  }, []);

  const mergeSyncedScoreJobs = useCallback((repoId: string, jobs: ScoreJobStatusV2[]) => {
    setScoreJobsByRepoId((prev) => {
      const existing = prev[repoId] ?? [];
      const merged = [...jobs];
      for (const local of existing) {
        if (!merged.some((item) => item.job_id === local.job_id)) {
          merged.push(local);
        }
      }
      const next = merged.slice(0, 20);
      if (
        existing.length === next.length &&
        existing.every((item, idx) => {
          const candidate = next[idx];
          return (
            candidate !== undefined &&
            item.job_id === candidate.job_id &&
            item.state === candidate.state &&
            item.scored_count === candidate.scored_count &&
            item.finished_at === candidate.finished_at &&
            (item.expansion_queue?.length ?? 0) === (candidate.expansion_queue?.length ?? 0)
          );
        })
      ) {
        return prev;
      }
      return { ...prev, [repoId]: next };
    });
  }, []);

  const scoreSelectedTask = useMemo(
    () =>
      rightMode?.kind === "task" ? { prdId: rightMode.prdId, taskId: rightMode.taskId } : null,
    [rightMode],
  );

  const handleSyncScoreJobs = useCallback(
    (jobs: ScoreJobStatusV2[]) => {
      if (selectedRepoId) {
        mergeSyncedScoreJobs(selectedRepoId, jobs);
      }
    },
    [selectedRepoId, mergeSyncedScoreJobs],
  );

  const activeRepoScoreJobs = selectedRepoId ? (scoreJobsByRepoId[selectedRepoId] ?? []) : [];
  const hasRunningScoreJob = activeRepoScoreJobs.some(
    (job) => job.state === "queued" || job.state === "running",
  );

  // Poll active background score jobs until terminal state (alongside score_job SSE frames)
  useEffect(() => {
    if (!selectedRepoId || !hasRunningScoreJob) {
      return;
    }
    const repoId = selectedRepoId;
    const seq = scoreJobsSeqRef.current;
    const controller = new AbortController();

    const pollPending = () => {
      const pending = (scoreJobsByRepoRef.current[repoId] ?? []).filter(
        (job) => job.state === "queued" || job.state === "running",
      );
      for (const job of pending) {
        void client
          .getScoreJob(repoId, job.job_id, { signal: controller.signal })
          .then((updated) => {
            if (controller.signal.aborted || seq !== scoreJobsSeqRef.current) {
              return;
            }
            upsertScoreJob(repoId, updated);
          })
          .catch(() => {
            // Keep polling on transient errors; SSE or next poll will refresh.
          });
      }
    };

    const timer = window.setInterval(pollPending, 600);
    return () => {
      controller.abort();
      window.clearInterval(timer);
    };
  }, [client, selectedRepoId, hasRunningScoreJob, upsertScoreJob]);

  const eventsUrl = useMemo(() => client.getEventsUrl(), [client]);
  const frontier = useFrontierEvents({
    eventsUrl,
    enabled: catalog !== null,
    createEventSource,
    onFrontier: (event, meta) => {
      setFrontierLog((prev) => [event, ...prev].slice(0, 30));
      const nextSigs: Record<string, string> = {};
      for (const repo of event.repositories) {
        nextSigs[repo.repository_id] = JSON.stringify([
          repo.available,
          repo.event_count ?? null,
          repo.frontier_sha256 ?? null,
          repo.size_bytes ?? null,
          repo.state_revision_tag ?? null,
        ]);
      }
      const incomingIds = event.repositories
        .map((repo) => repo.repository_id)
        .sort()
        .join(",");
      const catalogChanged =
        catalogRepoIdsRef.current !== "" && incomingIds !== catalogRepoIdsRef.current;

      const prevSigs = lastRepoSigsRef.current;
      lastRepoSigsRef.current = nextSigs;

      if (catalogChanged) {
        const seq = ++bootstrapSeqRef.current;
        void client
          .getCatalog()
          .then((nextCatalog) => {
            if (seq !== bootstrapSeqRef.current) {
              return;
            }
            setCatalog(nextCatalog);
            setSelectedRepoId((current) => {
              if (current && nextCatalog.repositories.some((repo) => repo.id === current)) {
                return current;
              }
              const firstWritable = nextCatalog.repositories.find((repo) => repo.writable);
              return firstWritable?.id ?? nextCatalog.repositories[0]?.id ?? null;
            });
            setRefreshTick((count) => count + 1);
          })
          .catch(() => {
            // Keep running; next tick or manual refresh recovers.
          });
        return;
      }

      if (prevSigs === null) {
        if (meta?.eventType === "hello") {
          return;
        }
        const activeRepoId = selectedRepoIdRef.current;
        if (activeRepoId !== null && loadedSnapshotRepoIdRef.current === activeRepoId) {
          setRefreshTick((count) => count + 1);
        } else {
          void refreshInbox();
        }
        return;
      }

      const changedIds: string[] = [];
      for (const [repoId, sig] of Object.entries(nextSigs)) {
        if (prevSigs[repoId] !== sig) {
          changedIds.push(repoId);
        }
      }
      for (const repoId of Object.keys(prevSigs)) {
        if (!(repoId in nextSigs)) {
          changedIds.push(repoId);
        }
      }
      if (changedIds.length === 0) {
        return;
      }

      const activeRepoId = selectedRepoIdRef.current;
      if (
        activeRepoId !== null &&
        changedIds.includes(activeRepoId) &&
        loadedSnapshotRepoIdRef.current === activeRepoId
      ) {
        setRefreshTick((count) => count + 1);
      } else {
        void refreshInbox();
      }
    },
    onScoreJob: (job) => {
      upsertScoreJob(job.repository_id, job);
    },
  });

  const handleManualRefresh = useCallback(() => {
    const seq = ++bootstrapSeqRef.current;
    void client
      .getCatalog()
      .then((nextCatalog) => {
        if (seq !== bootstrapSeqRef.current) {
          return;
        }
        setCatalog(nextCatalog);
        setErrors((prev) => (prev.catalog === undefined ? prev : { ...prev, catalog: undefined }));
      })
      .catch(() => {
        // Keep active view visible; refreshTick below also retries snapshot/inbox.
      });
    setRefreshTick((count) => count + 1);
    if (selectedRepoIdRef.current === null) {
      void refreshInbox();
    }
  }, [client, refreshInbox]);

  useEffect(() => {
    const onVisibilityChange = () => {
      if (document.hidden) {
        hiddenAtRef.current = Date.now();
        return;
      }
      const hiddenAt = hiddenAtRef.current;
      hiddenAtRef.current = null;
      if (hiddenAt !== null && Date.now() - hiddenAt > 3000) {
        handleManualRefresh();
      }
    };
    document.addEventListener("visibilitychange", onVisibilityChange);
    return () => document.removeEventListener("visibilitychange", onVisibilityChange);
  }, [handleManualRefresh]);

  useEffect(() => {
    if (
      catalog === null ||
      (frontier.status !== "reconnecting" && frontier.status !== "offline")
    ) {
      return;
    }
    const timer = window.setInterval(() => {
      handleManualRefresh();
    }, 5000);
    return () => window.clearInterval(timer);
  }, [catalog, frontier.status, handleManualRefresh]);

  const repositories = catalog?.repositories ?? [];
  const selectedRepo = repositories.find((repo) => repo.id === selectedRepoId) ?? null;
  const repoLabelsById = useMemo(
    () => Object.fromEntries(repositories.map((repo) => [repo.id, repo.label])),
    [repositories],
  );
  const pendingCount =
    (inbox?.summary.needs_review_count ?? 0) + (inbox?.summary.decision_count ?? 0);

  const resetHostContext = useCallback(() => {
    bootstrapSeqRef.current += 1;
    selectionSeqRef.current += 1;
    inboxSeqRef.current += 1;
    settingsSeqRef.current += 1;
    rightSeqRef.current += 1;
    bundlesSeqRef.current += 1;
    conflictsSeqRef.current += 1;
    mergeCheckSeqRef.current += 1;
    scoreJobsSeqRef.current += 1;
    previewSeqRef.current += 1;
    saveSeqRef.current += 1;
    casEpochRef.current += 1;
    modalEpochRef.current += 1;
    loadedSnapshotRepoIdRef.current = null;
    loadedRightKeyRef.current = null;
    lastRepoSigsRef.current = null;
    pendingJumpRef.current = null;
    modalBusyRef.current = false;
    savingRevisionRef.current = false;
    casLatestTaskRef.current = null;
    casLatestPrdRef.current = null;

    setCatalog(null);
    setInbox(null);
    setHostSettings(null);
    setSelectedRepoId(null);
    setSelectedPrdId(null);
    setRightMode(null);
    setBoardExpanded(false);
    setSnapshot(null);
    setTaskInspection(null);
    setPrdDocument(null);
    setBundles(null);
    setConflicts(null);
    setBundlesAfterCursor(undefined);
    setFrontierLog([]);
    setExecutionByTaskKey({});
    setExecutionMetadataByRepoId({});
    setScoreJobsByRepoId({});
    setBundleCheckpointsByRepoId({});
    setMergeCheckByTaskKey({});
    setMergeCheckLoadingByTaskKey({});
    setMergeCheckErrorByTaskKey({});
    setErrors({});
    setNoticeBanner(null);
    setPendingModal(null);
    setModalBusy(false);
    setModalRetryBlocked(false);
    setModalError(null);
    setSavingRevision(false);
    setCasConflict(null);
    setCasLoading(false);
    setPaletteOpen(false);
    setSettingsOpen(false);
    setHostDiagnosticsOpen(false);
    setScoreModalOpen(false);
    setCreatePrdModalOpen(false);
    setOpenRepoModalOpen(false);
    setLoading(true);
    setSnapshotLoading(false);
    setBundlesLoading(false);
    setConflictsLoading(false);
    setRightLoading(false);
    setRefreshTick(0);
    setHostSwitchEpoch((epoch) => epoch + 1);
  }, []);

  const handleSelectHost = useCallback(
    (hostId: string) => {
      if (modalBusyRef.current) {
        return;
      }
      const nextStore = selectActiveHost(hostStore, hostId);
      if (nextStore === hostStore) {
        return;
      }
      const saved = saveHostStore(nextStore);
      setHostStore(saved);
      setHasSwitchedHost(true);
      resetHostContext();
    },
    [hostStore, resetHostContext],
  );

  const handleSaveHost = useCallback(
    (input: HostSaveInput): { ok: true } | { ok: false; error: string } => {
      if (modalBusyRef.current) {
        return { ok: false, error: "Wait for the active confirmation action to finish." };
      }
      const result = upsertHostProfile(
        hostStore,
        { id: input.id, label: input.label, baseUrl: input.baseUrl },
        { activate: input.activate },
      );
      if (!result.ok) {
        return result;
      }
      const saved = saveHostStore(result.state);
      setHostStore(saved);
      if (!input.keepExistingToken) {
        setHostTokens((prev) => {
          const next = { ...prev };
          if (input.bearerToken) {
            next[result.host.id] = input.bearerToken;
          } else {
            delete next[result.host.id];
          }
          return next;
        });
      }
      if (saved.activeHostId === result.host.id) {
        setHasSwitchedHost(true);
        resetHostContext();
      }
      return { ok: true };
    },
    [hostStore, resetHostContext],
  );

  const handleRemoveHost = useCallback(
    (hostId: string): { ok: true } | { ok: false; error: string } => {
      if (modalBusyRef.current) {
        return { ok: false, error: "Wait for the active confirmation action to finish." };
      }
      const wasActive = hostStore.activeHostId === hostId;
      const result = removeHostProfile(hostStore, hostId);
      if (!result.ok) {
        return result;
      }
      const saved = saveHostStore(result.state);
      setHostStore(saved);
      setHostTokens((prev) => {
        if (!(hostId in prev)) {
          return prev;
        }
        const next = { ...prev };
        delete next[hostId];
        return next;
      });
      if (wasActive) {
        setHasSwitchedHost(true);
        resetHostContext();
      }
      return { ok: true };
    },
    [hostStore, resetHostContext],
  );

  const resetRepoContext = useCallback(
    (nextRepoId: string | null, jump: PendingJump | null) => {
      pendingJumpRef.current = jump;
      rightSeqRef.current += 1;
      bundlesSeqRef.current += 1;
      conflictsSeqRef.current += 1;
      mergeCheckSeqRef.current += 1;
      scoreJobsSeqRef.current += 1;
      previewSeqRef.current += 1;
      modalEpochRef.current += 1;
      loadedSnapshotRepoIdRef.current = null;
      loadedRightKeyRef.current = null;
      saveSeqRef.current += 1;
      casEpochRef.current += 1;
      modalBusyRef.current = false;
      savingRevisionRef.current = false;
      setSnapshot(null);
      setSnapshotLoading(nextRepoId !== null);
      setSelectedPrdId(null);
      setRightMode(null);
      setTaskInspection(null);
      setPrdDocument(null);
      setRightLoading(false);
      setBundles(null);
      setBundlesLoading(false);
      setConflicts(null);
      setConflictsLoading(false);
      setMergeCheckByTaskKey({});
      setMergeCheckLoadingByTaskKey({});
      setMergeCheckErrorByTaskKey({});
      setBundlesAfterCursor(undefined);
      setPendingModal(null);
      setModalBusy(false);
      setModalRetryBlocked(false);
      setModalError(null);
      setSavingRevision(false);
      setCasConflict(null);
      setCasLoading(false);
      setPaletteOpen(false);
      setScoreModalOpen(false);
      setCreatePrdModalOpen(false);
      casLatestTaskRef.current = null;
      casLatestPrdRef.current = null;
      setErrors((prev) => ({
        ...prev,
        snapshot: undefined,
        right: undefined,
        bundles: undefined,
        conflicts: undefined,
      }));
      setSelectedRepoId(nextRepoId);
    },
    [],
  );

  const handleSelectRepository = useCallback(
    (repositoryId: string) => {
      if (modalBusyRef.current) {
        return;
      }
      pendingJumpRef.current = null;
      setNoticeBanner(null);
      if (repositoryId !== selectedRepoId) {
        resetRepoContext(repositoryId, null);
      }
      setActiveLens((lens) => (lens === "inbox" ? "workbench" : lens));
    },
    [selectedRepoId, resetRepoContext],
  );

  const handleRepositoryOpened = useCallback(
    async (response: RepositoryOpenResponseV2) => {
      setOpenRepoModalOpen(false);
      const seq = ++bootstrapSeqRef.current;
      try {
        const nextCatalog = await client.getCatalog();
        if (seq !== bootstrapSeqRef.current) {
          return;
        }
        setCatalog(nextCatalog);
        setErrors((prev) =>
          prev.catalog === undefined ? prev : { ...prev, catalog: undefined },
        );
      } catch {
        setRefreshTick((t) => t + 1);
      }
      if (response.repository.id !== selectedRepoId) {
        resetRepoContext(response.repository.id, null);
      } else {
        setRefreshTick((t) => t + 1);
      }
      setActiveLens("workbench");
      setNoticeBanner(
        response.action === "opened"
          ? `Opened workspace "${response.repository.label}".`
          : `Switched to open workspace "${response.repository.label}".`,
      );
      void refreshInbox();
    },
    [client, selectedRepoId, resetRepoContext, refreshInbox],
  );

  const handleCloseRepository = useCallback(
    async (repo: RepositorySummaryV2) => {
      if (modalBusyRef.current) {
        return;
      }
      try {
        await client.closeRepository(repo.id);
        const seq = ++bootstrapSeqRef.current;
        const nextCatalog = await client.getCatalog();
        if (seq !== bootstrapSeqRef.current) {
          return;
        }
        setCatalog(nextCatalog);
        setErrors((prev) =>
          prev.catalog === undefined ? prev : { ...prev, catalog: undefined },
        );
        if (selectedRepoId === repo.id) {
          const nextFallback =
            nextCatalog.repositories.find((item) => item.writable)?.id ??
            nextCatalog.repositories[0]?.id ??
            null;
          resetRepoContext(nextFallback, null);
        }
        setNoticeBanner(`Closed workspace "${repo.label}" (files kept on disk).`);
        void refreshInbox();
      } catch (err) {
        setErrors((prev) => ({
          ...prev,
          catalog: formatError(err, `Failed to close workspace "${repo.label}".`),
        }));
      }
    },
    [client, selectedRepoId, resetRepoContext, refreshInbox],
  );

  const handleSelectPrd = useCallback((prdId: string) => {
    pendingJumpRef.current = null;
    rightSeqRef.current += 1;
    previewSeqRef.current += 1;
    saveSeqRef.current += 1;
    casEpochRef.current += 1;
    savingRevisionRef.current = false;
    loadedRightKeyRef.current = null;
    casLatestTaskRef.current = null;
    casLatestPrdRef.current = null;
    setSavingRevision(false);
    setCasLoading(false);
    setCasConflict(null);
    setNoticeBanner(null);
    setSelectedPrdId(prdId);
    setRightMode(null);
    setTaskInspection(null);
    setPrdDocument(null);
    setErrors((prev) => (prev.right === undefined ? prev : { ...prev, right: undefined }));
  }, []);

  const handleOpenPrdEditor = useCallback((prdId: string) => {
    saveSeqRef.current += 1;
    casEpochRef.current += 1;
    savingRevisionRef.current = false;
    setSavingRevision(false);
    setBoardExpanded(false);
    setNoticeBanner(null);
    setCasConflict(null);
    setErrors((prev) => (prev.right === undefined ? prev : { ...prev, right: undefined }));
    setRightMode({ kind: "prd", prdId });
  }, []);

  const handleSelectTask = useCallback((task: TaskEntry) => {
    saveSeqRef.current += 1;
    casEpochRef.current += 1;
    savingRevisionRef.current = false;
    setSavingRevision(false);
    setNoticeBanner(null);
    setCasConflict(null);
    setErrors((prev) => (prev.right === undefined ? prev : { ...prev, right: undefined }));
    setRightMode({ kind: "task", prdId: task.prd_id, taskId: task.task_id });
  }, []);

  const handleInboxOpenTask = useCallback(
    (repoId: string, prdId: string, taskId: string) => {
      setNoticeBanner(null);
      if (repoId === selectedRepoId) {
        pendingJumpRef.current = null;
        saveSeqRef.current += 1;
        casEpochRef.current += 1;
        savingRevisionRef.current = false;
        setSavingRevision(false);
        setCasLoading(false);
        setCasConflict(null);
        setErrors((prev) => (prev.right === undefined ? prev : { ...prev, right: undefined }));
        setSelectedPrdId(prdId);
        setRightMode({ kind: "task", prdId, taskId });
        setActiveLens("workbench");
        return;
      }
      resetRepoContext(repoId, { repoId, prdId, taskId });
      setActiveLens("workbench");
    },
    [selectedRepoId, resetRepoContext],
  );

  const handleInboxOpenDecision = useCallback(
    (repoId: string, prdId: string) => {
      setNoticeBanner(null);
      if (repoId === selectedRepoId) {
        pendingJumpRef.current = null;
        saveSeqRef.current += 1;
        casEpochRef.current += 1;
        savingRevisionRef.current = false;
        setSavingRevision(false);
        setCasLoading(false);
        setCasConflict(null);
        setErrors((prev) => (prev.right === undefined ? prev : { ...prev, right: undefined }));
        setSelectedPrdId(prdId);
        setRightMode({ kind: "prd", prdId });
        setActiveLens("workbench");
        return;
      }
      resetRepoContext(repoId, { repoId, prdId });
      setActiveLens("workbench");
    },
    [selectedRepoId, resetRepoContext],
  );

  const handleRequestTransition = useCallback(
    async (task: TaskEntry, action: WorkflowActionEntry, taskVersion: string) => {
      const repoId = selectedRepoId;
      if (!repoId || modalBusyRef.current) {
        return;
      }
      const previewSeq = ++previewSeqRef.current;
      setNoticeBanner(null);
      setModalError(null);
      setModalRetryBlocked(false);
      try {
        const preview = await client.previewTaskAction(
          repoId,
          task.prd_id,
          task.task_id,
          { action: action.id, task_version: taskVersion },
        );
        if (previewSeq !== previewSeqRef.current || modalBusyRef.current) {
          return;
        }
        setPendingModal({
          kind: "task",
          repoId,
          prdId: task.prd_id,
          taskId: task.task_id,
          preview,
        });
      } catch (err) {
        if (previewSeq !== previewSeqRef.current) {
          return;
        }
        setNoticeBanner(formatError(err, "Could not create transition preview."));
      }
    },
    [client, selectedRepoId],
  );

  const handleRequestBundleClaim = useCallback(
    async (bundleId: string) => {
      const repoId = selectedRepoId;
      if (!repoId || modalBusyRef.current) {
        return;
      }
      const previewSeq = ++previewSeqRef.current;
      setNoticeBanner(null);
      setModalError(null);
      setModalRetryBlocked(false);
      try {
        const preview = await client.previewBundleClaim(repoId, bundleId, {
          bundle_id: bundleId,
        });
        if (previewSeq !== previewSeqRef.current || modalBusyRef.current) {
          return;
        }
        setPendingModal({
          kind: "bundle",
          repoId,
          bundleId,
          preview,
        });
      } catch (err) {
        if (previewSeq !== previewSeqRef.current) {
          return;
        }
        setNoticeBanner(formatError(err, "Could not preview bundle claim."));
      }
    },
    [client, selectedRepoId],
  );

  const handleRequestClaimRenew = useCallback(
    async (prdId: string, taskId: string, claimId?: string) => {
      const repoId = selectedRepoId;
      if (!repoId || modalBusyRef.current) {
        return;
      }
      const previewSeq = ++previewSeqRef.current;
      setNoticeBanner(null);
      setModalError(null);
      setModalRetryBlocked(false);
      try {
        const preview = await client.previewClaimRenew(
          repoId,
          prdId,
          taskId,
          claimId ? { claim_id: claimId } : {},
        );
        if (previewSeq !== previewSeqRef.current || modalBusyRef.current) {
          return;
        }
        setPendingModal({
          kind: "claim_renew",
          repoId,
          prdId,
          taskId,
          preview,
        });
      } catch (err) {
        if (previewSeq !== previewSeqRef.current) {
          return;
        }
        setNoticeBanner(formatError(err, "Could not preview claim renewal."));
      }
    },
    [client, selectedRepoId],
  );

  const handleRequestCreatePrd = useCallback(
    async (request: PrdCreatePreviewRequestV2) => {
      const repoId = selectedRepoId;
      if (!repoId || modalBusyRef.current) {
        return;
      }
      const previewSeq = ++previewSeqRef.current;
      setNoticeBanner(null);
      setModalError(null);
      setModalRetryBlocked(false);
      try {
        const preview = await client.previewPrdCreate(repoId, request);
        if (previewSeq !== previewSeqRef.current || modalBusyRef.current) {
          return;
        }
        setPendingModal({
          kind: "prd_create",
          repoId,
          prdId: request.prd_id,
          preview,
        });
      } catch (err) {
        if (previewSeq !== previewSeqRef.current) {
          return;
        }
        setNoticeBanner(formatError(err, "Could not preview PRD creation."));
      }
    },
    [client, selectedRepoId],
  );

  const handleRequestScore = useCallback(
    async (request: ScorePreviewRequestV2) => {
      const repoId = selectedRepoId;
      if (!repoId || modalBusyRef.current) {
        return;
      }
      const previewSeq = ++previewSeqRef.current;
      setNoticeBanner(null);
      setModalError(null);
      setModalRetryBlocked(false);
      try {
        const preview = await client.previewScore(repoId, request);
        if (previewSeq !== previewSeqRef.current || modalBusyRef.current) {
          return;
        }
        setPendingModal({
          kind: "score",
          repoId,
          preview,
        });
      } catch (err) {
        if (previewSeq !== previewSeqRef.current) {
          return;
        }
        setNoticeBanner(formatError(err, "Could not preview task scoring."));
      }
    },
    [client, selectedRepoId],
  );

  const handleRequestPlan = useCallback(
    async (prdId: string) => {
      const repoId = selectedRepoId;
      if (!repoId || modalBusyRef.current) {
        return;
      }
      const previewSeq = ++previewSeqRef.current;
      setNoticeBanner(null);
      setModalError(null);
      setModalRetryBlocked(false);
      try {
        const preview = await client.previewPlan(repoId, { prd_id: prdId });
        if (previewSeq !== previewSeqRef.current || modalBusyRef.current) {
          return;
        }
        setPendingModal({
          kind: "plan",
          repoId,
          prdId,
          preview,
        });
      } catch (err) {
        if (previewSeq !== previewSeqRef.current) {
          return;
        }
        setNoticeBanner(formatError(err, "Could not preview PRD planning."));
      }
    },
    [client, selectedRepoId],
  );

  const handleRequestReviewTasks = useCallback(
    async (prdId: string) => {
      const repoId = selectedRepoId;
      if (!repoId || modalBusyRef.current) {
        return;
      }
      const previewSeq = ++previewSeqRef.current;
      setNoticeBanner(null);
      setModalError(null);
      setModalRetryBlocked(false);
      try {
        const preview = await client.previewReviewTasks(repoId, { prd_id: prdId });
        if (previewSeq !== previewSeqRef.current || modalBusyRef.current) {
          return;
        }
        setPendingModal({
          kind: "review_tasks",
          repoId,
          prdId,
          preview,
        });
      } catch (err) {
        if (previewSeq !== previewSeqRef.current) {
          return;
        }
        setNoticeBanner(formatError(err, "Could not preview Promote Ready."));
      }
    },
    [client, selectedRepoId],
  );

  const handleRequestBundleCreate = useCallback(
    async (request: BundleCreatePreviewRequestV2) => {
      const repoId = selectedRepoId;
      if (!repoId || modalBusyRef.current) {
        return;
      }
      const previewSeq = ++previewSeqRef.current;
      setNoticeBanner(null);
      setModalError(null);
      setModalRetryBlocked(false);
      try {
        const preview = await client.previewBundleCreate(repoId, request);
        if (previewSeq !== previewSeqRef.current || modalBusyRef.current) {
          return;
        }
        setPendingModal({
          kind: "bundle_create",
          repoId,
          bundleId: request.bundle_id,
          preview,
        });
      } catch (err) {
        if (previewSeq !== previewSeqRef.current) {
          return;
        }
        setNoticeBanner(formatError(err, "Could not preview bundle creation."));
      }
    },
    [client, selectedRepoId],
  );

  const handleRequestBundleCheckpoint = useCallback(
    async (bundleId: string, request: BundleCheckpointPreviewRequestV2) => {
      const repoId = selectedRepoId;
      if (!repoId || modalBusyRef.current) {
        return;
      }
      const previewSeq = ++previewSeqRef.current;
      setNoticeBanner(null);
      setModalError(null);
      setModalRetryBlocked(false);
      try {
        const preview = await client.previewBundleCheckpoint(repoId, bundleId, request);
        if (previewSeq !== previewSeqRef.current || modalBusyRef.current) {
          return;
        }
        setPendingModal({
          kind: "bundle_checkpoint",
          repoId,
          bundleId,
          preview,
        });
      } catch (err) {
        if (previewSeq !== previewSeqRef.current) {
          return;
        }
        setNoticeBanner(formatError(err, "Could not preview bundle checkpoint."));
      }
    },
    [client, selectedRepoId],
  );

  const handleRunMergeCheck = useCallback(
    async (prdId: string, taskId: string) => {
      const repoId = selectedRepoId;
      if (!repoId) {
        return;
      }
      const scopedKey = `${repoId}:${prdId}:${taskId}`;
      const contextEpoch = mergeCheckSeqRef.current;
      setMergeCheckLoadingByTaskKey((prev) => ({ ...prev, [scopedKey]: true }));
      setMergeCheckErrorByTaskKey((prev) => {
        if (!(scopedKey in prev)) {
          return prev;
        }
        const next = { ...prev };
        delete next[scopedKey];
        return next;
      });
      try {
        const res = await client.getMergeCheck(repoId, prdId, taskId);
        if (contextEpoch !== mergeCheckSeqRef.current) {
          return;
        }
        setMergeCheckByTaskKey((prev) => ({ ...prev, [scopedKey]: res }));
      } catch (err) {
        if (contextEpoch !== mergeCheckSeqRef.current) {
          return;
        }
        setMergeCheckErrorByTaskKey((prev) => ({
          ...prev,
          [scopedKey]: formatError(err, "Failed to run merge check."),
        }));
      } finally {
        if (contextEpoch === mergeCheckSeqRef.current) {
          setMergeCheckLoadingByTaskKey((prev) => ({ ...prev, [scopedKey]: false }));
        }
      }
    },
    [client, selectedRepoId],
  );

  const handleConfirmModal = useCallback(
    async (payload: {
      preview_id: string;
      confirmed: true;
      reason?: string;
      resolution?: ActionConfirmation["resolution"];
      duplicate_of?: string;
    }) => {
      if (!pendingModal || modalBusyRef.current || modalRetryBlocked) {
        return;
      }
      const confirmEpoch = ++modalEpochRef.current;
      modalBusyRef.current = true;
      setModalBusy(true);
      setModalError(null);
      try {
        if (pendingModal.kind === "task") {
          await client.confirmTaskAction(
            pendingModal.repoId,
            pendingModal.prdId,
            pendingModal.taskId,
            payload,
          );
        } else if (pendingModal.kind === "prd_action") {
          const updatedPrd = await client.confirmPrdAction(
            pendingModal.repoId,
            pendingModal.prdId,
            {
              preview_id: payload.preview_id,
              confirmed: true,
              ...(pendingModal.action.action === "resolve_decision"
                ? pendingModal.action.resolution
                  ? { resolution: pendingModal.action.resolution }
                  : {}
                : payload.reason
                  ? { notes: payload.reason }
                  : {}),
            },
          );
          if (confirmEpoch === modalEpochRef.current) {
            setPrdDocument(updatedPrd);
          }
        } else if (pendingModal.kind === "bundle") {
          await client.confirmBundleClaim(pendingModal.repoId, pendingModal.bundleId, {
            preview_id: payload.preview_id,
            confirmed: true,
          });
        } else if (pendingModal.kind === "bundle_create") {
          await client.confirmBundleCreate(pendingModal.repoId, {
            preview_id: payload.preview_id,
            confirmed: true,
          });
          if (confirmEpoch === modalEpochRef.current) {
            setNoticeBanner(`Created bundle ${pendingModal.bundleId}.`);
          }
        } else if (pendingModal.kind === "bundle_checkpoint") {
          const cpOutcome = await client.confirmBundleCheckpoint(
            pendingModal.repoId,
            pendingModal.bundleId,
            {
              preview_id: payload.preview_id,
              confirmed: true,
            },
          );
          if (confirmEpoch === modalEpochRef.current) {
            setBundleCheckpointsByRepoId((prev) => ({
              ...prev,
              [pendingModal.repoId]: {
                ...(prev[pendingModal.repoId] ?? {}),
                [cpOutcome.bundle_id]: cpOutcome,
              },
            }));
            setNoticeBanner(
              `Checkpointed bundle ${cpOutcome.bundle_id} (${cpOutcome.status}).`,
            );
          }
        } else if (pendingModal.kind === "prd_create") {
          const createdPrd = await client.confirmPrdCreate(pendingModal.repoId, {
            preview_id: payload.preview_id,
            confirmed: true,
          });
          if (confirmEpoch === modalEpochRef.current) {
            setSelectedPrdId(createdPrd.prd_id);
            setTaskInspection(null);
            setPrdDocument(createdPrd);
            setRightMode({ kind: "prd", prdId: createdPrd.prd_id });
            setActiveLens("workbench");
            setNoticeBanner(`Created PRD ${createdPrd.prd_id}.`);
          }
        } else if (pendingModal.kind === "score") {
          const scoreJob = await client.confirmScore(pendingModal.repoId, {
            preview_id: payload.preview_id,
            confirmed: true,
          });
          if (confirmEpoch === modalEpochRef.current) {
            upsertScoreJob(pendingModal.repoId, scoreJob);
            setNoticeBanner(`Dispatched scoring job ${scoreJob.job_id} (${scoreJob.state}).`);
          }
        } else if (pendingModal.kind === "plan") {
          const planOutcome = await client.confirmPlan(pendingModal.repoId, {
            preview_id: payload.preview_id,
            confirmed: true,
          });
          if (confirmEpoch === modalEpochRef.current) {
            setNoticeBanner(
              `Planned ${planOutcome.tasks} task(s) across ${planOutcome.features} feature(s) in ${planOutcome.prd_id}.`,
            );
          }
        } else if (pendingModal.kind === "review_tasks") {
          const rtOutcome = await client.confirmReviewTasks(pendingModal.repoId, {
            preview_id: payload.preview_id,
            confirmed: true,
          });
          if (confirmEpoch === modalEpochRef.current) {
            const promoted = rtOutcome.promoted_to_ready?.length ?? 0;
            const blocked = rtOutcome.blocked?.length ?? 0;
            setNoticeBanner(
              `Promoted ${promoted} task(s) to ready${blocked > 0 ? ` (${blocked} blocked)` : ""}.`,
            );
          }
        } else if (pendingModal.kind === "claim_renew") {
          const renewOutcome = await client.confirmClaimRenew(
            pendingModal.repoId,
            pendingModal.prdId,
            pendingModal.taskId,
            {
              preview_id: payload.preview_id,
              confirmed: true,
            },
          );
          if (confirmEpoch === modalEpochRef.current) {
            const taskKey = `${pendingModal.prdId}:${pendingModal.taskId}`;
            const updatedLastRenewed =
              renewOutcome.last_renewed_at ?? renewOutcome.last_heartbeat_at;
            setSnapshot((prev) => {
              if (!prev || prev.repository.id !== pendingModal.repoId) {
                return prev;
              }
              const existing = prev.claim_telemetry?.[taskKey];
              if (!existing) {
                return prev;
              }
              return {
                ...prev,
                claim_telemetry: {
                  ...prev.claim_telemetry,
                  [taskKey]: {
                    ...existing,
                    lease_expires_at: renewOutcome.lease_expires_at,
                    last_heartbeat_at: renewOutcome.last_heartbeat_at,
                    last_renewed_at: updatedLastRenewed,
                    renewal_count: renewOutcome.renewal_count,
                  },
                },
              };
            });
            setTaskInspection((prev) => {
              if (
                !prev ||
                prev.repository_id !== pendingModal.repoId ||
                prev.prd_id !== pendingModal.prdId ||
                prev.task_id !== pendingModal.taskId ||
                !prev.claim_telemetry
              ) {
                return prev;
              }
              return {
                ...prev,
                claim_telemetry: {
                  ...prev.claim_telemetry,
                  lease_expires_at: renewOutcome.lease_expires_at,
                  last_heartbeat_at: renewOutcome.last_heartbeat_at,
                  last_renewed_at: updatedLastRenewed,
                  renewal_count: renewOutcome.renewal_count,
                },
              };
            });
            setConflicts((prev) => {
              if (!prev || prev.repository_id !== pendingModal.repoId || !prev.active_claims) {
                return prev;
              }
              return {
                ...prev,
                active_claims: prev.active_claims.map((claim) =>
                  claim.claim_id === renewOutcome.claim_id
                    ? {
                        ...claim,
                        lease_expires_at: renewOutcome.lease_expires_at,
                        last_heartbeat_at: renewOutcome.last_heartbeat_at,
                        last_renewed_at: updatedLastRenewed,
                        renewal_count: renewOutcome.renewal_count,
                      }
                    : claim,
                ),
              };
            });
          }
        } else if (pendingModal.kind === "execution") {
          const execRes = await client.confirmExecution(pendingModal.repoId, {
            preview_id: payload.preview_id,
            confirmed: true,
          });
          if (confirmEpoch === modalEpochRef.current) {
            const key = `${pendingModal.repoId}:${pendingModal.prdId}:${pendingModal.taskId}`;
            setExecutionByTaskKey((prev) => ({ ...prev, [key]: execRes }));
          }
        } else if (pendingModal.kind === "execution_metadata") {
          const metaRes = await client.confirmExecutionMetadata(pendingModal.repoId, {
            preview_id: payload.preview_id,
            confirmed: true,
          });
          if (confirmEpoch === modalEpochRef.current) {
            setExecutionMetadataByRepoId((prev) => ({
              ...prev,
              [pendingModal.repoId]: metaRes,
            }));
          }
        }
        if (confirmEpoch !== modalEpochRef.current) {
          return;
        }
        modalBusyRef.current = false;
        setPendingModal(null);
        setModalBusy(false);
        setModalRetryBlocked(false);
        setRefreshTick((t) => t + 1);
      } catch (err) {
        if (confirmEpoch !== modalEpochRef.current) {
          return;
        }
        modalBusyRef.current = false;
        setModalBusy(false);
        if (err instanceof ApiV2ClientError && err.isOutcomeUnknown) {
          setModalRetryBlocked(true);
          setModalError(
            "409 outcome_unknown: Refreshing canonical state before allowing another retry.",
          );
          setRefreshTick((t) => t + 1);
        } else if (err instanceof ApiV2ClientError && err.status === 409) {
          setModalRetryBlocked(true);
          setModalError(
            `${err.code}: ${err.message} Cancel and request a fresh preview before retrying.`,
          );
          setRefreshTick((t) => t + 1);
        } else {
          setModalError(formatError(err, "Confirmation failed."));
        }
      }
    },
    [client, pendingModal, modalRetryBlocked, upsertScoreJob],
  );

  const handleRequestPrdAction = useCallback(
    async (actionReq: PrdActionPreviewRequestV2) => {
      const repoId = selectedRepoId;
      if (!repoId || !prdDocument || modalBusyRef.current) {
        return;
      }
      const previewSeq = ++previewSeqRef.current;
      setNoticeBanner(null);
      setModalError(null);
      setModalRetryBlocked(false);
      try {
        const preview = await client.previewPrdAction(repoId, prdDocument.prd_id, actionReq);
        if (previewSeq !== previewSeqRef.current || modalBusyRef.current) {
          return;
        }
        setPendingModal({
          kind: "prd_action",
          repoId,
          prdId: prdDocument.prd_id,
          action: actionReq,
          preview,
        });
      } catch (err) {
        if (previewSeq !== previewSeqRef.current) {
          return;
        }
        setNoticeBanner(formatError(err, "Could not preview PRD action."));
      }
    },
    [client, selectedRepoId, prdDocument],
  );

  const handleRequestExecution = useCallback(
    async (
      operation: "run" | "continue" | "metadata",
      options: ExecutionOptions,
      wallSeconds = 600,
      priorInspectionId?: string,
    ) => {
      const repoId = selectedRepoId;
      if (!repoId || !taskInspection || modalBusyRef.current) {
        return;
      }
      const previewSeq = ++previewSeqRef.current;
      setNoticeBanner(null);
      setModalError(null);
      setModalRetryBlocked(false);
      const taskKey = `${taskInspection.prd_id}:${taskInspection.task_id}`;
      try {
        if (operation === "metadata") {
          const preview = await client.previewExecutionMetadata(repoId, {
            ...(options.model ? { model: options.model } : {}),
            ...(options.provider ? { provider: options.provider } : {}),
          });
          if (previewSeq !== previewSeqRef.current || modalBusyRef.current) {
            return;
          }
          setPendingModal({
            kind: "execution_metadata",
            repoId,
            prdId: taskInspection.prd_id,
            taskId: taskInspection.task_id,
            preview,
          });
        } else {
          const taskVersion = parsedSnapshot?.versions[taskKey];
          if (!taskVersion) {
            setNoticeBanner(
              `Task ${taskInspection.task_id} is missing a current workflow version token; refresh and retry.`,
            );
            return;
          }
          const preview = await client.previewExecution(repoId, {
            operation,
            prd_id: taskInspection.prd_id,
            task_id: taskInspection.task_id,
            task_version: taskVersion,
            wall_seconds: wallSeconds,
            ...(priorInspectionId ? { prior_inspection_id: priorInspectionId } : {}),
            ...(Object.keys(options).length > 0 ? { options } : {}),
          });
          if (previewSeq !== previewSeqRef.current || modalBusyRef.current) {
            return;
          }
          setPendingModal({
            kind: "execution",
            repoId,
            prdId: taskInspection.prd_id,
            taskId: taskInspection.task_id,
            preview,
          });
        }
      } catch (err) {
        if (previewSeq !== previewSeqRef.current) {
          return;
        }
        setNoticeBanner(formatError(err, "Could not create execution preview."));
      }
    },
    [client, selectedRepoId, taskInspection, parsedSnapshot],
  );

  const handleSaveTaskRevision = useCallback(
    async (
      request: TaskReviseRequestV2,
      onSaved: (updated: TaskInspectionResponseV2) => void,
      localSummary: string,
    ) => {
      const repoId = selectedRepoId;
      if (!repoId || !taskInspection || savingRevisionRef.current) {
        return;
      }
      const { prd_id: prdId, task_id: taskId } = taskInspection;
      const targetKey = `${repoId}:task:${prdId}:${taskId}`;
      const saveSeq = ++saveSeqRef.current;
      savingRevisionRef.current = true;
      setSavingRevision(true);
      setNoticeBanner(null);
      try {
        const updated = await client.reviseTask(repoId, prdId, taskId, request);
        if (saveSeq !== saveSeqRef.current || loadedRightKeyRef.current !== targetKey) {
          return;
        }
        savingRevisionRef.current = false;
        setTaskInspection(updated);
        setSavingRevision(false);
        setCasConflict(null);
        casLatestTaskRef.current = null;
        onSaved(updated);
        setRefreshTick((t) => t + 1);
      } catch (err) {
        if (saveSeq !== saveSeqRef.current || loadedRightKeyRef.current !== targetKey) {
          return;
        }
        savingRevisionRef.current = false;
        setSavingRevision(false);
        if (err instanceof ApiV2ClientError && err.status === 409) {
          casLatestTaskRef.current = null;
          casEpochRef.current += 1;
          setCasConflict({
            targetKind: "task",
            targetLabel: `${prdId}:${taskId}`,
            code: err.code,
            message: err.message,
            attemptedRevision: request.expected_revision,
            reloaded: false,
            localPreview: localSummary,
          });
        } else {
          setNoticeBanner(formatError(err, "Failed to save task revision."));
        }
      }
    },
    [client, selectedRepoId, taskInspection],
  );

  const handleSavePrdRevision = useCallback(
    async (
      request: PrdReviseRequestV2,
      onSaved: (updated: PrdDocumentResponseV2) => void,
      localSummary: string,
    ) => {
      const repoId = selectedRepoId;
      if (!repoId || !prdDocument || savingRevisionRef.current) {
        return;
      }
      const prdId = prdDocument.prd_id;
      const targetKey = `${repoId}:prd:${prdId}`;
      const saveSeq = ++saveSeqRef.current;
      savingRevisionRef.current = true;
      setSavingRevision(true);
      setNoticeBanner(null);
      try {
        const updated = await client.revisePrd(repoId, prdId, request);
        if (saveSeq !== saveSeqRef.current || loadedRightKeyRef.current !== targetKey) {
          return;
        }
        savingRevisionRef.current = false;
        setPrdDocument(updated);
        setSavingRevision(false);
        setCasConflict(null);
        casLatestPrdRef.current = null;
        onSaved(updated);
        setRefreshTick((t) => t + 1);
      } catch (err) {
        if (saveSeq !== saveSeqRef.current || loadedRightKeyRef.current !== targetKey) {
          return;
        }
        savingRevisionRef.current = false;
        setSavingRevision(false);
        if (err instanceof ApiV2ClientError && err.status === 409) {
          casLatestPrdRef.current = null;
          casEpochRef.current += 1;
          setCasConflict({
            targetKind: "prd",
            targetLabel: `PRD:${prdId}`,
            code: err.code,
            message: err.message,
            attemptedRevision: request.expected_revision,
            reloaded: false,
            localPreview: localSummary,
          });
        } else {
          setNoticeBanner(formatError(err, "Failed to save PRD revision."));
        }
      }
    },
    [client, selectedRepoId, prdDocument],
  );

  const handleReloadCasServer = useCallback(async () => {
    if (!selectedRepoId || !casConflict) {
      return;
    }
    const repoId = selectedRepoId;
    const reloadEpoch = casEpochRef.current;
    setCasLoading(true);
    try {
      if (casConflict.targetKind === "task" && taskInspection) {
        const targetKey = `${repoId}:task:${taskInspection.prd_id}:${taskInspection.task_id}`;
        const latest = await client.getTaskInspection(
          repoId,
          taskInspection.prd_id,
          taskInspection.task_id,
        );
        if (casEpochRef.current !== reloadEpoch || loadedRightKeyRef.current !== targetKey) {
          return;
        }
        casLatestTaskRef.current = latest;
        const t = latest.task;
        const acList = Array.isArray(t.acceptance_criteria)
          ? t.acceptance_criteria.filter((x): x is string => typeof x === "string")
          : [];
        const verRec =
          t.verification && typeof t.verification === "object" && !Array.isArray(t.verification)
            ? (t.verification as Record<string, unknown>)
            : null;
        const cmdList = Array.isArray(verRec?.commands)
          ? verRec.commands.filter((x): x is string => typeof x === "string")
          : [];
        const fileList = Array.isArray(t.likely_files)
          ? t.likely_files.filter((x): x is string => typeof x === "string")
          : [];
        const serverSummary = [
          `Title: ${typeof t.title === "string" ? t.title : latest.task_id}`,
          `Priority: ${typeof t.priority === "string" ? t.priority : "medium"}`,
          `Description:\n${typeof t.description === "string" ? t.description : ""}`,
          `Acceptance Criteria:\n${acList.join("\n")}`,
          `Verification Commands:\n${cmdList.join("\n")}`,
          `Likely Files:\n${fileList.join("\n")}`,
        ].join("\n\n");
        setCasConflict((prev) =>
          prev
            ? {
                ...prev,
                reloaded: true,
                serverEditable: latest.editable,
                latestRevision: latest.revision,
                serverPreview: serverSummary,
              }
            : null,
        );
      } else if (casConflict.targetKind === "prd" && prdDocument) {
        const targetKey = `${repoId}:prd:${prdDocument.prd_id}`;
        const latest = await client.getPrdDocument(repoId, prdDocument.prd_id);
        if (casEpochRef.current !== reloadEpoch || loadedRightKeyRef.current !== targetKey) {
          return;
        }
        casLatestPrdRef.current = latest;
        setCasConflict((prev) =>
          prev
            ? {
                ...prev,
                reloaded: true,
                serverEditable: latest.content_available,
                latestRevision: latest.revision,
                serverPreview: latest.markdown ?? "",
              }
            : null,
        );
      }
    } catch (err) {
      if (casEpochRef.current !== reloadEpoch) {
        return;
      }
      setNoticeBanner(formatError(err, "Failed to reload latest server state."));
      setCasConflict(null);
    } finally {
      if (casEpochRef.current === reloadEpoch) {
        setCasLoading(false);
      }
    }
  }, [client, selectedRepoId, casConflict, taskInspection, prdDocument]);

  const handleAdoptCasServer = useCallback(() => {
    if (!casConflict) {
      return;
    }
    if (casConflict.targetKind === "task" && casLatestTaskRef.current) {
      const latest = casLatestTaskRef.current;
      setTaskInspection(latest);
      taskCasHandlersRef.current?.adoptServer(latest);
    } else if (casConflict.targetKind === "prd" && casLatestPrdRef.current) {
      const latest = casLatestPrdRef.current;
      setPrdDocument(latest);
      prdCasHandlersRef.current?.adoptServer(latest);
    }
    setCasConflict(null);
    setRefreshTick((t) => t + 1);
  }, [casConflict]);

  const handleRetryCasSave = useCallback(() => {
    if (!casConflict) {
      return;
    }
    if (casConflict.targetKind === "task" && casLatestTaskRef.current && taskCasHandlersRef.current) {
      const latest = casLatestTaskRef.current;
      const retry = taskCasHandlersRef.current.getRetryRequest(latest);
      setCasConflict(null);
      void handleSaveTaskRevision(retry.request, retry.applySaved, retry.localSummary);
    } else if (
      casConflict.targetKind === "prd" &&
      casLatestPrdRef.current &&
      prdCasHandlersRef.current
    ) {
      const latest = casLatestPrdRef.current;
      const retry = prdCasHandlersRef.current.getRetryRequest(latest);
      setCasConflict(null);
      void handleSavePrdRevision(retry.request, retry.applySaved, retry.localSummary);
    }
  }, [casConflict, handleSaveTaskRevision, handleSavePrdRevision]);

  const handleTaskActionForTarget = useCallback(
    (prdId: string, taskId: string, actionId: string) => {
      if (!parsedSnapshot) {
        return;
      }
      const key = `${prdId}:${taskId}`;
      const taskEntry = parsedSnapshot.tasks.find((t) => t.key === key);
      const actions = parsedSnapshot.actionsByTask[key] ?? [];
      const matched = actions.find((a) => a.id === actionId);
      const version = parsedSnapshot.versions[key];
      if (!taskEntry || !matched || !version) {
        setNoticeBanner("Current action metadata is unavailable; refresh state and retry.");
        return;
      }
      void handleRequestTransition(taskEntry, matched, version);
    },
    [parsedSnapshot, handleRequestTransition],
  );

  const handleTaskActionById = useCallback(
    (actionId: string) => {
      if (!taskInspection) {
        return;
      }
      handleTaskActionForTarget(taskInspection.prd_id, taskInspection.task_id, actionId);
    },
    [taskInspection, handleTaskActionForTarget],
  );

  const handleCancelModal = useCallback(() => {
    if (modalBusyRef.current) {
      return;
    }
    previewSeqRef.current += 1;
    modalEpochRef.current += 1;
    setPendingModal(null);
    setModalError(null);
    setModalRetryBlocked(false);
  }, []);

  const selectedTaskKey =
    rightMode?.kind === "task" ? `${rightMode.prdId}:${rightMode.taskId}` : null;

  const visiblePrdTasks = useMemo(() => {
    const all = parsedSnapshot?.tasks ?? [];
    if (!selectedPrdId) {
      return all;
    }
    return all.filter((task) => task.prd_id === selectedPrdId);
  }, [parsedSnapshot, selectedPrdId]);

  useEffect(() => {
    const handleGlobalShortcuts = (event: KeyboardEvent) => {
      if (
        pendingModal ||
        casConflict ||
        settingsOpen ||
        hostManagerOpen ||
        hostDiagnosticsOpen ||
        scoreModalOpen ||
        createPrdModalOpen
      ) {
        return;
      }
      if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === "k") {
        event.preventDefault();
        setPaletteOpen((prev) => !prev);
        return;
      }
      if (
        event.key === "Escape" &&
        !paletteOpen &&
        activeLens === "workbench" &&
        boardExpanded
      ) {
        event.preventDefault();
        setBoardExpanded(false);
        return;
      }
      if (
        paletteOpen ||
        activeLens !== "workbench" ||
        event.metaKey ||
        event.ctrlKey ||
        event.altKey ||
        event.shiftKey
      ) {
        return;
      }
      const target = event.target as HTMLElement | null;
      const tag = target?.tagName?.toUpperCase() ?? "";
      if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT" || target?.isContentEditable) {
        return;
      }
      if (visiblePrdTasks.length === 0) {
        return;
      }
      if (event.key === "j" || event.key === "k") {
        event.preventDefault();
        const currentIndex = selectedTaskKey
          ? visiblePrdTasks.findIndex((item) => item.key === selectedTaskKey)
          : -1;
        const nextIndex =
          event.key === "j"
            ? currentIndex < 0
              ? 0
              : Math.min(visiblePrdTasks.length - 1, currentIndex + 1)
            : currentIndex <= 0
              ? 0
              : currentIndex - 1;
        const targetTask = visiblePrdTasks[nextIndex];
        if (targetTask) {
          handleSelectTask(targetTask);
        }
      }
    };
    window.addEventListener("keydown", handleGlobalShortcuts);
    return () => window.removeEventListener("keydown", handleGlobalShortcuts);
  }, [
    pendingModal,
    casConflict,
    paletteOpen,
    settingsOpen,
    hostManagerOpen,
    hostDiagnosticsOpen,
    scoreModalOpen,
    createPrdModalOpen,
    activeLens,
    boardExpanded,
    visiblePrdTasks,
    selectedTaskKey,
    handleSelectTask,
  ]);

  const paletteItems: CommandPaletteItem[] = useMemo(() => {
    const items: CommandPaletteItem[] = [
      {
        id: "lens-workbench",
        label: "Open Workspace",
        category: "Lens",
        onSelect: () => setActiveLens("workbench"),
      },
      {
        id: "lens-inbox",
        label: "Open Cross-Repo Review Inbox",
        category: "Lens",
        onSelect: () => setActiveLens("inbox"),
      },
      {
        id: "lens-claims",
        label: "Open Active Claims & Conflicts",
        category: "Lens",
        onSelect: () => setActiveLens("claims"),
      },
      {
        id: "lens-bundles",
        label: "Open Execution Bundles",
        category: "Lens",
        onSelect: () => setActiveLens("bundles"),
      },
      {
        id: "lens-events",
        label: "Open Event Frontier",
        category: "Lens",
        onSelect: () => setActiveLens("events"),
      },
      {
        id: "action-create-prd",
        label: "Create New Named PRD",
        category: "Overseer",
        onSelect: () => setCreatePrdModalOpen(true),
      },
      {
        id: "action-score-tasks",
        label: "Score Tasks & Inspect Expansion Queue",
        category: "Overseer",
        onSelect: () => setScoreModalOpen(true),
      },
      ...(catalog?.workflow.enabled
        ? [
            {
              id: "action-open-workspace",
              label: "Open Repository / Workspace...",
              category: "Repository",
              onSelect: () => setOpenRepoModalOpen(true),
            },
          ]
        : []),
      {
        id: "action-hosts",
        label: "Manage Host Profiles / Switch Host",
        category: "Host",
        onSelect: () => setHostManagerOpen(true),
      },
      {
        id: "action-host-diagnostics",
        label: "Host Config & Logs — Inspect controller diagnostics",
        category: "Host",
        onSelect: () => setHostDiagnosticsOpen(true),
      },
      {
        id: "action-settings",
        label: "Open Global Settings & Harnesses",
        category: "Preference",
        onSelect: () => setSettingsOpen(true),
      },
      {
        id: "action-theme",
        label: `Switch Theme (current: ${resolvedTheme})`,
        category: "Preference",
        onSelect: toggleTheme,
      },
    ];
    for (const host of hostStore.hosts) {
      if (host.id !== activeHost.id) {
        items.push({
          id: `host-${host.id}`,
          label: `Switch Host: ${host.label} (${host.baseUrl})`,
          category: "Host",
          onSelect: () => handleSelectHost(host.id),
        });
      }
    }
    for (const repo of repositories) {
      items.push({
        id: `repo-${repo.id}`,
        label: `Switch Repository: ${repo.label}`,
        category: "Repository",
        onSelect: () => handleSelectRepository(repo.id),
      });
    }
    for (const prd of parsedSnapshot?.prds ?? []) {
      items.push({
        id: `prd-${prd.prd_id}`,
        label: `Edit PRD: ${prd.title} (${prd.prd_id})`,
        category: "PRD",
        onSelect: () => {
          handleSelectPrd(prd.prd_id);
          handleOpenPrdEditor(prd.prd_id);
          setActiveLens("workbench");
        },
      });
    }
    for (const task of parsedSnapshot?.tasks ?? []) {
      items.push({
        id: `task-${task.key}`,
        label: `${task.prd_id}:${task.task_id} — ${task.title}`,
        category: `Task (${task.status})`,
        onSelect: () => {
          setSelectedPrdId(task.prd_id);
          handleSelectTask(task);
          setActiveLens("workbench");
        },
      });
    }
    return items;
  }, [
    resolvedTheme,
    toggleTheme,
    catalog?.workflow.enabled,
    hostStore.hosts,
    activeHost.id,
    handleSelectHost,
    repositories,
    parsedSnapshot,
    handleSelectRepository,
    handleSelectPrd,
    handleOpenPrdEditor,
    handleSelectTask,
  ]);

  const releasableTaskKeys = useMemo(() => {
    const keys = new Set<string>();
    for (const [taskKey, actions] of Object.entries(parsedSnapshot?.actionsByTask ?? {})) {
      if (actions.some((action) => action.id === "release")) {
        keys.add(taskKey);
      }
    }
    return keys;
  }, [parsedSnapshot]);

  const leftPane =
    activeLens === "inbox" ? (
      <ReviewInbox
        inbox={inbox}
        loading={loading}
        onRefresh={() => {
          void refreshInbox();
        }}
        onOpenTask={handleInboxOpenTask}
        onOpenDecision={handleInboxOpenDecision}
      />
    ) : activeLens === "claims" ? (
      <ClaimsLens
        repositoryId={selectedRepoId}
        selectedPrdId={selectedPrdId}
        conflicts={conflicts}
        loading={conflictsLoading}
        workflowEnabled={parsedSnapshot?.workflowEnabled ?? false}
        releasableTaskKeys={releasableTaskKeys}
        mergeCheckByTaskKey={mergeCheckByTaskKey}
        mergeCheckLoadingByTaskKey={mergeCheckLoadingByTaskKey}
        mergeCheckErrorByTaskKey={mergeCheckErrorByTaskKey}
        onRefresh={() => setRefreshTick((t) => t + 1)}
        onOpenTask={(prdId, taskId) => {
          setSelectedPrdId(prdId);
          setRightMode({ kind: "task", prdId, taskId });
          setActiveLens("workbench");
        }}
        onRenewClaim={(prdId, taskId, claimId) => {
          void handleRequestClaimRenew(prdId, taskId, claimId);
        }}
        onReleaseClaim={(prdId, taskId) => {
          handleTaskActionForTarget(prdId, taskId, "release");
        }}
        onCheckMerge={(prdId, taskId) => {
          void handleRunMergeCheck(prdId, taskId);
        }}
      />
    ) : activeLens === "bundles" ? (
      <BundlesLens
        bundles={bundles}
        loading={bundlesLoading}
        workflowEnabled={parsedSnapshot?.workflowEnabled ?? false}
        activePrdId={selectedPrdId}
        tasks={parsedSnapshot?.tasks ?? []}
        checkpointsByBundleId={
          selectedRepoId ? bundleCheckpointsByRepoId[selectedRepoId] : undefined
        }
        onRefresh={() => {
          setBundlesAfterCursor(undefined);
          setRefreshTick((t) => t + 1);
        }}
        onLoadNextPage={(cursor) => setBundlesAfterCursor(cursor)}
        onClaimBundle={(bundleId) => {
          void handleRequestBundleClaim(bundleId);
        }}
        onPreviewCreateBundle={(req) => {
          void handleRequestBundleCreate(req);
        }}
        onPreviewCheckpointBundle={(bundleId, req) => {
          void handleRequestBundleCheckpoint(bundleId, req);
        }}
      />
    ) : activeLens === "events" ? (
      <EventFrontierLens
        status={frontier.status}
        events={frontierLog}
        repoLabelsById={repoLabelsById}
      />
    ) : (
      <LeftPane
        repositoryId={selectedRepoId}
        repositoryLabel={selectedRepo?.label ?? "Repository"}
        parsedSnapshot={parsedSnapshot}
        taskRevisions={snapshot?.task_revisions ?? {}}
        claimTelemetry={snapshot?.claim_telemetry ?? {}}
        latestScoreJob={activeRepoScoreJobs[0] ?? null}
        loading={loading || snapshotLoading}
        selectedPrdId={selectedPrdId}
        selectedTaskKey={selectedTaskKey}
        boardExpanded={boardExpanded}
        onToggleBoardExpanded={() => setBoardExpanded((prev) => !prev)}
        onViewModeChange={(mode) => {
          if (mode !== "columns") {
            setBoardExpanded(false);
          }
        }}
        onSelectPrd={handleSelectPrd}
        onOpenPrdEditor={handleOpenPrdEditor}
        onOpenCreatePrd={() => setCreatePrdModalOpen(true)}
        onOpenScoreModal={() => setScoreModalOpen(true)}
        onRequestPlan={(prdId) => {
          void handleRequestPlan(prdId);
        }}
        onRequestPromoteReady={(prdId) => {
          void handleRequestReviewTasks(prdId);
        }}
        onSelectTask={handleSelectTask}
        onRequestTransition={(task, action, version) => {
          void handleRequestTransition(task, action, version);
        }}
        onRefuseTransition={(msg) => setNoticeBanner(msg)}
      />
    );

  const handleRegisterTaskCasHandlers = useCallback(
    (handlers: {
      getRetryRequest: (latest: TaskInspectionResponseV2) => {
        request: TaskReviseRequestV2;
        localSummary: string;
        applySaved: (updated: TaskInspectionResponseV2) => void;
      };
      adoptServer: (latest: TaskInspectionResponseV2) => void;
    } | null) => {
      taskCasHandlersRef.current = handlers;
    },
    [],
  );

  const handleRegisterPrdCasHandlers = useCallback(
    (handlers: {
      getRetryRequest: (latest: PrdDocumentResponseV2) => {
        request: PrdReviseRequestV2;
        localSummary: string;
        applySaved: (updated: PrdDocumentResponseV2) => void;
      };
      adoptServer: (latest: PrdDocumentResponseV2) => void;
    } | null) => {
      prdCasHandlersRef.current = handlers;
    },
    [],
  );

  const anyModalOpen =
    pendingModal !== null ||
    casConflict !== null ||
    paletteOpen ||
    settingsOpen ||
    hostManagerOpen ||
    hostDiagnosticsOpen ||
    scoreModalOpen ||
    createPrdModalOpen;

  const currentExecutionKey =
    selectedRepoId && taskInspection
      ? `${selectedRepoId}:${taskInspection.prd_id}:${taskInspection.task_id}`
      : null;

  const rightPane = (
    <div className="pane-card right-pane-card">
      {rightLoading ? (
        <p className="pane-muted">Loading details...</p>
      ) : taskInspection && selectedRepoId ? (
        <TaskEditor
          key={`${selectedRepoId}:${taskInspection.prd_id}:${taskInspection.task_id}`}
          repositoryId={selectedRepoId}
          inspection={taskInspection}
          workflowEnabled={parsedSnapshot?.workflowEnabled ?? false}
          saving={savingRevision}
          executionBusy={modalBusy}
          shortcutDisabled={anyModalOpen}
          executionStatus={currentExecutionKey ? (executionByTaskKey[currentExecutionKey] ?? null) : null}
          capabilitiesStatus={executionMetadataByRepoId[selectedRepoId] ?? null}
          snapshotClaimTelemetry={
            snapshot?.claim_telemetry?.[
              `${taskInspection.prd_id}:${taskInspection.task_id}`
            ] ?? null
          }
          mergeCheck={
            currentExecutionKey ? (mergeCheckByTaskKey[currentExecutionKey] ?? null) : null
          }
          mergeCheckLoading={
            currentExecutionKey ? Boolean(mergeCheckLoadingByTaskKey[currentExecutionKey]) : false
          }
          mergeCheckError={
            currentExecutionKey ? (mergeCheckErrorByTaskKey[currentExecutionKey] ?? null) : null
          }
          onSaveRevision={(req, onSaved, summary) => {
            void handleSaveTaskRevision(req, onSaved, summary);
          }}
          onRequestAction={handleTaskActionById}
          onRenewClaim={(claimId) => {
            void handleRequestClaimRenew(taskInspection.prd_id, taskInspection.task_id, claimId);
          }}
          onCheckMerge={() => {
            void handleRunMergeCheck(taskInspection.prd_id, taskInspection.task_id);
          }}
          onPreviewRun={(opts, wall) => {
            void handleRequestExecution("run", opts, wall);
          }}
          onPreviewContinue={(priorId, opts, wall) => {
            void handleRequestExecution("continue", opts, wall, priorId);
          }}
          onPreviewCapabilities={(opts) => {
            void handleRequestExecution("metadata", opts);
          }}
          onRegisterCasHandlers={handleRegisterTaskCasHandlers}
        />
      ) : prdDocument && selectedRepoId ? (
        <PrdEditor
          key={`${selectedRepoId}:${prdDocument.prd_id}`}
          repositoryId={selectedRepoId}
          prd={prdDocument}
          workflowEnabled={parsedSnapshot?.workflowEnabled ?? false}
          saving={savingRevision}
          shortcutDisabled={anyModalOpen}
          onSavePrd={(req, onSaved, summary) => {
            void handleSavePrdRevision(req, onSaved, summary);
          }}
          onRequestPrdAction={(actionReq) => {
            void handleRequestPrdAction(actionReq);
          }}
          onRegisterCasHandlers={handleRegisterPrdCasHandlers}
        />
      ) : (
        <div>
          <h2 className="pane-heading">Task &amp; PRD Cockpit</h2>
          <p className="pane-muted">
            Select a task or click Edit PRD in the left pane to inspect details, edit specs, and
            review proofs. Use <code>j</code>/<code>k</code> to step tasks or{" "}
            <code>⌘K</code> for command palette.
          </p>
        </div>
      )}
    </div>
  );

  return (
    <div className="workbench-shell" data-theme={resolvedTheme}>
      <NavigationRail
        hosts={hostStore.hosts}
        activeHostId={activeHost.id}
        activeHostHasToken={Boolean(activeHostToken)}
        repositories={repositories}
        selectedRepoId={selectedRepoId}
        activeLens={activeLens}
        inboxPendingCount={pendingCount}
        frontierStatus={frontier.status}
        theme={resolvedTheme}
        canWrite={Boolean(catalog?.workflow.enabled)}
        onSelectHost={handleSelectHost}
        onOpenHostManager={() => setHostManagerOpen(true)}
        onOpenHostDiagnostics={() => setHostDiagnosticsOpen(true)}
        onOpenWorkspaceModal={() => setOpenRepoModalOpen(true)}
        onCloseRepository={(repo) => {
          void handleCloseRepository(repo);
        }}
        onSelectInbox={() => {
          previewSeqRef.current += 1;
          setBoardExpanded(false);
          setActiveLens("inbox");
        }}
        onSelectRepository={handleSelectRepository}
        onSelectLens={(lens) => {
          previewSeqRef.current += 1;
          setNoticeBanner(null);
          if (lens !== "workbench") {
            setBoardExpanded(false);
          }
          setActiveLens(lens);
        }}
        onToggleTheme={toggleTheme}
        onOpenSettings={() => setSettingsOpen(true)}
      />
      <main className="workbench-main">
        <header className="titlebar">
          <div className="titlebar-title">
            <span>{selectedRepo ? selectedRepo.label : "Anvil Workbench"}</span>
            <span className="titlebar-subtitle">
              {catalog ? `${activeHost.label} · ${catalog.machine.label}` : activeHost.label}
            </span>
          </div>
          <div className="titlebar-actions">
            {catalog && (
              <span
                className="live-pill"
                title={`Change watcher status: ${frontier.status}`}
                aria-label={`Change watcher: ${frontier.status}`}
              >
                <span className="frontier-dot" data-status={frontier.status} aria-hidden="true" />
                <span>
                  {frontier.status === "connected"
                    ? "Live"
                    : frontier.status === "reconnecting"
                      ? "Reconnecting"
                      : frontier.status === "offline"
                        ? "Offline"
                        : "Connecting"}
                </span>
              </span>
            )}
            <button
              type="button"
              className="btn-secondary"
              onClick={handleManualRefresh}
              aria-label="Refresh workbench"
            >
              Refresh
            </button>
            {hostSettings?.llm_provider && (
              <span className="mode-badge" title="Active host harness provider">
                {hostSettings.llm_provider}
              </span>
            )}
            <button
              type="button"
              className="btn-secondary"
              onClick={() => setPaletteOpen(true)}
              aria-label="Open command palette"
            >
              ⌘K Jump
            </button>
            {catalog && (
              <span className={`mode-badge ${catalog.workflow.enabled ? "is-writable" : ""}`}>
                {catalog.workflow.enabled
                  ? `write: ${catalog.workflow.actor ?? "operator"}`
                  : "read-only"}
              </span>
            )}
          </div>
        </header>

        {errorMessage && (
          <div className="status-banner" role="alert">
            {errorMessage}
          </div>
        )}
        {noticeBanner && (
          <div className="notice-banner" role="status">
            <span>{noticeBanner}</span>
            <button
              type="button"
              className="btn-ghost"
              onClick={() => setNoticeBanner(null)}
              aria-label="Dismiss notice"
            >
              Dismiss
            </button>
          </div>
        )}

        <SplitPane
          left={leftPane}
          right={rightPane}
          hideRight={activeLens === "workbench" && boardExpanded}
        />
      </main>

      <ActionConfirmModal
        preview={pendingModal?.preview ?? null}
        busy={modalBusy}
        confirmDisabled={modalRetryBlocked}
        error={modalError}
        onCancel={handleCancelModal}
        onConfirm={(payload) => {
          void handleConfirmModal(payload);
        }}
      />

      <CasConfirmModal
        conflict={casConflict}
        busy={casLoading || savingRevision}
        onReloadServer={() => {
          void handleReloadCasServer();
        }}
        onAdoptServer={handleAdoptCasServer}
        onRetrySave={handleRetryCasSave}
        onClose={() => {
          if (!casLoading && !savingRevision) {
            setCasConflict(null);
          }
        }}
      />

      <CommandPalette
        open={paletteOpen}
        items={paletteItems}
        onClose={() => setPaletteOpen(false)}
      />

      <SettingsModal
        key={hostSwitchEpoch}
        open={settingsOpen}
        client={client}
        onClose={() => setSettingsOpen(false)}
        onSaved={(outcome) => {
          setHostSettings(outcome.settings);
          setNoticeBanner(
            outcome.updated_keys.length > 0
              ? `Saved global settings (${outcome.updated_keys.join(", ")}).`
              : "Saved global settings.",
          );
        }}
      />

      <HostManagerModal
        open={hostManagerOpen}
        hosts={hostStore.hosts}
        activeHostId={activeHost.id}
        tokens={hostTokens}
        onClose={() => setHostManagerOpen(false)}
        onSelectHost={handleSelectHost}
        onSaveHost={handleSaveHost}
        onRemoveHost={handleRemoveHost}
      />

      <HostDiagnosticsModal
        key={`host-diag-${hostSwitchEpoch}`}
        open={hostDiagnosticsOpen}
        client={client}
        activeHost={activeHost}
        activeHostHasToken={Boolean(activeHostToken)}
        onClose={() => setHostDiagnosticsOpen(false)}
      />

      <ScoreModal
        key={`score-${hostSwitchEpoch}-${selectedRepoId ?? "none"}`}
        open={scoreModalOpen}
        client={client}
        repositoryId={selectedRepoId}
        activePrdId={selectedPrdId}
        selectedTask={scoreSelectedTask}
        scoreJobs={activeRepoScoreJobs}
        onClose={() => setScoreModalOpen(false)}
        onPreviewScore={(req) => {
          void handleRequestScore(req);
        }}
        onSyncScoreJobs={handleSyncScoreJobs}
        onOpenTask={(prdId, taskId) => {
          setSelectedPrdId(prdId);
          setRightMode({ kind: "task", prdId, taskId });
          setActiveLens("workbench");
        }}
      />

      <CreatePrdModal
        open={createPrdModalOpen}
        onClose={() => setCreatePrdModalOpen(false)}
        onPreviewCreatePrd={(req) => {
          void handleRequestCreatePrd(req);
        }}
      />

      <OpenRepositoryModal
        key={`open-repo-${hostSwitchEpoch}`}
        open={openRepoModalOpen}
        client={client}
        activeHostLabel={activeHost.label}
        onClose={() => setOpenRepoModalOpen(false)}
        onOpened={(resp) => {
          void handleRepositoryOpened(resp);
        }}
      />
    </div>
  );
}
export default App;

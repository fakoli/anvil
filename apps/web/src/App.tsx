import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { AnvilApiClient, ApiV2ClientError } from "./api/client";
import type {
  ActionConfirmation,
  BundlesResponseV2,
  CatalogResponseV2,
  FrontierEventV2,
  InboxResponseV2,
  PrdDocumentResponseV2,
  PreviewResponseV2,
  RepositorySnapshotResponseV2,
  TaskInspectionResponseV2,
} from "./api/schema.generated";
import { parseSnapshotData } from "./api/snapshotTypes";
import type { TaskEntry, WorkflowActionEntry } from "./api/snapshotTypes";
import { useFrontierEvents } from "./api/useFrontierEvents";
import type { UseFrontierEventsOptions } from "./api/useFrontierEvents";
import { ActionConfirmModal } from "./components/ActionConfirmModal";
import { BundlesLens } from "./components/BundlesLens";
import { EventFrontierLens } from "./components/EventFrontierLens";
import { LeftPane } from "./components/LeftPane";
import { NavigationRail } from "./components/NavigationRail";
import type { WorkbenchLens } from "./components/NavigationRail";
import { ReviewInbox } from "./components/ReviewInbox";
import { SplitPane } from "./components/SplitPane";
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
  | { kind: "task"; repoId: string; prdId: string; taskId: string; preview: PreviewResponseV2 }
  | { kind: "bundle"; repoId: string; bundleId: string; preview: PreviewResponseV2 };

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
  const client = useMemo(() => providedClient ?? new AnvilApiClient(), [providedClient]);
  const { resolvedTheme, toggleTheme } = useTheme();

  const [catalog, setCatalog] = useState<CatalogResponseV2 | null>(null);
  const [inbox, setInbox] = useState<InboxResponseV2 | null>(null);
  const [selectedRepoId, setSelectedRepoId] = useState<string | null>(null);
  const [selectedPrdId, setSelectedPrdId] = useState<string | null>(null);
  const [rightMode, setRightMode] = useState<RightMode>(null);
  const [activeLens, setActiveLens] = useState<WorkbenchLens>("workbench");

  const [snapshot, setSnapshot] = useState<RepositorySnapshotResponseV2 | null>(null);
  const [taskInspection, setTaskInspection] = useState<TaskInspectionResponseV2 | null>(null);
  const [prdDocument, setPrdDocument] = useState<PrdDocumentResponseV2 | null>(null);
  const [bundles, setBundles] = useState<BundlesResponseV2 | null>(null);
  const [frontierLog, setFrontierLog] = useState<FrontierEventV2[]>([]);

  const [loading, setLoading] = useState<boolean>(true);
  const [snapshotLoading, setSnapshotLoading] = useState<boolean>(false);
  const [bundlesLoading, setBundlesLoading] = useState<boolean>(false);
  const [rightLoading, setRightLoading] = useState<boolean>(false);
  const [noticeBanner, setNoticeBanner] = useState<string | null>(null);

  const [pendingModal, setPendingModal] = useState<PendingModal | null>(null);
  const [modalBusy, setModalBusy] = useState<boolean>(false);
  const [modalRetryBlocked, setModalRetryBlocked] = useState<boolean>(false);
  const [modalError, setModalError] = useState<string | null>(null);

  const [errors, setErrors] = useState<{
    catalog?: string;
    inbox?: string;
    snapshot?: string;
    right?: string;
    bundles?: string;
  }>({});
  const [refreshTick, setRefreshTick] = useState(0);
  const [bundlesAfterCursor, setBundlesAfterCursor] = useState<string | undefined>(undefined);

  const selectionSeqRef = useRef(0);
  const inboxSeqRef = useRef(0);
  const rightSeqRef = useRef(0);
  const bundlesSeqRef = useRef(0);
  const previewSeqRef = useRef(0);
  const modalEpochRef = useRef(0);
  const modalBusyRef = useRef(false);
  const loadedSnapshotRepoIdRef = useRef<string | null>(null);
  const loadedRightKeyRef = useRef<string | null>(null);
  const pendingJumpRef = useRef<PendingJump | null>(null);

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

  const loadBootstrap = useCallback(
    async (signal?: AbortSignal) => {
      try {
        const nextCatalog = await client.getCatalog({ signal });
        if (signal?.aborted) {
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
        if (signal?.aborted || (err as { name?: string })?.name === "AbortError") {
          return;
        }
        const message = formatError(err, "Failed to load Anvil catalog.");
        setErrors((prev) => ({ ...prev, catalog: message }));
        return;
      } finally {
        if (!signal?.aborted) {
          setLoading(false);
        }
      }
      await refreshInbox(signal);
    },
    [client, refreshInbox],
  );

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

  const eventsUrl = useMemo(() => client.getEventsUrl(), [client]);
  const frontier = useFrontierEvents({
    eventsUrl,
    enabled: catalog !== null,
    createEventSource,
    onFrontier: (event) => {
      setFrontierLog((prev) => [event, ...prev].slice(0, 30));
      setRefreshTick((count) => count + 1);
    },
  });

  const repositories = catalog?.repositories ?? [];
  const selectedRepo = repositories.find((repo) => repo.id === selectedRepoId) ?? null;
  const repoLabelsById = useMemo(
    () => Object.fromEntries(repositories.map((repo) => [repo.id, repo.label])),
    [repositories],
  );
  const pendingCount =
    (inbox?.summary.needs_review_count ?? 0) + (inbox?.summary.decision_count ?? 0);

  const resetRepoContext = useCallback(
    (nextRepoId: string, jump: PendingJump | null) => {
      pendingJumpRef.current = jump;
      rightSeqRef.current += 1;
      bundlesSeqRef.current += 1;
      previewSeqRef.current += 1;
      modalEpochRef.current += 1;
      loadedSnapshotRepoIdRef.current = null;
      loadedRightKeyRef.current = null;
      modalBusyRef.current = false;
      setSnapshot(null);
      setSnapshotLoading(true);
      setSelectedPrdId(null);
      setRightMode(null);
      setTaskInspection(null);
      setPrdDocument(null);
      setRightLoading(false);
      setBundles(null);
      setBundlesLoading(false);
      setBundlesAfterCursor(undefined);
      setPendingModal(null);
      setModalBusy(false);
      setModalRetryBlocked(false);
      setModalError(null);
      setErrors((prev) => ({
        ...prev,
        snapshot: undefined,
        right: undefined,
        bundles: undefined,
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

  const handleSelectPrd = useCallback((prdId: string) => {
    pendingJumpRef.current = null;
    rightSeqRef.current += 1;
    previewSeqRef.current += 1;
    loadedRightKeyRef.current = null;
    setNoticeBanner(null);
    setSelectedPrdId(prdId);
    setRightMode(null);
    setTaskInspection(null);
    setPrdDocument(null);
    setErrors((prev) => (prev.right === undefined ? prev : { ...prev, right: undefined }));
  }, []);

  const handleOpenPrdEditor = useCallback((prdId: string) => {
    setNoticeBanner(null);
    setErrors((prev) => (prev.right === undefined ? prev : { ...prev, right: undefined }));
    setRightMode({ kind: "prd", prdId });
  }, []);

  const handleSelectTask = useCallback((task: TaskEntry) => {
    setNoticeBanner(null);
    setErrors((prev) => (prev.right === undefined ? prev : { ...prev, right: undefined }));
    setRightMode({ kind: "task", prdId: task.prd_id, taskId: task.task_id });
  }, []);

  const handleInboxOpenTask = useCallback(
    (repoId: string, prdId: string, taskId: string) => {
      setNoticeBanner(null);
      if (repoId === selectedRepoId) {
        pendingJumpRef.current = null;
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
        } else {
          await client.confirmBundleClaim(pendingModal.repoId, pendingModal.bundleId, {
            preview_id: payload.preview_id,
            confirmed: true,
          });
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
    [client, pendingModal, modalRetryBlocked],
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
    ) : activeLens === "bundles" ? (
      <BundlesLens
        bundles={bundles}
        loading={bundlesLoading}
        workflowEnabled={parsedSnapshot?.workflowEnabled ?? false}
        onRefresh={() => {
          setBundlesAfterCursor(undefined);
          setRefreshTick((t) => t + 1);
        }}
        onLoadNextPage={(cursor) => setBundlesAfterCursor(cursor)}
        onClaimBundle={(bundleId) => {
          void handleRequestBundleClaim(bundleId);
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
        loading={loading || snapshotLoading}
        selectedPrdId={selectedPrdId}
        selectedTaskKey={selectedTaskKey}
        onSelectPrd={handleSelectPrd}
        onOpenPrdEditor={handleOpenPrdEditor}
        onSelectTask={handleSelectTask}
        onRequestTransition={(task, action, version) => {
          void handleRequestTransition(task, action, version);
        }}
        onRefuseTransition={(msg) => setNoticeBanner(msg)}
      />
    );

  const rightPane = (
    <div className="pane-card">
      {rightLoading ? (
        <p className="pane-muted">Loading details...</p>
      ) : taskInspection ? (
        <div>
          <div className="right-preview-header">
            <span className="task-id-pill">
              {taskInspection.prd_id}:{taskInspection.task_id}
            </span>
            <span className="rev-pill">v{taskInspection.revision}</span>
          </div>
          <h2 className="pane-heading">
            {typeof taskInspection.task.title === "string"
              ? taskInspection.task.title
              : taskInspection.task_id}
          </h2>
          <p className="pane-muted">
            Status: {String(taskInspection.task.status ?? "unknown")} &middot;{" "}
            {taskInspection.editable ? "Editable" : taskInspection.editability_reason ?? "Locked"}
            {" "}&middot; Diff files: {taskInspection.git_diff.files_changed_count ?? 0}
          </p>
          {typeof taskInspection.task.description === "string" &&
            taskInspection.task.description && (
              <p className="right-preview-body">{taskInspection.task.description}</p>
            )}
        </div>
      ) : prdDocument ? (
        <div>
          <div className="right-preview-header">
            <span className="task-id-pill">PRD: {prdDocument.prd_id}</span>
            <span className="prd-status-pill">{prdDocument.status}</span>
            <span className="rev-pill">v{prdDocument.revision}</span>
          </div>
          <h2 className="pane-heading">{prdDocument.title}</h2>
          <p className="pane-muted">
            {prdDocument.decisions.length} unresolved decision item(s)
          </p>
          {prdDocument.markdown && (
            <pre className="prd-preview-excerpt">{prdDocument.markdown.slice(0, 800)}</pre>
          )}
        </div>
      ) : (
        <div>
          <h2 className="pane-heading">Task &amp; PRD Cockpit</h2>
          <p className="pane-muted">
            Select a task or click Edit PRD in the left pane to inspect details, edit specs, and
            review proofs.
          </p>
        </div>
      )}
    </div>
  );

  return (
    <div className="workbench-shell" data-theme={resolvedTheme}>
      <NavigationRail
        repositories={repositories}
        selectedRepoId={selectedRepoId}
        activeLens={activeLens}
        inboxPendingCount={pendingCount}
        frontierStatus={frontier.status}
        theme={resolvedTheme}
        onSelectInbox={() => {
          previewSeqRef.current += 1;
          setActiveLens("inbox");
        }}
        onSelectRepository={handleSelectRepository}
        onSelectLens={(lens) => {
          previewSeqRef.current += 1;
          setNoticeBanner(null);
          setActiveLens(lens);
        }}
        onToggleTheme={toggleTheme}
      />
      <main className="workbench-main">
        <header className="titlebar">
          <div className="titlebar-title">
            <span>{selectedRepo ? selectedRepo.label : "Anvil Workbench"}</span>
            {catalog && <span className="titlebar-subtitle">{catalog.machine.label}</span>}
          </div>
          <div>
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

        <SplitPane left={leftPane} right={rightPane} />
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
    </div>
  );
}
export default App;

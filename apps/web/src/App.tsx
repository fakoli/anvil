import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { AnvilApiClient, ApiV2ClientError } from "./api/client";
import type {
  CatalogResponseV2,
  InboxResponseV2,
  RepositorySnapshotResponseV2,
} from "./api/schema.generated";
import { useFrontierEvents } from "./api/useFrontierEvents";
import type { UseFrontierEventsOptions } from "./api/useFrontierEvents";
import { NavigationRail } from "./components/NavigationRail";
import type { WorkbenchLens } from "./components/NavigationRail";
import { SplitPane } from "./components/SplitPane";
import { useTheme } from "./theme/useTheme";

export interface AppProps {
  client?: AnvilApiClient;
  createEventSource?: UseFrontierEventsOptions["createEventSource"];
}

export function App({ client: providedClient, createEventSource }: AppProps) {
  const client = useMemo(() => providedClient ?? new AnvilApiClient(), [providedClient]);
  const { resolvedTheme, toggleTheme } = useTheme();

  const [catalog, setCatalog] = useState<CatalogResponseV2 | null>(null);
  const [inbox, setInbox] = useState<InboxResponseV2 | null>(null);
  const [selectedRepoId, setSelectedRepoId] = useState<string | null>(null);
  const [activeLens, setActiveLens] = useState<WorkbenchLens>("workbench");
  const [snapshot, setSnapshot] = useState<RepositorySnapshotResponseV2 | null>(null);
  const [loading, setLoading] = useState<boolean>(true);
  const [errors, setErrors] = useState<{
    catalog?: string;
    inbox?: string;
    snapshot?: string;
  }>({});
  const [frontierTick, setFrontierTick] = useState(0);

  const selectionSeqRef = useRef(0);
  const errorMessage = errors.catalog ?? errors.snapshot ?? errors.inbox ?? null;

  const refreshInbox = useCallback(
    async (signal?: AbortSignal) => {
      try {
        const nextInbox = await client.getInbox({ signal });
        if (!signal?.aborted) {
          setInbox(nextInbox);
          setErrors((prev) => (prev.inbox === undefined ? prev : { ...prev, inbox: undefined }));
        }
      } catch (err) {
        if (signal?.aborted || (err as { name?: string })?.name === "AbortError") {
          return;
        }
        const message =
          err instanceof ApiV2ClientError
            ? `${err.code}: ${err.message}`
            : err instanceof Error
              ? err.message
              : "Failed to load review inbox.";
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
        const message =
          err instanceof ApiV2ClientError
            ? `${err.code}: ${err.message}`
            : err instanceof Error
              ? err.message
              : "Failed to load Anvil catalog.";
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
    if (frontierTick === 0) {
      return;
    }
    const controller = new AbortController();
    void refreshInbox(controller.signal);
    return () => controller.abort();
  }, [frontierTick, refreshInbox]);

  useEffect(() => {
    if (!selectedRepoId) {
      setSnapshot(null);
      return;
    }
    const seq = ++selectionSeqRef.current;
    const controller = new AbortController();
    setSnapshot((prev) => (prev?.repository.id === selectedRepoId ? prev : null));

    void client
      .getRepositorySnapshot(selectedRepoId, { signal: controller.signal })
      .then((nextSnapshot) => {
        if (controller.signal.aborted || seq !== selectionSeqRef.current) {
          return;
        }
        setSnapshot(nextSnapshot);
        setErrors((prev) => (prev.snapshot === undefined ? prev : { ...prev, snapshot: undefined }));
      })
      .catch((err) => {
        if (controller.signal.aborted || seq !== selectionSeqRef.current) {
          return;
        }
        const message =
          err instanceof ApiV2ClientError
            ? `${err.code}: ${err.message}`
            : err instanceof Error
              ? err.message
              : "Failed to load repository snapshot.";
        setErrors((prev) => ({ ...prev, snapshot: message }));
      });

    return () => controller.abort();
  }, [client, selectedRepoId, frontierTick]);

  const eventsUrl = useMemo(() => client.getEventsUrl(), [client]);
  const frontier = useFrontierEvents({
    eventsUrl,
    enabled: catalog !== null,
    createEventSource,
    onFrontier: () => {
      setFrontierTick((count) => count + 1);
    },
  });

  const repositories = catalog?.repositories ?? [];
  const selectedRepo = repositories.find((repo) => repo.id === selectedRepoId) ?? null;
  const pendingCount =
    (inbox?.summary.needs_review_count ?? 0) + (inbox?.summary.decision_count ?? 0);

  const handleSelectRepository = useCallback((repositoryId: string) => {
    setSelectedRepoId(repositoryId);
    setActiveLens((lens) => (lens === "inbox" ? "workbench" : lens));
  }, []);

  const leftPane = (
    <div className="pane-card">
      <h2 className="pane-heading">
        {activeLens === "inbox"
          ? "Review Inbox"
          : activeLens === "bundles"
            ? "Execution Bundles"
            : activeLens === "events"
              ? "Event Frontier"
              : selectedRepo
                ? `${selectedRepo.label} — Stages & Columns`
                : "Repositories"}
      </h2>
      {loading ? (
        <p className="pane-muted">Connecting to local Anvil API v2 daemon...</p>
      ) : activeLens === "inbox" ? (
        <p className="pane-muted">
          {pendingCount === 0
            ? "No pending review tasks or PRD decisions across enrolled repositories."
            : `${inbox?.summary.needs_review_count ?? 0} task(s) in review, ${inbox?.summary.decision_count ?? 0} open PRD decision(s).`}
        </p>
      ) : snapshot ? (
        <p className="pane-muted">
          Project {snapshot.repository.project_id} loaded at {snapshot.observed_at}.
        </p>
      ) : (
        <p className="pane-muted">Select an enrolled repository to inspect PRDs and tasks.</p>
      )}
    </div>
  );

  const rightPane = (
    <div className="pane-card">
      <h2 className="pane-heading">Task &amp; PRD Cockpit</h2>
      <p className="pane-muted">
        Select a task or PRD to open the inline versioned editor, 3-reviewer gate, and proof
        diff viewer.
      </p>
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
        onSelectInbox={() => setActiveLens("inbox")}
        onSelectRepository={handleSelectRepository}
        onSelectLens={setActiveLens}
        onToggleTheme={toggleTheme}
      />
      <main className="workbench-main">
        <header className="titlebar">
          <div className="titlebar-title">
            <span>{selectedRepo ? selectedRepo.label : "Anvil Workbench"}</span>
            {catalog && (
              <span className="titlebar-subtitle">
                {catalog.machine.label}
              </span>
            )}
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

        <SplitPane left={leftPane} right={rightPane} />
      </main>
    </div>
  );
}
export default App;

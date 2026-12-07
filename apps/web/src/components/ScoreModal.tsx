import { useEffect, useRef, useState } from "react";
import type { FormEvent } from "react";
import type { AnvilApiClient } from "../api/client";
import type {
  HarnessCapabilityV2,
  HarnessesResponseV2,
  ScoreJobStatusV2,
  ScorePreviewRequestV2,
} from "../api/schema.generated";

export interface ScoreModalProps {
  open: boolean;
  client: AnvilApiClient;
  repositoryId: string | null;
  activePrdId: string | null;
  selectedTask?: { prdId: string; taskId: string } | null;
  scoreJobs: ScoreJobStatusV2[];
  onClose: () => void;
  onPreviewScore: (request: ScorePreviewRequestV2) => void;
  onSyncScoreJobs?: (jobs: ScoreJobStatusV2[]) => void;
  onOpenTask?: (prdId: string, taskId: string) => void;
}

type ScoreScope = "prd" | "task" | "all_prds";
type EffortOption = "" | "low" | "medium" | "high" | "xhigh" | "max";

export function ScoreModal({
  open,
  client,
  repositoryId,
  activePrdId,
  selectedTask = null,
  scoreJobs,
  onClose,
  onPreviewScore,
  onSyncScoreJobs,
  onOpenTask,
}: ScoreModalProps) {
  const [harnesses, setHarnesses] = useState<HarnessesResponseV2 | null>(null);
  const [useLlm, setUseLlm] = useState(false);
  const [provider, setProvider] = useState<NonNullable<ScorePreviewRequestV2["provider"]>>("agent-sdk");
  const [model, setModel] = useState("");
  const [reasoningEffort, setReasoningEffort] = useState<EffortOption>("");
  const [scope, setScope] = useState<ScoreScope>("prd");
  const [rescore, setRescore] = useState(false);
  const [loading, setLoading] = useState(false);
  const [formError, setFormError] = useState<string | null>(null);

  const dialogRef = useRef<HTMLDivElement | null>(null);
  const closeButtonRef = useRef<HTMLButtonElement | null>(null);
  const loadSeqRef = useRef(0);
  const onSyncScoreJobsRef = useRef(onSyncScoreJobs);
  onSyncScoreJobsRef.current = onSyncScoreJobs;
  const onCloseRef = useRef(onClose);
  onCloseRef.current = onClose;
  const initialScopeRef = useRef<ScoreScope>("prd");
  initialScopeRef.current = selectedTask ? "task" : activePrdId ? "prd" : "all_prds";

  useEffect(() => {
    if (!open || !repositoryId) {
      return;
    }
    const previousFocus =
      document.activeElement instanceof HTMLElement ? document.activeElement : null;
    queueMicrotask(() => closeButtonRef.current?.focus());

    return () => {
      if (previousFocus && previousFocus.isConnected) {
        previousFocus.focus();
      }
    };
  }, [open, repositoryId]);

  useEffect(() => {
    if (!open || !repositoryId) {
      return;
    }
    const seq = ++loadSeqRef.current;
    const controller = new AbortController();
    setFormError(null);
    setUseLlm(false);
    setRescore(false);
    setScope(initialScopeRef.current);
    setLoading(true);

    void Promise.allSettled([
      client.getHarnesses({ signal: controller.signal }),
      client.getSettings({ signal: controller.signal }),
      client.listScoreJobs(repositoryId, { signal: controller.signal }),
    ]).then(([harnessesRes, settingsRes, jobsRes]) => {
      if (controller.signal.aborted || seq !== loadSeqRef.current) {
        return;
      }
      setLoading(false);
      if (harnessesRes.status === "fulfilled" && Array.isArray(harnessesRes.value?.harnesses)) {
        setHarnesses(harnessesRes.value);
        const activeId = harnessesRes.value.active_provider;
        const matched = harnessesRes.value.harnesses.find((h) => h.id === activeId);
        if (matched && (matched.billing_mode === "subscription" || harnessesRes.value.llm_allow_api)) {
          setProvider(matched.id);
        }
      }
      if (settingsRes.status === "fulfilled" && settingsRes.value && typeof settingsRes.value === "object") {
        if (typeof settingsRes.value.llm_model === "string") {
          setModel(settingsRes.value.llm_model);
        }
        if (settingsRes.value.llm_reasoning_effort) {
          setReasoningEffort(settingsRes.value.llm_reasoning_effort);
        }
      }
      if (jobsRes.status === "fulfilled" && Array.isArray(jobsRes.value?.jobs)) {
        onSyncScoreJobsRef.current?.(jobsRes.value.jobs);
      }
    });

    return () => {
      controller.abort();
    };
  }, [open, client, repositoryId]);

  useEffect(() => {
    if (!open) {
      return;
    }
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        event.preventDefault();
        onCloseRef.current();
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [open]);

  if (!open || !repositoryId) {
    return null;
  }

  const subscriptionHarnesses: HarnessCapabilityV2[] = (harnesses?.harnesses ?? []).filter(
    (h) => h.billing_mode === "subscription",
  );
  const apiTokenProviders: HarnessCapabilityV2[] = (harnesses?.harnesses ?? []).filter(
    (h) => h.billing_mode === "api_token",
  );
  const allowApi = harnesses?.llm_allow_api === true;

  const handleSubmit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (scope === "prd" && !activePrdId) {
      setFormError("Select an active PRD or switch scope to All PRDs.");
      return;
    }
    if (scope === "task" && !selectedTask) {
      setFormError("Select a task first or choose PRD / All PRDs scope.");
      return;
    }

    const request: ScorePreviewRequestV2 = {
      use_llm: useLlm,
      rescore,
    };

    if (scope === "all_prds") {
      request.all_prds = true;
    } else if (scope === "task" && selectedTask) {
      request.prd_id = selectedTask.prdId;
      request.task_id = selectedTask.taskId;
    } else if (activePrdId) {
      request.prd_id = activePrdId;
    }

    if (useLlm) {
      request.provider = provider;
      const trimmedModel = model.trim();
      if (trimmedModel) {
        request.model = trimmedModel;
      }
      if (reasoningEffort) {
        request.reasoning_effort = reasoningEffort;
      }
    }

    setFormError(null);
    onClose();
    onPreviewScore(request);
  };

  return (
    <div className="modal-backdrop" role="presentation">
      <div
        ref={dialogRef}
        tabIndex={-1}
        className="modal-card modal-card-settings"
        role="dialog"
        aria-modal="true"
        aria-label="Score Tasks"
      >
        <div className="settings-modal-header">
          <div>
            <h2 className="modal-title">Score Tasks &amp; Expansion Queue</h2>
            <p className="pane-muted">
              Run deterministic scoring or dispatch a bounded LLM harness scoring job (Preview
              &rarr; Confirm).
            </p>
          </div>
          <button
            ref={closeButtonRef}
            type="button"
            className="btn-ghost"
            onClick={onClose}
            aria-label="Close score dialog"
          >
            Close
          </button>
        </div>

        <form className="settings-body" onSubmit={handleSubmit}>
          {formError && (
            <div className="modal-error" role="alert">
              {formError}
            </div>
          )}

          <section className="settings-section" aria-label="Scoring Mode">
            <h3 className="inbox-section-title">Scoring Engine</h3>
            <div className="harness-grid">
              <button
                type="button"
                className={`harness-card ${!useLlm ? "is-selected" : ""}`}
                aria-pressed={!useLlm}
                onClick={() => setUseLlm(false)}
              >
                <div className="harness-card-top">
                  <strong>Deterministic (No LLM)</strong>
                  <span className="rev-pill">Fast</span>
                </div>
                <p className="harness-detail">
                  Rule-based complexity &amp; blast-radius scoring with zero token usage.
                </p>
              </button>

              {subscriptionHarnesses.map((item) => {
                const selected = useLlm && provider === item.id;
                return (
                  <button
                    key={item.id}
                    type="button"
                    className={`harness-card ${selected ? "is-selected" : ""} ${!item.available ? "is-dimmed" : ""}`}
                    aria-pressed={selected}
                    onClick={() => {
                      setUseLlm(true);
                      setProvider(item.id);
                    }}
                  >
                    <div className="harness-card-top">
                      <strong>{item.label}</strong>
                      <span className="mode-badge is-writable">Subscription</span>
                    </div>
                    <p className="harness-detail">{item.status_detail}</p>
                  </button>
                );
              })}

              {subscriptionHarnesses.length === 0 && (
                <button
                  type="button"
                  className={`harness-card ${useLlm ? "is-selected" : ""}`}
                  aria-pressed={useLlm}
                  onClick={() => {
                    setUseLlm(true);
                    setProvider("agent-sdk");
                  }}
                >
                  <div className="harness-card-top">
                    <strong>Subscription Harness</strong>
                    <span className="mode-badge is-writable">LLM</span>
                  </div>
                  <p className="harness-detail">
                    Use configured subscription harness (<code>agent-sdk</code>, <code>codex</code>,
                    or <code>agy</code>).
                  </p>
                </button>
              )}
            </div>

            {apiTokenProviders.length > 0 && (
              <div className="cockpit-meta-block">
                <div className="cas-compare-label">
                  API-Token Providers (Opt-In{allowApi ? "" : " — disabled in global settings"})
                </div>
                <div className="harness-grid">
                  {apiTokenProviders.map((item) => {
                    const selected = useLlm && provider === item.id;
                    return (
                      <button
                        key={item.id}
                        type="button"
                        disabled={!allowApi}
                        className={`harness-card ${selected ? "is-selected" : ""} ${!allowApi ? "is-dimmed" : ""}`}
                        aria-pressed={selected}
                        onClick={() => {
                          setUseLlm(true);
                          setProvider(item.id);
                        }}
                      >
                        <div className="harness-card-top">
                          <strong>{item.label}</strong>
                          <span className="rev-pill">API Token</span>
                        </div>
                        <p className="harness-detail">{item.status_detail}</p>
                      </button>
                    );
                  })}
                </div>
              </div>
            )}
          </section>

          <section className="settings-section" aria-label="Scope and Options">
            <div className="settings-fields-grid">
              <label className="modal-field">
                <span className="modal-label">Scope</span>
                <select
                  aria-label="Score scope"
                  className="modal-input"
                  value={scope}
                  onChange={(e) => setScope(e.target.value as ScoreScope)}
                >
                  {selectedTask && (
                    <option value="task">
                      Selected Task ({selectedTask.prdId}:{selectedTask.taskId})
                    </option>
                  )}
                  <option value="prd" disabled={!activePrdId}>
                    Active PRD ({activePrdId ?? "none"})
                  </option>
                  <option value="all_prds">All PRDs in Repository</option>
                </select>
              </label>

              {useLlm && (
                <>
                  <label className="modal-field">
                    <span className="modal-label">Model Override (optional)</span>
                    <input
                      type="text"
                      className="modal-input"
                      aria-label="Score model override"
                      placeholder="inherited from settings"
                      value={model}
                      onChange={(e) => setModel(e.target.value)}
                    />
                  </label>

                  <label className="modal-field">
                    <span className="modal-label">Reasoning Effort</span>
                    <select
                      aria-label="Score reasoning effort"
                      className="modal-input"
                      value={reasoningEffort}
                      onChange={(e) => setReasoningEffort(e.target.value as EffortOption)}
                    >
                      <option value="">Inherited</option>
                      <option value="low">low</option>
                      <option value="medium">medium</option>
                      <option value="high">high</option>
                      <option value="xhigh">xhigh</option>
                      <option value="max">max</option>
                    </select>
                  </label>
                </>
              )}
            </div>

            <label className="settings-checkbox-row">
              <input
                type="checkbox"
                checked={rescore}
                onChange={(e) => setRescore(e.target.checked)}
              />
              <span>Rescore already-scored tasks</span>
            </label>
          </section>

          {scoreJobs.length > 0 && (
            <section className="settings-section" aria-label="Recent Score Jobs">
              <h3 className="inbox-section-title">
                Background Score Jobs {loading ? "(syncing...)" : `(${scoreJobs.length})`}
              </h3>
              <div className="cockpit-list">
                {scoreJobs.slice(0, 5).map((job) => (
                  <div key={job.job_id} className="cockpit-card">
                    <div className="cockpit-card-top">
                      <span>
                        <code>{job.job_id}</code> &middot;{" "}
                        {job.all_prds
                          ? "all PRDs"
                          : job.task_id
                            ? `${job.prd_id ?? "default"}:${job.task_id}`
                            : (job.prd_id ?? "default")}
                      </span>
                      <span
                        className={`verdict-pill ${
                          job.state === "succeeded"
                            ? "is-pass"
                            : job.state === "failed"
                              ? "is-danger"
                              : "is-warn"
                        }`}
                      >
                        {job.state}
                      </span>
                    </div>
                    {typeof job.scored_count === "number" && (
                      <p className="harness-detail">
                        Scored {job.scored_count} task(s)
                        {job.provider_used ? ` via ${job.provider_used}` : ""}.
                      </p>
                    )}
                    {job.error_message && (
                      <p className="cockpit-card-body">{job.error_message}</p>
                    )}
                    {Array.isArray(job.expansion_queue) && job.expansion_queue.length > 0 && (
                      <div className="cockpit-meta-block">
                        <div className="cas-compare-label">
                          Expansion Queue ({job.expansion_queue.length})
                        </div>
                        <ul className="proof-list">
                          {job.expansion_queue.map((cand) => (
                            <li key={cand.task_id} className="proof-row">
                              <span>
                                <strong>{cand.task_id}</strong> (cx:{cand.complexity}, depth:
                                {cand.depth}, ~{cand.suggested_subtasks} subtasks) — {cand.title}
                              </span>
                              {onOpenTask && (
                                <button
                                  type="button"
                                  className="btn-ghost"
                                  onClick={() => {
                                    onOpenTask(job.prd_id ?? activePrdId ?? "default", cand.task_id);
                                    onClose();
                                  }}
                                >
                                  Inspect
                                </button>
                              )}
                            </li>
                          ))}
                        </ul>
                      </div>
                    )}
                  </div>
                ))}
              </div>
            </section>
          )}

          <div className="modal-actions">
            <button type="button" className="btn-secondary" onClick={onClose}>
              Cancel
            </button>
            <button type="submit" className="btn-primary">
              Preview Score
            </button>
          </div>
        </form>
      </div>
    </div>
  );
}

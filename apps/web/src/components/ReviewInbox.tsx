import type { InboxResponseV2 } from "../api/schema.generated";

export interface ReviewInboxProps {
  inbox: InboxResponseV2 | null;
  loading?: boolean;
  onRefresh: () => void;
  onOpenTask: (repositoryId: string, prdId: string, taskId: string) => void;
  onOpenDecision: (repositoryId: string, prdId: string) => void;
}

export function ReviewInbox({
  inbox,
  loading = false,
  onRefresh,
  onOpenTask,
  onOpenDecision,
}: ReviewInboxProps) {
  if (loading && !inbox) {
    return (
      <div className="pane-card">
        <p className="pane-muted">Loading cross-repository Review Inbox...</p>
      </div>
    );
  }

  if (!inbox) {
    return (
      <div className="pane-card">
        <div className="lens-header">
          <p className="pane-muted">Review Inbox unavailable.</p>
          <button type="button" className="btn-secondary" onClick={onRefresh}>
            Refresh
          </button>
        </div>
      </div>
    );
  }

  return (
    <div className="inbox-lens" role="region" aria-label="Cross-repository Review Inbox">
      <div className="lens-header">
        <div>
          <h2 className="pane-heading">Review Inbox</h2>
          <p className="pane-muted">
            {inbox.summary.needs_review_count} task(s) awaiting review &middot;{" "}
            {inbox.summary.decision_count} open decision(s) across{" "}
            {inbox.summary.repositories_ok}/{inbox.summary.repositories_total} repositories
          </p>
        </div>
        <button type="button" className="btn-secondary" onClick={onRefresh}>
          Refresh
        </button>
      </div>

      {inbox.repository_errors.length > 0 && (
        <div className="inbox-section">
          <h3 className="inbox-section-title">Unavailable Repositories</h3>
          {inbox.repository_errors.map((err) => (
            <div key={err.repository_id} className="inbox-error-card" role="status">
              <strong>{err.repository_label}</strong> ({err.code}): {err.message}
            </div>
          ))}
        </div>
      )}

      <div className="inbox-section">
        <h3 className="inbox-section-title">Needs Review ({inbox.tasks.length})</h3>
        {inbox.tasks.length === 0 ? (
          <p className="pane-muted">Zero tasks pending review.</p>
        ) : (
          <div className="inbox-cards">
            {inbox.tasks.map((task) => (
              <button
                key={`${task.repository_id}:${task.prd_id}:${task.task_id}`}
                type="button"
                className="inbox-item-card"
                onClick={() => onOpenTask(task.repository_id, task.prd_id, task.task_id)}
              >
                <span className="inbox-item-top">
                  <span className="task-id-pill">
                    {task.repository_label} / {task.prd_id}:{task.task_id}
                  </span>
                  <span className={`priority-pill is-${task.priority}`}>{task.priority}</span>
                </span>
                <span className="inbox-item-title">{task.title}</span>
                <span className="inbox-item-meta">
                  <span>v{task.revision}</span>
                  <span>{task.has_evidence ? "evidence ready" : "missing evidence"}</span>
                </span>
              </button>
            ))}
          </div>
        )}
      </div>

      <div className="inbox-section">
        <h3 className="inbox-section-title">Open PRD Decisions ({inbox.decisions.length})</h3>
        {inbox.decisions.length === 0 ? (
          <p className="pane-muted">Zero unresolved PRD decision markers.</p>
        ) : (
          <div className="inbox-cards">
            {inbox.decisions.map((decision) => (
              <button
                key={`${decision.repository_id}:${decision.prd_id}:${decision.decision_id}`}
                type="button"
                className="inbox-item-card"
                onClick={() => onOpenDecision(decision.repository_id, decision.prd_id)}
              >
                <span className="inbox-item-top">
                  <span className="task-id-pill">
                    {decision.repository_label} / {decision.prd_id}
                  </span>
                  <span className="prd-status-pill">{decision.kind}</span>
                </span>
                <span className="inbox-item-title">{decision.text}</span>
                <span className="inbox-item-meta">{decision.location}</span>
              </button>
            ))}
          </div>
        )}
      </div>
    </div>
  );
}

import type { FrontierEventV2 } from "../api/schema.generated";
import type { FrontierConnectionStatus } from "../api/useFrontierEvents";

export interface EventFrontierLensProps {
  status: FrontierConnectionStatus;
  events: FrontierEventV2[];
  repoLabelsById: Record<string, string>;
}

export function EventFrontierLens({
  status,
  events,
  repoLabelsById,
}: EventFrontierLensProps) {
  return (
    <div className="inbox-lens" role="region" aria-label="Event Frontier">
      <div className="lens-header">
        <div>
          <h2 className="pane-heading">Event Frontier</h2>
          <p className="pane-muted">Live SSE stream status: {status}</p>
        </div>
      </div>

      {events.length === 0 ? (
        <div className="pane-card">
          <p className="pane-muted">Waiting for live event frontier updates...</p>
        </div>
      ) : (
        <div className="inbox-cards">
          {events.map((evt, idx) => (
            <div key={`${evt.observed_at}-${idx}`} className="bundle-card">
              <div className="bundle-card-top">
                <span className="rev-pill">{evt.observed_at}</span>
                <span className="pane-muted">{evt.repositories.length} repo(s)</span>
              </div>
              <ul className="frontier-repo-list">
                {evt.repositories.map((repo) => (
                  <li key={repo.repository_id}>
                    <span>{repoLabelsById[repo.repository_id] ?? repo.repository_id}</span>
                    <span>
                      {repo.available
                        ? `events: ${repo.event_count ?? 0} (${(repo.frontier_sha256 ?? "").slice(0, 8)})`
                        : "unavailable"}
                    </span>
                  </li>
                ))}
              </ul>
            </div>
          ))}
        </div>
      )}
    </div>
  );
}

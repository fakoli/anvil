import type {
  ClaimTelemetryV2,
  GitDiffFileStatV2,
  GitDiffSummaryV2,
  MergeCheckResponseV2,
} from "../api/schema.generated";
import { ClaimTelemetryStrip } from "./ClaimTelemetryStrip";
import { MergeCheckPanel } from "./MergeCheckPanel";

export interface ReviewCockpitProps {
  reviews: Record<string, unknown>[];
  attemptView?: Record<string, unknown>;
  claimTelemetry?: ClaimTelemetryV2 | null;
  mergeCheck?: MergeCheckResponseV2 | null;
  mergeCheckLoading?: boolean;
  mergeCheckError?: string | null;
  evidence: Record<string, unknown> | null | undefined;
  evidencePreflight: Record<string, unknown>;
  gitDiff: GitDiffSummaryV2;
  workflowEnabled: boolean;
  actions: Record<string, unknown>[];
  onRequestAction: (actionId: string) => void;
  onCheckMerge?: () => void;
  onRenewClaim?: () => void;
  onReleaseClaim?: () => void;
}

function asString(val: unknown, fallback = ""): string {
  return typeof val === "string" ? val : fallback;
}

function asRecord(val: unknown): Record<string, unknown> | null {
  return val !== null && typeof val === "object" && !Array.isArray(val)
    ? (val as Record<string, unknown>)
    : null;
}

function asStringList(val: unknown): string[] {
  return Array.isArray(val) ? val.filter((item): item is string => typeof item === "string") : [];
}

function isPassVerdict(verdictUpper: string): boolean {
  return verdictUpper === "PASS" || verdictUpper === "ACCEPTED" || verdictUpper === "APPROVE";
}

function isFailVerdict(verdictUpper: string): boolean {
  return (
    verdictUpper.includes("MUST") ||
    verdictUpper === "FAIL" ||
    verdictUpper === "REJECTED" ||
    verdictUpper === "REJECT" ||
    verdictUpper === "NEEDS_CHANGES"
  );
}

function extractVerdict(review: Record<string, unknown>): string {
  return asString(
    review.verdict,
    asString(review.outcome, asString(review.decision, "RECORDED")),
  ).toUpperCase();
}

function classifyDiffLine(line: string): string {
  if (line.startsWith("+++") || line.startsWith("---") || line.startsWith("diff --git")) {
    return "diff-line-header";
  }
  if (line.startsWith("@@")) {
    return "diff-line-hunk";
  }
  if (line.startsWith("+")) {
    return "diff-line-add";
  }
  if (line.startsWith("-")) {
    return "diff-line-del";
  }
  return "diff-line-ctx";
}

export function ReviewCockpit({
  reviews,
  attemptView,
  claimTelemetry = null,
  mergeCheck = null,
  mergeCheckLoading = false,
  mergeCheckError = null,
  evidence,
  evidencePreflight,
  gitDiff,
  workflowEnabled,
  actions,
  onRequestAction,
  onCheckMerge,
  onRenewClaim,
  onReleaseClaim,
}: ReviewCockpitProps) {
  const attemptCurrent = asRecord(attemptView?.current);
  const rawCurrentReviews = Array.isArray(attemptCurrent?.reviews)
    ? attemptCurrent.reviews
        .map(asRecord)
        .filter((r): r is Record<string, unknown> => r !== null)
    : reviews;
  const invalidatedAcceptedIds = new Set(
    rawCurrentReviews
      .filter((item) => asString(item.kind) === "acceptance_invalidation")
      .map((item) => asString(asRecord(item.invalidation)?.accepted_event_id))
      .filter((id) => id.length > 0),
  );
  const currentReviews = rawCurrentReviews.filter(
    (item) =>
      asString(item.kind) !== "acceptance_invalidation" &&
      !invalidatedAcceptedIds.has(asString(item.event_id)),
  );

  const passCount = currentReviews.filter((item) => isPassVerdict(extractVerdict(item))).length;

  const reviewActions = workflowEnabled
    ? actions.filter((a) => {
        const id = asString(a.id);
        return id === "approve" || id === "reject";
      })
    : [];

  const requiredProofs = Array.isArray(evidencePreflight.required_command_proofs)
    ? evidencePreflight.required_command_proofs
        .map((item) => asRecord(item))
        .filter((item): item is Record<string, unknown> => item !== null)
    : [];
  const problems = asStringList(evidencePreflight.problems);

  const evidenceCommands = evidence ? asStringList(evidence.commands_run) : [];
  const evidenceFiles = evidence ? asStringList(evidence.files_changed) : [];
  const diffFiles: GitDiffFileStatV2[] = gitDiff.files ?? [];
  const patchLines = gitDiff.patch ? gitDiff.patch.replace(/\r?\n$/, "").split("\n") : [];

  return (
    <div className="cockpit-stack">
      {claimTelemetry && (
        <section className="cockpit-section" aria-label="Active Claim Lease">
          <h3 className="inbox-section-title">Active Claim Lease</h3>
          <ClaimTelemetryStrip
            telemetry={claimTelemetry}
            variant="detail"
            workflowEnabled={workflowEnabled}
            onRenew={onRenewClaim}
            onRelease={onReleaseClaim}
          />
        </section>
      )}

      {(onCheckMerge || mergeCheck || mergeCheckError) && (
        <section className="cockpit-section" aria-label="Merge Check">
          <MergeCheckPanel
            result={mergeCheck}
            loading={mergeCheckLoading}
            error={mergeCheckError}
            onRunCheck={onCheckMerge}
          />
        </section>
      )}

      <section className="cockpit-section" aria-label="3-Reviewer Adversarial Gate">
        <div className="cockpit-section-header">
          <h3 className="inbox-section-title">
            Adversarial Review Gate ({passCount}/3 PASS)
          </h3>
          {reviewActions.length > 0 && (
            <div className="cockpit-action-row">
              {reviewActions.map((action) => {
                const id = asString(action.id);
                const label = asString(action.label, id);
                return (
                  <button
                    key={id}
                    type="button"
                    className={id === "approve" ? "btn-primary" : "btn-secondary"}
                    onClick={() => onRequestAction(id)}
                  >
                    {label}
                  </button>
                );
              })}
            </div>
          )}
        </div>

        {currentReviews.length === 0 ? (
          <p className="pane-muted">
            No adversarial review verdicts recorded for this attempt yet.
          </p>
        ) : (
          <div className="cockpit-list">
            {currentReviews.map((review, index) => {
              const reviewer = asString(
                review.reviewed_by,
                asString(review.reviewer, asString(review.agent, `Reviewer ${index + 1}`)),
              );
              const angle = asString(review.angle, asString(review.perspective, "General"));
              const verdict = extractVerdict(review);
              const summary = asString(
                review.summary,
                asString(review.reason, asString(review.notes)),
              );
              const badgeClass = isPassVerdict(verdict)
                ? "is-pass"
                : isFailVerdict(verdict)
                  ? "is-danger"
                  : "is-warn";

              return (
                <div key={index} className="cockpit-card">
                  <div className="cockpit-card-top">
                    <span>
                      <strong>{reviewer}</strong> &middot; {angle}
                    </span>
                    <span className={`verdict-pill ${badgeClass}`}>{verdict}</span>
                  </div>
                  {summary && <p className="cockpit-card-body">{summary}</p>}
                </div>
              );
            })}
          </div>
        )}
      </section>

      <section className="cockpit-section" aria-label="Verification Proofs">
        <h3 className="inbox-section-title">Verification &amp; Evidence Preflight</h3>
        {problems.length > 0 && (
          <div className="inbox-error-card" role="status">
            Preflight warnings: {problems.join(", ")}
          </div>
        )}

        {requiredProofs.length > 0 && (
          <ul className="proof-list">
            {requiredProofs.map((proof, index) => {
              const cmd = asString(proof.command, asString(proof.label, `Proof ${index + 1}`));
              const satisfied = proof.satisfied === true;
              return (
                <li key={index} className="proof-row">
                  <code className="proof-cmd">{cmd}</code>
                  <span className={`verdict-pill ${satisfied ? "is-pass" : "is-warn"}`}>
                    {satisfied ? "SATISFIED" : "MISSING"}
                  </span>
                </li>
              );
            })}
          </ul>
        )}

        {evidence ? (
          <div className="cockpit-card">
            <div className="cockpit-card-top">
              <span>
                Evidence <code>{asString(evidence.id, asString(evidence.evidence_id, "recorded"))}</code>
              </span>
              <span className="pane-muted">by {asString(evidence.submitted_by, "operator")}</span>
            </div>
            {evidenceCommands.length > 0 && (
              <div className="cockpit-meta-block">
                <div className="cas-compare-label">Commands Run</div>
                <ul className="proof-list">
                  {evidenceCommands.map((cmd, idx) => (
                    <li key={idx}>
                      <code>{cmd}</code>
                    </li>
                  ))}
                </ul>
              </div>
            )}
            {evidenceFiles.length > 0 && (
              <div className="cockpit-meta-block">
                <div className="cas-compare-label">Files Changed ({evidenceFiles.length})</div>
                <ul className="proof-list">
                  {evidenceFiles.map((file) => (
                    <li key={file}>
                      <code>{file}</code>
                    </li>
                  ))}
                </ul>
              </div>
            )}
          </div>
        ) : (
          <p className="pane-muted">No completion evidence submitted yet.</p>
        )}
      </section>

      <section className="cockpit-section" aria-label="Unified Git Diff">
        <div className="cockpit-section-header">
          <h3 className="inbox-section-title">
            Git Diff ({gitDiff.files_changed_count ?? diffFiles.length} files)
          </h3>
          {gitDiff.base_ref && <span className="rev-pill">base: {gitDiff.base_ref}</span>}
        </div>

        {!gitDiff.available ? (
          <p className="pane-muted">
            {gitDiff.reason ?? "Git diff unavailable for the current claim/evidence baseline."}
          </p>
        ) : (
          <>
            {diffFiles.length > 0 && (
              <div className="diff-files-list">
                {diffFiles.map((file) => (
                  <div key={file.path} className="diff-file-row">
                    <code>{file.path}</code>
                    <span className="diff-file-stat">
                      {file.binary ? (
                        "binary"
                      ) : (
                        <>
                          <span className="diff-stat-add">+{file.additions ?? 0}</span>{" "}
                          <span className="diff-stat-del">-{file.deletions ?? 0}</span>
                        </>
                      )}
                    </span>
                  </div>
                ))}
              </div>
            )}

            {gitDiff.truncated && (
              <p className="pane-muted">Diff output truncated to configured server byte limit.</p>
            )}

            {patchLines.length > 0 && (
              <pre className="diff-viewer" aria-label="Unified diff hunks">
                {patchLines.map((line, index) => (
                  <span key={index} className={`diff-line ${classifyDiffLine(line)}`}>
                    {line}
                    {"\n"}
                  </span>
                ))}
              </pre>
            )}
          </>
        )}
      </section>
    </div>
  );
}

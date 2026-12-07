import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { ApiV2ClientError } from "../api/client";
import type { AnvilApiClient } from "../api/client";
import type {
  GlobalSettingsResponseV2,
  HarnessCapabilityV2,
  HarnessesResponseV2,
  SettingsPreviewResponseV2,
  SettingsUpdateOutcomeV2,
  SettingsUpdatePreviewRequestV2,
} from "../api/schema.generated";

type ProviderId = NonNullable<GlobalSettingsResponseV2["llm_provider"]>;
type ClearableField = NonNullable<SettingsUpdatePreviewRequestV2["clear_fields"]>[number];
type EffortLevel = NonNullable<GlobalSettingsResponseV2["llm_reasoning_effort"]>;
type TierName = NonNullable<GlobalSettingsResponseV2["llm_tier"]>;

export interface SettingsDraft {
  llm_provider: ProviderId | null;
  llm_allow_api: boolean;
  llm_model: string;
  llm_tier: TierName | "";
  llm_reasoning_effort: EffortLevel;
  auto_expand: boolean;
  auto_expand_threshold: number;
  score_ceiling: string;
  default_actor: string;
  bedrock_region: string;
  bedrock_profile: string;
  custom_base_url: string;
  custom_api_key_env: string;
}

export interface SettingsModalProps {
  open: boolean;
  client: AnvilApiClient;
  onClose: () => void;
  onSaved?: (outcome: SettingsUpdateOutcomeV2) => void;
}

const API_TOKEN_PROVIDERS = new Set<string>(["openai", "anthropic", "bedrock", "custom"]);

export function draftFromSettings(settings: GlobalSettingsResponseV2): SettingsDraft {
  return {
    llm_provider: settings.llm_provider ?? null,
    llm_allow_api: settings.llm_allow_api ?? false,
    llm_model: settings.llm_model ?? "",
    llm_tier: settings.llm_tier ?? "",
    llm_reasoning_effort: settings.llm_reasoning_effort ?? "medium",
    auto_expand: settings.auto_expand ?? true,
    auto_expand_threshold: settings.auto_expand_threshold ?? 4,
    score_ceiling:
      settings.score_ceiling === null || settings.score_ceiling === undefined
        ? ""
        : String(settings.score_ceiling),
    default_actor: settings.default_actor ?? "",
    bedrock_region: settings.bedrock_region ?? "",
    bedrock_profile: settings.bedrock_profile ?? "",
    custom_base_url: settings.custom_base_url ?? "",
    custom_api_key_env: settings.custom_api_key_env ?? "",
  };
}

export function buildSettingsDiffRequest(
  server: GlobalSettingsResponseV2,
  draft: SettingsDraft,
): SettingsUpdatePreviewRequestV2 | null {
  const payload: SettingsUpdatePreviewRequestV2 = {
    expected_config_digest: server.config_digest,
  };
  const clearFields: ClearableField[] = [];
  let hasChange = false;

  const serverProvider = server.llm_provider ?? null;
  if (draft.llm_provider !== serverProvider && draft.llm_provider !== null) {
    payload.llm_provider = draft.llm_provider;
    hasChange = true;
  } else if (draft.llm_provider === null && serverProvider !== null) {
    clearFields.push("llm_provider");
    hasChange = true;
  }

  const serverAllowApi = server.llm_allow_api ?? false;
  if (draft.llm_allow_api !== serverAllowApi) {
    payload.llm_allow_api = draft.llm_allow_api;
    hasChange = true;
  }

  const serverEffort = server.llm_reasoning_effort ?? "medium";
  if (draft.llm_reasoning_effort !== serverEffort) {
    payload.llm_reasoning_effort = draft.llm_reasoning_effort;
    hasChange = true;
  }

  const serverAutoExpand = server.auto_expand ?? true;
  if (draft.auto_expand !== serverAutoExpand) {
    payload.auto_expand = draft.auto_expand;
    hasChange = true;
  }

  const serverThreshold = server.auto_expand_threshold ?? 4;
  if (draft.auto_expand_threshold !== serverThreshold) {
    payload.auto_expand_threshold = draft.auto_expand_threshold;
    hasChange = true;
  }

  const parsedCeiling = draft.score_ceiling === "" ? null : Number(draft.score_ceiling);
  const serverCeiling = server.score_ceiling ?? null;
  if (parsedCeiling !== serverCeiling) {
    if (parsedCeiling === null) {
      clearFields.push("score_ceiling");
    } else if (Number.isInteger(parsedCeiling) && parsedCeiling >= 1 && parsedCeiling <= 5) {
      payload.score_ceiling = parsedCeiling;
    }
    hasChange = true;
  }

  const draftTier = draft.llm_tier === "" ? null : draft.llm_tier;
  const serverTier = server.llm_tier ?? null;
  if (draftTier !== serverTier) {
    if (draftTier === null) {
      clearFields.push("llm_tier");
    } else {
      payload.llm_tier = draftTier;
    }
    hasChange = true;
  }

  const stringFieldPairs: Array<
    [
      keyof Pick<
        SettingsDraft,
        | "llm_model"
        | "default_actor"
        | "bedrock_region"
        | "bedrock_profile"
        | "custom_base_url"
        | "custom_api_key_env"
      >,
      string | null | undefined,
    ]
  > = [
    ["llm_model", server.llm_model],
    ["default_actor", server.default_actor],
    ["bedrock_region", server.bedrock_region],
    ["bedrock_profile", server.bedrock_profile],
    ["custom_base_url", server.custom_base_url],
    ["custom_api_key_env", server.custom_api_key_env],
  ];

  for (const [field, serverVal] of stringFieldPairs) {
    const trimmed = draft[field].trim();
    const normalizedServer = (serverVal ?? "").trim();
    if (trimmed !== normalizedServer) {
      if (trimmed === "") {
        clearFields.push(field);
      } else {
        (payload as Record<string, unknown>)[field] = trimmed;
      }
      hasChange = true;
    }
  }

  if (!hasChange) {
    return null;
  }
  if (clearFields.length > 0) {
    payload.clear_fields = clearFields;
  }
  return payload;
}

function formatSettingsError(err: unknown, fallback: string): string {
  if (err instanceof ApiV2ClientError) {
    return `${err.code}: ${err.message}`;
  }
  return err instanceof Error ? err.message : fallback;
}

export function SettingsModal({ open, client, onClose, onSaved }: SettingsModalProps) {
  const [settings, setSettings] = useState<GlobalSettingsResponseV2 | null>(null);
  const [harnesses, setHarnesses] = useState<HarnessesResponseV2 | null>(null);
  const [draft, setDraft] = useState<SettingsDraft | null>(null);
  const [loading, setLoading] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [conflictDetected, setConflictDetected] = useState(false);
  const [notice, setNotice] = useState<string | null>(null);
  const [preview, setPreview] = useState<SettingsPreviewResponseV2 | null>(null);

  const dialogRef = useRef<HTMLDivElement | null>(null);
  const closeButtonRef = useRef<HTMLButtonElement | null>(null);
  const loadSeqRef = useRef(0);

  useEffect(() => {
    loadSeqRef.current += 1;
    setSettings(null);
    setHarnesses(null);
    setDraft(null);
    setPreview(null);
    setError(null);
    setConflictDetected(false);
    setNotice(null);
    setBusy(false);
    setLoading(false);
  }, [client]);

  const loadAll = useCallback(
    (signal?: AbortSignal) => {
      const seq = ++loadSeqRef.current;
      setLoading(true);
      setError(null);
      setConflictDetected(false);
      setPreview(null);
      void Promise.all([client.getSettings({ signal }), client.getHarnesses({ signal })])
        .then(([nextSettings, nextHarnesses]) => {
          if (signal?.aborted || seq !== loadSeqRef.current) {
            return;
          }
          setSettings(nextSettings);
          setHarnesses(nextHarnesses);
          setDraft(draftFromSettings(nextSettings));
          setLoading(false);
        })
        .catch((err) => {
          if (signal?.aborted || seq !== loadSeqRef.current) {
            return;
          }
          setLoading(false);
          setError(formatSettingsError(err, "Failed to load global settings."));
        });
    },
    [client],
  );

  useEffect(() => {
    if (!open) {
      return;
    }
    const controller = new AbortController();
    setNotice(null);
    loadAll(controller.signal);
    const previousFocus =
      document.activeElement instanceof HTMLElement ? document.activeElement : null;
    queueMicrotask(() => closeButtonRef.current?.focus());
    return () => {
      controller.abort();
      if (previousFocus && previousFocus.isConnected) {
        previousFocus.focus();
      }
    };
  }, [open, loadAll]);

  useEffect(() => {
    if (!open) {
      return;
    }
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape" && !busy) {
        event.preventDefault();
        onClose();
        return;
      }
      if (event.key === "Tab" && dialogRef.current) {
        const focusable = Array.from(
          dialogRef.current.querySelectorAll<HTMLElement>(
            'button:not(:disabled), [href], input:not(:disabled), select:not(:disabled), textarea:not(:disabled), [tabindex]:not([tabindex="-1"])',
          ),
        );
        if (focusable.length === 0) {
          event.preventDefault();
          return;
        }
        const first = focusable[0]!;
        const last = focusable[focusable.length - 1]!;
        const active = document.activeElement as HTMLElement | null;
        if (!active || active === dialogRef.current || !dialogRef.current.contains(active)) {
          event.preventDefault();
          (event.shiftKey ? last : first).focus();
        } else if (event.shiftKey && active === first) {
          event.preventDefault();
          last.focus();
        } else if (!event.shiftKey && active === last) {
          event.preventDefault();
          first.focus();
        }
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [open, busy, onClose]);

  const diffRequest = useMemo(
    () => (settings && draft ? buildSettingsDiffRequest(settings, draft) : null),
    [settings, draft],
  );

  if (!open) {
    return null;
  }

  const updateDraft = <K extends keyof SettingsDraft>(key: K, value: SettingsDraft[K]) => {
    setDraft((prev) => (prev ? { ...prev, [key]: value } : prev));
    setPreview(null);
    setNotice(null);
    setError(null);
  };

  const selectedProvider = draft?.llm_provider ?? harnesses?.active_provider ?? "agent-sdk";
  const allHarnesses = harnesses?.harnesses ?? [];
  const subscriptionHarnesses = allHarnesses.filter((h) => h.billing_mode === "subscription");
  const apiTokenHarnesses = allHarnesses.filter((h) => h.billing_mode === "api_token");
  const activeHarnessInfo: HarnessCapabilityV2 | undefined = allHarnesses.find(
    (h) => h.id === selectedProvider,
  );
  const apiProviderBlocked =
    Boolean(draft) &&
    !draft!.llm_allow_api &&
    API_TOKEN_PROVIDERS.has(selectedProvider);
  const showBedrockFields =
    selectedProvider === "bedrock" ||
    Boolean(draft?.bedrock_region.trim() || draft?.bedrock_profile.trim());
  const showCustomFields =
    selectedProvider === "custom" ||
    Boolean(draft?.custom_base_url.trim() || draft?.custom_api_key_env.trim());

  const handlePreview = async () => {
    if (!settings || !settings.writable || !diffRequest || apiProviderBlocked || busy) {
      return;
    }
    setBusy(true);
    setError(null);
    setConflictDetected(false);
    try {
      const nextPreview = await client.previewSettingsUpdate(diffRequest);
      setPreview(nextPreview);
    } catch (err) {
      if (err instanceof ApiV2ClientError && err.status === 409) {
        setConflictDetected(true);
      }
      setError(formatSettingsError(err, "Could not preview settings update."));
    } finally {
      setBusy(false);
    }
  };

  const handleConfirm = async () => {
    if (!preview || busy) {
      return;
    }
    setBusy(true);
    setError(null);
    setConflictDetected(false);
    try {
      const outcome = await client.confirmSettingsUpdate({
        preview_id: preview.preview_id,
        confirmed: true,
      });
      setSettings(outcome.settings);
      setDraft(draftFromSettings(outcome.settings));
      setPreview(null);
      setNotice(
        outcome.updated_keys.length > 0
          ? `Saved ${outcome.updated_keys.join(", ")} to global config.`
          : "Global settings saved.",
      );
      const latestHarnesses = await client.getHarnesses().catch(() => null);
      if (latestHarnesses) {
        setHarnesses(latestHarnesses);
      }
      onSaved?.(outcome);
    } catch (err) {
      if (err instanceof ApiV2ClientError && err.status === 409) {
        setConflictDetected(true);
        setPreview(null);
      }
      setError(formatSettingsError(err, "Could not persist settings update."));
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="modal-backdrop" role="presentation">
      <div
        ref={dialogRef}
        tabIndex={-1}
        className="modal-card modal-card-settings"
        role="dialog"
        aria-modal="true"
        aria-label="Global Settings and Harnesses"
      >
        <div className="settings-modal-header">
          <div>
            <h2 className="modal-title">Global Settings &amp; Harnesses</h2>
            <p className="pane-muted">
              Host-local defaults stored in <code>~/.config/anvil/config.yaml</code>
              {settings ? ` · digest ${settings.config_digest.slice(0, 12)}` : ""}
            </p>
          </div>
          <div className="editor-actions">
            <button
              type="button"
              className="btn-secondary"
              disabled={loading || busy}
              onClick={() => loadAll()}
            >
              Refresh
            </button>
            <button
              ref={closeButtonRef}
              type="button"
              className="btn-ghost"
              disabled={busy}
              onClick={onClose}
            >
              Close
            </button>
          </div>
        </div>

        {loading && <p className="pane-muted">Loading settings and harness availability...</p>}

        {settings && !settings.writable && (
          <div className="readonly-banner" role="status">
            Read-only workbench server: configuration can be inspected here, but saving changes is
            disabled unless launched with write permissions.
          </div>
        )}

        {error && (
          <div className="status-banner" role="alert">
            <span>{error}</span>
            {conflictDetected && (
              <button
                type="button"
                className="btn-secondary"
                disabled={busy}
                onClick={() => loadAll()}
              >
                Reload Latest
              </button>
            )}
          </div>
        )}

        {notice && (
          <div className="notice-banner" role="status">
            <span>{notice}</span>
          </div>
        )}

        {settings && draft && (
          <div className="settings-body">
            <section aria-labelledby="settings-sub-heading" className="settings-section">
              <div className="settings-section-head">
                <h3 id="settings-sub-heading" className="pane-heading">
                  Subscription Harnesses (Recommended)
                </h3>
                <span className="pill-badge is-pass">Zero per-token billing</span>
              </div>
              <p className="pane-muted">
                Route scoring and planning through logged-in local CLI subscriptions with API-key
                environment variables scrubbed.
              </p>

              <div className="harness-grid">
                {subscriptionHarnesses.map((harness) => {
                  const isSelected = selectedProvider === harness.id;
                  return (
                    <button
                      key={harness.id}
                      type="button"
                      className={`harness-card ${isSelected ? "is-selected" : ""}`}
                      aria-pressed={isSelected}
                      disabled={busy || !settings.writable}
                      onClick={() => updateDraft("llm_provider", harness.id)}
                    >
                      <div className="harness-card-top">
                        <strong>{harness.label}</strong>
                        <span className="pill-badge is-pass">Recommended</span>
                      </div>
                      <div className="harness-card-badges">
                        <span
                          className={`pill-badge ${harness.available ? "is-pass" : "is-warn"}`}
                        >
                          {harness.available ? "Available" : "Missing binary"}
                        </span>
                        {harness.configured && (
                          <span className="pill-badge is-active">Active</span>
                        )}
                      </div>
                      <p className="harness-detail">{harness.status_detail}</p>
                    </button>
                  );
                })}
              </div>
            </section>

            <hr className="settings-divider" />

            <section aria-labelledby="settings-api-heading" className="settings-section">
              <div className="settings-section-head">
                <h3 id="settings-api-heading" className="pane-heading">
                  API-Token Providers (Opt-in / Discouraged)
                </h3>
                <span className="pill-badge is-warn">Billed per token</span>
              </div>

              <label className="settings-checkbox-row">
                <input
                  type="checkbox"
                  checked={draft.llm_allow_api}
                  disabled={!settings.writable || busy}
                  onChange={(e) => updateDraft("llm_allow_api", e.target.checked)}
                />
                <span>
                  Allow billed API-token providers (<code>llm_allow_api</code>)
                </span>
              </label>

              {!draft.llm_allow_api && (
                <div className="readonly-banner" role="status">
                  API-token providers are disabled. Check <code>llm_allow_api</code> above only when
                  subscription harnesses cannot be used.
                </div>
              )}

              <div className="harness-grid">
                {apiTokenHarnesses.map((harness) => {
                  const isSelected = selectedProvider === harness.id;
                  const disabledByGuard = !draft.llm_allow_api;
                  return (
                    <button
                      key={harness.id}
                      type="button"
                      className={`harness-card ${isSelected ? "is-selected" : ""} ${
                        disabledByGuard ? "is-dimmed" : ""
                      }`}
                      aria-pressed={isSelected}
                      disabled={busy || (!settings.writable && !isSelected) || disabledByGuard}
                      onClick={() => updateDraft("llm_provider", harness.id)}
                    >
                      <div className="harness-card-top">
                        <strong>{harness.label}</strong>
                        <span className="pill-badge is-warn">API Token</span>
                      </div>
                      <div className="harness-card-badges">
                        <span
                          className={`pill-badge ${harness.available ? "is-pass" : "is-warn"}`}
                        >
                          {harness.available ? "Ready" : "Unavailable"}
                        </span>
                        {harness.configured && (
                          <span className="pill-badge is-active">Active</span>
                        )}
                      </div>
                      <p className="harness-detail">{harness.status_detail}</p>
                    </button>
                  );
                })}
              </div>
            </section>

            <section aria-labelledby="settings-model-heading" className="settings-section">
              <h3 id="settings-model-heading" className="pane-heading">
                Model, Reasoning &amp; Planning Guardrails
              </h3>

              <div className="settings-fields-grid">
                <label className="editor-field">
                  <span className="editor-label">Model Override (llm_model)</span>
                  <input
                    type="text"
                    className="editor-input"
                    value={draft.llm_model}
                    disabled={!settings.writable || busy}
                    placeholder="Blank uses provider default (never paste secrets)"
                    onChange={(e) => updateDraft("llm_model", e.target.value)}
                  />
                </label>

                <label className="editor-field">
                  <span className="editor-label">
                    Model Tier (llm_tier)
                    {activeHarnessInfo && !activeHarnessInfo.supports_tiers ? " · unused by CLI" : ""}
                  </span>
                  <select
                    className="editor-input"
                    value={draft.llm_tier}
                    disabled={!settings.writable || busy}
                    onChange={(e) => updateDraft("llm_tier", e.target.value as TierName | "")}
                  >
                    <option value="">Provider default</option>
                    <option value="opus">opus</option>
                    <option value="sonnet">sonnet</option>
                    <option value="haiku">haiku</option>
                  </select>
                </label>

                <label className="editor-field">
                  <span className="editor-label">Reasoning Effort</span>
                  <select
                    className="editor-input"
                    value={draft.llm_reasoning_effort}
                    disabled={!settings.writable || busy}
                    onChange={(e) =>
                      updateDraft("llm_reasoning_effort", e.target.value as EffortLevel)
                    }
                  >
                    <option value="low">low</option>
                    <option value="medium">medium</option>
                    <option value="high">high</option>
                    <option value="xhigh">xhigh</option>
                    <option value="max">max</option>
                  </select>
                </label>

                <label className="editor-field">
                  <span className="editor-label">Default Actor</span>
                  <input
                    type="text"
                    className="editor-input"
                    value={draft.default_actor}
                    disabled={!settings.writable || busy}
                    placeholder="e.g. fakoli"
                    onChange={(e) => updateDraft("default_actor", e.target.value)}
                  />
                </label>

                <label className="editor-field">
                  <span className="editor-label">Auto-Expand Threshold (1–5)</span>
                  <select
                    className="editor-input"
                    value={String(draft.auto_expand_threshold)}
                    disabled={!settings.writable || busy}
                    onChange={(e) => updateDraft("auto_expand_threshold", Number(e.target.value))}
                  >
                    <option value="1">1</option>
                    <option value="2">2</option>
                    <option value="3">3</option>
                    <option value="4">4</option>
                    <option value="5">5</option>
                  </select>
                </label>

                <label className="editor-field">
                  <span className="editor-label">Score Ceiling</span>
                  <select
                    className="editor-input"
                    value={draft.score_ceiling}
                    disabled={!settings.writable || busy}
                    onChange={(e) => updateDraft("score_ceiling", e.target.value)}
                  >
                    <option value="">Unset (no ceiling)</option>
                    <option value="1">1</option>
                    <option value="2">2</option>
                    <option value="3">3</option>
                    <option value="4">4</option>
                    <option value="5">5</option>
                  </select>
                </label>
              </div>

              <label className="settings-checkbox-row">
                <input
                  type="checkbox"
                  checked={draft.auto_expand}
                  disabled={!settings.writable || busy}
                  onChange={(e) => updateDraft("auto_expand", e.target.checked)}
                />
                <span>Automatically flag complex tasks for expansion (<code>auto_expand</code>)</span>
              </label>

              {showBedrockFields && (
                <div className="settings-fields-grid">
                  <label className="editor-field">
                    <span className="editor-label">Bedrock Region</span>
                    <input
                      type="text"
                      className="editor-input"
                      value={draft.bedrock_region}
                      disabled={!settings.writable || busy}
                      placeholder="us-west-2"
                      onChange={(e) => updateDraft("bedrock_region", e.target.value)}
                    />
                  </label>
                  <label className="editor-field">
                    <span className="editor-label">Bedrock Profile</span>
                    <input
                      type="text"
                      className="editor-input"
                      value={draft.bedrock_profile}
                      disabled={!settings.writable || busy}
                      placeholder="AWS profile name"
                      onChange={(e) => updateDraft("bedrock_profile", e.target.value)}
                    />
                  </label>
                </div>
              )}

              {showCustomFields && (
                <div className="settings-fields-grid">
                  <label className="editor-field">
                    <span className="editor-label">Custom Base URL</span>
                    <input
                      type="url"
                      className="editor-input"
                      value={draft.custom_base_url}
                      disabled={!settings.writable || busy}
                      placeholder="https://endpoint.example.test/v1 or http://127.0.0.1:..."
                      onChange={(e) => updateDraft("custom_base_url", e.target.value)}
                    />
                  </label>
                  <label className="editor-field">
                    <span className="editor-label">API Key Env Var Name (name only)</span>
                    <input
                      type="text"
                      className="editor-input"
                      value={draft.custom_api_key_env}
                      disabled={!settings.writable || busy}
                      placeholder="CUSTOM_LLM_API_KEY"
                      onChange={(e) => updateDraft("custom_api_key_env", e.target.value)}
                    />
                  </label>
                </div>
              )}
            </section>

            {preview && (
              <div className="settings-preview-box" role="status">
                <strong>Preview ready:</strong> {preview.summary}
                <div className="pane-muted">
                  Keys: <code>{preview.diff_keys.join(", ")}</code> · Expected digest:{" "}
                  <code>{preview.expected_config_digest.slice(0, 12)}</code>
                </div>
              </div>
            )}

            <div className="modal-actions">
              {apiProviderBlocked && (
                <span className="pane-muted">
                  Enable <code>llm_allow_api</code> to preview an API-token provider change.
                </span>
              )}
              <button
                type="button"
                className="btn-secondary"
                disabled={!settings.writable || !diffRequest || apiProviderBlocked || busy}
                onClick={() => {
                  void handlePreview();
                }}
              >
                {busy && !preview ? "Previewing..." : "Preview Changes"}
              </button>
              {preview && (
                <>
                  <button
                    type="button"
                    className="btn-ghost"
                    disabled={busy}
                    onClick={() => setPreview(null)}
                  >
                    Discard Preview
                  </button>
                  <button
                    type="button"
                    className="btn-primary"
                    disabled={!settings.writable || busy}
                    onClick={() => {
                      void handleConfirm();
                    }}
                  >
                    {busy ? "Saving..." : "Confirm Save"}
                  </button>
                </>
              )}
            </div>
          </div>
        )}
      </div>
    </div>
  );
}

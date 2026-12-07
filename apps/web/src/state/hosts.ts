export const HOSTS_STORAGE_KEY = "anvil:workbench-hosts:v1";
export const DEFAULT_HOST_ID = "local-controller";
export const DEFAULT_HOST_LABEL = "Local Controller";
export const DEFAULT_HOST_BASE_URL = "http://127.0.0.1:8780";

const SAFE_HOST_ID_RE = /^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$/;
const MAX_HOST_LABEL_LENGTH = 64;

export interface HostProfile {
  id: string;
  label: string;
  baseUrl: string;
}

export interface HostStoreState {
  activeHostId: string;
  hosts: HostProfile[];
}

export type HostTokenMap = Record<string, string>;

export type HostValidationResult<T> =
  | { ok: true; value: T }
  | { ok: false; error: string };

export function validateHostUrl(rawUrl: string): HostValidationResult<string> {
  const trimmed = rawUrl.trim();
  if (!trimmed) {
    return { ok: false, error: "Controller URL is required." };
  }
  if (/\s/.test(trimmed)) {
    return { ok: false, error: "Controller URL must not contain whitespace." };
  }
  if (trimmed.includes("\\")) {
    return { ok: false, error: "Controller URL must not contain backslashes." };
  }
  if (trimmed.includes("?") || trimmed.includes("#")) {
    return { ok: false, error: "Controller URL must not contain query or fragment components." };
  }

  const schemeSep = trimmed.indexOf("://");
  if (schemeSep <= 0) {
    return {
      ok: false,
      error: "Controller URL must include an explicit http://127.0.0.1 or https:// scheme.",
    };
  }
  const authority = trimmed.slice(schemeSep + 3).split("/")[0] ?? "";
  if (authority.includes("@")) {
    return { ok: false, error: "Controller URL must not contain userinfo credentials." };
  }

  let parsed: URL;
  try {
    parsed = new URL(trimmed);
  } catch {
    return { ok: false, error: "Malformed controller URL." };
  }

  if (parsed.username !== "" || parsed.password !== "") {
    return { ok: false, error: "Controller URL must not contain userinfo credentials." };
  }
  if (parsed.search !== "" || parsed.hash !== "") {
    return { ok: false, error: "Controller URL must not contain query or fragment components." };
  }
  if (parsed.pathname !== "/" && parsed.pathname !== "") {
    return { ok: false, error: "Controller URL must not contain a path prefix." };
  }
  if (parsed.port === "0") {
    return { ok: false, error: "Controller URL port must be between 1 and 65535." };
  }

  const hostname = parsed.hostname.toLowerCase();
  if (!hostname) {
    return { ok: false, error: "Controller URL must specify a host." };
  }
  if (hostname === "localhost" || hostname.endsWith(".localhost")) {
    return {
      ok: false,
      error: "Host 'localhost' is refused; use http://127.0.0.1 loopback or explicit https://.",
    };
  }

  if (parsed.protocol === "http:") {
    if (hostname !== "127.0.0.1") {
      return {
        ok: false,
        error: "Plaintext http:// endpoints are restricted exclusively to 127.0.0.1 loopback.",
      };
    }
  } else if (parsed.protocol !== "https:") {
    return {
      ok: false,
      error: `Unsupported URL scheme '${parsed.protocol}'; expected http://127.0.0.1 or https://.`,
    };
  }

  return { ok: true, value: `${parsed.protocol}//${parsed.host}` };
}

export function validateHostLabel(rawLabel: string): HostValidationResult<string> {
  const label = rawLabel.trim();
  if (!label) {
    return { ok: false, error: "Host label is required." };
  }
  if (label.length > MAX_HOST_LABEL_LENGTH) {
    return {
      ok: false,
      error: `Host label must be ${MAX_HOST_LABEL_LENGTH} characters or fewer.`,
    };
  }
  return { ok: true, value: label };
}

export function validateBearerToken(rawToken: string): HostValidationResult<string | null> {
  const trimmed = rawToken.trim();
  if (!trimmed) {
    return { ok: true, value: null };
  }
  for (let i = 0; i < trimmed.length; i += 1) {
    const code = trimmed.charCodeAt(i);
    if (code <= 0x20 || code >= 0x7f) {
      return {
        ok: false,
        error: "Bearer token must contain printable ASCII characters without spaces or newlines.",
      };
    }
  }
  return { ok: true, value: trimmed };
}

export function getDefaultHostBaseUrl(): string {
  if (typeof window !== "undefined" && window.location?.origin) {
    const validated = validateHostUrl(window.location.origin);
    if (validated.ok) {
      return validated.value;
    }
  }
  return DEFAULT_HOST_BASE_URL;
}

export function createDefaultHostStore(): HostStoreState {
  const defaultHost: HostProfile = {
    id: DEFAULT_HOST_ID,
    label: DEFAULT_HOST_LABEL,
    baseUrl: getDefaultHostBaseUrl(),
  };
  return {
    activeHostId: defaultHost.id,
    hosts: [defaultHost],
  };
}

function getStorage(explicitStorage?: Storage | null): Storage | null {
  if (explicitStorage !== undefined) {
    return explicitStorage;
  }
  if (typeof window === "undefined") {
    return null;
  }
  try {
    return window.localStorage;
  } catch {
    return null;
  }
}

function sanitizeHostProfiles(rawHosts: unknown): HostProfile[] {
  if (!Array.isArray(rawHosts)) {
    return [];
  }
  const seenIds = new Set<string>();
  const seenUrls = new Set<string>();
  const sanitized: HostProfile[] = [];

  for (const item of rawHosts) {
    if (!item || typeof item !== "object" || Array.isArray(item)) {
      continue;
    }
    const candidate = item as Record<string, unknown>;
    if (
      typeof candidate.id !== "string" ||
      !SAFE_HOST_ID_RE.test(candidate.id) ||
      candidate.id.includes("..") ||
      typeof candidate.label !== "string" ||
      typeof candidate.baseUrl !== "string"
    ) {
      continue;
    }
    const labelCheck = validateHostLabel(candidate.label);
    const urlCheck = validateHostUrl(candidate.baseUrl);
    if (!labelCheck.ok || !urlCheck.ok) {
      continue;
    }
    if (seenIds.has(candidate.id) || seenUrls.has(urlCheck.value)) {
      continue;
    }
    seenIds.add(candidate.id);
    seenUrls.add(urlCheck.value);
    // Deliberately drop any extra properties (including any stray token fields).
    sanitized.push({
      id: candidate.id,
      label: labelCheck.value,
      baseUrl: urlCheck.value,
    });
  }
  return sanitized;
}

export function loadHostStore(explicitStorage?: Storage | null): HostStoreState {
  const storage = getStorage(explicitStorage);
  if (!storage) {
    return createDefaultHostStore();
  }
  try {
    const raw = storage.getItem(HOSTS_STORAGE_KEY);
    if (!raw) {
      return createDefaultHostStore();
    }
    const parsed = JSON.parse(raw) as Partial<HostStoreState>;
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
      return createDefaultHostStore();
    }
    const hosts = sanitizeHostProfiles(parsed.hosts);
    if (hosts.length === 0) {
      return createDefaultHostStore();
    }
    const activeHostId =
      typeof parsed.activeHostId === "string" && hosts.some((h) => h.id === parsed.activeHostId)
        ? parsed.activeHostId
        : hosts[0]!.id;
    return { activeHostId, hosts };
  } catch {
    return createDefaultHostStore();
  }
}

export function saveHostStore(
  state: HostStoreState,
  explicitStorage?: Storage | null,
): HostStoreState {
  const sanitizedHosts = sanitizeHostProfiles(state.hosts);
  const normalized: HostStoreState =
    sanitizedHosts.length === 0
      ? createDefaultHostStore()
      : {
          activeHostId: sanitizedHosts.some((h) => h.id === state.activeHostId)
            ? state.activeHostId
            : sanitizedHosts[0]!.id,
          hosts: sanitizedHosts,
        };

  const storage = getStorage(explicitStorage);
  if (storage) {
    try {
      storage.setItem(HOSTS_STORAGE_KEY, JSON.stringify(normalized));
    } catch {
      // Ignore storage quota or private-mode errors gracefully.
    }
  }
  return normalized;
}

function createHostId(label: string, existingIds: Set<string>): string {
  const slug = label
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, "-")
    .replace(/^-+|-+$/g, "")
    .slice(0, 40);
  const base = slug ? `host-${slug}` : "host-profile";
  if (!existingIds.has(base)) {
    return base;
  }
  let suffix = 2;
  while (existingIds.has(`${base}-${suffix}`)) {
    suffix += 1;
  }
  return `${base}-${suffix}`;
}

export function getActiveHost(state: HostStoreState): HostProfile {
  return state.hosts.find((h) => h.id === state.activeHostId) ?? state.hosts[0]!;
}

export function upsertHostProfile(
  state: HostStoreState,
  input: { id?: string; label: string; baseUrl: string },
  options?: { activate?: boolean },
): { ok: true; state: HostStoreState; host: HostProfile } | { ok: false; error: string } {
  const labelCheck = validateHostLabel(input.label);
  if (!labelCheck.ok) {
    return labelCheck;
  }
  const urlCheck = validateHostUrl(input.baseUrl);
  if (!urlCheck.ok) {
    return urlCheck;
  }

  const editingExisting = Boolean(input.id && state.hosts.some((h) => h.id === input.id));
  const targetId = editingExisting
    ? input.id!
    : createHostId(labelCheck.value, new Set(state.hosts.map((h) => h.id)));

  const duplicateUrlHost = state.hosts.find(
    (h) => h.baseUrl === urlCheck.value && h.id !== targetId,
  );
  if (duplicateUrlHost) {
    return {
      ok: false,
      error: `URL is already saved under host "${duplicateUrlHost.label}".`,
    };
  }

  const nextHost: HostProfile = {
    id: targetId,
    label: labelCheck.value,
    baseUrl: urlCheck.value,
  };

  const nextHosts = editingExisting
    ? state.hosts.map((h) => (h.id === targetId ? nextHost : h))
    : [...state.hosts, nextHost];

  const nextState: HostStoreState = {
    activeHostId: options?.activate ? nextHost.id : state.activeHostId,
    hosts: nextHosts,
  };
  return { ok: true, state: nextState, host: nextHost };
}

export function removeHostProfile(
  state: HostStoreState,
  hostId: string,
): { ok: true; state: HostStoreState } | { ok: false; error: string } {
  if (!state.hosts.some((h) => h.id === hostId)) {
    return { ok: false, error: "Selected host profile was not found." };
  }
  if (state.hosts.length <= 1) {
    return { ok: false, error: "At least one host profile must remain." };
  }
  const nextHosts = state.hosts.filter((h) => h.id !== hostId);
  const nextActiveHostId =
    state.activeHostId === hostId ? nextHosts[0]!.id : state.activeHostId;
  return {
    ok: true,
    state: {
      activeHostId: nextActiveHostId,
      hosts: nextHosts,
    },
  };
}

export function selectActiveHost(state: HostStoreState, hostId: string): HostStoreState {
  if (!state.hosts.some((h) => h.id === hostId) || state.activeHostId === hostId) {
    return state;
  }
  return {
    ...state,
    activeHostId: hostId,
  };
}

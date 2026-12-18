import type {
  Attachment, CollectiveDetail, CollectiveInquirySummary, CollectiveOverview, CollectivePayload,
  Draft, LedgerEvent, ModelCatalog, ProviderStatus, Report, SearchResult, Snapshot, Status,
} from "./types";

export class ApiError extends Error {
  code: string;
  status: number;
  details?: unknown;

  constructor(message: string, code: string, status: number, details?: unknown) {
    super(message);
    this.name = "ApiError";
    this.code = code;
    this.status = status;
    this.details = details;
  }
}

let csrf = "";

export function setCsrf(value: string) {
  csrf = value;
}

export function authExpired() {
  window.dispatchEvent(new CustomEvent("commons:auth-expired"));
}

export async function request<T>(path: string, options: RequestInit = {}): Promise<T> {
  const method = (options.method || "GET").toUpperCase();
  const headers = new Headers(options.headers);
  if (options.body && !headers.has("content-type") && !(options.body instanceof Blob)) {
    headers.set("content-type", "application/json");
  }
  if (method !== "GET" && method !== "HEAD" && csrf) {
    headers.set("x-commons-csrf", csrf);
  }
  const response = await fetch(path, {
    ...options,
    method,
    headers,
    credentials: "same-origin",
    cache: "no-store",
  });
  if (response.status === 401) {
    authExpired();
  }
  const type = response.headers.get("content-type") || "";
  let payload: unknown = null;
  if (type.includes("application/json")) {
    payload = await response.json().catch(() => null);
  }
  if (!response.ok) {
    const body = payload as { error?: { code?: string; message?: string; details?: unknown } } | null;
    throw new ApiError(
      body?.error?.message || `Request failed (${response.status})`,
      body?.error?.code || "REQUEST_FAILED",
      response.status,
      body?.error?.details,
    );
  }
  return payload as T;
}

export const api = {
  bootstrap: (token: string) =>
    request<{ csrf: string; instance_id: string; expires_at: string }>(
      "/api/session/bootstrap",
      { method: "POST", body: JSON.stringify({ token }) },
    ),
  session: () =>
    request<{ csrf: string; instance_id: string; expires_at: string }>("/api/session"),
  logout: () => request<{ logged_out: boolean }>("/api/session/logout", { method: "POST" }),
  status: () => request<Status>("/api/status"),
  providers: () => request<ProviderStatus>("/api/providers"),
  checkProvider: () => request<Record<string, unknown>>("/api/providers/check", { method: "POST" }),
  createProfile: () => request<ProviderStatus>("/api/providers/profile", { method: "POST" }),
  startLogin: () =>
    request<{ id: string; state: string; lines: string[]; signed_in_marker: boolean }>(
      "/api/providers/login", { method: "POST" },
    ),
  loginStatus: (id: string) =>
    request<{ id: string; state: string; lines: string[]; signed_in_marker: boolean; returncode: number | null }>(
      `/api/providers/login/${encodeURIComponent(id)}`,
    ),
  cancelLogin: (id: string) =>
    request<{ id: string; state: string }>(`/api/providers/login/${encodeURIComponent(id)}`,
      { method: "DELETE" }),
  saveSettings: (patch: Record<string, string | null>) =>
    request<ProviderStatus["settings"]>("/api/settings", {
      method: "PUT", body: JSON.stringify(patch),
    }),

  models: (refresh = false) =>
    request<ModelCatalog>(`/api/models${refresh ? "?refresh=1" : ""}`),
  drafts: () => request<{ drafts: Draft[] }>("/api/drafts"),
  createDraft: (question: string, options: {
    parent?: string | null; title?: string; depth?: string; attachments?: Attachment[];
    preview_local?: boolean;
  } = {}) =>
    request<Draft>("/api/drafts", {
      method: "POST",
      body: JSON.stringify({
        question,
        parent: options.parent || null,
        title: options.title,
        depth: options.depth || "deep",
        attachments: options.attachments || [],
        preview_local: options.preview_local === true,
      }),
    }),
  draft: (id: string) => request<Draft>(`/api/drafts/${encodeURIComponent(id)}`),
  patchDraft: (id: string, patch: Record<string, unknown>) =>
    request<Draft>(`/api/drafts/${encodeURIComponent(id)}`, {
      method: "PATCH", body: JSON.stringify(patch),
    }),
  planDraft: (id: string, body: {
    version: number; refine?: string; depth?: string; provisional?: boolean;
    grant?: { authorized: true; digest: string; policy: string };
  }) =>
    request<Draft>(`/api/drafts/${encodeURIComponent(id)}/plan`, {
      method: "POST", body: JSON.stringify(body),
    }),
  launchDraft: (id: string, version: number, digest: string) =>
    request<Snapshot["project"]>(`/api/drafts/${encodeURIComponent(id)}/launch`, {
      method: "POST",
      body: JSON.stringify({
        version,
        consent: { authorized: true, policy: "commons-research-consent/2", digest },
      }),
    }),
  deleteDraft: (id: string, version: number) =>
    request<{ deleted: string }>(`/api/drafts/${encodeURIComponent(id)}`, { method: "DELETE", body: JSON.stringify({version}) }),
  preflightDraft: (id: string) =>
    request<{ ok: boolean; expires_at: string; workers: Record<string, unknown>; charter_sha256: string }>(
      `/api/drafts/${encodeURIComponent(id)}/preflight`, { method: "POST" },
    ),
  approveDraft: (id: string, version: number) =>
    request<Draft>(`/api/drafts/${encodeURIComponent(id)}/approve`, {
      method: "POST",
      body: JSON.stringify({
        version,
        confirmations: { scope: true, privacy: true, allowance: true, provider: true },
      }),
    }),
  startDraft: (id: string, version: number) =>
    request<Snapshot["project"]>(`/api/drafts/${encodeURIComponent(id)}/start`, {
      method: "POST", body: JSON.stringify({ version }),
    }),

  projects: (offset=0) => request<{ projects: Snapshot["project"][]; more:boolean; incomplete:boolean }>(`/api/projects?offset=${offset}`),
  project: (id: string) => request<Snapshot>(`/api/projects/${encodeURIComponent(id)}`),
  report: (id: string) => request<Report>(`/api/projects/${encodeURIComponent(id)}/report`),
  dossierUrl: (id: string) => `/api/projects/${encodeURIComponent(id)}/dossier`,
  replicationUrl: (id: string) => `/api/projects/${encodeURIComponent(id)}/replication`,
  events: (id: string, after = 0) =>
    request<{ events: LedgerEvent[]; cursor: number }>(
      `/api/projects/${encodeURIComponent(id)}/events?after=${after}`,
    ),
  source: (projectId: string, sourceId: string) =>
    request<Record<string, unknown>>(
      `/api/projects/${encodeURIComponent(projectId)}/sources/${encodeURIComponent(sourceId)}`,
    ),
  projectPreflight: (id: string) =>
    request<Record<string, unknown>>(`/api/projects/${encodeURIComponent(id)}/preflight`, { method: "POST" }),
  startRun: (id: string, key: string) =>
    request<Record<string, unknown>>(`/api/projects/${encodeURIComponent(id)}/runs`, {
      method: "POST", headers: { "idempotency-key": key },
    }),
  run: (id: string) =>
    request<{ run: Snapshot["run"] }>(`/api/projects/${encodeURIComponent(id)}/run`),
  pause: (id: string, reason = "Pause requested") =>
    request<{ project: Snapshot["project"]; run: Snapshot["run"] }>(
      `/api/projects/${encodeURIComponent(id)}/pause`,
      { method: "POST", body: JSON.stringify({ reason }) },
    ),
  resume: (id: string, reason = "Resume requested") =>
    request<Record<string, unknown>>(`/api/projects/${encodeURIComponent(id)}/resume`, {
      method: "POST", body: JSON.stringify({ reason }),
    }),
  stop: (id: string, reason = "Stop requested") =>
    request<{ project: Snapshot["project"]; run: Snapshot["run"] }>(
      `/api/projects/${encodeURIComponent(id)}/stop`,
      { method: "POST", body: JSON.stringify({ reason }) },
    ),
  reconcile: (id: string) =>
    request<Record<string, unknown>>(`/api/projects/${encodeURIComponent(id)}/reconcile`, { method: "POST" }),
  verify: (id: string) =>
    request<{ qualification_receipts_reproduced: number; checked_at: string }>(
      `/api/projects/${encodeURIComponent(id)}/verify`, { method: "POST" },
    ),
  exportUrl: (id: string) => `/api/projects/${encodeURIComponent(id)}/export`,
  search: (query: string, offset=0) =>
    request<{ results: SearchResult[]; query: string; more:boolean; incomplete:boolean }>(`/api/search?q=${encodeURIComponent(query)}&offset=${offset}`),
  collective: () => request<CollectiveOverview>("/api/collective"),
  collectiveSample: () => request<CollectivePayload>("/api/collective"),
  collectiveInquiry: (id: string) =>
    request<CollectiveDetail>(`/api/collective/${encodeURIComponent(id)}`),
  createCollective: (body: Record<string, unknown>) =>
    request<CollectiveInquirySummary>("/api/collective", {
      method: "POST", body: JSON.stringify(body),
    }),
  updateCollective: (id: string, body: Record<string, unknown>) =>
    request<CollectiveInquirySummary>(`/api/collective/${encodeURIComponent(id)}`, {
      method: "PATCH", body: JSON.stringify(body),
    }),
  deleteCollective: (id: string) =>
    request<{ deleted: string }>(`/api/collective/${encodeURIComponent(id)}`, { method: "DELETE" }),
  preflightCollective: (id: string) =>
    request<{ ok: boolean; expires_at: string; workers: Array<Record<string, unknown>>; config_sha256: string }>(
      `/api/collective/${encodeURIComponent(id)}/preflight`, { method: "POST" },
    ),
  approveCollective: (id: string, version: number) =>
    request<CollectiveInquirySummary>(`/api/collective/${encodeURIComponent(id)}/approve`, {
      method: "POST",
      body: JSON.stringify({
        version,
        confirmations: { scope: true, privacy: true, allowance: true, provider: true },
      }),
    }),
  startCollective: (id: string, key: string) =>
    request<{ inquiry: CollectiveInquirySummary; run: CollectiveDetail["run"] }>(
      `/api/collective/${encodeURIComponent(id)}/start`,
      { method: "POST", headers: { "idempotency-key": key } },
    ),
  collectiveRun: (id: string) =>
    request<{ run: CollectiveDetail["run"] }>(`/api/collective/${encodeURIComponent(id)}/run`),
  pauseCollective: (id: string, reason = "Pause requested") =>
    request<{ inquiry: CollectiveInquirySummary; run: CollectiveDetail["run"] }>(
      `/api/collective/${encodeURIComponent(id)}/pause`,
      { method: "POST", body: JSON.stringify({ reason }) },
    ),
  resumeCollective: (id: string, reason = "Resume requested") =>
    request<{ inquiry: CollectiveInquirySummary; run: CollectiveDetail["run"] }>(
      `/api/collective/${encodeURIComponent(id)}/resume`,
      { method: "POST", body: JSON.stringify({ reason }) },
    ),
  stopCollective: (id: string, reason = "Stop requested") =>
    request<{ inquiry: CollectiveInquirySummary; run: CollectiveDetail["run"] }>(
      `/api/collective/${encodeURIComponent(id)}/stop`,
      { method: "POST", body: JSON.stringify({ reason }) },
    ),
  reconcileCollective: (id: string) =>
    request<Record<string, unknown>>(`/api/collective/${encodeURIComponent(id)}/reconcile`, { method: "POST" }),
  collectiveExportUrl: (id: string) => `/api/collective/${encodeURIComponent(id)}/export`,
  diagnostics: () => request<Record<string, unknown>>("/api/diagnostics"),

  uploadArchive: (file: File) =>
    request<{ token: string; size: number; preview: Snapshot["project"] }>("/api/archives", {
      method: "POST",
      headers: { "content-type": "application/zip" },
      body: file,
    }),
  previewArchive: (token: string) =>
    request<{ token: string; size: number; preview: Snapshot["project"] }>(
      `/api/archives/${encodeURIComponent(token)}`,
    ),
  commitArchive: (token: string) =>
    request<Snapshot["project"]>(`/api/archives/${encodeURIComponent(token)}/commit`, { method: "POST" }),

  streamUrl: (id: string, after: number) =>
    `/api/projects/${encodeURIComponent(id)}/stream?after=${after}`,
};

export async function privateDownload(path: string, data: object, filename?: string) {
  const response = await fetch(path, { method: "POST", credentials: "same-origin",
    headers: { "x-commons-csrf": csrf, "content-type": "application/json" },
    body: JSON.stringify(data) });
  if (response.status === 401) authExpired();
  if (!response.ok) throw new Error((await response.json()).error?.message || "Export failed.");
  const url = URL.createObjectURL(await response.blob());
  const link = document.createElement("a");
  link.href = url;
  link.download = filename ?? (path.endsWith("/discovery") ? "sources.json" : path.endsWith("/dossier") ? "research-dossier.zip" : "commons-private.zip");
  link.click();
  window.setTimeout(() => URL.revokeObjectURL(url), 30_000);
}

import type {
  AgentSetting,
  GitHubCall,
  Schedule,
  ScheduleInput,
  ScheduleRun,
  LogEntry,
  Model,
  OfferedModel,
  ProvidersInfo,
  Reviewers,
  RepoMetadata,
  RepoSkill,
  Repo,
  ContextNote,
  SecurityStatus,
  Session,
  SessionCi,
  SessionSpec,
  SessionType,
  Skill,
  SkillWithContent,
  WikiPage,
  WikiResponse,
} from "./types";

const API_ORIGIN = process.env.NEXT_PUBLIC_API_ORIGIN ?? "http://127.0.0.1:8787";

/** A failed API call. `message` is human text only; the raw body stays out of it. */
export class ApiError extends Error {
  constructor(
    readonly status: number,
    message: string,
  ) {
    super(message);
    this.name = "ApiError";
  }
}

/** The server's `detail` text when it sent one, otherwise a plain fallback. */
async function errorMessage(res: Response): Promise<string> {
  try {
    const body = (await res.json()) as { detail?: unknown };
    if (typeof body.detail === "string") return body.detail;
    if (Array.isArray(body.detail)) {
      return body.detail.map((d) => (d as { msg?: string }).msg ?? "invalid value").join("; ");
    }
  } catch {
    // Not JSON (an HTML error page, say); fall through to the generic text.
  }
  return res.status === 404 ? "Not found" : `Request failed (${res.status})`;
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  let res: Response;
  try {
    res = await fetch(`${API_ORIGIN}${path}`, {
      headers: { "Content-Type": "application/json" },
      ...init,
    });
  } catch {
    throw new ApiError(0, `Can't reach the API at ${API_ORIGIN}`);
  }
  if (!res.ok) {
    throw new ApiError(res.status, await errorMessage(res));
  }
  return res.json() as Promise<T>;
}

export const api = {
  listSessions: () => request<Session[]>("/api/sessions"),
  getSession: (id: number) => request<Session>(`/api/sessions/${id}`),
  getSessionByRef: (ref: string) =>
    request<Session>(`/api/sessions/by-ref/${encodeURIComponent(ref)}`),
  getLogs: (id: number) => request<LogEntry[]>(`/api/sessions/${id}/logs`),
  getSessionCi: (id: number) => request<SessionCi>(`/api/sessions/${id}/ci`),
  /** QC reviews the session's PR, in a new session. */
  startReview: (id: number) => request<Session>(`/api/sessions/${id}/review`, { method: "POST" }),
  setAutoReview: (repoId: number, on: boolean) =>
    request<Repo>(`/api/repos/${repoId}/auto-review`, { method: "PUT", body: JSON.stringify({ on }) }),
  /** Server-sent events for one session: a snapshot, then each change. */
  sessionEventsUrl: (id: number) => `${API_ORIGIN}/api/sessions/${id}/events`,
  listRepos: () => request<Repo[]>("/api/repos"),
  listContextNotes: (repo?: string) =>
    request<ContextNote[]>(`/api/context-notes${repo ? `?repo=${encodeURIComponent(repo)}` : ""}`),
  updateContextNote: (id: number, patch: Partial<Pick<ContextNote, "title" | "body" | "status">>) =>
    request<ContextNote>(`/api/context-notes/${id}`, { method: "PATCH", body: JSON.stringify(patch) }),
  voteContextNote: (id: number, delta: 1 | -1) =>
    request<ContextNote>(`/api/context-notes/${id}/vote`, { method: "POST", body: JSON.stringify({ delta }) }),
  getRepoMetadata: (repoId: number) => request<RepoMetadata>(`/api/repos/${repoId}/metadata`),
  getWiki: (repoId: number) => request<WikiResponse>(`/api/repos/${repoId}/wiki`),
  getWikiPage: (repoId: number, slug: string) =>
    request<WikiPage>(`/api/repos/${repoId}/wiki/pages/${encodeURIComponent(slug)}`),
  listSkills: () => request<Skill[]>("/api/skills"),
  getSkillByName: (name: string) =>
    request<SkillWithContent>(`/api/skills/by-name/${encodeURIComponent(name)}`),
  saveSkill: (content: string) =>
    request<SkillWithContent & { created: boolean }>("/api/skills", {
      method: "POST",
      body: JSON.stringify({ content }),
    }),
  setSkillMetadata: (skillId: number, metadata: Record<string, string>) =>
    request<SkillWithContent>(`/api/skills/${skillId}/metadata`, {
      method: "PUT",
      body: JSON.stringify({ metadata }),
    }),
  deleteSkill: (skillId: number) =>
    request<{ ok: boolean }>(`/api/skills/${skillId}`, { method: "DELETE" }),
  listRepoSkills: (repoId: number) => request<RepoSkill[]>(`/api/repos/${repoId}/skills`),
  setRepoSkill: (repoId: number, skillId: number, enabled: boolean) =>
    request<RepoSkill[]>(`/api/repos/${repoId}/skills/${skillId}`, {
      method: "PUT",
      body: JSON.stringify({ enabled }),
    }),
  indexWiki: (repoId: number, force: boolean) =>
    request<WikiResponse>(`/api/repos/${repoId}/wiki/index`, {
      method: "POST",
      body: JSON.stringify({ force }),
    }),

  listSchedules: () => request<Schedule[]>("/api/schedules"),
  getSchedule: (id: number) => request<Schedule>(`/api/schedules/${id}`),
  createSchedule: (body: ScheduleInput) =>
    request<Schedule>("/api/schedules", { method: "POST", body: JSON.stringify(body) }),
  updateSchedule: (id: number, body: ScheduleInput) =>
    request<Schedule>(`/api/schedules/${id}`, { method: "PUT", body: JSON.stringify(body) }),
  deleteSchedule: (id: number) => request<{ ok: boolean }>(`/api/schedules/${id}`, { method: "DELETE" }),
  runScheduleNow: (id: number) =>
    request<{ id: number; status: string; session_id?: number }>(`/api/schedules/${id}/run`, { method: "POST" }),
  listScheduleRuns: (id: number) => request<ScheduleRun[]>(`/api/schedules/${id}/runs`),
  previewCron: (cron: string, timezone: string) =>
    request<{ next: number[] }>("/api/schedules/preview", {
      method: "POST",
      body: JSON.stringify({ cron, timezone }),
    }),
  listGitHubCalls: (sessionId: number) => request<GitHubCall[]>(`/api/sessions/${sessionId}/github`),
  undoGitHubCalls: (sessionId: number) =>
    request<{ id: number; undone: boolean; error?: string }[]>(`/api/sessions/${sessionId}/github/undo`, {
      method: "POST",
    }),
  getSecurity: () => request<SecurityStatus>("/api/security"),
  listSettings: () => request<AgentSetting[]>("/api/settings"),
  updateSettings: (values: Record<string, number>) =>
    request<AgentSetting[]>("/api/settings", { method: "PUT", body: JSON.stringify(values) }),
  listModels: () => request<Model[]>("/api/models"),
  refreshModels: () => request<Model[]>("/api/models/refresh", { method: "POST" }),
  updateModel: (
    key: string,
    patch: Partial<Pick<Model, "tier" | "description" | "enabled" | "context_length" | "price_in" | "price_out">>,
  ) =>
    request<Model>(`/api/models/${encodeURIComponent(key)}`, {
      method: "PATCH",
      body: JSON.stringify(patch),
    }),
  addModel: (provider: string, modelId: string) =>
    request<Model>("/api/models", { method: "POST", body: JSON.stringify({ provider, model_id: modelId }) }),
  removeModel: (key: string) =>
    request<{ ok: boolean }>(`/api/models/${encodeURIComponent(key)}`, { method: "DELETE" }),
  listProviders: () => request<ProvidersInfo>("/api/providers"),
  getReviewers: () => request<Reviewers>("/api/reviewers"),
  setReviewers: (values: Reviewers) =>
    request<Reviewers>("/api/reviewers", { method: "PUT", body: JSON.stringify(values) }),
  providerModels: (provider: string) =>
    request<OfferedModel[]>(`/api/providers/${encodeURIComponent(provider)}/models`),

  createSession: (body: {
    session_type: SessionType;
    repo: string | null;
    prompt: string | null;
    model: string | null;
    spec_first?: boolean;
    issue_number?: number | null;
  }) =>
    request<Session>("/api/sessions", { method: "POST", body: JSON.stringify(body) }),

  getSpec: (id: number) => request<SessionSpec>(`/api/sessions/${id}/spec`),
  approveSpec: (id: number) => request<Session>(`/api/sessions/${id}/spec/approve`, { method: "POST" }),
  abandonSpec: (id: number) => request<Session>(`/api/sessions/${id}/spec/abandon`, { method: "POST" }),

  sendMessage: (id: number, text: string) =>
    request<Session>(`/api/sessions/${id}/message`, {
      method: "POST",
      body: JSON.stringify({ text }),
    }),

  /** Pins the session to a model, or hands it back to routing when `model` is null. */
  setSessionModel: (id: number, model: string | null) =>
    request<Session>(`/api/sessions/${id}/model`, {
      method: "PUT",
      body: JSON.stringify({ model }),
    }),
  stopSession: (id: number) => request<Session>(`/api/sessions/${id}/stop`, { method: "POST" }),
  closeSession: (id: number) => request<Session>(`/api/sessions/${id}/close`, { method: "POST" }),
  archiveSession: (id: number) => request<Session>(`/api/sessions/${id}/archive`, { method: "POST" }),
  reopenSession: (id: number) => request<Session>(`/api/sessions/${id}/reopen`, { method: "POST" }),
};

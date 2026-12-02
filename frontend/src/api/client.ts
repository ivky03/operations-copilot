/**
 * The one place the web app talks to the backend.
 *
 * - Types come from schema.d.ts, generated from the backend's OpenAPI contract, so a field
 *   renamed on the server becomes a TypeScript error here instead of a blank screen.
 * - The session cookie is HttpOnly: this code never sees it. The browser attaches it to
 *   same-origin requests automatically.
 * - The CSRF token is kept in memory (not localStorage, which any script on the page could read)
 *   and sent on every request that changes data.
 */
import type { components } from "./schema";

export type User = components["schemas"]["UserOut"];
export type Session = components["schemas"]["SessionOut"];
export type SourceItem = components["schemas"]["SourceOut"];

export class ApiError extends Error {
  constructor(
    public status: number,
    message: string,
  ) {
    super(message);
  }
}

let csrfToken: string | null = null;

async function request<T>(method: string, path: string, body?: unknown): Promise<T> {
  const headers: Record<string, string> = {};
  // File uploads are sent as multipart form data; the browser sets that Content-Type itself.
  const isForm = body instanceof FormData;
  if (body !== undefined && !isForm) headers["Content-Type"] = "application/json";
  if (method !== "GET" && csrfToken) headers["X-CSRF-Token"] = csrfToken;

  let response: Response;
  try {
    response = await fetch(path, {
      method,
      headers,
      body: body === undefined ? undefined : isForm ? body : JSON.stringify(body),
      credentials: "same-origin",
    });
  } catch {
    throw new ApiError(0, "Can't reach the server. Is the backend running?");
  }

  if (!response.ok) {
    let message = `Request failed (${response.status})`;
    try {
      const data = await response.json();
      if (typeof data.detail === "string") message = data.detail;
    } catch {
      /* non-JSON error body: keep the generic message */
    }
    throw new ApiError(response.status, message);
  }
  return response.status === 204 ? (undefined as T) : ((await response.json()) as T);
}

export async function login(email: string, password: string): Promise<Session> {
  const session = await request<Session>("POST", "/api/auth/login", { email, password });
  csrfToken = session.csrf_token;
  return session;
}

/** Restore an existing session on page load. Resolves to null when not logged in. */
export async function currentSession(): Promise<Session | null> {
  try {
    const session = await request<Session>("GET", "/api/auth/me");
    csrfToken = session.csrf_token;
    return session;
  } catch (e) {
    if (e instanceof ApiError && e.status === 401) return null;
    throw e;
  }
}

export async function logout(): Promise<void> {
  try {
    await request<void>("POST", "/api/auth/logout");
  } finally {
    csrfToken = null;
  }
}

export const listSources = () => request<SourceItem[]>("GET", "/api/sources");

// --- Following sources and notifications --------------------------------------------------

export type NotificationsList = components["schemas"]["NotificationsOut"];
export type NotificationItem = components["schemas"]["NotificationOut"];
type Subscription = components["schemas"]["SubscriptionOut"];

const subscriptionPath = (slug: string) => `/api/sources/${encodeURIComponent(slug)}/subscription`;
export const followSource = (slug: string) => request<Subscription>("PUT", subscriptionPath(slug));
export const unfollowSource = (slug: string) => request<void>("DELETE", subscriptionPath(slug));
export const listNotifications = () => request<NotificationsList>("GET", "/api/notifications");
/** Mark the given notifications read, or all of them when no ids are given. */
export const markNotificationsRead = (ids?: string[]) =>
  request<NotificationsList>("POST", "/api/notifications/read", ids ? { ids } : {});

export type AskResponse = components["schemas"]["AskResponse"];
export type Evidence = components["schemas"]["EvidenceOut"];
export type Passage = components["schemas"]["PassageOut"];

export type ConversationSummary = components["schemas"]["ConversationSummary"];
export type Conversation = components["schemas"]["ConversationOut"];

/** Ask a question; without a conversation id the server starts a new conversation. */
export const ask = (question: string, conversationId?: string | null) =>
  request<AskResponse>("POST", "/api/ask", {
    question,
    ...(conversationId ? { conversation_id: conversationId } : {}),
  });

export type StreamEvent =
  | { event: "step"; data: { step: string } }
  | { event: "planned"; data: { kind: string; queries: number; doc_searches: string[]; standalone_question: string | null } }
  | { event: "evidence"; data: { items: Evidence[]; notes: string[] } }
  | { event: "passages"; data: { items: Passage[] } }
  | { event: "answer"; data: AskResponse }
  | { event: "error"; data: { message: string } };

/**
 * Ask with live progress. The server sends server-sent events over a POST response
 * (EventSource only supports GET, and asking needs a body and the CSRF token), so this reads
 * the stream with fetch and splits it into events. Resolves with the final, verified answer.
 */
export async function askStream(
  question: string,
  conversationId: string | null,
  onEvent: (e: StreamEvent) => void,
): Promise<AskResponse> {
  const headers: Record<string, string> = { "Content-Type": "application/json" };
  if (csrfToken) headers["X-CSRF-Token"] = csrfToken;
  let response: Response;
  try {
    response = await fetch("/api/ask/stream", {
      method: "POST",
      headers,
      credentials: "same-origin",
      body: JSON.stringify({ question, ...(conversationId ? { conversation_id: conversationId } : {}) }),
    });
  } catch {
    throw new ApiError(0, "Can't reach the server. Is the backend running?");
  }
  if (!response.ok || !response.body) {
    let message = `Request failed (${response.status})`;
    try {
      const data = await response.json();
      if (typeof data.detail === "string") message = data.detail;
    } catch {
      /* keep the generic message */
    }
    throw new ApiError(response.status, message);
  }

  const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
  let buffer = "";
  for (;;) {
    const { value, done } = await reader.read();
    if (done) break;
    buffer += value;
    let end: number;
    while ((end = buffer.indexOf("\n\n")) !== -1) {  // events are separated by a blank line
      const block = buffer.slice(0, end);
      buffer = buffer.slice(end + 2);
      const name = block.match(/^event: (.*)$/m)?.[1];
      const data = block.match(/^data: (.*)$/m)?.[1];
      if (!name || data === undefined) continue;
      const event = { event: name, data: JSON.parse(data) } as StreamEvent;
      if (event.event === "answer") return event.data;
      if (event.event === "error") throw new ApiError(500, event.data.message);
      onEvent(event);
    }
  }
  throw new ApiError(0, "The connection closed before the answer arrived. Please try again.");
}

export const listConversations = () => request<ConversationSummary[]>("GET", "/api/conversations");
export const getConversation = (id: string) => request<Conversation>("GET", `/api/conversations/${id}`);
export const renameConversation = (id: string, title: string) =>
  request<ConversationSummary>("PATCH", `/api/conversations/${id}`, { title });
export const deleteConversation = (id: string) => request<void>("DELETE", `/api/conversations/${id}`);

// ----------------------------------------------------------------------------- stewards

export type StewardSource = components["schemas"]["StewardSourceOut"];
export type Job = components["schemas"]["JobOut"];
export type Version = components["schemas"]["VersionOut"];
export type VersionDetail = components["schemas"]["VersionDetail"];

const sourcePath = (slug: string) => `/api/steward/sources/${encodeURIComponent(slug)}`;

export const stewardSources = () => request<StewardSource[]>("GET", "/api/steward/sources");
export const listVersions = (slug: string) => request<Version[]>("GET", `${sourcePath(slug)}/versions`);
export const getVersion = (slug: string, version: number) =>
  request<VersionDetail>("GET", `${sourcePath(slug)}/versions/${version}`);
export const publishVersion = (slug: string, version: number) =>
  request<Version>("POST", `${sourcePath(slug)}/versions/${version}/publish`);
export const discardVersion = (slug: string, version: number) =>
  request<Version>("POST", `${sourcePath(slug)}/versions/${version}/discard`);
export const listJobs = (slug: string) =>
  request<Job[]>("GET", `/api/steward/jobs?source=${encodeURIComponent(slug)}&limit=20`);
export const retryJob = (id: string) => request<Job>("POST", `/api/steward/jobs/${id}/retry`);
/** Hide a source from every answer (reversible), or bring it back. */
export const archiveSource = (slug: string) => request<StewardSource>("POST", `${sourcePath(slug)}/archive`);
export const restoreSource = (slug: string) => request<StewardSource>("POST", `${sourcePath(slug)}/restore`);

/** Upload files for a new version: {manifest, data} for a dataset, {document} for a document. */
export function uploadVersion(slug: string, files: Record<string, File>): Promise<Job> {
  const form = new FormData();
  for (const [name, file] of Object.entries(files)) form.append(name, file);
  return request<Job>("POST", `${sourcePath(slug)}/uploads`, form);
}

// ----------------------------------------------------------------------------- administrators

export type AdminSource = components["schemas"]["AdminSourceOut"];
export type Group = components["schemas"]["GroupOut"];
export type RegisterSource = components["schemas"]["RegisterSource"];

export const adminSources = () => request<AdminSource[]>("GET", "/api/admin/sources");
export type Metrics = components["schemas"]["Metrics"];
export const adminMetrics = (days: number) => request<Metrics>("GET", `/api/admin/metrics?days=${days}`);
export const adminGroups = () => request<Group[]>("GET", "/api/admin/groups");
export const registerSource = (body: RegisterSource) => request<AdminSource>("POST", "/api/admin/sources", body);

export type DeleteResult = components["schemas"]["DeleteOut"];
/** Permanent: `confirm` must repeat the source's name. */
export const deleteSource = (slug: string) =>
  request<DeleteResult>("POST", `/api/admin/sources/${encodeURIComponent(slug)}/delete`, { confirm: slug });

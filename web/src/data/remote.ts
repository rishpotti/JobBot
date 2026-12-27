import type { AgentStatus, ApprovalRow, CommandRow, DocumentRow } from './api';

/** The agent counts as online when its last heartbeat is this recent (it beats every 30 s). */
export const ONLINE_WINDOW_MS = 90_000;
export const COMMANDS_LIMIT = 30;
/** Column lists: explicit and lean (bytes never travel in lists; documents are never `select('*')`). */
export const COMMAND_FIELDS = ['id', 'kind', 'payload', 'status', 'created_at', 'picked_at', 'finished_at', 'result', 'error', 'cancel_requested'] as const;
export const AGENT_FIELDS = ['last_seen_at', 'host', 'paused', 'paused_until', 'running'] as const;
/** Lists never carry `body` (up to 20 KB each); the detail page reads one full row through `getApproval`. */
export const APPROVAL_LIST_FIELDS = ['id', 'command_id', 'job_key', 'kind', 'title', 'options', 'has_screenshot', 'status', 'verdict', 'answer', 'answered_at', 'created_at', 'expires_at'] as const;
export const APPROVAL_FIELDS = ['id', 'command_id', 'job_key', 'kind', 'title', 'body', 'options', 'has_screenshot', 'status', 'verdict', 'answer', 'answered_at', 'created_at', 'expires_at'] as const;
export const DOCUMENT_FIELDS = ['id', 'job_key', 'kind', 'file_name', 'size', 'updated_at'] as const;

type Raw = Record<string, unknown>;
const str = (v: unknown, d = '') => (typeof v === 'string' ? v : d);
const strOrNull = (v: unknown) => (typeof v === 'string' ? v : null);
const numOrNull = (v: unknown) => (v === null || v === undefined ? null : Number(v));

export function toCommand(r: Raw): CommandRow {
  return {
    id: Number(r.id), kind: r.kind as CommandRow['kind'], payload: (r.payload ?? {}) as Record<string, unknown>,
    status: r.status as CommandRow['status'], created_at: str(r.created_at), picked_at: strOrNull(r.picked_at),
    finished_at: strOrNull(r.finished_at), result: (r.result ?? null) as Record<string, unknown> | null,
    error: str(r.error), cancel_requested: r.cancel_requested === true,
  };
}

export function toApproval(r: Raw): ApprovalRow {
  return {
    id: Number(r.id), command_id: numOrNull(r.command_id), job_key: str(r.job_key), kind: r.kind as ApprovalRow['kind'],
    title: str(r.title), body: str(r.body), options: Array.isArray(r.options) ? r.options.map(String) : [],
    has_screenshot: r.has_screenshot === true, status: r.status as ApprovalRow['status'], verdict: strOrNull(r.verdict),
    answer: str(r.answer), answered_at: strOrNull(r.answered_at), created_at: str(r.created_at), expires_at: str(r.expires_at),
  };
}

export function toDocument(r: Raw): DocumentRow {
  return { id: Number(r.id), job_key: str(r.job_key), kind: r.kind as DocumentRow['kind'], file_name: str(r.file_name),
    size: Number(r.size ?? 0), updated_at: str(r.updated_at) };
}

export function isOnline(lastSeen: string | null | undefined, now: number = Date.now()): boolean {
  const t = lastSeen ? Date.parse(lastSeen) : NaN;
  return !Number.isNaN(t) && now - t < ONLINE_WINDOW_MS;
}

export const NO_AGENT: AgentStatus = { online: false, last_seen_at: null, host: '', paused: false, paused_until: null, running: [] };

export function toAgent(r: Raw | null | undefined, now: number = Date.now()): AgentStatus {
  if (!r) return NO_AGENT;
  const running = Array.isArray(r.running) ? (r.running as Raw[]).map((x) => ({
    command_id: Number(x.command_id), kind: str(x.kind), started_at: str(x.started_at),
    job_keys: Array.isArray(x.job_keys) ? x.job_keys.map(String) : [],
  })) : [];
  const last = strOrNull(r.last_seen_at);
  return { online: isOnline(last, now), last_seen_at: last, host: str(r.host), paused: r.paused === true,
    paused_until: strOrNull(r.paused_until), running };
}

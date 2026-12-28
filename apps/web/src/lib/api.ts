import type {
  ApiErrorEnvelope,
  AuditRecord,
  AuthSession,
  ConfirmationAnswer,
  ConfirmationResponse,
  ConversationCreated,
  ConversationDetail,
  HandoverDecision,
  HandoverItem,
  PaginatedResponse,
  Role,
  SseActionBlockedEvent,
  SseConfirmationRequiredEvent,
  SseDeltaEvent,
  SseDoneEvent,
  SseHandoverEvent,
} from "./types";

export const API_BASE_URL = (
  process.env.NEXT_PUBLIC_API_BASE_URL?.trim() || "http://127.0.0.1:8000"
).replace(/\/+$/, "");

export class ApiClientError extends Error {
  readonly code: string;
  readonly status: number;
  readonly traceId: string;

  constructor(options: {
    message: string;
    code: string;
    status: number;
    traceId: string;
  }) {
    super(options.message);
    this.name = "ApiClientError";
    this.code = options.code;
    this.status = options.status;
    this.traceId = options.traceId;
  }
}

export function createIdempotencyKey(): string {
  if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
    return crypto.randomUUID();
  }
  const bytes = new Uint8Array(16);
  if (typeof crypto !== "undefined" && typeof crypto.getRandomValues === "function") {
    crypto.getRandomValues(bytes);
  } else {
    for (let i = 0; i < bytes.length; i += 1) {
      bytes[i] = Math.floor(Math.random() * 256);
    }
  }
  bytes[6] = (bytes[6] & 0x0f) | 0x40;
  bytes[8] = (bytes[8] & 0x3f) | 0x80;
  const hex = Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
  return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
}

async function parseErrorResponse(response: Response): Promise<ApiClientError> {
  const headerTraceId = response.headers.get("X-Trace-Id") || "";
  let code = `http_${response.status}`;
  let message = response.statusText || `Request failed with status ${response.status}`;
  let traceId = headerTraceId || "unavailable";

  const contentType = response.headers.get("content-type") || "";
  if (contentType.includes("application/json")) {
    try {
      const body = (await response.json()) as ApiErrorEnvelope;
      if (body?.error) {
        if (typeof body.error.code === "string" && body.error.code.trim()) {
          code = body.error.code;
        }
        if (typeof body.error.message === "string" && body.error.message.trim()) {
          message = body.error.message;
        }
        if (typeof body.error.trace_id === "string" && body.error.trace_id.trim()) {
          traceId = body.error.trace_id;
        }
      }
    } catch {
      // Keep fallback message and header trace id.
    }
  } else {
    try {
      const text = (await response.text()).trim();
      if (text) {
        message = text.slice(0, 300);
      }
    } catch {
      // Keep fallback message.
    }
  }

  return new ApiClientError({
    message,
    code,
    status: response.status,
    traceId,
  });
}

export function isAbortError(err: unknown): boolean {
  return (
    (err instanceof DOMException && err.name === "AbortError") ||
    (err instanceof Error && err.name === "AbortError")
  );
}

async function requestJson<T>(
  path: string,
  options: {
    method?: "GET" | "POST";
    token?: string;
    body?: unknown;
    idempotencyKey?: string;
    signal?: AbortSignal;
  } = {},
): Promise<T> {
  const headers: Record<string, string> = {
    Accept: "application/json",
  };
  if (options.token) {
    headers.Authorization = `Bearer ${options.token}`;
  }
  if (options.idempotencyKey) {
    headers["Idempotency-Key"] = options.idempotencyKey;
  }
  if (options.body !== undefined) {
    headers["Content-Type"] = "application/json";
  }

  let response: Response;
  try {
    response = await fetch(`${API_BASE_URL}${path}`, {
      method: options.method ?? "GET",
      headers,
      body: options.body !== undefined ? JSON.stringify(options.body) : undefined,
      signal: options.signal,
    });
  } catch (err) {
    if (isAbortError(err)) {
      throw err;
    }
    const message =
      err instanceof Error ? err.message : "Could not reach the ResolveDesk API.";
    throw new ApiClientError({
      message: `Network error: ${message}`,
      code: "network_error",
      status: 0,
      traceId: "client-network-error",
    });
  }

  if (!response.ok) {
    throw await parseErrorResponse(response);
  }

  return (await response.json()) as T;
}

export interface DevTokenRequest {
  role: Role;
  customer_id?: string | null;
  actor_id?: string | null;
}

export async function mintDevToken(payload: DevTokenRequest): Promise<AuthSession> {
  const body: Record<string, string> = { role: payload.role };
  if (payload.customer_id) body.customer_id = payload.customer_id;
  if (payload.actor_id) body.actor_id = payload.actor_id;

  return requestJson<AuthSession>("/v1/dev/token", {
    method: "POST",
    body,
  });
}

export async function createConversation(
  token: string,
  idempotencyKey = createIdempotencyKey(),
  signal?: AbortSignal,
): Promise<ConversationCreated> {
  return requestJson<ConversationCreated>("/v1/conversations", {
    method: "POST",
    token,
    idempotencyKey,
    signal,
  });
}

export async function getConversation(
  token: string,
  conversationId: string,
  signal?: AbortSignal,
): Promise<ConversationDetail> {
  return requestJson<ConversationDetail>(
    `/v1/conversations/${encodeURIComponent(conversationId)}`,
    { token, signal },
  );
}

export interface MessageStreamHandlers {
  onDelta?: (event: SseDeltaEvent) => void;
  onConfirmationRequired?: (event: SseConfirmationRequiredEvent) => void;
  onActionBlocked?: (event: SseActionBlockedEvent) => void;
  onHandover?: (event: SseHandoverEvent) => void;
  onDone?: (event: SseDoneEvent) => void;
}

const KNOWN_SSE_EVENTS = new Set([
  "delta",
  "confirmation_required",
  "action_blocked",
  "handover",
  "done",
]);

function dispatchSseEvent(
  eventName: string,
  rawData: string,
  handlers: MessageStreamHandlers,
): void {
  if (!rawData) return;
  if (!KNOWN_SSE_EVENTS.has(eventName)) return;

  let parsed: unknown;
  try {
    parsed = JSON.parse(rawData);
  } catch {
    throw new ApiClientError({
      message: `Received malformed JSON payload for stream event "${eventName}".`,
      code: "malformed_sse_event",
      status: 0,
      traceId: "client-stream-error",
    });
  }

  switch (eventName) {
    case "delta":
      handlers.onDelta?.(parsed as SseDeltaEvent);
      break;
    case "confirmation_required":
      handlers.onConfirmationRequired?.(parsed as SseConfirmationRequiredEvent);
      break;
    case "action_blocked":
      handlers.onActionBlocked?.(parsed as SseActionBlockedEvent);
      break;
    case "handover":
      handlers.onHandover?.(parsed as SseHandoverEvent);
      break;
    case "done":
      handlers.onDone?.(parsed as SseDoneEvent);
      break;
    default:
      break;
  }
}

export function parseSseBuffer(
  buffer: string,
  handlers: MessageStreamHandlers,
): string {
  const normalized = buffer.replace(/\r\n/g, "\n");
  let remainder = normalized;
  let boundaryIndex = remainder.indexOf("\n\n");

  while (boundaryIndex !== -1) {
    const rawBlock = remainder.slice(0, boundaryIndex);
    remainder = remainder.slice(boundaryIndex + 2);

    let eventName = "message";
    const dataLines: string[] = [];

    for (const line of rawBlock.split("\n")) {
      if (!line || line.startsWith(":")) continue;
      const colonIdx = line.indexOf(":");
      const field = colonIdx === -1 ? line : line.slice(0, colonIdx);
      let value = colonIdx === -1 ? "" : line.slice(colonIdx + 1);
      if (value.startsWith(" ")) {
        value = value.slice(1);
      }

      if (field === "event") {
        eventName = value;
      } else if (field === "data") {
        dataLines.push(value);
      }
    }

    if (dataLines.length > 0) {
      dispatchSseEvent(eventName, dataLines.join("\n"), handlers);
    }

    boundaryIndex = remainder.indexOf("\n\n");
  }

  return remainder;
}

export async function sendMessageStream(
  token: string,
  conversationId: string,
  content: string,
  handlers: MessageStreamHandlers,
  options: { idempotencyKey?: string; signal?: AbortSignal } = {},
): Promise<void> {
  const idempotencyKey = options.idempotencyKey ?? createIdempotencyKey();

  let response: Response;
  try {
    response = await fetch(
      `${API_BASE_URL}/v1/conversations/${encodeURIComponent(conversationId)}/messages`,
      {
        method: "POST",
        headers: {
          Authorization: `Bearer ${token}`,
          "Content-Type": "application/json",
          Accept: "text/event-stream, application/json",
          "Idempotency-Key": idempotencyKey,
        },
        body: JSON.stringify({ content }),
        signal: options.signal,
      },
    );
  } catch (err) {
    if (isAbortError(err)) {
      throw err;
    }
    const message =
      err instanceof Error ? err.message : "Could not reach the ResolveDesk API.";
    throw new ApiClientError({
      message: `Network error: ${message}`,
      code: "network_error",
      status: 0,
      traceId: "client-network-error",
    });
  }

  if (!response.ok) {
    throw await parseErrorResponse(response);
  }

  if (!response.body) {
    throw new ApiClientError({
      message: "The server returned an empty event stream.",
      code: "empty_stream",
      status: response.status,
      traceId: response.headers.get("X-Trace-Id") || "unavailable",
    });
  }

  const reader = response.body.getReader();
  const decoder = new TextDecoder("utf-8");
  let buffer = "";

  try {
    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      buffer = parseSseBuffer(buffer, handlers);
    }
    buffer += decoder.decode();
    if (buffer.trim()) {
      parseSseBuffer(`${buffer}\n\n`, handlers);
    }
  } finally {
    reader.releaseLock();
  }
}

export async function submitConfirmation(
  token: string,
  confirmationId: string,
  answer: ConfirmationAnswer,
  idempotencyKey = createIdempotencyKey(),
  signal?: AbortSignal,
): Promise<ConfirmationResponse> {
  return requestJson<ConfirmationResponse>(
    `/v1/confirmations/${encodeURIComponent(confirmationId)}`,
    {
      method: "POST",
      token,
      body: { answer },
      idempotencyKey,
      signal,
    },
  );
}

export async function listHandovers(
  token: string,
  options: { pendingOnly?: boolean; limit?: number; cursor?: string | null } = {},
): Promise<PaginatedResponse<HandoverItem>> {
  const params = new URLSearchParams();
  params.set("pending_only", String(options.pendingOnly ?? true));
  params.set("limit", String(options.limit ?? 20));
  if (options.cursor) {
    params.set("cursor", options.cursor);
  }
  return requestJson<PaginatedResponse<HandoverItem>>(
    `/v1/handovers?${params.toString()}`,
    { token },
  );
}

export async function decideHandover(
  token: string,
  handoverId: string,
  decision: HandoverDecision,
  note: string | null,
  idempotencyKey = createIdempotencyKey(),
): Promise<HandoverItem> {
  return requestJson<HandoverItem>(
    `/v1/handovers/${encodeURIComponent(handoverId)}/decision`,
    {
      method: "POST",
      token,
      body: {
        decision,
        note: note && note.trim() ? note.trim() : null,
      },
      idempotencyKey,
    },
  );
}

export async function listAuditRecords(
  token: string,
  options: { caseId?: string; limit?: number; cursor?: string | null } = {},
): Promise<PaginatedResponse<AuditRecord>> {
  const params = new URLSearchParams();
  if (options.caseId && options.caseId.trim()) {
    params.set("case_id", options.caseId.trim());
  }
  params.set("limit", String(options.limit ?? 50));
  if (options.cursor) {
    params.set("cursor", options.cursor);
  }
  return requestJson<PaginatedResponse<AuditRecord>>(
    `/v1/audit?${params.toString()}`,
    { token },
  );
}

export type Role = "customer" | "staff" | "manager";

export interface AuthSession {
  access_token: string;
  token_type: string;
  role: Role;
  customer_id: string | null;
  actor_id?: string | null;
  label?: string;
}

export interface ApiErrorEnvelope {
  error?: {
    code?: string;
    message?: string;
    trace_id?: string;
  };
}

export interface ConversationCreated {
  id: string;
  case_id: string;
  status: ConversationStatus;
  agent_version: string;
  prompt_version: string;
  created_at: string;
}

export type ConversationStatus = "open" | "handed_over" | "closed";

export interface ConversationMessage {
  id: string;
  role: "customer" | "assistant" | "system";
  content: string;
  evidence_ids: string[];
  confirmation_id: string | null;
  created_at: string;
}

export interface PendingConfirmation {
  confirmation_id: string;
  tool: string;
  arguments: Record<string, unknown>;
  shown_text: string;
  action_hash: string;
  expires_at: string;
  evidence_ids: string[];
}

export interface ConversationDetail {
  id: string;
  case_id: string;
  customer_id: string;
  status: ConversationStatus;
  agent_version: string;
  prompt_version: string;
  messages: ConversationMessage[];
  pending_confirmation: PendingConfirmation | null;
  handover_id?: string | null;
  created_at: string;
  updated_at?: string;
}

export interface SseDeltaEvent {
  text: string;
  message_id: string;
}

export interface SseConfirmationRequiredEvent {
  confirmation_id: string;
  tool: string;
  arguments: Record<string, unknown>;
  shown_text: string;
  action_hash: string;
  expires_at: string;
  evidence_ids: string[];
}

export interface SseActionBlockedEvent {
  reason_code: string;
  message: string;
  proposed_action_id: string;
}

export interface SseHandoverEvent {
  handover_id: string;
  reason_code: string;
  message: string;
  evidence_ids: string[];
}

export interface SseDoneEvent {
  conversation_id: string;
  status: ConversationStatus;
  message_id: string;
  trace_id: string;
}

export type ConfirmationAnswer = "accepted" | "refused";

export interface ConfirmationResponse {
  confirmation_id: string;
  answer: ConfirmationAnswer;
  status: "executed" | "refused" | "blocked" | "handed_over";
  executed: boolean;
  gate_result: string | null;
  reason_code: string | null;
  proposed_action_id: string | null;
  result: Record<string, unknown> | null;
  handover_id: string | null;
  message: string | null;
}

export type HandoverDecision = "approved" | "rejected" | "completed_manually";

export interface HandoverItem {
  id: string;
  case_id: string;
  customer_id: string;
  summary: string;
  reason_code: string;
  evidence_ids: string[];
  assigned_to: string | null;
  decision: HandoverDecision | null;
  decision_note: string | null;
  created_at: string;
  decided_at: string | null;
}

export interface AuditCheck {
  name?: string;
  check?: string;
  passed?: boolean;
  verdict?: string;
  reason_code?: string;
  message?: string;
  detail?: string;
  [key: string]: unknown;
}

export interface AuditRecord {
  id: string;
  case_id: string;
  customer_id: string;
  tool: string;
  arguments: Record<string, unknown>;
  evidence_ids: string[];
  action_hash: string;
  risk_level: "low" | "medium" | "high" | string;
  gate_result: "allow" | "block" | "needs_human" | string;
  reason_code: string;
  checks_json: AuditCheck[];
  idempotency_key: string;
  execution_status: "not_executed" | "executed" | "failed" | string;
  created_at: string;
}

export interface PaginatedResponse<T> {
  items: T[];
  next_cursor: string | null;
}

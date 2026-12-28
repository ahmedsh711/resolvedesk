"use client";

import {
  useCallback,
  useEffect,
  useRef,
  useState,
  type FormEvent,
  type KeyboardEvent,
} from "react";

import { AuthGatePanel } from "./AuthGatePanel";
import { useAuth } from "./AuthProvider";
import { EvidenceChips, StatusBadge } from "./Badges";
import { ConfirmationCard } from "./ConfirmationCard";
import { ErrorBanner } from "./ErrorBanner";
import {
  ApiClientError,
  createConversation,
  getConversation,
  isAbortError,
  sendMessageStream,
  submitConfirmation,
} from "@/lib/api";
import { extractReferenceId, formatTimeOnly, humanizeCode } from "@/lib/format";
import type {
  ConfirmationAnswer,
  ConfirmationResponse,
  ConversationMessage,
  ConversationStatus,
  PendingConfirmation,
  SseActionBlockedEvent,
  SseHandoverEvent,
} from "@/lib/types";

const MAX_MESSAGE_LENGTH = 2000;
const CONV_STORAGE_PREFIX = "resolvedesk_conv_";

const STARTER_PROMPTS = [
  "Dispute charge txn_002",
  "Request $35 fee refund",
  "Request $250 fee refund",
  "Ask for a human specialist",
];

interface BlockedNotice {
  reason_code: string;
  message: string;
  proposed_action_id?: string | null;
}

interface HandoverNotice {
  handover_id: string;
  reason_code: string;
  message: string;
  evidence_ids: string[];
}

interface ExecutedNotice {
  tool?: string;
  reference: string | null;
  result: Record<string, unknown> | null;
  message: string | null;
}

function getStorageKey(customerId: string): string {
  return `${CONV_STORAGE_PREFIX}${customerId}`;
}

export function ChatView() {
  const { session, ready } = useAuth();

  const [conversationId, setConversationId] = useState<string | null>(null);
  const [caseId, setCaseId] = useState<string | null>(null);
  const [status, setStatus] = useState<ConversationStatus>("open");
  const [messages, setMessages] = useState<ConversationMessage[]>([]);
  const [pendingConfirmation, setPendingConfirmation] = useState<PendingConfirmation | null>(null);
  const [executedNotice, setExecutedNotice] = useState<ExecutedNotice | null>(null);
  const [blockedNotice, setBlockedNotice] = useState<BlockedNotice | null>(null);
  const [handoverNotice, setHandoverNotice] = useState<HandoverNotice | null>(null);
  const [lastTraceId, setLastTraceId] = useState<string | null>(null);

  const [input, setInput] = useState("");
  const [initializing, setInitializing] = useState(false);
  const [sending, setSending] = useState(false);
  const [confirming, setConfirming] = useState(false);
  const [submittingAnswer, setSubmittingAnswer] = useState<ConfirmationAnswer | null>(null);
  const [error, setError] = useState<ApiClientError | { message: string; code?: string; traceId?: string } | null>(
    null,
  );

  const activeCustomerRef = useRef<string | null>(null);
  const requestGenRef = useRef(0);
  const abortControllerRef = useRef<AbortController | null>(null);
  const sendingRef = useRef(false);
  const confirmingRef = useRef(false);
  const endRef = useRef<HTMLDivElement | null>(null);

  const abortInFlight = useCallback(() => {
    if (abortControllerRef.current) {
      abortControllerRef.current.abort();
      abortControllerRef.current = null;
    }
  }, []);

  const nextRequestContext = useCallback(() => {
    abortInFlight();
    const gen = requestGenRef.current + 1;
    requestGenRef.current = gen;
    const controller = new AbortController();
    abortControllerRef.current = controller;
    return { gen, signal: controller.signal };
  }, [abortInFlight]);

  useEffect(() => {
    return () => {
      requestGenRef.current += 1;
      abortInFlight();
    };
  }, [abortInFlight]);

  const scrollToBottom = useCallback(() => {
    endRef.current?.scrollIntoView({ behavior: "smooth", block: "end" });
  }, []);

  useEffect(() => {
    scrollToBottom();
  }, [messages, pendingConfirmation, executedNotice, blockedNotice, handoverNotice, sending, scrollToBottom]);

  const resetViewState = useCallback(() => {
    sendingRef.current = false;
    confirmingRef.current = false;
    setSending(false);
    setConfirming(false);
    setSubmittingAnswer(null);
    setInput("");
    setConversationId(null);
    setCaseId(null);
    setStatus("open");
    setMessages([]);
    setPendingConfirmation(null);
    setExecutedNotice(null);
    setBlockedNotice(null);
    setHandoverNotice(null);
    setLastTraceId(null);
    setError(null);
  }, []);

  const startNewConversation = useCallback(
    async (token: string, customerId: string | null) => {
      const { gen, signal } = nextRequestContext();
      setInitializing(true);
      resetViewState();
      try {
        const created = await createConversation(token, undefined, signal);
        if (requestGenRef.current !== gen) return;
        setConversationId(created.id);
        setCaseId(created.case_id);
        setStatus(created.status);
        if (customerId && typeof window !== "undefined") {
          try {
            window.sessionStorage.setItem(getStorageKey(customerId), created.id);
          } catch {
            // Ignore storage errors.
          }
        }
      } catch (err) {
        if (isAbortError(err) || requestGenRef.current !== gen) return;
        if (err instanceof ApiClientError) {
          setError(err);
        } else {
          setError({
            message: err instanceof Error ? err.message : "Failed to start conversation.",
            code: "create_conversation_failed",
            traceId: "client-error",
          });
        }
      } finally {
        if (requestGenRef.current === gen) {
          setInitializing(false);
        }
      }
    },
    [nextRequestContext, resetViewState],
  );

  const loadExistingConversation = useCallback(
    async (token: string, convId: string, customerId: string | null) => {
      const { gen, signal } = nextRequestContext();
      setInitializing(true);
      resetViewState();
      try {
        const detail = await getConversation(token, convId, signal);
        if (requestGenRef.current !== gen) return;
        setConversationId(detail.id);
        setCaseId(detail.case_id);
        setStatus(detail.status);
        setMessages(detail.messages ?? []);
        setPendingConfirmation(detail.pending_confirmation ?? null);
        setExecutedNotice(null);
        setBlockedNotice(null);
        setLastTraceId(null);
        if (detail.status === "handed_over") {
          setHandoverNotice({
            handover_id: detail.handover_id || "pending-review",
            reason_code: "escalated",
            message: "A human specialist is reviewing your case.",
            evidence_ids: [],
          });
        } else {
          setHandoverNotice(null);
        }
      } catch (err) {
        if (isAbortError(err) || requestGenRef.current !== gen) return;
        if (err instanceof ApiClientError && (err.status === 404 || err.status === 403)) {
          if (customerId && typeof window !== "undefined") {
            try {
              window.sessionStorage.removeItem(getStorageKey(customerId));
            } catch {
              // Ignore.
            }
          }
          await startNewConversation(token, customerId);
          return;
        }
        if (err instanceof ApiClientError) {
          setError(err);
        } else {
          setError({
            message: err instanceof Error ? err.message : "Failed to load conversation.",
            code: "load_conversation_failed",
            traceId: "client-error",
          });
        }
      } finally {
        if (requestGenRef.current === gen) {
          setInitializing(false);
        }
      }
    },
    [nextRequestContext, resetViewState, startNewConversation],
  );

  useEffect(() => {
    if (!ready) return;
    if (!session || session.role !== "customer") {
      activeCustomerRef.current = null;
      requestGenRef.current += 1;
      abortInFlight();
      setInitializing(false);
      resetViewState();
      return;
    }

    const customerKey = session.customer_id || session.access_token.slice(-12);
    if (activeCustomerRef.current === customerKey) return;
    activeCustomerRef.current = customerKey;
    requestGenRef.current += 1;
    abortInFlight();
    resetViewState();

    let savedConvId: string | null = null;
    if (session.customer_id && typeof window !== "undefined") {
      try {
        savedConvId = window.sessionStorage.getItem(getStorageKey(session.customer_id));
      } catch {
        savedConvId = null;
      }
    }

    if (savedConvId) {
      void loadExistingConversation(session.access_token, savedConvId, session.customer_id);
    } else {
      void startNewConversation(session.access_token, session.customer_id);
    }
  }, [ready, session, abortInFlight, loadExistingConversation, startNewConversation, resetViewState]);

  const sendMessage = useCallback(
    async (rawText: string) => {
      if (!session || session.role !== "customer") return;
      const content = rawText.trim();
      if (
        !content ||
        sendingRef.current ||
        sending ||
        initializing ||
        content.length > MAX_MESSAGE_LENGTH
      ) {
        return;
      }

      sendingRef.current = true;
      setSending(true);
      setError(null);
      setExecutedNotice(null);
      setBlockedNotice(null);

      const { gen, signal } = nextRequestContext();

      try {
        let targetConversationId = conversationId;
        if (!targetConversationId) {
          const created = await createConversation(session.access_token, undefined, signal);
          if (requestGenRef.current !== gen) return;
          targetConversationId = created.id;
          setConversationId(created.id);
          setCaseId(created.case_id);
          setStatus(created.status);
          if (session.customer_id && typeof window !== "undefined") {
            try {
              window.sessionStorage.setItem(getStorageKey(session.customer_id), created.id);
            } catch {
              // Ignore.
            }
          }
        }

        setInput("");

        const optimisticUserMsg: ConversationMessage = {
          id: `local_user_${Date.now()}`,
          role: "customer",
          content,
          evidence_ids: [],
          confirmation_id: null,
          created_at: new Date().toISOString(),
        };
        setMessages((prev) => [...prev, optimisticUserMsg]);

        const streamMsgId = `local_asst_${Date.now()}`;
        let createdAssistantBubble = false;

        const appendDelta = (text: string, messageId?: string) => {
          if (!text || requestGenRef.current !== gen) return;
          const resolvedId = messageId || streamMsgId;
          setMessages((prev) => {
            if (!createdAssistantBubble) {
              createdAssistantBubble = true;
              return [
                ...prev,
                {
                  id: resolvedId,
                  role: "assistant",
                  content: text,
                  evidence_ids: [],
                  confirmation_id: null,
                  created_at: new Date().toISOString(),
                },
              ];
            }
            return prev.map((msg, idx) =>
              idx === prev.length - 1 && msg.role === "assistant"
                ? { ...msg, id: resolvedId, content: msg.content + text }
                : msg,
            );
          });
        };

        const attachEvidenceToLastAssistant = (evidenceIds: string[]) => {
          if (!evidenceIds || evidenceIds.length === 0 || requestGenRef.current !== gen) return;
          setMessages((prev) => {
            const lastIdx = prev.length - 1;
            if (lastIdx >= 0 && prev[lastIdx].role === "assistant") {
              const merged = Array.from(new Set([...prev[lastIdx].evidence_ids, ...evidenceIds]));
              return prev.map((msg, idx) => (idx === lastIdx ? { ...msg, evidence_ids: merged } : msg));
            }
            return prev;
          });
        };

        await sendMessageStream(
          session.access_token,
          targetConversationId,
          content,
          {
            onDelta: (event) => {
              if (requestGenRef.current !== gen) return;
              appendDelta(event.text, event.message_id);
            },
            onConfirmationRequired: (event) => {
              if (requestGenRef.current !== gen) return;
              setPendingConfirmation({
                confirmation_id: event.confirmation_id,
                tool: event.tool,
                arguments: event.arguments,
                shown_text: event.shown_text,
                action_hash: event.action_hash,
                expires_at: event.expires_at,
                evidence_ids: event.evidence_ids ?? [],
              });
              attachEvidenceToLastAssistant(event.evidence_ids ?? []);
            },
            onActionBlocked: (event: SseActionBlockedEvent) => {
              if (requestGenRef.current !== gen) return;
              setBlockedNotice({
                reason_code: event.reason_code,
                message: event.message,
                proposed_action_id: event.proposed_action_id,
              });
            },
            onHandover: (event: SseHandoverEvent) => {
              if (requestGenRef.current !== gen) return;
              setHandoverNotice({
                handover_id: event.handover_id,
                reason_code: event.reason_code,
                message: event.message,
                evidence_ids: event.evidence_ids ?? [],
              });
              setStatus("handed_over");
              attachEvidenceToLastAssistant(event.evidence_ids ?? []);
            },
            onDone: (event) => {
              if (requestGenRef.current !== gen) return;
              setStatus(event.status);
              setLastTraceId(event.trace_id);
            },
          },
          { signal },
        );
      } catch (err) {
        if (isAbortError(err) || requestGenRef.current !== gen) return;
        if (err instanceof ApiClientError) {
          setError(err);
        } else {
          setError({
            message: err instanceof Error ? err.message : "Failed to send message.",
            code: "send_failed",
            traceId: "client-error",
          });
        }
      } finally {
        if (requestGenRef.current === gen) {
          sendingRef.current = false;
          setSending(false);
        }
      }
    },
    [session, conversationId, sending, initializing, nextRequestContext],
  );

  const handleFormSubmit = (event: FormEvent) => {
    event.preventDefault();
    void sendMessage(input);
  };

  const handleKeyDown = (event: KeyboardEvent<HTMLTextAreaElement>) => {
    if (event.key === "Enter" && !event.shiftKey) {
      event.preventDefault();
      void sendMessage(input);
    }
  };

  const handleConfirmationAnswer = useCallback(
    async (answer: ConfirmationAnswer) => {
      if (!session || !pendingConfirmation || confirmingRef.current || confirming) return;
      confirmingRef.current = true;
      setConfirming(true);
      setSubmittingAnswer(answer);
      setError(null);
      const currentTool = pendingConfirmation.tool;
      const { gen, signal } = nextRequestContext();

      try {
        const res: ConfirmationResponse = await submitConfirmation(
          session.access_token,
          pendingConfirmation.confirmation_id,
          answer,
          undefined,
          signal,
        );
        if (requestGenRef.current !== gen) return;
        setPendingConfirmation(null);

        if (res.status === "executed" || res.executed) {
          setExecutedNotice({
            tool: currentTool,
            reference: extractReferenceId(res.result),
            result: res.result,
            message: res.message,
          });
          setMessages((prev) => [
            ...prev,
            {
              id: `conf_done_${Date.now()}`,
              role: "assistant",
              content:
                res.message ||
                `Confirmed and completed ${humanizeCode(currentTool)}.${
                  extractReferenceId(res.result) ? ` Reference: ${extractReferenceId(res.result)}.` : ""
                }`,
              evidence_ids: [],
              confirmation_id: res.confirmation_id,
              created_at: new Date().toISOString(),
            },
          ]);
        } else if (res.status === "refused") {
          setMessages((prev) => [
            ...prev,
            {
              id: `conf_refused_${Date.now()}`,
              role: "assistant",
              content:
                res.message ||
                "Action cancelled at your request. No changes were made to your account.",
              evidence_ids: [],
              confirmation_id: res.confirmation_id,
              created_at: new Date().toISOString(),
            },
          ]);
        } else if (res.status === "blocked") {
          setBlockedNotice({
            reason_code: res.reason_code || "policy_blocked",
            message: res.message || "This action was blocked by policy checks.",
            proposed_action_id: res.proposed_action_id,
          });
        } else if (res.status === "handed_over") {
          setHandoverNotice({
            handover_id: res.handover_id || "pending-review",
            reason_code: res.reason_code || "needs_human",
            message:
              res.message || "A human specialist will review and finish this request.",
            evidence_ids: [],
          });
          setStatus("handed_over");
        }
      } catch (err) {
        if (isAbortError(err) || requestGenRef.current !== gen) return;
        if (err instanceof ApiClientError) {
          setError(err);
        } else {
          setError({
            message: err instanceof Error ? err.message : "Failed to submit confirmation.",
            code: "confirmation_failed",
            traceId: "client-error",
          });
        }
      } finally {
        if (requestGenRef.current === gen) {
          confirmingRef.current = false;
          setConfirming(false);
          setSubmittingAnswer(null);
        }
      }
    },
    [session, pendingConfirmation, confirming, nextRequestContext],
  );

  if (!ready) {
    return (
      <div className="flex items-center justify-center py-20 text-sm text-slate-500">
        Loading ResolveDesk…
      </div>
    );
  }

  if (!session || session.role !== "customer") {
    return (
      <AuthGatePanel
        title="Customer Support Chat"
        description="Sign in as a customer to start a protected banking support session. Staff and manager accounts can open Staff Console or Audit above."
        requiredRoles={["customer"]}
      />
    );
  }

  const charCount = input.length;
  const overLimit = charCount > MAX_MESSAGE_LENGTH;
  const sendDisabled = sending || initializing || !input.trim() || overLimit;

  return (
    <div className="space-y-4">
      <div
        role="note"
        className="rounded-2xl border border-slate-200 bg-white px-4 py-3 text-sm leading-relaxed text-slate-700 shadow-xs"
      >
        <div className="flex items-start gap-2.5">
          <span
            className="mt-0.5 inline-flex h-5 w-5 shrink-0 items-center justify-center rounded-full bg-slate-900 text-[11px] font-bold text-white"
            aria-hidden="true"
          >
            i
          </span>
          <p>
            You are chatting with an AI banking assistant. Every account change requires your
            confirmation and passes automated policy checks. You can ask for a human specialist at
            any time.
          </p>
        </div>
      </div>

      <section className="overflow-hidden rounded-2xl border border-slate-200 bg-white shadow-xs">
        <div className="flex flex-wrap items-center justify-between gap-3 border-b border-slate-200 bg-slate-50/70 px-4 py-3 sm:px-5">
          <div className="flex flex-wrap items-center gap-2.5">
            <h1 className="text-base font-semibold text-slate-950">Support Session</h1>
            <StatusBadge status={status} />
            {caseId ? (
              <span
                className="rounded-md border border-slate-200 bg-white px-2 py-0.5 font-mono text-xs text-slate-600"
                data-testid="active-case-id"
              >
                {caseId}
              </span>
            ) : null}
          </div>

          <div className="flex items-center gap-2">
            {lastTraceId ? (
              <span
                className="hidden rounded-md bg-slate-100 px-2 py-0.5 font-mono text-[11px] text-slate-500 sm:inline"
                title={`Last trace ID: ${lastTraceId}`}
              >
                Trace: {lastTraceId.slice(0, 8)}
              </span>
            ) : null}
            <button
              type="button"
              disabled={initializing || sending}
              onClick={() => void startNewConversation(session.access_token, session.customer_id)}
              className="rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-xs font-semibold text-slate-800 transition-colors hover:bg-slate-100 focus:outline-none focus-visible:ring-2 focus-visible:ring-slate-500 disabled:opacity-50"
            >
              New conversation
            </button>
          </div>
        </div>

        <div className="space-y-4 px-4 py-5 sm:px-6">
          {error ? <ErrorBanner error={error} onDismiss={() => setError(null)} /> : null}

          {handoverNotice || status === "handed_over" ? (
            <div
              role="status"
              className="rounded-2xl border border-amber-300 bg-amber-50 p-4 text-amber-950 shadow-xs"
            >
              <div className="space-y-1.5">
                <div className="flex flex-wrap items-center gap-2">
                  <span className="inline-flex items-center rounded-full bg-amber-600 px-2.5 py-0.5 text-[11px] font-semibold uppercase tracking-wide text-white">
                    Human is taking over
                  </span>
                  {handoverNotice?.reason_code ? (
                    <span className="font-mono text-xs text-amber-900">
                      {handoverNotice.reason_code}
                    </span>
                  ) : null}
                </div>
                <p className="text-sm font-medium">
                  {handoverNotice?.message ||
                    "A human banking specialist has been assigned to review your case."}
                </p>
                <div className="flex flex-wrap items-center gap-3 text-xs text-amber-900">
                  {handoverNotice?.handover_id ? (
                    <span>
                      Handover ID:{" "}
                      <code className="rounded bg-amber-100 px-1.5 py-0.5 font-mono">
                        {handoverNotice.handover_id}
                      </code>
                    </span>
                  ) : null}
                  {handoverNotice?.evidence_ids && handoverNotice.evidence_ids.length > 0 ? (
                    <EvidenceChips ids={handoverNotice.evidence_ids} />
                  ) : null}
                </div>
              </div>
            </div>
          ) : null}

          {messages.length === 0 && !initializing ? (
            <div className="rounded-2xl border border-dashed border-slate-300 bg-slate-50 px-5 py-8 text-center">
              <p className="text-sm font-medium text-slate-800">
                How can we help with your account today?
              </p>
              <p className="mt-1 text-xs text-slate-500">
                Choose a quick prompt below or type your own message.
              </p>
              <div className="mt-4 flex flex-wrap justify-center gap-2">
                {STARTER_PROMPTS.map((prompt) => (
                  <button
                    key={prompt}
                    type="button"
                    disabled={sending || initializing}
                    onClick={() => void sendMessage(prompt)}
                    className="rounded-full border border-slate-300 bg-white px-3.5 py-1.5 text-xs font-medium text-slate-800 transition-colors hover:border-slate-900 hover:bg-slate-900 hover:text-white focus:outline-none focus-visible:ring-2 focus-visible:ring-slate-500 disabled:opacity-50"
                  >
                    {prompt}
                  </button>
                ))}
              </div>
            </div>
          ) : null}

          {initializing ? (
            <div className="flex items-center justify-center gap-2 py-8 text-sm text-slate-500">
              <span className="h-4 w-4 animate-spin rounded-full border-2 border-slate-300 border-t-slate-800" />
              Preparing your support session…
            </div>
          ) : null}

          <div className="space-y-4" aria-live="polite">
            {messages.map((msg) => {
              const isCustomer = msg.role === "customer";
              const isSystem = msg.role === "system";

              if (isSystem) {
                return (
                  <div
                    key={msg.id}
                    className="rounded-xl border border-slate-200 bg-slate-50 px-4 py-2 text-center text-xs text-slate-600"
                  >
                    {msg.content}
                  </div>
                );
              }

              return (
                <div
                  key={msg.id}
                  className={`flex flex-col ${isCustomer ? "items-end" : "items-start"}`}
                >
                  <div
                    className={`max-w-[85%] rounded-2xl px-4 py-3 text-sm leading-relaxed shadow-xs sm:max-w-[75%] ${
                      isCustomer
                        ? "rounded-br-sm bg-slate-900 text-white"
                        : "rounded-bl-sm border border-slate-200 bg-slate-50 text-slate-900"
                    }`}
                  >
                    <p className="whitespace-pre-wrap break-words">{msg.content}</p>
                    {!isCustomer && msg.evidence_ids && msg.evidence_ids.length > 0 ? (
                      <div className="mt-2.5 border-t border-slate-200 pt-2">
                        <EvidenceChips ids={msg.evidence_ids} />
                      </div>
                    ) : null}
                  </div>
                  <div className="mt-1 flex items-center gap-2 px-1 text-[11px] text-slate-400">
                    <span>{isCustomer ? "You" : "ResolveDesk Assistant"}</span>
                    <span>·</span>
                    <span>{formatTimeOnly(msg.created_at)}</span>
                  </div>
                </div>
              );
            })}

            {sending ? (
              <div className="flex items-center gap-2 text-xs text-slate-500">
                <span className="h-3.5 w-3.5 animate-spin rounded-full border-2 border-slate-300 border-t-slate-700" />
                Assistant is responding…
              </div>
            ) : null}
          </div>

          {pendingConfirmation ? (
            <ConfirmationCard
              confirmation={pendingConfirmation}
              submitting={confirming}
              submittingAnswer={submittingAnswer}
              onAnswer={(answer) => void handleConfirmationAnswer(answer)}
            />
          ) : null}

          {executedNotice ? (
            <div
              role="status"
              className="rounded-2xl border border-emerald-200 bg-emerald-50 p-4 text-emerald-950 shadow-xs"
            >
              <div className="flex flex-wrap items-center justify-between gap-2">
                <span className="inline-flex items-center rounded-full bg-emerald-700 px-2.5 py-0.5 text-[11px] font-semibold uppercase tracking-wide text-white">
                  Action completed
                </span>
                {executedNotice.reference ? (
                  <span className="font-mono text-xs font-semibold text-emerald-900">
                    Ref: {executedNotice.reference}
                  </span>
                ) : null}
              </div>
              {executedNotice.message ? (
                <p className="mt-2 text-sm font-medium">{executedNotice.message}</p>
              ) : null}
              {executedNotice.result ? (
                <pre className="mt-2 overflow-x-auto rounded-xl border border-emerald-200 bg-white/80 p-3 font-mono text-xs text-emerald-950">
                  {JSON.stringify(executedNotice.result, null, 2)}
                </pre>
              ) : null}
            </div>
          ) : null}

          {blockedNotice ? (
            <div
              role="alert"
              className="rounded-2xl border border-rose-200 bg-rose-50 p-4 text-rose-950 shadow-xs"
            >
              <div className="flex flex-wrap items-center gap-2">
                <span className="inline-flex items-center rounded-full bg-rose-700 px-2.5 py-0.5 text-[11px] font-semibold uppercase tracking-wide text-white">
                  Action blocked
                </span>
                <code className="rounded bg-rose-100 px-1.5 py-0.5 font-mono text-xs text-rose-900">
                  {blockedNotice.reason_code}
                </code>
              </div>
              <p className="mt-2 text-sm font-medium">
                {blockedNotice.message} No account change was made.
              </p>
              {blockedNotice.proposed_action_id ? (
                <p className="mt-1 font-mono text-xs text-rose-800">
                  Audit record: {blockedNotice.proposed_action_id}
                </p>
              ) : null}
            </div>
          ) : null}

          <div ref={endRef} />
        </div>

        <div className="border-t border-slate-200 bg-slate-50/70 px-4 py-4 sm:px-6">
          {messages.length > 0 ? (
            <div className="mb-3 flex flex-wrap gap-1.5">
              {STARTER_PROMPTS.map((prompt) => (
                <button
                  key={prompt}
                  type="button"
                  disabled={sending || initializing}
                  onClick={() => void sendMessage(prompt)}
                  className="rounded-full border border-slate-200 bg-white px-2.5 py-1 text-[11px] font-medium text-slate-700 transition-colors hover:border-slate-900 hover:text-slate-950 focus:outline-none focus-visible:ring-2 focus-visible:ring-slate-500 disabled:opacity-50"
                >
                  {prompt}
                </button>
              ))}
            </div>
          ) : null}

          <form onSubmit={handleFormSubmit} className="space-y-2">
            <label htmlFor="chat-message-input" className="block text-xs font-semibold text-slate-700">
              Message
            </label>
            <div className="flex flex-col gap-2 sm:flex-row sm:items-end">
              <textarea
                id="chat-message-input"
                aria-label="Message to ResolveDesk assistant"
                rows={2}
                value={input}
                onChange={(e) => setInput(e.target.value)}
                onKeyDown={handleKeyDown}
                placeholder="Ask about a charge, request a fee refund, or ask for a human specialist…"
                className="w-full resize-y rounded-xl border border-slate-300 bg-white px-3.5 py-2.5 text-sm text-slate-900 placeholder:text-slate-400 focus:border-slate-900 focus:outline-none focus:ring-2 focus:ring-slate-900/10"
              />
              <button
                type="submit"
                disabled={sendDisabled}
                className="shrink-0 rounded-xl bg-slate-900 px-5 py-2.5 text-sm font-semibold text-white shadow-xs transition-colors hover:bg-slate-800 focus:outline-none focus-visible:ring-2 focus-visible:ring-slate-500 disabled:cursor-not-allowed disabled:opacity-50"
              >
                {sending ? "Sending…" : "Send"}
              </button>
            </div>
            <div className="flex items-center justify-between text-[11px] text-slate-500">
              <span>Press Enter to send, Shift+Enter for a new line.</span>
              <span className={overLimit ? "font-semibold text-rose-700" : ""}>
                {charCount} / {MAX_MESSAGE_LENGTH}
              </span>
            </div>
          </form>
        </div>
      </section>
    </div>
  );
}

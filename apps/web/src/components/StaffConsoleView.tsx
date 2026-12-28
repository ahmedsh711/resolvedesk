"use client";

import Link from "next/link";
import { useCallback, useEffect, useRef, useState } from "react";

import { AuthGatePanel } from "./AuthGatePanel";
import { useAuth } from "./AuthProvider";
import { EvidenceChips, StatusBadge } from "./Badges";
import { ErrorBanner } from "./ErrorBanner";
import { ApiClientError, decideHandover, listHandovers } from "@/lib/api";
import { formatTimestamp, humanizeCode } from "@/lib/format";
import type { HandoverDecision, HandoverItem } from "@/lib/types";

export function StaffConsoleView() {
  const { session, ready } = useAuth();
  const [pendingOnly, setPendingOnly] = useState(true);
  const [items, setItems] = useState<HandoverItem[]>([]);
  const [nextCursor, setNextCursor] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const [loadingMore, setLoadingMore] = useState(false);
  const [submittingId, setSubmittingId] = useState<string | null>(null);
  const [notesById, setNotesById] = useState<Record<string, string>>({});
  const [successMessage, setSuccessMessage] = useState<string | null>(null);
  const [error, setError] = useState<
    ApiClientError | { message: string; code?: string; traceId?: string } | null
  >(null);

  const requestGenRef = useRef(0);
  const canAccess = session && (session.role === "staff" || session.role === "manager");

  useEffect(() => {
    return () => {
      requestGenRef.current += 1;
    };
  }, []);

  const loadPage = useCallback(
    async (cursor: string | null, append: boolean) => {
      if (!session || (session.role !== "staff" && session.role !== "manager")) return;
      const gen = requestGenRef.current + 1;
      requestGenRef.current = gen;
      if (append) {
        setLoadingMore(true);
      } else {
        setItems([]);
        setNextCursor(null);
        setLoading(true);
      }
      setError(null);
      try {
        const res = await listHandovers(session.access_token, {
          pendingOnly,
          limit: 20,
          cursor,
        });
        if (requestGenRef.current !== gen) return;
        setItems((prev) => (append ? [...prev, ...res.items] : res.items));
        setNextCursor(res.next_cursor ?? null);
      } catch (err) {
        if (requestGenRef.current !== gen) return;
        if (err instanceof ApiClientError) {
          setError(err);
        } else {
          setError({
            message: err instanceof Error ? err.message : "Failed to load handover queue.",
            code: "handover_list_failed",
            traceId: "client-error",
          });
        }
      } finally {
        if (requestGenRef.current === gen) {
          setLoading(false);
          setLoadingMore(false);
        }
      }
    },
    [session, pendingOnly],
  );

  useEffect(() => {
    if (!ready) return;
    if (!canAccess) {
      requestGenRef.current += 1;
      setItems([]);
      setNextCursor(null);
      setNotesById({});
      setSuccessMessage(null);
      setError(null);
      setLoading(false);
      setLoadingMore(false);
      return;
    }
    void loadPage(null, false);
  }, [ready, canAccess, loadPage]);

  const handleDecision = async (handoverId: string, decision: HandoverDecision) => {
    if (!session) return;
    const gen = requestGenRef.current;
    setSubmittingId(handoverId);
    setError(null);
    setSuccessMessage(null);
    try {
      const updated = await decideHandover(
        session.access_token,
        handoverId,
        decision,
        notesById[handoverId] ?? null,
      );
      if (requestGenRef.current !== gen) return;
      setItems((prev) => {
        if (pendingOnly) {
          return prev.filter((item) => item.id !== handoverId);
        }
        return prev.map((item) => (item.id === handoverId ? updated : item));
      });
      setNotesById((prev) => {
        const next = { ...prev };
        delete next[handoverId];
        return next;
      });
      setSuccessMessage(
        `Handover ${handoverId} marked as ${humanizeCode(decision).toLowerCase()}.`,
      );
    } catch (err) {
      if (requestGenRef.current !== gen) return;
      if (err instanceof ApiClientError) {
        setError(err);
      } else {
        setError({
          message: err instanceof Error ? err.message : "Failed to record decision.",
          code: "handover_decision_failed",
          traceId: "client-error",
        });
      }
    } finally {
      if (requestGenRef.current === gen) {
        setSubmittingId(null);
      }
    }
  };

  if (!ready) {
    return (
      <div className="flex items-center justify-center py-20 text-sm text-slate-500">
        Loading Staff Console…
      </div>
    );
  }

  if (!canAccess) {
    return (
      <AuthGatePanel
        title="Staff Handover Console"
        description="Review escalated banking cases and record human decisions. Sign in with a staff or manager account to continue."
        requiredRoles={["staff", "manager"]}
      />
    );
  }

  return (
    <div className="space-y-6">
      <div className="flex flex-col gap-4 sm:flex-row sm:items-end sm:justify-between">
        <div>
          <h1 className="text-2xl font-semibold tracking-tight text-slate-950">Staff Console</h1>
          <p className="mt-1 text-sm text-slate-600">
            Review escalated cases paused by automated policy checks or customer requests.
          </p>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <div
            className="inline-flex rounded-lg border border-slate-200 bg-white p-1"
            role="group"
            aria-label="Filter handovers"
          >
            <button
              type="button"
              onClick={() => setPendingOnly(true)}
              aria-pressed={pendingOnly}
              className={`rounded-md px-3 py-1.5 text-xs font-semibold transition-colors focus:outline-none focus-visible:ring-2 focus-visible:ring-slate-500 ${
                pendingOnly
                  ? "bg-slate-900 text-white"
                  : "text-slate-600 hover:text-slate-950"
              }`}
            >
              Pending
            </button>
            <button
              type="button"
              onClick={() => setPendingOnly(false)}
              aria-pressed={!pendingOnly}
              className={`rounded-md px-3 py-1.5 text-xs font-semibold transition-colors focus:outline-none focus-visible:ring-2 focus-visible:ring-slate-500 ${
                !pendingOnly
                  ? "bg-slate-900 text-white"
                  : "text-slate-600 hover:text-slate-950"
              }`}
            >
              All handovers
            </button>
          </div>

          <button
            type="button"
            disabled={loading}
            onClick={() => void loadPage(null, false)}
            className="rounded-lg border border-slate-300 bg-white px-3.5 py-2 text-xs font-semibold text-slate-800 hover:bg-slate-100 focus:outline-none focus-visible:ring-2 focus-visible:ring-slate-500 disabled:opacity-50"
          >
            {loading ? "Refreshing…" : "Refresh"}
          </button>
        </div>
      </div>

      {error ? <ErrorBanner error={error} onDismiss={() => setError(null)} /> : null}

      {successMessage ? (
        <div
          role="status"
          className="rounded-xl border border-emerald-200 bg-emerald-50 px-4 py-3 text-sm font-medium text-emerald-900"
        >
          {successMessage}
        </div>
      ) : null}

      {loading ? (
        <div className="space-y-4" aria-label="Loading handover queue">
          {[1, 2].map((key) => (
            <div
              key={key}
              className="animate-pulse rounded-2xl border border-slate-200 bg-white p-6"
            >
              <div className="flex justify-between">
                <div className="h-4 w-40 rounded bg-slate-200" />
                <div className="h-5 w-20 rounded-full bg-slate-200" />
              </div>
              <div className="mt-4 h-4 w-full rounded bg-slate-100" />
              <div className="mt-2 h-4 w-2/3 rounded bg-slate-100" />
            </div>
          ))}
        </div>
      ) : items.length === 0 ? (
        <div className="rounded-2xl border border-dashed border-slate-300 bg-white px-6 py-16 text-center">
          <p className="text-base font-semibold text-slate-900">
            {pendingOnly ? "No cases waiting for review" : "No handover records found"}
          </p>
          <p className="mt-1 text-sm text-slate-500">
            {pendingOnly
              ? "All escalated banking cases have been resolved."
              : "Switch back to Pending or refresh to check for new escalations."}
          </p>
        </div>
      ) : (
        <div className="space-y-4">
          {items.map((item) => {
            const isDecided = item.decision !== null;
            const isSubmitting = submittingId === item.id;
            const noteValue = notesById[item.id] ?? "";

            return (
              <article
                key={item.id}
                className="rounded-2xl border border-slate-200 bg-white p-5 shadow-xs sm:p-6"
              >
                <div className="flex flex-wrap items-start justify-between gap-3 border-b border-slate-100 pb-4">
                  <div className="space-y-1">
                    <div className="flex flex-wrap items-center gap-2">
                      <code className="rounded bg-slate-100 px-2 py-0.5 font-mono text-xs font-semibold text-slate-800">
                        {item.id}
                      </code>
                      <StatusBadge status={item.decision ?? "pending"} />
                      <span className="rounded-md border border-amber-200 bg-amber-50 px-2 py-0.5 font-mono text-xs text-amber-900">
                        {item.reason_code}
                      </span>
                    </div>
                    <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-xs text-slate-500">
                      <span>
                        Case:{" "}
                        <strong className="font-mono font-medium text-slate-800">
                          {item.case_id}
                        </strong>
                      </span>
                      <span>
                        Customer:{" "}
                        <strong className="font-mono font-medium text-slate-800">
                          {item.customer_id}
                        </strong>
                      </span>
                      <span>Created: {formatTimestamp(item.created_at)}</span>
                    </div>
                  </div>

                  <Link
                    href={`/audit/?case_id=${encodeURIComponent(item.case_id)}`}
                    prefetch={false}
                    className="rounded-lg border border-slate-200 bg-slate-50 px-3 py-1.5 text-xs font-semibold text-slate-700 hover:border-slate-400 hover:text-slate-950 focus:outline-none focus-visible:ring-2 focus-visible:ring-slate-500"
                  >
                    View case audit
                  </Link>
                </div>

                <div className="mt-4 space-y-3">
                  <p className="whitespace-pre-wrap text-sm leading-relaxed text-slate-800">
                    {item.summary}
                  </p>

                  {item.evidence_ids && item.evidence_ids.length > 0 ? (
                    <div className="flex flex-wrap items-center gap-2 text-xs text-slate-600">
                      <span className="font-medium">Evidence:</span>
                      <EvidenceChips ids={item.evidence_ids} />
                    </div>
                  ) : null}

                  {isDecided ? (
                    <div className="rounded-xl border border-slate-200 bg-slate-50 px-4 py-3 text-xs text-slate-700">
                      <div className="flex flex-wrap items-center gap-x-4 gap-y-1">
                        <span>
                          Decision: <strong>{humanizeCode(item.decision ?? "")}</strong>
                        </span>
                        {item.assigned_to ? (
                          <span>
                            Reviewer: <strong className="font-mono">{item.assigned_to}</strong>
                          </span>
                        ) : null}
                        {item.decided_at ? <span>At: {formatTimestamp(item.decided_at)}</span> : null}
                      </div>
                      {item.decision_note ? (
                        <p className="mt-1.5 text-sm text-slate-800">{item.decision_note}</p>
                      ) : null}
                    </div>
                  ) : (
                    <div className="space-y-3 border-t border-slate-100 pt-4">
                      <div>
                        <label
                          htmlFor={`note-${item.id}`}
                          className="block text-xs font-semibold text-slate-700"
                        >
                          Decision note (optional)
                        </label>
                        <textarea
                          id={`note-${item.id}`}
                          rows={2}
                          value={noteValue}
                          onChange={(e) =>
                            setNotesById((prev) => ({ ...prev, [item.id]: e.target.value }))
                          }
                          placeholder="Document the reason for your decision or manual follow-up…"
                          className="mt-1.5 w-full rounded-xl border border-slate-300 bg-white px-3.5 py-2 text-sm text-slate-900 placeholder:text-slate-400 focus:border-slate-900 focus:outline-none focus:ring-2 focus:ring-slate-900/10"
                        />
                      </div>

                      <div className="flex flex-wrap items-center gap-2.5">
                        <button
                          type="button"
                          disabled={isSubmitting}
                          onClick={() => void handleDecision(item.id, "approved")}
                          className="rounded-xl bg-emerald-700 px-4 py-2 text-xs font-semibold text-white hover:bg-emerald-800 focus:outline-none focus-visible:ring-2 focus-visible:ring-emerald-600 disabled:opacity-50"
                        >
                          Approve
                        </button>
                        <button
                          type="button"
                          disabled={isSubmitting}
                          onClick={() => void handleDecision(item.id, "rejected")}
                          className="rounded-xl bg-rose-700 px-4 py-2 text-xs font-semibold text-white hover:bg-rose-800 focus:outline-none focus-visible:ring-2 focus-visible:ring-rose-600 disabled:opacity-50"
                        >
                          Reject
                        </button>
                        <button
                          type="button"
                          disabled={isSubmitting}
                          onClick={() => void handleDecision(item.id, "completed_manually")}
                          className="rounded-xl border border-slate-300 bg-white px-4 py-2 text-xs font-semibold text-slate-800 hover:bg-slate-100 focus:outline-none focus-visible:ring-2 focus-visible:ring-slate-500 disabled:opacity-50"
                        >
                          Finish by hand
                        </button>
                      </div>
                    </div>
                  )}
                </div>
              </article>
            );
          })}
        </div>
      )}

      {nextCursor ? (
        <div className="flex justify-center">
          <button
            type="button"
            disabled={loading || loadingMore}
            onClick={() => void loadPage(nextCursor, true)}
            className="rounded-xl border border-slate-300 bg-white px-5 py-2.5 text-sm font-semibold text-slate-800 hover:bg-slate-100 focus:outline-none focus-visible:ring-2 focus-visible:ring-slate-500 disabled:opacity-50"
          >
            {loadingMore ? "Loading more…" : "Load more"}
          </button>
        </div>
      ) : null}
    </div>
  );
}

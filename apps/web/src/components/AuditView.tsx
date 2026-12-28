"use client";

import { useSearchParams } from "next/navigation";
import { Fragment, useCallback, useEffect, useRef, useState, type FormEvent } from "react";

import { AuthGatePanel } from "./AuthGatePanel";
import { useAuth } from "./AuthProvider";
import { EvidenceChips, GateBadge, RiskBadge, StatusBadge } from "./Badges";
import { ErrorBanner } from "./ErrorBanner";
import { ApiClientError, listAuditRecords } from "@/lib/api";
import { formatTimestamp, humanizeCode, truncateHash } from "@/lib/format";
import type { AuditRecord } from "@/lib/types";

export function AuditView() {
  const { session, ready } = useAuth();
  const searchParams = useSearchParams();
  const initialCaseId = searchParams.get("case_id") ?? "";

  const [queryInput, setQueryInput] = useState(initialCaseId);
  const [appliedCaseId, setAppliedCaseId] = useState(initialCaseId);
  const [records, setRecords] = useState<AuditRecord[]>([]);
  const [nextCursor, setNextCursor] = useState<string | null>(null);
  const [expandedIds, setExpandedIds] = useState<Record<string, boolean>>({});
  const [loading, setLoading] = useState(false);
  const [loadingMore, setLoadingMore] = useState(false);
  const [error, setError] = useState<
    ApiClientError | { message: string; code?: string; traceId?: string } | null
  >(null);

  const requestGenRef = useRef(0);
  const canAccess = session !== null && session.role === "manager";

  useEffect(() => {
    return () => {
      requestGenRef.current += 1;
    };
  }, []);

  useEffect(() => {
    setQueryInput(initialCaseId);
    setAppliedCaseId(initialCaseId);
  }, [initialCaseId]);

  const loadAudit = useCallback(
    async (caseId: string, cursor: string | null, append: boolean) => {
      const normalizedCaseId = caseId.trim();
      if (!session || session.role !== "manager") return;
      if (!normalizedCaseId) {
        requestGenRef.current += 1;
        setRecords([]);
        setNextCursor(null);
        setExpandedIds({});
        setError(null);
        setLoading(false);
        setLoadingMore(false);
        return;
      }
      const gen = requestGenRef.current + 1;
      requestGenRef.current = gen;
      if (append) {
        setLoadingMore(true);
      } else {
        setRecords([]);
        setNextCursor(null);
        setLoading(true);
      }
      setError(null);
      try {
        const res = await listAuditRecords(session.access_token, {
          caseId: normalizedCaseId,
          limit: 50,
          cursor,
        });
        if (requestGenRef.current !== gen) return;
        setRecords((prev) => (append ? [...prev, ...res.items] : res.items));
        setNextCursor(res.next_cursor ?? null);
      } catch (err) {
        if (requestGenRef.current !== gen) return;
        if (err instanceof ApiClientError) {
          setError(err);
        } else {
          setError({
            message: err instanceof Error ? err.message : "Failed to load audit records.",
            code: "audit_load_failed",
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
    [session],
  );

  useEffect(() => {
    if (!ready) return;
    if (!canAccess) {
      requestGenRef.current += 1;
      setRecords([]);
      setNextCursor(null);
      setExpandedIds({});
      setError(null);
      setLoading(false);
      setLoadingMore(false);
      return;
    }
    void loadAudit(appliedCaseId, null, false);
  }, [ready, canAccess, appliedCaseId, loadAudit]);

  const handleSearch = (event: FormEvent) => {
    event.preventDefault();
    setAppliedCaseId(queryInput.trim());
  };

  const handleClear = () => {
    setQueryInput("");
    setAppliedCaseId("");
  };

  const toggleExpanded = (id: string) => {
    setExpandedIds((prev) => ({ ...prev, [id]: !prev[id] }));
  };

  if (!ready) {
    return (
      <div className="flex items-center justify-center py-20 text-sm text-slate-500">
        Loading Audit Log…
      </div>
    );
  }

  if (!canAccess) {
    return (
      <AuthGatePanel
        title="Manager Audit Trail"
        description="Inspect every proposed write action, automated policy check, risk rating, and execution result. Sign in with a manager account to view audit records."
        requiredRoles={["manager"]}
      />
    );
  }

  return (
    <div className="space-y-6">
      <div className="flex flex-col gap-2 sm:flex-row sm:items-end sm:justify-between">
        <div>
          <h1 className="text-2xl font-semibold tracking-tight text-slate-950">Manager Audit</h1>
          <p className="mt-1 text-sm text-slate-600">
            Immutable record of proposed account actions and deterministic policy gate outcomes.
          </p>
        </div>
        <button
          type="button"
          disabled={loading || !appliedCaseId.trim()}
          onClick={() => void loadAudit(appliedCaseId, null, false)}
          className="self-start rounded-lg border border-slate-300 bg-white px-3.5 py-2 text-xs font-semibold text-slate-800 hover:bg-slate-100 focus:outline-none focus-visible:ring-2 focus-visible:ring-slate-500 disabled:opacity-50 sm:self-auto"
        >
          {loading ? "Refreshing…" : "Refresh"}
        </button>
      </div>

      <form
        onSubmit={handleSearch}
        className="flex flex-col gap-3 rounded-2xl border border-slate-200 bg-white p-4 shadow-xs sm:flex-row sm:items-end"
      >
        <div className="flex-1 space-y-1.5">
          <label htmlFor="audit-case-id" className="block text-xs font-semibold text-slate-700">
            Filter by case ID
          </label>
          <input
            id="audit-case-id"
            type="text"
            value={queryInput}
            onChange={(e) => setQueryInput(e.target.value)}
            placeholder="Enter a case ID"
            className="w-full rounded-xl border border-slate-300 bg-white px-3.5 py-2 font-mono text-sm text-slate-900 placeholder:font-sans placeholder:text-slate-400 focus:border-slate-900 focus:outline-none focus:ring-2 focus:ring-slate-900/10"
          />
        </div>
        <div className="flex items-center gap-2">
          <button
            type="submit"
            className="rounded-xl bg-slate-900 px-4 py-2 text-sm font-semibold text-white hover:bg-slate-800 focus:outline-none focus-visible:ring-2 focus-visible:ring-slate-500"
          >
            Search
          </button>
          {appliedCaseId || queryInput ? (
            <button
              type="button"
              onClick={handleClear}
              className="rounded-xl border border-slate-300 bg-white px-4 py-2 text-sm font-semibold text-slate-700 hover:bg-slate-100 focus:outline-none focus-visible:ring-2 focus-visible:ring-slate-500"
            >
              Clear
            </button>
          ) : null}
        </div>
      </form>

      {error ? <ErrorBanner error={error} onDismiss={() => setError(null)} /> : null}

      <div className="overflow-hidden rounded-2xl border border-slate-200 bg-white shadow-xs">
        {loading ? (
          <div className="flex items-center justify-center gap-2 px-6 py-16 text-sm text-slate-500">
            <span className="h-4 w-4 animate-spin rounded-full border-2 border-slate-300 border-t-slate-800" />
            Loading audit records…
          </div>
        ) : !appliedCaseId.trim() ? (
          <div className="px-6 py-16 text-center">
            <p className="text-base font-semibold text-slate-900">Enter a case ID</p>
            <p className="mt-1 text-sm text-slate-500">
              Enter a case ID to view its action gate audit trail.
            </p>
          </div>
        ) : records.length === 0 ? (
          <div className="px-6 py-16 text-center">
            <p className="text-base font-semibold text-slate-900">No audit records found</p>
            <p className="mt-1 text-sm text-slate-500">
              {`No proposed actions matched case ID "${appliedCaseId}".`}
            </p>
          </div>
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full min-w-[820px] text-left text-sm">
              <thead className="border-b border-slate-200 bg-slate-50 text-xs font-semibold uppercase tracking-wide text-slate-500">
                <tr>
                  <th scope="col" className="px-4 py-3">
                    Time
                  </th>
                  <th scope="col" className="px-4 py-3">
                    Tool & Case
                  </th>
                  <th scope="col" className="px-4 py-3">
                    Risk
                  </th>
                  <th scope="col" className="px-4 py-3">
                    Gate Result
                  </th>
                  <th scope="col" className="px-4 py-3">
                    Reason
                  </th>
                  <th scope="col" className="px-4 py-3">
                    Execution
                  </th>
                  <th scope="col" className="px-4 py-3">
                    Evidence
                  </th>
                  <th scope="col" className="px-4 py-3 text-right">
                    Details
                  </th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-200">
                {records.map((record) => {
                  const isExpanded = Boolean(expandedIds[record.id]);
                  return (
                    <Fragment key={record.id}>
                      <tr className="align-top transition-colors hover:bg-slate-50/70">
                        <td className="whitespace-nowrap px-4 py-3 text-xs text-slate-600">
                          {formatTimestamp(record.created_at)}
                        </td>
                        <td className="px-4 py-3">
                          <div className="font-mono text-xs font-semibold text-slate-900">
                            {record.tool}
                          </div>
                          <div className="mt-0.5 font-mono text-[11px] text-slate-500">
                            {record.case_id}
                          </div>
                        </td>
                        <td className="whitespace-nowrap px-4 py-3">
                          <RiskBadge level={record.risk_level} />
                        </td>
                        <td className="whitespace-nowrap px-4 py-3">
                          <GateBadge result={record.gate_result} />
                        </td>
                        <td className="px-4 py-3">
                          <code className="rounded bg-slate-100 px-1.5 py-0.5 font-mono text-xs text-slate-700">
                            {record.reason_code}
                          </code>
                        </td>
                        <td className="whitespace-nowrap px-4 py-3">
                          <StatusBadge status={record.execution_status} />
                        </td>
                        <td className="px-4 py-3">
                          {record.evidence_ids && record.evidence_ids.length > 0 ? (
                            <EvidenceChips ids={record.evidence_ids} />
                          ) : (
                            <span className="text-xs text-slate-400">—</span>
                          )}
                        </td>
                        <td className="whitespace-nowrap px-4 py-3 text-right">
                          <button
                            type="button"
                            aria-expanded={isExpanded}
                            onClick={() => toggleExpanded(record.id)}
                            className="rounded-lg border border-slate-200 bg-white px-2.5 py-1 text-xs font-semibold text-slate-700 hover:bg-slate-100 focus:outline-none focus-visible:ring-2 focus-visible:ring-slate-500"
                          >
                            {isExpanded ? "Hide" : "Inspect"}
                          </button>
                        </td>
                      </tr>

                      {isExpanded ? (
                        <tr className="bg-slate-50/80">
                          <td colSpan={8} className="px-4 py-4">
                            <div className="grid gap-4 lg:grid-cols-2">
                              <div className="space-y-2">
                                <h3 className="text-xs font-semibold uppercase tracking-wide text-slate-600">
                                  Action Metadata & Arguments
                                </h3>
                                <div className="flex flex-wrap gap-x-4 gap-y-1 text-xs text-slate-600">
                                  <span>
                                    Record ID:{" "}
                                    <code className="font-mono text-slate-900">{record.id}</code>
                                  </span>
                                  <span>
                                    Customer:{" "}
                                    <code className="font-mono text-slate-900">
                                      {record.customer_id}
                                    </code>
                                  </span>
                                  <span title={record.action_hash}>
                                    Hash:{" "}
                                    <code className="font-mono text-slate-900">
                                      {truncateHash(record.action_hash, 12)}
                                    </code>
                                  </span>
                                  <span>
                                    Idempotency:{" "}
                                    <code className="font-mono text-slate-900">
                                      {truncateHash(record.idempotency_key, 16)}
                                    </code>
                                  </span>
                                </div>
                                <pre className="overflow-x-auto rounded-xl border border-slate-200 bg-white p-3 font-mono text-xs text-slate-800">
                                  {JSON.stringify(record.arguments, null, 2)}
                                </pre>
                              </div>

                              <div className="space-y-2">
                                <h3 className="text-xs font-semibold uppercase tracking-wide text-slate-600">
                                  Gate Checks ({record.checks?.length ?? 0})
                                </h3>
                                {record.checks && record.checks.length > 0 ? (
                                  <ul className="space-y-1.5">
                                    {record.checks.map((check, idx) => {
                                      const name =
                                        (typeof check.name === "string" && check.name) ||
                                        (typeof check.check === "string" && check.check) ||
                                        `Check ${idx + 1}`;
                                      const passed =
                                        typeof check.passed === "boolean"
                                          ? check.passed
                                          : check.verdict === "allow";
                                      return (
                                        <li
                                          key={`${record.id}_chk_${idx}`}
                                          className="rounded-lg border border-slate-200 bg-white px-3 py-2 text-xs"
                                        >
                                          <div className="flex flex-wrap items-center justify-between gap-2">
                                            <span className="font-mono font-semibold text-slate-900">
                                              {humanizeCode(name)}
                                            </span>
                                            <span
                                              className={`rounded-full px-2 py-0.5 text-[11px] font-semibold ${
                                                passed
                                                  ? "bg-emerald-50 text-emerald-800"
                                                  : "bg-rose-50 text-rose-800"
                                              }`}
                                            >
                                              {typeof check.verdict === "string"
                                                ? humanizeCode(check.verdict)
                                                : passed
                                                  ? "Pass"
                                                  : "Fail"}
                                            </span>
                                          </div>
                                          {typeof check.reason_code === "string" ? (
                                            <div className="mt-0.5 font-mono text-[11px] text-slate-500">
                                              {check.reason_code}
                                            </div>
                                          ) : null}
                                          {typeof check.message === "string" ? (
                                            <p className="mt-1 text-slate-700">{check.message}</p>
                                          ) : typeof check.detail === "string" ? (
                                            <p className="mt-1 text-slate-700">{check.detail}</p>
                                          ) : null}
                                        </li>
                                      );
                                    })}
                                  </ul>
                                ) : (
                                  <p className="text-xs text-slate-500">
                                    No individual check details recorded.
                                  </p>
                                )}
                              </div>
                            </div>
                          </td>
                        </tr>
                      ) : null}
                    </Fragment>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
      </div>

      {nextCursor ? (
        <div className="flex justify-center">
          <button
            type="button"
            disabled={loading || loadingMore}
            onClick={() => void loadAudit(appliedCaseId, nextCursor, true)}
            className="rounded-xl border border-slate-300 bg-white px-5 py-2.5 text-sm font-semibold text-slate-800 hover:bg-slate-100 focus:outline-none focus-visible:ring-2 focus-visible:ring-slate-500 disabled:opacity-50"
          >
            {loadingMore ? "Loading more…" : "Load more"}
          </button>
        </div>
      ) : null}
    </div>
  );
}

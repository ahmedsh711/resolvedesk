"use client";

import { useEffect, useState } from "react";

import { EvidenceChips } from "./Badges";
import {
  formatArgumentValue,
  formatCountdown,
  formatTimeOnly,
  formatToolName,
  truncateHash,
} from "@/lib/format";
import type { ConfirmationAnswer, PendingConfirmation } from "@/lib/types";

interface ConfirmationCardProps {
  confirmation: PendingConfirmation;
  submitting: boolean;
  submittingAnswer?: ConfirmationAnswer | null;
  onAnswer: (answer: ConfirmationAnswer) => void;
}

export function ConfirmationCard({
  confirmation,
  submitting,
  submittingAnswer = null,
  onAnswer,
}: ConfirmationCardProps) {
  const [nowMs, setNowMs] = useState(() => Date.now());

  useEffect(() => {
    const timer = window.setInterval(() => setNowMs(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, []);

  const countdown = formatCountdown(confirmation.expires_at, nowMs);
  const argumentEntries = Object.entries(confirmation.arguments ?? {});

  return (
    <section
      role="region"
      aria-label="Action confirmation required"
      className="rounded-2xl border-2 border-slate-900 bg-white p-5 shadow-md"
    >
      <div className="flex flex-wrap items-start justify-between gap-3 border-b border-slate-200 pb-3.5">
        <div className="space-y-1">
          <div className="flex flex-wrap items-center gap-2">
            <span className="inline-flex items-center rounded-full bg-slate-900 px-2.5 py-0.5 text-[11px] font-semibold uppercase tracking-wide text-white">
              Confirmation required
            </span>
            <span
              className={`inline-flex items-center rounded-full border px-2.5 py-0.5 text-xs font-medium ${
                countdown.expired
                  ? "border-rose-200 bg-rose-50 text-rose-800"
                  : "border-amber-200 bg-amber-50 text-amber-900"
              }`}
            >
              {countdown.label}
            </span>
          </div>
          <h2 className="text-lg font-semibold tracking-tight text-slate-950">
            {formatToolName(confirmation.tool)}
          </h2>
          <p className="font-mono text-xs text-slate-500">{confirmation.tool}</p>
        </div>

        <div className="text-right text-xs text-slate-500">
          <div>Expires at {formatTimeOnly(confirmation.expires_at) || confirmation.expires_at}</div>
          <div className="mt-0.5 font-mono" title={confirmation.action_hash}>
            Hash: {truncateHash(confirmation.action_hash, 12)}
          </div>
        </div>
      </div>

      <div className="mt-4 space-y-4">
        <p className="rounded-xl border border-slate-200 bg-slate-50 px-4 py-3 text-sm leading-relaxed text-slate-900">
          {confirmation.shown_text}
        </p>

        {argumentEntries.length > 0 ? (
          <div className="overflow-hidden rounded-xl border border-slate-200">
            <table className="w-full text-left text-sm">
              <thead className="bg-slate-50 text-xs font-semibold uppercase tracking-wide text-slate-500">
                <tr>
                  <th scope="col" className="px-3.5 py-2">
                    Parameter
                  </th>
                  <th scope="col" className="px-3.5 py-2">
                    Value
                  </th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-200 bg-white">
                {argumentEntries.map(([key, value]) => (
                  <tr key={key}>
                    <td className="whitespace-nowrap px-3.5 py-2 font-mono text-xs text-slate-600">
                      {key}
                    </td>
                    <td className="px-3.5 py-2 font-medium text-slate-900">
                      {formatArgumentValue(key, value)}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        ) : null}

        {confirmation.evidence_ids && confirmation.evidence_ids.length > 0 ? (
          <div className="flex flex-wrap items-center gap-2 text-xs text-slate-600">
            <span className="font-medium">Policy evidence:</span>
            <EvidenceChips ids={confirmation.evidence_ids} />
          </div>
        ) : null}

        <div className="flex flex-wrap items-center justify-end gap-3 pt-1">
          <button
            type="button"
            disabled={submitting}
            onClick={() => onAnswer("refused")}
            className="rounded-xl border border-slate-300 bg-white px-4 py-2 text-sm font-semibold text-slate-800 transition-colors hover:bg-slate-100 focus:outline-none focus-visible:ring-2 focus-visible:ring-slate-500 disabled:cursor-not-allowed disabled:opacity-50"
          >
            {submitting && submittingAnswer === "refused" ? "Submitting…" : "Refuse"}
          </button>
          <button
            type="button"
            disabled={submitting || countdown.expired}
            onClick={() => onAnswer("accepted")}
            className="rounded-xl bg-emerald-700 px-5 py-2 text-sm font-semibold text-white shadow-xs transition-colors hover:bg-emerald-800 focus:outline-none focus-visible:ring-2 focus-visible:ring-emerald-600 disabled:cursor-not-allowed disabled:opacity-50"
          >
            {submitting && submittingAnswer === "accepted" ? "Submitting…" : "Confirm action"}
          </button>
        </div>
      </div>
    </section>
  );
}

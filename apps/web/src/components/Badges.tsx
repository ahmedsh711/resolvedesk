import { humanizeCode } from "@/lib/format";

const GATE_STYLES: Record<string, string> = {
  allow: "border-emerald-200 bg-emerald-50 text-emerald-800",
  block: "border-rose-200 bg-rose-50 text-rose-800",
  needs_human: "border-amber-200 bg-amber-50 text-amber-900",
};

const RISK_STYLES: Record<string, string> = {
  low: "border-slate-200 bg-slate-100 text-slate-700",
  medium: "border-amber-200 bg-amber-50 text-amber-800",
  high: "border-rose-200 bg-rose-50 text-rose-800",
};

const STATUS_STYLES: Record<string, string> = {
  open: "border-sky-200 bg-sky-50 text-sky-800",
  handed_over: "border-amber-200 bg-amber-50 text-amber-900",
  closed: "border-slate-200 bg-slate-100 text-slate-700",
  executed: "border-emerald-200 bg-emerald-50 text-emerald-800",
  not_executed: "border-slate-200 bg-slate-100 text-slate-700",
  failed: "border-rose-200 bg-rose-50 text-rose-800",
  approved: "border-emerald-200 bg-emerald-50 text-emerald-800",
  rejected: "border-rose-200 bg-rose-50 text-rose-800",
  completed_manually: "border-indigo-200 bg-indigo-50 text-indigo-800",
  pending: "border-amber-200 bg-amber-50 text-amber-900",
};

export function GateBadge({ result }: { result: string }) {
  const style = GATE_STYLES[result] ?? "border-slate-200 bg-slate-100 text-slate-700";
  return (
    <span className={`inline-flex items-center rounded-full border px-2.5 py-0.5 text-xs font-semibold ${style}`}>
      {humanizeCode(result)}
    </span>
  );
}

export function RiskBadge({ level }: { level: string }) {
  const style = RISK_STYLES[level] ?? "border-slate-200 bg-slate-100 text-slate-700";
  return (
    <span className={`inline-flex items-center rounded-full border px-2.5 py-0.5 text-xs font-medium ${style}`}>
      {humanizeCode(level)}
    </span>
  );
}

export function StatusBadge({ status }: { status: string }) {
  const style = STATUS_STYLES[status] ?? "border-slate-200 bg-slate-100 text-slate-700";
  return (
    <span className={`inline-flex items-center rounded-full border px-2.5 py-0.5 text-xs font-semibold ${style}`}>
      {humanizeCode(status)}
    </span>
  );
}

export function EvidenceChips({ ids }: { ids: string[] }) {
  if (!ids || ids.length === 0) return null;
  return (
    <div className="flex flex-wrap items-center gap-1.5" aria-label="Policy evidence references">
      {ids.map((id) => (
        <span
          key={id}
          className="inline-flex items-center rounded-md border border-slate-200 bg-slate-50 px-2 py-0.5 font-mono text-[11px] font-medium text-slate-600"
          title={`Policy evidence: ${id}`}
        >
          {id}
        </span>
      ))}
    </div>
  );
}

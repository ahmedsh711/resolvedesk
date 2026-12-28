"use client";

import type { ApiClientError } from "@/lib/api";

interface ErrorBannerProps {
  error: ApiClientError | { message: string; code?: string; traceId?: string } | null;
  onDismiss?: () => void;
  className?: string;
}

export function ErrorBanner({ error, onDismiss, className = "" }: ErrorBannerProps) {
  if (!error) return null;

  const traceId = error.traceId || "unavailable";
  const code = error.code;

  return (
    <div
      role="alert"
      className={`rounded-xl border border-rose-200 bg-rose-50 px-4 py-3 text-sm text-rose-900 shadow-xs ${className}`}
    >
      <div className="flex items-start justify-between gap-3">
        <div className="min-w-0 space-y-1">
          <div className="flex flex-wrap items-center gap-2">
            <span className="inline-flex h-5 w-5 shrink-0 items-center justify-center rounded-full bg-rose-600 text-xs font-bold text-white">
              !
            </span>
            <p className="font-semibold text-rose-950">{error.message}</p>
          </div>
          <div className="flex flex-wrap items-center gap-x-4 gap-y-1 pl-7 text-xs text-rose-800">
            {code ? (
              <span>
                Code: <code className="rounded bg-rose-100 px-1.5 py-0.5 font-mono">{code}</code>
              </span>
            ) : null}
            <span>
              Trace ID:{" "}
              <code className="rounded bg-rose-100 px-1.5 py-0.5 font-mono" data-testid="error-trace-id">
                {traceId}
              </code>
            </span>
          </div>
        </div>
        {onDismiss ? (
          <button
            type="button"
            onClick={onDismiss}
            aria-label="Dismiss error"
            className="shrink-0 rounded-lg px-2 py-1 text-xs font-medium text-rose-800 hover:bg-rose-100 focus:outline-none focus-visible:ring-2 focus-visible:ring-rose-500"
          >
            Dismiss
          </button>
        ) : null}
      </div>
    </div>
  );
}

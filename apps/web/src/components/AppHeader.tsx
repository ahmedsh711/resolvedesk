"use client";

import Link from "next/link";
import { usePathname } from "next/navigation";

import { DEV_PRESETS, IS_LOCAL_AUTH, useAuth } from "./AuthProvider";
import { ErrorBanner } from "./ErrorBanner";

const NAV_ITEMS = [
  { href: "/", label: "Chat" },
  { href: "/staff/", label: "Staff Console" },
  { href: "/audit/", label: "Audit" },
];

function isActiveRoute(pathname: string, href: string): boolean {
  if (href === "/") {
    return pathname === "/";
  }
  return pathname === href || pathname === href.replace(/\/$/, "");
}

export function AppHeader() {
  const pathname = usePathname() || "/";
  const { session, activePresetKey, authLoading, authError, selectDevPreset, clearSession, clearAuthError } =
    useAuth();

  return (
    <header className="sticky top-0 z-30 border-b border-slate-200 bg-white/95 backdrop-blur-sm">
      <div className="mx-auto flex max-w-6xl flex-col gap-3 px-4 py-3 sm:flex-row sm:items-center sm:justify-between sm:px-6">
        <div className="flex flex-wrap items-center gap-4 sm:gap-6">
          <Link
            href="/"
            prefetch={false}
            className="flex items-center gap-2.5 text-slate-900 focus:outline-none focus-visible:ring-2 focus-visible:ring-slate-500 rounded-lg"
          >
            <span
              className="flex h-8 w-8 items-center justify-center rounded-lg bg-slate-900 text-sm font-bold text-white shadow-xs"
              aria-hidden="true"
            >
              R
            </span>
            <div className="leading-tight">
              <span className="block text-base font-semibold tracking-tight text-slate-950">
                ResolveDesk
              </span>
              <span className="block text-[11px] font-medium text-slate-500">
                Customer Banking Support
              </span>
            </div>
          </Link>

          <nav aria-label="Primary" className="flex items-center gap-1 rounded-lg bg-slate-100 p-1">
            {NAV_ITEMS.map((item) => {
              const active = isActiveRoute(pathname, item.href);
              return (
                <Link
                  key={item.href}
                  href={item.href}
                  prefetch={false}
                  aria-current={active ? "page" : undefined}
                  className={`rounded-md px-3 py-1.5 text-sm font-medium transition-colors focus:outline-none focus-visible:ring-2 focus-visible:ring-slate-500 ${
                    active
                      ? "bg-white text-slate-950 shadow-xs"
                      : "text-slate-600 hover:text-slate-950"
                  }`}
                >
                  {item.label}
                </Link>
              );
            })}
          </nav>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          {IS_LOCAL_AUTH ? (
            <div
              className="flex flex-wrap items-center gap-1 rounded-lg border border-slate-200 bg-slate-50 p-1"
              role="group"
              aria-label="Local development role switcher"
            >
              <span className="px-2 text-[11px] font-semibold uppercase tracking-wide text-slate-500">
                Dev role
              </span>
              {DEV_PRESETS.map((preset) => {
                const isSelected = activePresetKey === preset.key;
                return (
                  <button
                    key={preset.key}
                    type="button"
                    disabled={authLoading}
                    onClick={() => void selectDevPreset(preset)}
                    aria-pressed={isSelected}
                    className={`rounded-md px-2.5 py-1 text-xs font-medium transition-colors focus:outline-none focus-visible:ring-2 focus-visible:ring-slate-500 disabled:opacity-50 ${
                      isSelected
                        ? "bg-slate-900 text-white shadow-xs"
                        : "text-slate-700 hover:bg-white hover:text-slate-950"
                    }`}
                    title={preset.label}
                  >
                    {preset.label}
                  </button>
                );
              })}
            </div>
          ) : session ? (
            <div className="flex items-center gap-2">
              <span className="inline-flex items-center rounded-full border border-slate-200 bg-slate-50 px-3 py-1 text-xs font-medium text-slate-700">
                {session.label || session.role}
                {session.customer_id ? ` · ${session.customer_id}` : ""}
              </span>
              <button
                type="button"
                onClick={clearSession}
                className="rounded-lg border border-slate-200 bg-white px-2.5 py-1 text-xs font-medium text-slate-700 hover:bg-slate-50 focus:outline-none focus-visible:ring-2 focus-visible:ring-slate-500"
              >
                Sign out
              </button>
            </div>
          ) : (
            <span className="text-xs font-medium text-slate-500">Not signed in</span>
          )}
        </div>
      </div>

      {authError ? (
        <div className="mx-auto max-w-6xl px-4 pb-3 sm:px-6">
          <ErrorBanner error={authError} onDismiss={clearAuthError} />
        </div>
      ) : null}
    </header>
  );
}

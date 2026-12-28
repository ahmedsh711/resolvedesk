"use client";

import { useState, type FormEvent } from "react";

import { DEV_PRESETS, IS_LOCAL_AUTH, useAuth } from "./AuthProvider";
import type { Role } from "@/lib/types";

interface AuthGatePanelProps {
  title: string;
  description: string;
  requiredRoles?: Role[];
}

export function AuthGatePanel({ title, description, requiredRoles }: AuthGatePanelProps) {
  const {
    session,
    authLoading,
    cognitoConfigured,
    selectDevPreset,
    signInWithCognito,
    setManualToken,
  } = useAuth();
  const [tokenInput, setTokenInput] = useState("");
  const [selectedRole, setSelectedRole] = useState<Role>(requiredRoles?.[0] ?? "customer");
  const [customerIdInput, setCustomerIdInput] = useState("");

  const handleSubmit = (event: FormEvent) => {
    event.preventDefault();
    setManualToken(tokenInput, selectedRole, customerIdInput);
    setTokenInput("");
  };

  const allowedPresets = requiredRoles
    ? DEV_PRESETS.filter((preset) => requiredRoles.includes(preset.role))
    : DEV_PRESETS;

  const manualTokenForm = (
    <form onSubmit={handleSubmit} className="space-y-4">
      <div className="space-y-1.5">
        <label htmlFor="bearer-token-input" className="block text-sm font-medium text-slate-800">
          Bearer access token
        </label>
        <input
          id="bearer-token-input"
          type="password"
          autoComplete="off"
          value={tokenInput}
          onChange={(e) => setTokenInput(e.target.value)}
          placeholder="Paste RS256 access token"
          className="w-full rounded-xl border border-slate-300 bg-white px-3.5 py-2 text-sm text-slate-900 placeholder:text-slate-400 focus:border-slate-900 focus:outline-none focus:ring-2 focus:ring-slate-900/10"
          required
        />
      </div>

      <div className="grid gap-3 sm:grid-cols-2">
        <div className="space-y-1.5">
          <label htmlFor="role-select" className="block text-sm font-medium text-slate-800">
            Display role
          </label>
          <select
            id="role-select"
            value={selectedRole}
            onChange={(e) => setSelectedRole(e.target.value as Role)}
            className="w-full rounded-xl border border-slate-300 bg-white px-3 py-2 text-sm text-slate-900 focus:border-slate-900 focus:outline-none focus:ring-2 focus:ring-slate-900/10"
          >
            <option value="customer">Customer</option>
            <option value="staff">Staff</option>
            <option value="manager">Manager</option>
          </select>
        </div>
        {selectedRole === "customer" ? (
          <div className="space-y-1.5">
            <label
              htmlFor="customer-id-input"
              className="block text-sm font-medium text-slate-800"
            >
              Customer label (optional)
            </label>
            <input
              id="customer-id-input"
              type="text"
              value={customerIdInput}
              onChange={(e) => setCustomerIdInput(e.target.value)}
              placeholder="From token"
              className="w-full rounded-xl border border-slate-300 bg-white px-3.5 py-2 text-sm text-slate-900 placeholder:text-slate-400 focus:border-slate-900 focus:outline-none focus:ring-2 focus:ring-slate-900/10"
            />
          </div>
        ) : null}
      </div>

      <button
        type="submit"
        className="w-full rounded-xl bg-slate-900 px-4 py-2.5 text-sm font-semibold text-white hover:bg-slate-800 focus:outline-none focus-visible:ring-2 focus-visible:ring-slate-500"
      >
        Continue with token
      </button>
    </form>
  );

  return (
    <section className="mx-auto max-w-xl rounded-2xl border border-slate-200 bg-white p-6 shadow-xs sm:p-8">
      <div className="space-y-2">
        <p className="text-xs font-semibold uppercase tracking-wider text-slate-500">
          Authentication required
        </p>
        <h1 className="text-xl font-semibold tracking-tight text-slate-950">{title}</h1>
        <p className="text-sm leading-relaxed text-slate-600">{description}</p>
        {session && requiredRoles && !requiredRoles.includes(session.role) ? (
          <p className="rounded-lg border border-amber-200 bg-amber-50 px-3 py-2 text-xs font-medium text-amber-900">
            Currently signed in as <strong>{session.label || session.role}</strong>. This view
            requires role: {requiredRoles.join(" or ")}.
          </p>
        ) : null}
      </div>

      {IS_LOCAL_AUTH ? (
        <div className="mt-6 space-y-3">
          <p className="text-xs font-medium text-slate-600">
            Local development mode is enabled. Choose a test account:
          </p>
          <div className="grid gap-2.5 sm:grid-cols-2">
            {allowedPresets.map((preset) => (
              <button
                key={preset.key}
                type="button"
                disabled={authLoading}
                onClick={() => void selectDevPreset(preset)}
                className="flex flex-col items-start rounded-xl border border-slate-200 bg-slate-50 px-4 py-3 text-left transition-colors hover:border-slate-900 hover:bg-slate-900 hover:text-white focus:outline-none focus-visible:ring-2 focus-visible:ring-slate-500 disabled:opacity-50"
              >
                <span className="text-sm font-semibold">{preset.label}</span>
                <span className="text-xs opacity-75">Role: {preset.role}</span>
              </button>
            ))}
          </div>
        </div>
      ) : cognitoConfigured ? (
        <div className="mt-6 space-y-4">
          <button
            type="button"
            disabled={authLoading}
            onClick={() => void signInWithCognito()}
            className="w-full rounded-xl bg-slate-900 px-4 py-2.5 text-sm font-semibold text-white hover:bg-slate-800 focus:outline-none focus-visible:ring-2 focus-visible:ring-slate-500 disabled:opacity-50"
          >
            {authLoading ? "Redirecting to Cognito..." : "Sign in with Cognito"}
          </button>

          <details className="rounded-xl border border-slate-200 bg-slate-50 p-4">
            <summary className="cursor-pointer rounded text-xs font-medium text-slate-700 focus:outline-none focus-visible:ring-2 focus-visible:ring-slate-500">
              Advanced: continue with bearer token
            </summary>
            <div className="mt-4">{manualTokenForm}</div>
          </details>
        </div>
      ) : (
        <div className="mt-6 space-y-4">
          <div className="rounded-xl border border-slate-200 bg-slate-50 px-3.5 py-2.5 text-xs leading-relaxed text-slate-600">
            Cognito is not configured for this build. Paste an RS256 bearer token for API testing.
          </div>
          {manualTokenForm}
        </div>
      )}
    </section>
  );
}

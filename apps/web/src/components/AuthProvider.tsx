"use client";

import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from "react";

import { ApiClientError, mintDevToken } from "@/lib/api";
import {
  buildCognitoLogoutUrl,
  clearCognitoSessionMarker,
  completeCognitoCallback,
  isCognitoConfigured,
  isCognitoSessionActive,
  startCognitoLogin,
} from "@/lib/cognito";
import type { AuthSession, Role } from "@/lib/types";

export const IS_LOCAL_AUTH = process.env.NEXT_PUBLIC_LOCAL_AUTH === "1";

const SESSION_STORAGE_KEY = "resolvedesk_auth_session_v1";

export interface DevPreset {
  key: string;
  label: string;
  shortLabel: string;
  role: Role;
  customer_id?: string;
  actor_id?: string;
}

export const DEV_PRESETS: DevPreset[] = IS_LOCAL_AUTH
  ? [
      {
        key: "cust_001",
        label: "Maya Carter (cust_001)",
        shortLabel: "Maya Carter",
        role: "customer",
        customer_id: "cust_001",
        actor_id: "cust_001",
      },
      {
        key: "cust_002",
        label: "Omar Haddad (cust_002)",
        shortLabel: "Omar Haddad",
        role: "customer",
        customer_id: "cust_002",
        actor_id: "cust_002",
      },
      {
        key: "staff",
        label: "Support Staff",
        shortLabel: "Support Staff",
        role: "staff",
        actor_id: "staff_local",
      },
      {
        key: "manager",
        label: "Support Manager",
        shortLabel: "Support Manager",
        role: "manager",
        actor_id: "manager_local",
      },
    ]
  : [];

interface AuthContextValue {
  session: AuthSession | null;
  ready: boolean;
  authLoading: boolean;
  authError: ApiClientError | { message: string; code?: string; traceId?: string } | null;
  activePresetKey: string | null;
  cognitoConfigured: boolean;
  selectDevPreset: (preset: DevPreset) => Promise<void>;
  signInWithCognito: () => Promise<void>;
  signOut: () => void;
  setManualToken: (token: string, role: Role, customerId?: string) => void;
  clearSession: () => void;
  clearAuthError: () => void;
}

const AuthContext = createContext<AuthContextValue | null>(null);

function readStoredSession(): AuthSession | null {
  if (typeof window === "undefined") return null;
  try {
    const raw = window.sessionStorage.getItem(SESSION_STORAGE_KEY);
    if (!raw) return null;
    const parsed = JSON.parse(raw) as Partial<AuthSession>;
    if (
      typeof parsed.access_token === "string" &&
      parsed.access_token.trim() &&
      (parsed.role === "customer" || parsed.role === "staff" || parsed.role === "manager")
    ) {
      return {
        access_token: parsed.access_token,
        token_type: typeof parsed.token_type === "string" ? parsed.token_type : "bearer",
        role: parsed.role,
        customer_id: typeof parsed.customer_id === "string" ? parsed.customer_id : null,
        actor_id: typeof parsed.actor_id === "string" ? parsed.actor_id : null,
        label: typeof parsed.label === "string" ? parsed.label : undefined,
      };
    }
  } catch {
    // Ignore malformed sessionStorage values.
  }
  return null;
}

function writeStoredSession(session: AuthSession | null): void {
  if (typeof window === "undefined") return;
  try {
    if (session) {
      window.sessionStorage.setItem(SESSION_STORAGE_KEY, JSON.stringify(session));
    } else {
      window.sessionStorage.removeItem(SESSION_STORAGE_KEY);
    }
  } catch {
    // Ignore storage quota or privacy-mode errors.
  }
}

function matchPresetKey(session: AuthSession | null): string | null {
  if (!IS_LOCAL_AUTH || !session) return null;
  const matched = DEV_PRESETS.find((preset) => {
    if (preset.role !== session.role) return false;
    if (preset.role === "customer") return preset.customer_id === session.customer_id;
    return true;
  });
  return matched ? matched.key : null;
}

export function AuthProvider({ children }: { children: ReactNode }) {
  const [session, setSession] = useState<AuthSession | null>(null);
  const [ready, setReady] = useState(false);
  const [authLoading, setAuthLoading] = useState(false);
  const [authError, setAuthError] = useState<
    ApiClientError | { message: string; code?: string; traceId?: string } | null
  >(null);
  const callbackHandledRef = useRef(false);
  const cognitoConfigured = !IS_LOCAL_AUTH && isCognitoConfigured();

  const selectDevPreset = useCallback(async (preset: DevPreset) => {
    if (process.env.NEXT_PUBLIC_LOCAL_AUTH !== "1") return;
    setAuthLoading(true);
    setAuthError(null);
    try {
      const issued = await mintDevToken({
        role: preset.role,
        customer_id: preset.customer_id,
        actor_id: preset.actor_id,
      });
      const nextSession: AuthSession = {
        ...issued,
        actor_id: preset.actor_id ?? null,
        label: preset.label,
      };
      setSession(nextSession);
      writeStoredSession(nextSession);
    } catch (err) {
      if (err instanceof ApiClientError) {
        setAuthError(err);
      } else {
        setAuthError({
          message: err instanceof Error ? err.message : "Unable to acquire local session token.",
          code: "auth_error",
          traceId: "client-auth-error",
        });
      }
    } finally {
      setAuthLoading(false);
    }
  }, []);

  useEffect(() => {
    if (!IS_LOCAL_AUTH && typeof window !== "undefined") {
      if (callbackHandledRef.current) return;
      const search = window.location.search;
      const params = new URLSearchParams(search);
      const hasAuthCallback = params.has("code") || params.has("error");
      if (hasAuthCallback) {
        callbackHandledRef.current = true;
        setAuthLoading(true);
        setAuthError(null);
        const cleanUrl = `${window.location.pathname}${window.location.hash}`;
        window.history.replaceState(null, "", cleanUrl);

        void (async () => {
          try {
            const nextSession = await completeCognitoCallback(search);
            if (nextSession) {
              setSession(nextSession);
              writeStoredSession(nextSession);
            }
          } catch (err) {
            clearCognitoSessionMarker();
            setAuthError({
              message: err instanceof Error ? err.message : "Cognito sign-in failed.",
              code: "cognito_callback_error",
              traceId: "client-auth-error",
            });
          } finally {
            setAuthLoading(false);
            setReady(true);
          }
        })();
        return;
      }
    }

    const stored = readStoredSession();
    if (stored) {
      setSession(stored);
      setReady(true);
      return;
    }
    setReady(true);
  }, []);

  const signInWithCognito = useCallback(async () => {
    if (IS_LOCAL_AUTH) return;
    setAuthLoading(true);
    setAuthError(null);
    try {
      const authorizeUrl = await startCognitoLogin();
      window.location.assign(authorizeUrl);
    } catch (err) {
      setAuthLoading(false);
      setAuthError({
        message: err instanceof Error ? err.message : "Unable to start Cognito sign-in.",
        code: "cognito_login_error",
        traceId: "client-auth-error",
      });
    }
  }, []);

  const setManualToken = useCallback((token: string, role: Role, customerId?: string) => {
    const trimmed = token.trim();
    if (!trimmed) {
      setAuthError({
        message: "Please enter a valid bearer access token.",
        code: "missing_token",
        traceId: "client-validation",
      });
      return;
    }
    const nextSession: AuthSession = {
      access_token: trimmed,
      token_type: "bearer",
      role,
      customer_id: role === "customer" ? customerId?.trim() || null : null,
      label:
        role === "customer" && customerId?.trim()
          ? `Customer (${customerId.trim()})`
          : role.charAt(0).toUpperCase() + role.slice(1),
    };
    clearCognitoSessionMarker();
    setAuthError(null);
    setSession(nextSession);
    writeStoredSession(nextSession);
  }, []);

  const clearSession = useCallback(() => {
    clearCognitoSessionMarker();
    setSession(null);
    writeStoredSession(null);
    setAuthError(null);
  }, []);

  const signOut = useCallback(() => {
    const wasCognito = !IS_LOCAL_AUTH && isCognitoSessionActive();
    clearCognitoSessionMarker();
    setSession(null);
    writeStoredSession(null);
    setAuthError(null);
    if (wasCognito) {
      const logoutUrl = buildCognitoLogoutUrl();
      if (logoutUrl) {
        window.location.assign(logoutUrl);
      }
    }
  }, []);

  const clearAuthError = useCallback(() => setAuthError(null), []);

  const value = useMemo<AuthContextValue>(
    () => ({
      session,
      ready,
      authLoading,
      authError,
      activePresetKey: matchPresetKey(session),
      cognitoConfigured,
      selectDevPreset,
      signInWithCognito,
      signOut,
      setManualToken,
      clearSession,
      clearAuthError,
    }),
    [
      session,
      ready,
      authLoading,
      authError,
      cognitoConfigured,
      selectDevPreset,
      signInWithCognito,
      signOut,
      setManualToken,
      clearSession,
      clearAuthError,
    ],
  );

  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>;
}

export function useAuth(): AuthContextValue {
  const ctx = useContext(AuthContext);
  if (!ctx) {
    throw new Error("useAuth must be used inside AuthProvider");
  }
  return ctx;
}

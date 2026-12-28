import type { AuthSession, Role } from "./types";

const PKCE_STORAGE_ID = "resolvedesk_cognito_pkce_v1";
const AUTH_SOURCE_KEY = "resolvedesk_auth_source_v1";
const ROLE_PRECEDENCE: readonly Role[] = ["manager", "staff", "customer"];

function normalizeCognitoDomain(raw: string): string {
  const trimmed = raw.trim();
  if (!trimmed) return "";
  try {
    const parsed = new URL(trimmed);
    if (parsed.protocol !== "https:") return "";
    if (parsed.pathname !== "/" || parsed.search || parsed.hash) return "";
    if (parsed.username || parsed.password) return "";
    return parsed.origin;
  } catch {
    return "";
  }
}

const COGNITO_DOMAIN = normalizeCognitoDomain(process.env.NEXT_PUBLIC_COGNITO_DOMAIN ?? "");
const COGNITO_CLIENT_ID = (process.env.NEXT_PUBLIC_COGNITO_CLIENT_ID ?? "").trim();

interface StoredPkceState {
  verifier: string;
  state: string;
  redirectUri: string;
}

interface TokenEndpointResponse {
  id_token?: unknown;
  access_token?: unknown;
  token_type?: unknown;
  error?: unknown;
  error_description?: unknown;
}

function bytesToBase64Url(bytes: Uint8Array): string {
  let binary = "";
  for (let i = 0; i < bytes.length; i += 1) {
    binary += String.fromCharCode(bytes[i]);
  }
  return btoa(binary).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}

function base64UrlToUtf8(segment: string): string {
  const normalized = segment.replace(/-/g, "+").replace(/_/g, "/");
  const padding = normalized.length % 4 === 0 ? "" : "=".repeat(4 - (normalized.length % 4));
  const binary = atob(normalized + padding);
  const bytes = new Uint8Array(binary.length);
  for (let i = 0; i < binary.length; i += 1) {
    bytes[i] = binary.charCodeAt(i);
  }
  return new TextDecoder("utf-8").decode(bytes);
}

function randomBase64Url(byteLength: number): string {
  const bytes = new Uint8Array(byteLength);
  crypto.getRandomValues(bytes);
  return bytesToBase64Url(bytes);
}

async function computeS256Challenge(verifier: string): Promise<string> {
  const data = new TextEncoder().encode(verifier);
  const digest = await crypto.subtle.digest("SHA-256", data);
  return bytesToBase64Url(new Uint8Array(digest));
}

function getRedirectUri(): string {
  return `${window.location.origin}/`;
}

function readPkceState(): StoredPkceState | null {
  try {
    const raw = window.sessionStorage.getItem(PKCE_STORAGE_ID);
    if (!raw) return null;
    const parsed = JSON.parse(raw) as Partial<StoredPkceState>;
    if (
      typeof parsed.verifier === "string" &&
      parsed.verifier.length >= 43 &&
      parsed.verifier.length <= 128 &&
      typeof parsed.state === "string" &&
      parsed.state.length > 0 &&
      typeof parsed.redirectUri === "string" &&
      parsed.redirectUri.length > 0
    ) {
      return {
        verifier: parsed.verifier,
        state: parsed.state,
        redirectUri: parsed.redirectUri,
      };
    }
  } catch {
    // Treat unreadable storage as missing PKCE state.
  }
  return null;
}

function clearPkceState(): void {
  try {
    window.sessionStorage.removeItem(PKCE_STORAGE_ID);
  } catch {
    // Ignore storage removal errors.
  }
}

function parseDisplayClaims(idToken: string): Record<string, unknown> {
  const parts = idToken.split(".");
  if (parts.length !== 3 || !parts[1]) {
    throw new Error("Cognito returned a malformed ID token.");
  }
  try {
    const parsed: unknown = JSON.parse(base64UrlToUtf8(parts[1]));
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
      throw new Error("ID token payload must be a JSON object.");
    }
    return parsed as Record<string, unknown>;
  } catch {
    throw new Error("Unable to decode Cognito ID token claims.");
  }
}

function deriveDisplayRole(claims: Record<string, unknown>): Role {
  const rawGroups = claims["cognito:groups"];
  if (Array.isArray(rawGroups)) {
    const groupSet = new Set(rawGroups.filter((item): item is string => typeof item === "string"));
    for (const candidate of ROLE_PRECEDENCE) {
      if (groupSet.has(candidate)) {
        return candidate;
      }
    }
  }
  const rawRole = claims.role;
  if (typeof rawRole === "string") {
    for (const candidate of ROLE_PRECEDENCE) {
      if (rawRole === candidate) {
        return candidate;
      }
    }
  }
  return "customer";
}

export function isCognitoConfigured(): boolean {
  return Boolean(COGNITO_DOMAIN && COGNITO_CLIENT_ID);
}

export function markCognitoSession(): void {
  if (typeof window === "undefined") return;
  try {
    window.sessionStorage.setItem(AUTH_SOURCE_KEY, "cognito");
  } catch {
    // Ignore storage quota or privacy-mode errors.
  }
}

export function isCognitoSessionActive(): boolean {
  if (typeof window === "undefined") return false;
  try {
    return window.sessionStorage.getItem(AUTH_SOURCE_KEY) === "cognito";
  } catch {
    return false;
  }
}

export function clearCognitoSessionMarker(): void {
  if (typeof window === "undefined") return;
  try {
    window.sessionStorage.removeItem(AUTH_SOURCE_KEY);
  } catch {
    // Ignore storage removal errors.
  }
}

export async function startCognitoLogin(): Promise<string> {
  if (!isCognitoConfigured()) {
    throw new Error("Cognito sign-in is not configured for this build.");
  }
  if (typeof window === "undefined" || !window.crypto?.subtle) {
    throw new Error("Browser Web Crypto API is required for Cognito PKCE sign-in.");
  }

  // 48 random bytes produce a 64-character base64url code_verifier (RFC 7636: 43-128 chars).
  const verifier = randomBase64Url(48);
  const state = randomBase64Url(32);
  const challenge = await computeS256Challenge(verifier);
  const redirectUri = getRedirectUri();

  const stored: StoredPkceState = { verifier, state, redirectUri };
  window.sessionStorage.setItem(PKCE_STORAGE_ID, JSON.stringify(stored));

  const params = new URLSearchParams({
    response_type: "code",
    client_id: COGNITO_CLIENT_ID,
    redirect_uri: redirectUri,
    scope: "openid email profile",
    state,
    code_challenge_method: "S256",
    code_challenge: challenge,
  });

  return `${COGNITO_DOMAIN}/oauth2/authorize?${params.toString()}`;
}

export async function completeCognitoCallback(search: string): Promise<AuthSession | null> {
  const params = new URLSearchParams(search);
  const error = params.get("error");
  const code = params.get("code");
  const returnedState = params.get("state");

  if (!error && !code) {
    return null;
  }

  const stored = readPkceState();
  clearPkceState();

  if (error) {
    const description = params.get("error_description");
    throw new Error(description?.trim() || `Sign-in failed (${error}).`);
  }

  if (!isCognitoConfigured()) {
    throw new Error("Cognito sign-in is not configured for this build.");
  }
  if (!code || !returnedState) {
    throw new Error("Missing authorization code or state in sign-in callback.");
  }
  if (!stored || stored.state !== returnedState) {
    throw new Error("Sign-in state verification failed. Please try signing in again.");
  }
  if (stored.redirectUri !== getRedirectUri()) {
    throw new Error("Sign-in redirect URI mismatch. Please try signing in again.");
  }

  const body = new URLSearchParams({
    grant_type: "authorization_code",
    client_id: COGNITO_CLIENT_ID,
    code,
    redirect_uri: stored.redirectUri,
    code_verifier: stored.verifier,
  });

  const response = await fetch(`${COGNITO_DOMAIN}/oauth2/token`, {
    method: "POST",
    headers: {
      "Content-Type": "application/x-www-form-urlencoded",
      Accept: "application/json",
    },
    body: body.toString(),
  });

  let payload: TokenEndpointResponse | null = null;
  try {
    payload = (await response.json()) as TokenEndpointResponse;
  } catch {
    payload = null;
  }

  if (!response.ok) {
    const message =
      (payload && typeof payload.error_description === "string" && payload.error_description) ||
      (payload && typeof payload.error === "string" && payload.error) ||
      `Token exchange failed (${response.status}).`;
    throw new Error(message);
  }

  // Use the Cognito id_token because the API verifier checks `aud` against the app client ID
  // and reads `custom:customer_id` (alongside `cognito:groups` and `sub`). Cognito omits
  // custom user attributes like `custom:customer_id` from access tokens by default.
  const idToken = payload && typeof payload.id_token === "string" ? payload.id_token.trim() : "";
  if (!idToken) {
    throw new Error("Cognito token response did not include an id_token.");
  }

  // Display-only claim decoding; the API always verifies the JWT signature and claims server-side.
  const claims = parseDisplayClaims(idToken);
  const role = deriveDisplayRole(claims);
  const sub = typeof claims.sub === "string" && claims.sub.trim() ? claims.sub.trim() : null;
  const customCustomerId =
    typeof claims["custom:customer_id"] === "string" && claims["custom:customer_id"].trim()
      ? claims["custom:customer_id"].trim()
      : null;
  const email = typeof claims.email === "string" && claims.email.trim() ? claims.email.trim() : null;

  const customerId = role === "customer" ? customCustomerId ?? sub : null;
  const label = email ?? (role.charAt(0).toUpperCase() + role.slice(1));

  markCognitoSession();

  return {
    access_token: idToken,
    token_type: "bearer",
    role,
    customer_id: customerId,
    actor_id: sub,
    label,
  };
}

export function buildCognitoLogoutUrl(): string | null {
  if (!isCognitoConfigured() || typeof window === "undefined") {
    return null;
  }
  const logoutUri = `${window.location.origin}/`;
  const params = new URLSearchParams({
    client_id: COGNITO_CLIENT_ID,
    logout_uri: logoutUri,
  });
  return `${COGNITO_DOMAIN}/logout?${params.toString()}`;
}

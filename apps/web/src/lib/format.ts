export function formatTimestamp(iso: string | null | undefined): string {
  if (!iso) return "—";
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return iso;
  return date.toLocaleString(undefined, {
    month: "short",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
  });
}

export function formatTimeOnly(iso: string | null | undefined): string {
  if (!iso) return "";
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return iso;
  return date.toLocaleTimeString(undefined, {
    hour: "2-digit",
    minute: "2-digit",
  });
}

export function formatCountdown(expiresAtIso: string, nowMs: number): {
  label: string;
  expired: boolean;
} {
  const expiresMs = new Date(expiresAtIso).getTime();
  if (Number.isNaN(expiresMs)) {
    return { label: "Unknown expiry", expired: false };
  }
  const diffSec = Math.floor((expiresMs - nowMs) / 1000);
  if (diffSec <= 0) {
    return { label: "Expired", expired: true };
  }
  const minutes = Math.floor(diffSec / 60);
  const seconds = diffSec % 60;
  return {
    label: `Expires in ${minutes}:${String(seconds).padStart(2, "0")}`,
    expired: false,
  };
}

export function truncateHash(hash: string, length = 12): string {
  if (!hash) return "—";
  if (hash.length <= length + 4) return hash;
  return `${hash.slice(0, length)}…${hash.slice(-4)}`;
}

export function formatToolName(tool: string): string {
  if (!tool) return "Unknown action";
  return tool
    .split("_")
    .filter(Boolean)
    .map((part) => part.charAt(0).toUpperCase() + part.slice(1))
    .join(" ");
}

export function formatArgumentValue(key: string, value: unknown): string {
  if (value === null || value === undefined) return "—";
  if (key.endsWith("_minor") && typeof value === "number" && Number.isInteger(value)) {
    return `$${(value / 100).toFixed(2)} (${value} cents)`;
  }
  if (typeof value === "object") {
    try {
      return JSON.stringify(value);
    } catch {
      return String(value);
    }
  }
  return String(value);
}

export function humanizeCode(code: string): string {
  if (!code) return "Unknown";
  return code
    .split("_")
    .filter(Boolean)
    .map((part) => part.charAt(0).toUpperCase() + part.slice(1))
    .join(" ");
}

export function extractReferenceId(result: Record<string, unknown> | null): string | null {
  if (!result) return null;
  for (const key of ["reference", "reference_id", "dispute_id", "transfer_id", "refund_id", "id"]) {
    const val = result[key];
    if (typeof val === "string" && val.trim()) {
      return val;
    }
  }
  return null;
}

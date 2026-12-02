import type { PendingSubmission } from "./types";

const STORAGE_KEY = "ai-desktop-agent-task-submissions";
type Receipt = { fingerprint: string; requestId: string };
let memory: Receipt[] = [];
let storageBroken = false;
let generation = 0;
const volatileReceipts = new Map<string, string>();

function pending(): Receipt[] {
  if (!storageBroken) {
    try {
      const value: unknown = JSON.parse(sessionStorage.getItem(STORAGE_KEY) ?? "[]");
      if (!Array.isArray(value) || value.some(item => !item || typeof item !== "object" ||
        typeof item.fingerprint !== "string" || typeof item.requestId !== "string" ||
        !/^[a-f0-9]{64}$/.test(item.fingerprint) || !/^[a-f0-9]{32}$/.test(item.requestId))) {
        throw new Error("Invalid pending submissions");
      }
      memory = value.map(({ fingerprint, requestId }) => ({ fingerprint, requestId }));
    } catch { storageBroken = true; }
  }
  return memory;
}

function save(receipts: Receipt[]) {
  memory = receipts;
  try { sessionStorage.setItem(STORAGE_KEY, JSON.stringify(receipts)); storageBroken = false; }
  catch { storageBroken = true; }
}

export function taskSubmissionRetry(attempt: PendingSubmission, forceNew = false): Promise<string> {
  const payload = JSON.stringify([attempt.instruction, attempt.vmId, attempt.allowVmRestart, ...(attempt.workspace ? [attempt.workspace] : [])]);
  return submissionRetry(payload, attempt.requestId, forceNew);
}

// A null candidate only looks up a receipt (for a reservation whose start time has passed).
export async function submissionRetry<T extends string | null>(payload: string, requestId: T, forceNew = false): Promise<string | T> {
  // Persist only the digest and opaque ID. Without Web Crypto, retain the pair in this page.
  let fingerprint: string;
  const started = generation;
  try {
    const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(payload));
    fingerprint = Array.from(new Uint8Array(digest), byte => byte.toString(16).padStart(2, "0")).join("");
  } catch {
    if (started !== generation) throw new DOMException("ログアウトしました", "AbortError");
    const existing = volatileReceipts.get(payload);
    if (existing && !forceNew) return existing;
    if (requestId) volatileReceipts.set(payload, requestId);
    return requestId;
  }
  if (started !== generation) throw new DOMException("ログアウトしました", "AbortError");
  const receipts = pending();
  const existing = receipts.find(item => item.fingerprint === fingerprint);
  if (existing && !forceNew) return existing.requestId;
  const fallback = forceNew ? undefined : volatileReceipts.get(payload);
  const id: string | T = fallback ?? requestId;
  if (id) save([...receipts.filter(item => item.fingerprint !== fingerprint), { fingerprint, requestId: id }]);
  volatileReceipts.delete(payload);
  return id;
}

export function forgetTaskSubmission(requestId: string) {
  for (const [payload, id] of volatileReceipts) {
    if (id === requestId) volatileReceipts.delete(payload);
  }
  save(pending().filter(item => item.requestId !== requestId));
}

export function clearTaskSubmissions() {
  generation++;
  volatileReceipts.clear();
  save([]);
}

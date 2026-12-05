import { api, ApiProblem, unwrap } from "../api/client";

/**
 * Sending replies safely (ADR 0004), shared by the inbox and Kia so they can't drift apart.
 *
 * The rule behind everything here: retrying with the SAME Idempotency-Key is always safe (the
 * server returns the first result, or 409 while it's unresolved). A duplicate can only happen
 * when a NEW key is made. So we never make a new key on our own after an uncertain failure: only
 * the owner can, after checking the chat ("I checked: it didn't arrive").
 */

/** One reply being written to one conversation. */
export type Draft = { text: string; key: string; locked: boolean };

export type SendOutcome = {
  /** what we know about delivery */
  delivery: "not-sent" | "maybe-sent" | "sent" | "unknown";
  /** true = don't send again with this key until the owner checks the chat */
  lock: boolean;
  /** shown to the owner, plain words */
  message: string;
  /** a field error to show next to the text box (422) */
  field?: string;
};

/**
 * What a failed send means. Only answers that PROVE nothing went out say "nothing was sent"
 * (review ERR-1): a 5xx or a lost connection might have happened after delivery.
 */
export function sendOutcome(err: unknown): SendOutcome {
  if (!(err instanceof ApiProblem)) {
    return {
      delivery: "unknown",
      lock: false,
      message: "Couldn't reach Kiakia, so we don't know if it went. Press Send again: it uses the same key, so it can't be sent twice.",
    };
  }
  const field = err.status === 422 ? err.fieldError("text") : undefined;
  if (field) return { delivery: "not-sent", lock: false, message: `text: ${field}`, field };
  switch (err.kind) {
    case "sent-not-recorded":
      return { delivery: "sent", lock: true, message: `${err.message}` };
    case "delivery-unknown":
      return {
        delivery: "maybe-sent",
        lock: true,
        message: "We couldn't confirm it was delivered. It may have arrived: check the chat on your phone before sending again.",
      };
    case "idempotency-key-reused":
      return { delivery: "maybe-sent", lock: true, message: `${err.message} Check the chat before sending again.` };
    case "channel-error":
    case "validation-error":
    case "bad-request":
    case "not-found":
      return { delivery: "not-sent", lock: false, message: `${err.message} Nothing was sent; your reply is kept.` };
    case "service-unavailable":
      return {
        delivery: "not-sent",
        lock: false,
        message: `${err.message} Nothing was sent. Press Send again in a moment: it can't be sent twice.`,
      };
    default:
      return {
        delivery: "unknown",
        lock: false,
        message: `${err.message} We don't know if it went. Press Send again: it uses the same key, so it can't be sent twice.`,
      };
  }
}

/**
 * Drafts per conversation, kept in sessionStorage so a key and its lock survive closing a case,
 * skipping it and coming back, or reloading the window (review ERR-2). Only OUR reply text is
 * stored, and sessionStorage is cleared when the window closes.
 */
export class DraftStore {
  /** In memory first: protects this window even when storage is blocked or full. */
  private readonly memory = new Map<number, Draft>();

  constructor(private readonly prefix: string, private readonly storage: Storage | undefined = safeSession()) {}

  get(conversationId: number): Draft | undefined {
    const held = this.memory.get(conversationId);
    if (held) return held;
    try {
      const raw = this.storage?.getItem(this.prefix + conversationId);
      if (!raw) return undefined;
      const d = JSON.parse(raw) as Partial<Draft>;
      if (typeof d.key !== "string" || typeof d.text !== "string" || !d.key) return undefined;
      const draft = { text: d.text, key: d.key, locked: d.locked === true };
      this.memory.set(conversationId, draft);
      return draft;
    } catch {
      return undefined;
    }
  }

  /** The saved draft, or a fresh one with a new key (saved straight away). */
  open(conversationId: number, text = ""): Draft {
    const saved = this.get(conversationId);
    if (saved) return saved;
    const fresh = { text, key: newKey(), locked: false };
    this.set(conversationId, fresh);
    return fresh;
  }

  set(conversationId: number, draft: Draft): void {
    this.memory.set(conversationId, draft);
    try {
      this.storage?.setItem(this.prefix + conversationId, JSON.stringify(draft));
    } catch {
      /* storage full or blocked: the in-memory state still protects this session */
    }
  }

  delete(conversationId: number): void {
    this.memory.delete(conversationId);
    try {
      this.storage?.removeItem(this.prefix + conversationId);
    } catch {
      /* ignore */
    }
  }
}

export const newKey = (): string => crypto.randomUUID();

function safeSession(): Storage | undefined {
  try {
    return typeof window === "undefined" ? undefined : window.sessionStorage;
  } catch {
    return undefined;
  }
}

/** A gap the owner must fill before sending, like [price] (the triage drafts use these). */
export const GAP = /\[[^\]\n]{1,40}\]/;

/** Telegram's limit, and the contract's (ReplyCreate.text maxLength). The one copy in the web app. */
export const MAX_REPLY_LENGTH = 4096;

/** The contract's rules for a reply, checked before the network; null = fine to send. */
export function replyProblem(text: string): { message: string; gap?: string } | null {
  const trimmed = text.trim();
  if (!trimmed) return { message: "must not be empty or only spaces" };
  if (trimmed.length > MAX_REPLY_LENGTH) return { message: `must be at most ${MAX_REPLY_LENGTH} characters` };
  const gap = GAP.exec(trimmed);
  if (gap) return { message: `fill in ${gap[0]} first`, gap: gap[0] };
  return null;
}

export type SendResult =
  | { ok: true; replayed: boolean }
  | { ok: false; outcome: SendOutcome };

/** Posts one reply; resolves with whether the server replayed an earlier send. Throws on errors. */
export type PostReply = (conversationId: number, key: string, text: string) => Promise<{ replayed: boolean }>;

const postReply: PostReply = async (conversationId, key, text) => {
  const result = await api.POST("/v1/conversations/{conversationId}/replies", {
    params: { path: { conversationId }, header: { "Idempotency-Key": key } },
    body: { text },
  });
  unwrap(result);
  return { replayed: result.response.headers.get("Idempotent-Replayed") === "true" };
};

/**
 * Send the conversation's draft, the ONE way both the inbox and Kia do it (review ARC-6).
 * Uses the draft's key (so retries are safe), deletes the draft when it went, and locks it when
 * it may have gone. The caller only shows the result. A locked draft is never sent.
 */
export async function sendDraft(
  drafts: DraftStore,
  conversationId: number,
  text: string,
  post: PostReply = postReply,
): Promise<SendResult> {
  const draft = drafts.open(conversationId, text);
  if (draft.locked) {
    return { ok: false, outcome: { delivery: "maybe-sent", lock: true, message: "This reply may already have been delivered." } };
  }
  try {
    const { replayed } = await post(conversationId, draft.key, text.trim());
    drafts.delete(conversationId);
    return { ok: true, replayed };
  } catch (err) {
    const outcome = sendOutcome(err);
    if (outcome.lock) drafts.set(conversationId, { ...draft, text, locked: true });
    return { ok: false, outcome };
  }
}

/** The owner checked the chat and the reply didn't arrive: only now does it get a new key. */
export function unlockWithNewKey(drafts: DraftStore, conversationId: number, text: string): Draft {
  const fresh = { text, key: newKey(), locked: false };
  drafts.set(conversationId, fresh);
  return fresh;
}

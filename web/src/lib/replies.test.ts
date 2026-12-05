import { describe, expect, it } from "vitest";
import { ApiProblem } from "../api/client";
import { DraftStore, MAX_REPLY_LENGTH, replyProblem, sendDraft, sendOutcome, unlockWithNewKey, type PostReply } from "./replies";

const problem = (status: number, kind: string, detail = "Oops.") =>
  new ApiProblem(status, { type: `https://kiakia.dev/problems/${kind}`, title: kind, status, detail });

describe("sendOutcome", () => {
  it("says 'nothing was sent' only when the server proves it", () => {
    for (const [status, kind] of [[502, "channel-error"], [404, "not-found"], [400, "bad-request"]] as const) {
      const out = sendOutcome(problem(status, kind));
      expect(out).toMatchObject({ delivery: "not-sent", lock: false });
      expect(out.message).toContain("Nothing was sent");
    }
  });

  it("locks the draft when the reply may have gone out", () => {
    expect(sendOutcome(problem(502, "delivery-unknown"))).toMatchObject({ delivery: "maybe-sent", lock: true });
    expect(sendOutcome(problem(409, "idempotency-key-reused"))).toMatchObject({ delivery: "maybe-sent", lock: true });
    expect(sendOutcome(problem(502, "sent-not-recorded"))).toMatchObject({ delivery: "sent", lock: true });
  });

  it("never claims nothing was sent for an unknown 5xx or a lost connection", () => {
    for (const err of [problem(500, "internal-error"), problem(502, "something-new"), new TypeError("Failed to fetch")]) {
      const out = sendOutcome(err);
      expect(out).toMatchObject({ delivery: "unknown", lock: false });
      expect(out.message).not.toContain("Nothing was sent");
      expect(out.message).toContain("can't be sent twice");
    }
  });

  it("returns the field error for a 422", () => {
    const err = new ApiProblem(422, { type: "x/validation-error", errors: [{ field: "text", message: "too long" }] });
    expect(sendOutcome(err)).toMatchObject({ delivery: "not-sent", field: "too long" });
  });
});

function memoryStorage(): Storage {
  const m = new Map<string, string>();
  return {
    get length() { return m.size; },
    clear: () => m.clear(),
    getItem: (k) => m.get(k) ?? null,
    key: (i) => [...m.keys()][i] ?? null,
    removeItem: (k) => void m.delete(k),
    setItem: (k, v) => void m.set(k, v),
  };
}

describe("DraftStore", () => {
  it("keeps the same key and lock for a conversation, even in a new window load", () => {
    const storage = memoryStorage();
    const first = new DraftStore("t.", storage).open(7, "hello");
    new DraftStore("t.", storage).set(7, { ...first, locked: true });
    const reloaded = new DraftStore("t.", storage).open(7, "something else");
    expect(reloaded).toEqual({ text: "hello", key: first.key, locked: true });
  });

  it("gives each conversation its own key, and a new one after delete", () => {
    const store = new DraftStore("t.", memoryStorage());
    const a = store.open(1);
    expect(store.open(2).key).not.toBe(a.key);
    store.delete(1);
    expect(store.open(1).key).not.toBe(a.key);
  });

  it("still works in memory when storage is blocked", () => {
    const broken = { ...memoryStorage(), setItem: () => { throw new Error("quota"); }, getItem: () => { throw new Error("blocked"); } };
    const store = new DraftStore("t.", broken as Storage);
    const d = store.open(3, "hi");
    expect(store.open(3)).toBe(d);
  });

  it("ignores damaged saved data", () => {
    const storage = memoryStorage();
    storage.setItem("t.4", "{not json");
    storage.setItem("t.5", JSON.stringify({ text: "x", key: "" }));
    const store = new DraftStore("t.", storage);
    expect(store.get(4)).toBeUndefined();
    expect(store.get(5)).toBeUndefined();
  });
});

describe("replyProblem (the contract's rules, before the network)", () => {
  it("refuses empty, too long, and unfilled gaps", () => {
    expect(replyProblem("   ")?.message).toContain("empty");
    expect(replyProblem("x".repeat(MAX_REPLY_LENGTH + 1))?.message).toContain(String(MAX_REPLY_LENGTH));
    expect(replyProblem("It costs [price] naira")).toMatchObject({ gap: "[price]" });
    expect(replyProblem("It costs 5,000 naira")).toBeNull();
  });
});

describe("sendDraft (the one send used by the inbox and Kia)", () => {
  const ok = (replayed = false): PostReply => async () => ({ replayed });
  const fail = (err: unknown): PostReply => async () => { throw err; };

  it("retries with the same key, and the NEXT reply gets a new key", async () => {
    const drafts = new DraftStore("t.", memoryStorage());
    const keys: string[] = [];
    const record: PostReply = async (_id, key) => { keys.push(key); throw new TypeError("Failed to fetch"); };
    await sendDraft(drafts, 7, "Hello", record);
    await sendDraft(drafts, 7, "Hello", record);
    expect(keys[0]).toBe(keys[1]); // a retry can't send twice
    const sent: string[] = [];
    await sendDraft(drafts, 7, "Hello", async (_id, key) => { sent.push(key); return { replayed: false }; });
    await sendDraft(drafts, 7, "Second reply", async (_id, key) => { sent.push(key); return { replayed: false }; });
    expect(sent[0]).toBe(keys[0]);
    expect(sent[1]).not.toBe(sent[0]); // regression: the used key must never be saved back
  });

  it("locks the draft when the reply may have gone, and then refuses to send", async () => {
    const drafts = new DraftStore("t.", memoryStorage());
    const maybe = new ApiProblem(502, { type: "https://kiakia.app/problems/delivery-unknown", status: 502, detail: "?" });
    const first = await sendDraft(drafts, 7, "Hello", fail(maybe));
    expect(first).toMatchObject({ ok: false, outcome: { lock: true } });
    let called = false;
    const second = await sendDraft(drafts, 7, "Hello", async () => { called = true; return { replayed: false }; });
    expect(second.ok).toBe(false);
    expect(called).toBe(false);
    unlockWithNewKey(drafts, 7, "Hello"); // only after the owner checked the chat
    expect(await sendDraft(drafts, 7, "Hello", ok())).toEqual({ ok: true, replayed: false });
  });

  it("reports a replayed send", async () => {
    const drafts = new DraftStore("t.", memoryStorage());
    expect(await sendDraft(drafts, 1, "Hi", ok(true))).toEqual({ ok: true, replayed: true });
  });
});

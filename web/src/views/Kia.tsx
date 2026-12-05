import { useEffect, useRef, useState, type FormEvent, type KeyboardEvent } from "react";
import { api, ApiProblem, isOutage, unwrap, type Conversation, type Message, type Triage } from "../api/client";
import { celebrate } from "../components/common";
import { DraftWarnings } from "../components/DraftWarnings";
import { ProposalCard } from "../components/ProposalCard";
import { usePolling } from "../hooks/usePolling";
import { duration, percent, plural, since } from "../lib/format";
import { PLATFORMS, PlatformIcon, PRIORITY_LABEL, previewText } from "../lib/platforms";
import { DraftStore, GAP, newKey, sendOutcome } from "../lib/replies";

/**
 * Kia: the desktop assistant (opened by the Kia app on the Desktop, at /#kia).
 *
 * She walks the owner through every waiting customer, most important first: what they said, why
 * it matters, and a suggested reply from the triage agent (ADR 0011), or one proposed by an AI
 * assistant (ADR 0013). Suggestions are shown NEXT TO the reply box, with warnings, and only go
 * in it when the owner presses "Use this" (review SEC-2: an injected draft shouldn't be one
 * keystroke from sending). Kia never sends by herself; the server refuses a reply with a [gap].
 * Same API as the inbox, same idempotent replies and error rules (ADR 0004, lib/replies.ts).
 * Free and offline: she understands a few plain commands, not free conversation.
 */

type Line = { id: number; who: "kia" | "me"; text: string };
type Case = {
  conv: Conversation;
  messages: Message[]; // oldest first
  triage: Triage | null; // null = triage is off or failed: the owner writes the reply
  key: string; // Idempotency-Key for this reply, reused on retries, kept per customer in `drafts`
  locked: boolean; // maybe delivered: don't send again with this key
};

const MAX = 4096;
const PREVIEWS_KEY = "kiakia.kia.alertPreviews";

function readFlag(key: string): boolean {
  try {
    return localStorage.getItem(key) === "1";
  } catch {
    return false;
  }
}

function writeFlag(key: string, on: boolean): void {
  try {
    localStorage.setItem(key, on ? "1" : "0");
  } catch {
    /* blocked storage: the choice lasts until the window closes */
  }
}
const LOCKED = "That reply may already have reached the customer, so I won't send it again. Check the chat on your phone first.";

function greeting(): string {
  const h = new Date().getHours();
  return h < 12 ? "Good morning" : h < 17 ? "Good afternoon" : "Good evening";
}

async function loadTriage(conversationId: number): Promise<Triage | null> {
  const path = { params: { path: { conversationId } } };
  try {
    const saved = unwrap(await api.GET("/v1/conversations/{conversationId}/triage", path));
    if (saved.upToDate) return saved;
  } catch (err) {
    if (!(err instanceof ApiProblem && err.status === 404)) throw err;
  }
  try {
    return unwrap(await api.POST("/v1/conversations/{conversationId}/triage", path));
  } catch (err) {
    if (err instanceof ApiProblem) return null; // triage off (503), agent failed (502), not waiting or already running (409)
    throw err;
  }
}

export function Kia() {
  const [lines, setLines] = useState<Line[]>([]);
  const [current, setCurrent] = useState<Case | null>(null);
  const [draft, setDraft] = useState("");
  const [busy, setBusy] = useState<"" | "loading" | "sending" | "thinking">("");
  const [command, setCommand] = useState("");
  const [alerts, setAlerts] = useState(() => ("Notification" in window ? Notification.permission : "denied"));
  // Desktop alerts show up on the lock screen and in screen shares, so by default they only say
  // how many are waiting. Names and messages are an explicit choice (review SEC-11).
  const [previews, setPreviews] = useState(() => readFlag(PREVIEWS_KEY));
  const skipped = useRef(new Set<number>());
  // Key, lock and text per customer: skipping someone and coming back (or reloading) must never
  // give a "maybe delivered" reply a new key (review ERR-2).
  const drafts = useRef(new DraftStore("kiakia.kia.draft."));
  const currentId = useRef<number | null>(null);
  const seen = useRef<Set<number> | null>(null);
  const greeted = useRef(false);
  const justSent = useRef(false);
  const nextLine = useRef(1);
  const bottom = useRef<HTMLDivElement>(null);
  const box = useRef<HTMLTextAreaElement>(null);

  const waiting = usePolling(
    async () =>
      unwrap(await api.GET("/v1/conversations", { params: { query: { status: "waiting", sort: "priority", limit: 50 } } }))
        .data,
    "kia-waiting",
  );
  const queue = waiting.data ?? [];
  const down = waiting.error !== undefined && isOutage(waiting.error);

  const say = (text: string, who: Line["who"] = "kia") =>
    setLines((l) => [...l.slice(-60), { id: nextLine.current++, who, text }]);

  // The window's icon and title: "(2) Kia" while customers wait.
  useEffect(() => {
    document.querySelector<HTMLLinkElement>("link[rel=icon]")?.setAttribute("href", "/kia.svg");
  }, []);
  useEffect(() => {
    document.title = queue.length ? `(${queue.length}) Kia` : "Kia · Kiakia assistant";
  }, [queue.length]);
  useEffect(() => {
    void bottom.current?.scrollIntoView({ behavior: "smooth", block: "end" }); // returns a Promise in new Chrome
  }, [lines, current]);

  // Greet once, then announce customers who start waiting while Kia is open.
  useEffect(() => {
    if (!waiting.data) return;
    if (!greeted.current) {
      greeted.current = true;
      seen.current = new Set(queue.map((c) => c.id));
      say(
        queue.length === 0
          ? `${greeting()}! Nobody is waiting 🎉 I'll tell you as soon as a customer writes.`
          : `${greeting()}! ${queue.length} ${plural(queue.length, "customer is", "customers are")} waiting. Let's start with the most important.`,
      );
      return;
    }
    let fresh = 0;
    for (const c of queue) {
      if (seen.current?.has(c.id)) continue;
      seen.current?.add(c.id);
      fresh++;
      const text = `New message from ${c.contact.displayName}: "${previewText(c.lastMessagePreview)}"`;
      say(`🔔 ${text}`);
      if (previews && alerts === "granted" && document.hidden) {
        new Notification("Kia", { body: text, icon: "/kia.svg", tag: `kia-${c.id}` });
      }
    }
    if (fresh && !previews && alerts === "granted" && document.hidden) {
      const body = `${queue.length} ${plural(queue.length, "customer is", "customers are")} waiting for a reply.`;
      new Notification("Kia", { body, icon: "/kia.svg", tag: "kia-waiting" }); // replaces the last one
    }
    for (const id of seen.current ?? []) if (!queue.some((c) => c.id === id)) seen.current?.delete(id);
  }, [waiting.data]);

  // Pick the next customer whenever Kia isn't on one (or theirs was answered somewhere else).
  useEffect(() => {
    if (!waiting.data || busy) return;
    if (current && queue.some((c) => c.id === current.conv.id)) return;
    if (current) {
      say(`${current.conv.contact.displayName} was answered somewhere else. Moving on.`);
      currentId.current = null;
      setCurrent(null);
      return;
    }
    const next = queue.find((c) => !skipped.current.has(c.id));
    if (next) void open(next);
    else if (justSent.current && queue.length === 0) {
      say("That's everyone! 🎉 I'll keep watching for new messages.");
      celebrate();
    }
    justSent.current = false;
  }, [waiting.data, current, busy]);

  async function open(conv: Conversation) {
    setBusy("loading");
    try {
      const [msgs, triage] = await Promise.all([
        api.GET("/v1/conversations/{conversationId}/messages", {
          params: { path: { conversationId: conv.id }, query: { limit: 12 } },
        }).then(unwrap),
        loadTriage(conv.id),
      ]);
      const saved = drafts.current.open(conv.id); // the owner's own text only: suggestions stay beside it
      currentId.current = conv.id;
      setCurrent({ conv, messages: [...msgs.data].reverse(), triage, key: saved.key, locked: saved.locked });
      setDraft(saved.text);
      if (saved.locked) say(`⚠ ${conv.contact.displayName}: ${LOCKED}`);
      window.setTimeout(() => box.current?.focus(), 50);
    } catch {
      say("I couldn't open that chat. I'll try again in a few seconds.");
      skipped.current.add(conv.id);
      window.setTimeout(() => skipped.current.delete(conv.id), 15_000);
    } finally {
      setBusy("");
    }
  }

  async function send(e?: FormEvent) {
    e?.preventDefault();
    if (!current || busy) return;
    const text = draft.trim();
    const gap = GAP.exec(text);
    if (!text) return say("The reply is empty. Write something first.");
    if (text.length > MAX) return say(`That's too long: at most ${MAX} characters.`);
    if (gap) {
      box.current?.focus();
      return say(`Please fill in ${gap[0]} first. I never guess prices, stock or dates.`);
    }
    if (current.locked) return say(LOCKED);
    const { conv, key } = current;
    setBusy("sending");
    try {
      const result = await api.POST("/v1/conversations/{conversationId}/replies", {
        params: { path: { conversationId: conv.id }, header: { "Idempotency-Key": key } },
        body: { text },
      });
      unwrap(result);
      const replayed = result.response.headers.get("Idempotent-Replayed") === "true";
      say(text, "me");
      say(replayed ? "That was already sent before, so I didn't send it twice." : `✓ Sent to ${conv.contact.displayName} on ${PLATFORMS[conv.channel].label}.`);
      drafts.current.delete(conv.id);
      justSent.current = true;
      await waiting.refresh(); // so the next pick doesn't see this customer as still waiting
      setCurrent((c) => (c?.conv.id === conv.id ? null : c));
      if (currentId.current === conv.id) {
        currentId.current = null;
        setDraft("");
      }
    } catch (err) {
      // Only an answer that proves nothing went out says "nothing was sent" (review ERR-1).
      const out = sendOutcome(err);
      if (out.lock) {
        const saved = drafts.current.get(conv.id);
        if (saved) drafts.current.set(conv.id, { ...saved, locked: true });
        setCurrent((c) => (c?.conv.id === conv.id ? { ...c, locked: true } : c));
      }
      say(out.lock ? `⚠ ${out.message}` : out.message);
    } finally {
      setBusy("");
    }
  }

  /** Change the reply text, and remember it for this customer. */
  function updateDraft(text: string) {
    setDraft(text);
    const id = currentId.current;
    const saved = id === null ? undefined : drafts.current.get(id);
    if (id !== null && saved) drafts.current.set(id, { ...saved, text });
  }

  /** Copy a suggestion into the reply box: the owner then reads it, fills any [gap] and sends. */
  function adopt(text: string) {
    updateDraft(text);
    window.setTimeout(() => box.current?.focus(), 0);
  }

  /** The owner checked the chat: the reply didn't arrive. Only now may it get a new key. */
  function sendAsNew() {
    if (!current) return;
    const id = current.conv.id;
    const fresh = { text: draft, key: newKey(), locked: false };
    drafts.current.set(id, fresh);
    setCurrent((c) => (c?.conv.id === id ? { ...c, key: fresh.key, locked: false } : c));
    say("OK, you checked it didn't arrive. You can send it now as a new message.");
  }

  async function askAgain() {
    if (!current || busy) return;
    const id = current.conv.id;
    setBusy("thinking");
    try {
      const fresh = unwrap(await api.POST("/v1/conversations/{conversationId}/triage", {
        params: { path: { conversationId: id } },
      }));
      setCurrent((c) => (c?.conv.id === id ? { ...c, triage: fresh } : c));
    } catch (err) {
      say(err instanceof ApiProblem ? `I couldn't make a new suggestion: ${err.message}` : "I couldn't reach Kiakia.");
    } finally {
      setBusy("");
    }
  }

  function skip() {
    if (!current) return;
    skipped.current.add(current.conv.id);
    say(`Skip ${current.conv.contact.displayName} for now`, "me");
    currentId.current = null;
    setCurrent(null);
    if (!queue.some((c) => !skipped.current.has(c.id))) {
      say(`You've skipped everyone who's waiting. Type "back" to go through them again.`);
    }
  }

  async function handle(raw: string) {
    const text = raw.trim();
    if (!text) return;
    say(text, "me");
    if (busy) return say("One moment, I'm still busy with this customer.");
    const t = text.toLowerCase();
    const byName = queue.find((c) => t.includes(c.contact.displayName.toLowerCase()) ||
      (c.contact.username && t.includes(c.contact.username.toLowerCase())));
    if (byName) {
      skipped.current.delete(byName.id);
      currentId.current = null;
      setCurrent(null);
      return void open(byName);
    }
    if (/\b(who|waiting|list|queue)\b/.test(t)) {
      if (queue.length === 0) return say("Nobody is waiting right now 🎉");
      return say(
        `${queue.length} waiting:\n` +
          queue
            .slice(0, 10)
            .map((c, i) => `${i + 1}. ${c.priority ? PRIORITY_LABEL[c.priority] : "⏳ Not triaged"} · ${c.contact.displayName} (${duration(since(c.waitingSince ?? c.lastMessageAt))})`)
            .join("\n") +
          `\nType a name to jump to that customer.`,
      );
    }
    if (/\b(numbers?|stats?|doing|going|rate)\b/.test(t)) {
      try {
        const s = unwrap(await api.GET("/v1/stats", { params: { query: {} } }));
        const median = s.medianFirstResponseSeconds;
        return say(
          `${s.waiting} waiting · ${s.contacts} ${plural(s.contacts, "customer")} · ${s.messagesReceived} messages received\n` +
            `Answered: ${percent(s.responseRate)} of chats` +
            (median !== null ? ` · usually within ${duration(median * 1000)}` : ""),
        );
      } catch {
        return say("I couldn't get the numbers right now.");
      }
    }
    if (/\b(next|skip)\b/.test(t)) return current ? skip() : say("There's nobody else waiting.");
    if (/\b(back|again|reset)\b/.test(t)) {
      skipped.current.clear();
      return say("OK, let's go through everyone again.");
    }
    say(
      `I'm a simple, free helper, so I understand a few things:\n` +
        `• "who's waiting"  • "numbers"  • "next"  • "back"  • a customer's name\n` +
        `To change a reply, just edit it in the box.`,
    );
  }

  function onDraftKey(e: KeyboardEvent<HTMLTextAreaElement>) {
    if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) void send();
  }

  // The customer's messages since our last reply (plus our last reply, for context).
  const lastOut = current ? current.messages.map((m) => m.direction).lastIndexOf("out") : -1;
  const shown = current ? current.messages.slice(Math.max(0, lastOut), undefined).slice(-6) : [];
  const gap = GAP.exec(draft);

  return (
    <div className="kia">
      <header className="kia-head">
        <img src="/kia.svg" alt="" width={44} height={44} />
        <div>
          <b>Kia</b>
          <span>{down ? "can't reach Kiakia" : queue.length ? `${queue.length} waiting` : "all caught up"}</span>
        </div>
        <div className="spacer" />
        {alerts === "default" && (
          <button className="btn" onClick={() => void Notification.requestPermission().then(setAlerts)}>🔔 Alerts</button>
        )}
        {alerts === "granted" && (
          <label className="kia-toggle" title="Alerts can show on the lock screen and in screen shares">
            <input type="checkbox" checked={previews} onChange={(e) => { setPreviews(e.target.checked); writeFlag(PREVIEWS_KEY, e.target.checked); }} />
            Names in alerts
          </label>
        )}
        <a className="btn" href="/" target="_blank" rel="noreferrer" title="Open the full Kiakia inbox">Inbox ↗</a>
      </header>

      {down && (
        <div className="banner show" role="alert">
          ⚠ I can't reach Kiakia. If it isn't running, open the Kia app again to start it. Retrying…
        </div>
      )}

      <main className="kia-chat" aria-live="polite">
        {lines.map((l) => (
          <div key={l.id} className={`kia-line ${l.who === "kia" ? "bot" : "me"}`}>
            {l.who === "kia" && <img src="/kia.svg" alt="" width={28} height={28} />}
            <p>{l.text}</p>
          </div>
        ))}

        {busy === "loading" && <div className="kia-line bot"><img src="/kia.svg" alt="" width={28} height={28} /><p>Reading the chat…</p></div>}

        {current && (
          <section className="kia-case" aria-label={`Reply to ${current.conv.contact.displayName}`}>
            <div className="kia-case-head">
              <PlatformIcon channel={current.conv.channel} />
              <b>{current.conv.contact.displayName}</b>
              <span className="muted">waiting {duration(since(current.conv.waitingSince ?? current.conv.lastMessageAt))}</span>
              {current.triage && <span className={`prio ${current.triage.priority}`}>{PRIORITY_LABEL[current.triage.priority]}</span>}
            </div>
            <div className="kia-msgs">
              {shown.map((m) => (
                <p key={m.id} className={m.direction === "in" ? "in" : "out"}>
                  {m.body ?? previewText(`[${m.kind}]`)}
                </p>
              ))}
            </div>
            <p className="kia-why">
              💡 {current.triage ? current.triage.reason : "I couldn't draft a reply this time, so please write one."}
            </p>
            {current.triage && (
              <div className="kia-suggest">
                <span className="muted">My suggestion</span>
                <p>{current.triage.suggestedReply}</p>
                <DraftWarnings warnings={current.triage.warnings} />
                <button type="button" className="btn" onClick={() => adopt(current.triage!.suggestedReply)}>✎ Use this</button>
              </div>
            )}
            <ProposalCard conversationId={current.conv.id} onUse={adopt} />
            <form onSubmit={(e) => void send(e)}>
              <label htmlFor="kia-draft" className="muted">Your reply</label>
              <textarea id="kia-draft" ref={box} value={draft} rows={4} maxLength={MAX}
                onChange={(e) => updateDraft(e.target.value)} onKeyDown={onDraftKey} />
              {gap && <p className="hint">✎ Fill in <b>{gap[0]}</b> before sending.</p>}
              {current.locked && (
                <div className="notice show warn" role="alert">
                  ⚠ {LOCKED}
                  <br />
                  <button type="button" onClick={sendAsNew}>I checked: it didn't arrive. Send as a new message</button>
                </div>
              )}
              <div className="kia-actions">
                <button type="submit" className="btn ok" disabled={busy !== "" || current.locked || !draft.trim()}>
                  {busy === "sending" ? "Sending…" : "Send ⌘↵"}
                </button>
                <button type="button" className="btn" disabled={busy !== ""} onClick={() => void askAgain()}>
                  {busy === "thinking" ? "Thinking…" : "↻ New suggestion"}
                </button>
                <button type="button" className="btn" disabled={busy !== ""} onClick={skip}>Skip</button>
              </div>
            </form>
          </section>
        )}
        <div ref={bottom} />
      </main>

      <form className="kia-ask" onSubmit={(e) => { e.preventDefault(); void handle(command); setCommand(""); }}>
        <input value={command} onChange={(e) => setCommand(e.target.value)} placeholder={`Ask Kia: "who's waiting", "numbers", a name…`} aria-label="Ask Kia" />
        <button className="btn" type="submit">Ask</button>
      </form>
    </div>
  );
}

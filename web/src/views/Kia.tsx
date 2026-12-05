import { useEffect, useRef, useState, type FormEvent, type KeyboardEvent } from "react";
import { api, ApiProblem, isOutage, unwrap, type Conversation, type Message, type Triage } from "../api/client";
import { celebrate } from "../components/common";
import { usePolling } from "../hooks/usePolling";
import { duration, percent, plural, since } from "../lib/format";
import { PLATFORMS, PlatformIcon, PRIORITY_LABEL, previewText } from "../lib/platforms";

/**
 * Kia: the desktop assistant (opened by the Kia app on the Desktop, at /#kia).
 *
 * She walks the owner through every waiting customer, most important first: what they said, why
 * it matters, and a draft reply from the triage agent (ADR 0011). The owner edits the draft and
 * presses Send; Kia never sends by herself, and refuses to send a reply that still has a [gap].
 * Same API as the inbox, same idempotent replies (ADR 0004). Free and offline: she understands a
 * few plain commands, not free conversation (that would need a paid AI key).
 */

type Line = { id: number; who: "kia" | "me"; text: string };
type Case = {
  conv: Conversation;
  messages: Message[]; // oldest first
  triage: Triage | null; // null = triage is off or failed: the owner writes the reply
  key: string; // Idempotency-Key for this reply, reused on retries
  locked: boolean; // maybe delivered: don't send again with this key
};

const GAP = /\[[^\]\n]{1,40}\]/;
const MAX = 4096;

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
    if (err instanceof ApiProblem) return null; // triage off (503), agent failed (502), not waiting (409)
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
  const skipped = useRef(new Set<number>());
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
    for (const c of queue) {
      if (seen.current?.has(c.id)) continue;
      seen.current?.add(c.id);
      const text = `🔔 New message from ${c.contact.displayName}: "${previewText(c.lastMessagePreview)}"`;
      say(text);
      if (alerts === "granted" && document.hidden) new Notification("Kia", { body: text.slice(2), icon: "/kia.svg" });
    }
    for (const id of seen.current ?? []) if (!queue.some((c) => c.id === id)) seen.current?.delete(id);
  }, [waiting.data]);

  // Pick the next customer whenever Kia isn't on one (or theirs was answered somewhere else).
  useEffect(() => {
    if (!waiting.data || busy) return;
    if (current && queue.some((c) => c.id === current.conv.id)) return;
    if (current) {
      say(`${current.conv.contact.displayName} was answered somewhere else. Moving on.`);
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
      setCurrent({ conv, messages: [...msgs.data].reverse(), triage, key: crypto.randomUUID(), locked: false });
      setDraft(triage?.suggestedReply ?? "");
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
    if (current.locked) {
      return say("That reply may already have reached the customer, so I won't send it again. Check the chat on your phone first.");
    }
    const { conv } = current;
    setBusy("sending");
    try {
      const result = await api.POST("/v1/conversations/{conversationId}/replies", {
        params: { path: { conversationId: conv.id }, header: { "Idempotency-Key": current.key } },
        body: { text },
      });
      unwrap(result);
      const replayed = result.response.headers.get("Idempotent-Replayed") === "true";
      say(text, "me");
      say(replayed ? "That was already sent before, so I didn't send it twice." : `✓ Sent to ${conv.contact.displayName} on ${PLATFORMS[conv.channel].label}.`);
      justSent.current = true;
      await waiting.refresh(); // so the next pick doesn't see this customer as still waiting
      setCurrent(null);
      setDraft("");
    } catch (err) {
      if (err instanceof ApiProblem && (err.kind === "delivery-unknown" || err.status === 409)) {
        setCurrent({ ...current, locked: true });
        say(`⚠ ${err.message} Check the chat on your phone before sending again.`);
      } else if (err instanceof ApiProblem) {
        say(`${err.message} Nothing was sent; your reply is kept.`);
      } else {
        say("I couldn't reach Kiakia. Your reply is kept: press Send again (it won't be sent twice).");
      }
    } finally {
      setBusy("");
    }
  }

  async function askAgain() {
    if (!current) return;
    setBusy("thinking");
    try {
      const fresh = unwrap(await api.POST("/v1/conversations/{conversationId}/triage", {
        params: { path: { conversationId: current.conv.id } },
      }));
      setCurrent({ ...current, triage: fresh });
      setDraft(fresh.suggestedReply);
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
    setCurrent(null);
    if (!queue.some((c) => !skipped.current.has(c.id))) {
      say(`You've skipped everyone who's waiting. Type "back" to go through them again.`);
    }
  }

  async function handle(raw: string) {
    const text = raw.trim();
    if (!text) return;
    say(text, "me");
    const t = text.toLowerCase();
    const byName = queue.find((c) => t.includes(c.contact.displayName.toLowerCase()) ||
      (c.contact.username && t.includes(c.contact.username.toLowerCase())));
    if (byName) {
      skipped.current.delete(byName.id);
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
            <form onSubmit={(e) => void send(e)}>
              <label htmlFor="kia-draft" className="muted">My suggestion: edit it, then send</label>
              <textarea id="kia-draft" ref={box} value={draft} rows={4} maxLength={MAX}
                onChange={(e) => setDraft(e.target.value)} onKeyDown={onDraftKey} />
              {gap && <p className="hint">✎ Fill in <b>{gap[0]}</b> before sending.</p>}
              <div className="kia-actions">
                <button type="submit" className="btn ok" disabled={busy !== "" || !draft.trim()}>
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

import { useState } from "react";
import { api, ApiProblem, unwrap, type Triage } from "../api/client";
import { usePolling } from "../hooks/usePolling";
import { CATEGORY_LABEL, PRIORITY_LABEL } from "../lib/platforms";
import { useToast } from "./common";
import { DraftWarnings } from "./DraftWarnings";

/**
 * The triage agent's suggestion for a waiting conversation (ADR 0011).
 * It never sends anything: "Use this reply" only copies the text into the reply box,
 * where the owner reads it, edits it and presses Send.
 */
export function TriageCard({ conversationId, onUse }: { conversationId: number; onUse: (text: string) => void }) {
  const toast = useToast();
  const [hidden, setHidden] = useState(false);
  const [running, setRunning] = useState(false);
  const [problem, setProblem] = useState("");
  // 404 = not triaged yet (the background agent will get to it, or press "Triage now").
  const triage = usePolling(async (): Promise<Triage | null> => {
    try {
      return unwrap(await api.GET("/v1/conversations/{conversationId}/triage", {
        params: { path: { conversationId } },
      }));
    } catch (err) {
      if (err instanceof ApiProblem && err.status === 404) return null;
      throw err;
    }
  }, `t${conversationId}`);

  async function runNow() {
    setRunning(true);
    setProblem("");
    try {
      const fresh = unwrap(await api.POST("/v1/conversations/{conversationId}/triage", {
        params: { path: { conversationId } },
      }));
      triage.setData(fresh);
      setHidden(false);
    } catch (err) {
      setProblem(err instanceof ApiProblem ? err.message : "Couldn't reach Kiakia. Try again.");
    } finally {
      setRunning(false);
    }
  }

  if (hidden) {
    return (
      <div className="triage collapsed">
        <button type="button" className="linkish" onClick={() => setHidden(false)}>🧭 Show the suggested reply</button>
      </div>
    );
  }
  const t = triage.data;
  if (t === undefined) return null; // first load: show nothing rather than a flicker

  return (
    <aside className="triage" aria-label="Suggested by the triage agent">
      {t === null ? (
        <div className="triage-head">
          <span>🧭 Not triaged yet. The agent checks waiting chats every few seconds.</span>
          <button type="button" className="btn" disabled={running} onClick={() => void runNow()}>
            {running ? "Thinking…" : "Triage now"}
          </button>
        </div>
      ) : (
        <>
          <div className="triage-head">
            <span className={`prio ${t.priority}`}>{PRIORITY_LABEL[t.priority]}</span>
            <span className="catTag">{CATEGORY_LABEL[t.category]}</span>
            <span className="reason">{t.reason}</span>
          </div>
          {!t.upToDate && (
            <p className="hint">⚠ The customer wrote again since this suggestion. Ask again for a fresh one.</p>
          )}
          <p className="suggested">{t.suggestedReply}</p>
          <DraftWarnings warnings={t.warnings} />
          <div className="triage-actions">
            <button type="button" className="btn ok" onClick={() => { onUse(t.suggestedReply); toast("Copied to the reply box. Check it, fill any [gaps], then press Send."); }}>
              ✎ Use this reply
            </button>
            <button type="button" className="btn" disabled={running} onClick={() => void runNow()}>
              {running ? "Thinking…" : "↻ Ask again"}
            </button>
            <button type="button" className="btn" onClick={() => setHidden(true)}>Hide</button>
            <span className="hint" title="Suggestions are never sent automatically">by {t.agent} · you decide what's sent</span>
          </div>
        </>
      )}
      {problem && <p className="err" role="alert">⚠ {problem}</p>}
    </aside>
  );
}

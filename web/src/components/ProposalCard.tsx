import { api, ApiProblem, ensureOk, unwrap, type Proposal } from "../api/client";
import { usePolling } from "../hooks/usePolling";
import { DraftWarnings } from "./DraftWarnings";

/**
 * A reply an AI assistant proposed over MCP (ADR 0013). The assistant can't send: the owner reads
 * it here, copies it into the reply box with "Use this", and sends it like any other reply.
 * Sending any reply removes the proposal on the server.
 */
export function ProposalCard({ conversationId, onUse }: { conversationId: number; onUse: (text: string) => void }) {
  const proposal = usePolling(async (): Promise<Proposal | null> => {
    try {
      return unwrap(await api.GET("/v1/conversations/{conversationId}/proposal", { params: { path: { conversationId } } }));
    } catch (err) {
      if (err instanceof ApiProblem && err.status === 404) return null;
      throw err;
    }
  }, `p${conversationId}`);

  async function discard() {
    try {
      ensureOk(await api.DELETE("/v1/conversations/{conversationId}/proposal", { params: { path: { conversationId } } }));
    } catch {
      /* already gone, or offline: the next poll shows the truth */
    }
    proposal.setData(null);
  }

  const p = proposal.data;
  if (!p) return null;
  return (
    <aside className="triage proposal" aria-label="Proposed by your AI assistant">
      <div className="triage-head">
        <span>🤖 Your AI assistant proposed this reply. Nothing was sent.</span>
      </div>
      <p className="suggested">{p.text}</p>
      <DraftWarnings warnings={p.warnings} />
      <div className="triage-actions">
        <button type="button" className="btn ok" onClick={() => onUse(p.text)}>✎ Use this</button>
        <button type="button" className="btn" onClick={() => void discard()}>Discard</button>
      </div>
    </aside>
  );
}

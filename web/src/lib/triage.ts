import { api, ApiProblem, unwrap, type Triage } from "../api/client";

/**
 * Reading and running the triage agent (ADR 0011), shared by the inbox's TriageCard and Kia
 * (review ARC-6), so both treat "not triaged yet", "out of date" and "already running" the same.
 */

/** The saved triage, or null if there is none yet (404). */
export async function savedTriage(conversationId: number): Promise<Triage | null> {
  try {
    return unwrap(await api.GET("/v1/conversations/{conversationId}/triage", { params: { path: { conversationId } } }));
  } catch (err) {
    if (err instanceof ApiProblem && err.status === 404) return null;
    throw err;
  }
}

/** Run the agent now. Throws ApiProblem: 409 not waiting or already running, 502, 503. */
export async function runTriage(conversationId: number): Promise<Triage> {
  return unwrap(await api.POST("/v1/conversations/{conversationId}/triage", { params: { path: { conversationId } } }));
}

/**
 * An up-to-date triage: the saved one if the customer hasn't written since, otherwise a new run.
 * null when the agent can't help right now (off, budget used up, failed, already running):
 * the owner writes the reply. Network errors are thrown, so the caller can show an outage.
 */
export async function upToDateTriage(conversationId: number): Promise<Triage | null> {
  const saved = await savedTriage(conversationId);
  if (saved?.upToDate) return saved;
  try {
    return await runTriage(conversationId);
  } catch (err) {
    if (err instanceof ApiProblem) return null; // an out-of-date suggestion would answer the wrong message
    throw err;
  }
}

# ADR 0011: Triage agent (priority + suggested reply, a person always sends)

- **Status:** Accepted, 05/12/2026

## Context
Kiakia already shows *who* is waiting. When ten customers are waiting, the owner still has to open
each chat to find the angry customer whose order didn't arrive, and then type the same kind of answer
again and again. Week 3 asks for an agent inside the product that makes it smarter.

## Decision
- **What it does:** for each waiting conversation, an agent decides a **priority** (`urgent`, `high`,
  `normal`, `low`), gives a one-line **reason**, suggests a **category** (the existing enquiry / order
  / complaint / other) and writes a **suggested reply**.
- **A person always sends.** The agent has no tool that sends or changes anything. It can only read
  and then call `submit_triage`. The web app shows the suggestion; *Use this reply* copies it into the
  normal reply box, where the owner edits it and presses Send (the existing idempotent
  `POST /replies`, ADR 0004). The suggested category is not applied automatically either.
- **A real agent loop:** Claude gets read-only tools and decides what it needs before deciding:
  `read_messages` (this customer's chats only), `get_customer_profile` (channels, how many orders and
  conversations, no contact details) and finally `submit_triage`. The loop stops when it submits,
  and gives up after 8 steps (`AgentFailed`, 502). A second loop, `kiakia triage --watch`, checks
  every 15 s for waiting conversations without an up-to-date triage, so new messages are triaged
  within seconds.
- **Up to date or not:** a triage remembers the newest customer message it saw
  (`based_on_message_id`). If the customer writes again, it is out of date: the inbox stops showing
  its priority, the API returns `upToDate: false`, and the watcher triages it again.
- **Ports and adapters:** `TriageAgent` and `TriageStore` ports. `adapters/anthropic/` is the Claude
  version (Messages API, a loop we own, strict tool schemas). `adapters/rules/triage.py` is a
  rule-based version (keywords and bulk quantities, tuned for wholesale): no API key, no cost,
  nothing leaves the laptop. `TRIAGE_AGENT=auto` (default) uses Claude only when `ANTHROPIC_API_KEY`
  is set and the free rules otherwise; demo mode and tests always use the rules.
- **Model:** `claude-opus-5-5` by default (`TRIAGE_MODEL`, `TRIAGE_EFFORT`), with Anthropic's
  server-side fallback turned on in case a request is declined. `BUSINESS_CONTEXT` (optional) tells the
  agent what the business sells and its rules. Without it, the agent writes `[price]`-style gaps
  instead of inventing prices, stock or delivery dates.
- **API:** `GET` / `POST /v1/conversations/{id}/triage`, `priority` on every conversation, and
  `sort=priority` (waiting only: urgent first, then longest waiting). Cursor pagination keeps working:
  the cursor also carries the priority rank.

## Privacy and safety (NDPA 2023, ADR 0007)
- Customer messages are sent to Anthropic's API to be read. Only what the agent asks for is sent:
  the customer's display name, their messages in this business's chats, and counts. **Never** phone
  numbers, email addresses or the full name they gave us, and never other customers' data (every tool
  is limited to the one customer).
- Customer messages are **untrusted input**: the prompt says to treat them as data, not instructions.
  The worst a "prompt injection" can do is produce a bad suggestion, which a person reads before
  anything is sent.
- Forgetting a customer (ADR 0009) deletes their triage too (`ON DELETE CASCADE`).
- Nothing is sent to Anthropic unless the owner adds a key: by default the free rule-based agent
  runs locally. `TRIAGE_AGENT=off` turns triage off completely (503; the inbox works as before).

## Consequences
- Each triage costs a few cents of API usage. The watcher only triages conversations that changed.
- The suggestion can be wrong; that's why it's a suggestion. The reason is shown, so the owner can
  see *why* something is marked urgent.
- Later: learn from the replies the owner actually sends; triage in a background job queue.

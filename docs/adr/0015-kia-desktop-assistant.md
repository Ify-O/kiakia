# ADR 0015: Kia, a desktop assistant that walks the owner through waiting customers

- **Status:** Accepted, 05/12/2026 (recorded after review ARC-15; Kia was built on 05/12/2026).

## Context
The inbox (ADR 0005) shows everything at once. On a busy day the owner wants the opposite: one
customer at a time, most important first, with a reply ready to check. They also asked for it to
feel like a helper with her own icon on the Desktop and in the Dock, not another browser tab.

## Decision
- **Kia is a view of the same web app** (`web/src/views/Kia.tsx`, opened at `/#kia`), not a second
  app. She uses the same `/v1` API, the same idempotent replies (ADR 0004) and the same error rules.
  Since review ARC-6 the inbox and Kia share one send function (`lib/replies.ts: sendDraft`) and
  one triage helper (`lib/triage.ts`), so a fix to one is a fix to both.
- **Kia.app** is a tiny macOS app built by `desktop/make-kia-app.sh`: an icon (`web/public/kia.svg`)
  and a launcher script. Clicking it starts Kiakia in Terminal if it isn't running, then opens Kia in
  a Chrome app window (or the default browser). No Electron, no signing, nothing to download.
- **Most important first:** waiting conversations sorted by triage priority, then longest waiting.
  For each one Kia shows what the customer said, the triage reason and suggestions (the triage
  agent's, and an AI assistant's proposal from MCP, ADR 0013).
- **A person sends, and reads first (review SEC-2):** suggestions are shown next to the reply box
  with warnings (links, account numbers, payment requests). They go into the box only when the owner
  presses "Use this". Kia never sends by herself, and the server refuses a reply with a `[gap]` left.
- **Quiet alerts by default (review SEC-11):** desktop notifications say "N customers are waiting"
  without names or message text, because notifications show on a locked screen. Showing names is a
  setting the owner turns on.
- **Plain commands, not chat:** Kia understands a few words ("who's waiting", "numbers", "next",
  "skip", "again", or a customer's name). She is free
  and offline; she is not a language model.

## Consequences
- One code base for the inbox and Kia; Kia gets every API improvement for free.
- macOS only for the launcher (the view itself works in any browser at `/#kia`).
- The launcher must be rebuilt after moving the kiakia folder. It never pastes the folder path into
  shell or AppleScript code (review SEC-9).
- Later: a Windows/Linux launcher, and keyboard shortcuts from the Dock.

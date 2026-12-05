# ADR 0014: Encrypt what identifies people, hash what we look up, keep less

- **Status:** Accepted, 05/12/2026 (review SEC-5, SEC-6, SEC-7, SEC-10)

## Context
Kiakia holds names, phone numbers, email addresses and chats of real customers, on a laptop, in a
PostgreSQL Docker volume, connected as the database superuser. A lost laptop, a shared database
dump or a backup in the wrong place exposed everything in plain text. The NDPA 2023 asks for
"appropriate technical measures", and encryption of personal data is the usual one.

## Decision
**Layers, cheapest first:**
1. **Disk encryption (FileVault).** Protects everything on a lost or stolen laptop, including the
   Docker volume and message texts. `start.sh` warns when it is off.
2. **Least-privilege database role.** The app connects as `kiakia_app`: it can read and write rows,
   not create, change or drop tables (`start.sh` creates it; its password is a local secret in
   `.kiakia/.env`). Migrations and the demo reset use the owner. A bug or an injection in the app
   can no longer drop a table.
3. **Field encryption for the details customers give us**: `contacts.full_name`, `phone`, `email`.
   - **AES-256-GCM** (authenticated: tampering is detected), a fresh 96-bit nonce per value, and the
     column name and key id as associated data, so a value can't be moved to another column.
   - **Envelope encryption.** Random 32-byte data keys live in `encryption_keys`, each wrapped with a
     **master key** that is never in the database: from the macOS **Keychain** (made on first start),
     or `KIAKIA_MASTER_KEY` on a server. A database dump alone is ciphertext.
   - Stored as `enc:v1:<key id>:<base64url>`, so old rows are recognised and `kiakia.cli secure-data`
     (run by `start.sh`) encrypts them. New data keys can be added; old values still decrypt.
4. **Blind indexes** (HMAC-SHA256 with a key derived by HKDF from the first data key) in
   `phone_hash` and `email_hash`, so "find this phone number" still works, exactly and only exactly:
   `08025550123` finds `+234 802 555 0123` (phones compare on their last 10 digits, emails in lower
   case). The full name is no longer searchable; display names and usernames still are.
5. **Keyed fingerprints.** Idempotency fingerprints are HMACs, not plain SHA-256 (a hash of "ok" can
   be reversed by guessing).
6. **Pseudonyms for email names.** A sender without a name shows as `b•••@example.com`, not their
   address, because display names reach AI assistants and outlive a withdrawal of consent.
7. **Forget means everything.** Forgetting a customer also deletes the dead letters (`rejected_updates`)
   that mention any of their ids, and the idempotency records of replies to them.
8. **Retention.** Dead letters after 30 days (`DEAD_LETTER_DAYS`), import history and AI usage after
   90 (`RUN_HISTORY_DAYS`), completed idempotency keys after 24 hours.
9. **Logs are redacted** (`infrastructure/logs.py`): database error values, email addresses,
   phone-like numbers and bot tokens are removed from every line and traceback.

## What is NOT encrypted, and why
- **Message texts, display names, usernames and chat ids.** The inbox searches and sorts by names,
  the waiting list is built in SQL from messages, and every send needs the chat id. Encrypting them
  would move most queries into Python and remove search. They are protected by FileVault, the
  least-privilege role and by "forget". A later step could encrypt message bodies (they are only
  read, never searched) with the same cipher.

## Keys: backup and loss
- The Keychain entry ("Kiakia master key") is included in Time Machine and iCloud Keychain. On a new
  laptop, restoring the Keychain restores access. **Without the master key, the encrypted details are
  gone for good** (that is what makes a stolen dump useless). Messages are not affected.
- If the master key doesn't match the database, Kiakia refuses to start with a clear message instead
  of writing values no one can read.

## Consequences
- Tests use a fixed test master key and never touch the Keychain.
- Exports decrypt on the way out (only for customers who agreed, ADR 0009).
- Cost: microseconds per field; search by phone or email uses an index instead of a table scan.

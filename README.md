# Kiakia

*Every customer, answered fast.* ("Kiakia" means "quickly" in Yoruba.)

One simple inbox for small businesses that sell through chat. Kiakia brings in customer
messages from every channel, shows you **which customers are still waiting for a reply**,
turns voice notes into text, and sends payment links from inside the chat.
Messaging only: no CRM, no marketing broadcasts.

- Product plan: [PLAN.md](PLAN.md)
- Engineering rules (architecture, errors, migrations, tests, security): [docs/ENGINEERING.md](docs/ENGINEERING.md)
- Architecture diagrams and review (weak parts + improvement plan): [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)
- UI/UX design (screens, states, contract mapping) and a clickable mockup: [docs/ui/UI_DESIGN.md](docs/ui/UI_DESIGN.md)

## Quick start: one command

Needs uv, Docker (Colima is fine), Node 22 and a filled-in `.env` (see "How to run" below).

```bash
./scripts/start.sh          # real mode: database + API + live Telegram watcher + web app
./scripts/start.sh --demo   # demo mode: fake customers on all 6 platforms, nothing is really sent
```

Then open http://localhost:5173. Ctrl+C stops everything.

- **Live messages:** `uv run python -m kiakia.cli watch` keeps listening to Telegram (long polling),
  and `watch --channel email` checks the email inbox every 10 s (see "Email channel" below),
  so new messages appear in the inbox within seconds. The start script runs both for you, and
  restarts a watcher or the triage agent if it stops (after 5 s, then up to 60 s). It reads `.env`
  through Python (`kiakia start-env`), never as shell code, and stops everything if the API or the
  web app dies.
- **Demo mode** ([ADR 0008](docs/adr/0008-demo-mode.md)): `KIAKIA_DEMO=1` with a database whose name
  ends in `demo` (the script creates `kiakia_demo`). `seed-demo` resets and fills it.
  `import` and `watch` are disabled, and the web app shows a 🎬 ribbon.
- **Customer rights** ([ADR 0009](docs/adr/0009-customer-rights-and-export.md)): on a customer's page,
  *Stop offers*, *Withdraw details* (erases what they gave) or *Forget this customer* (deletes everything,
  logged anonymously).
- **Export the offers list**: *Customers → ⬇️ Export offers list* gives Excel, CSV (Google Sheets:
  File → Import) or a Google Ads Customer Match file. Only customers who said YES to offers are included.
  API: `GET /v1/exports/customers?format=csv|xlsx&layout=standard|google-ads`.
- **Presenting?** Follow [docs/DEMO.md](docs/DEMO.md).
- **The API is locked to this computer and this app:** every `/v1` call needs a secret token
  (made once in `.kiakia/.env`, never committed), which the web app's dev server adds for you, and
  calls from other websites are refused. Scripts can send it as `X-Kiakia-Token`.
- **Paid triage has a daily budget:** `TRIAGE_DAILY_LIMIT` (default 200 Claude runs a day). After
  that, triage says so and you write replies yourself until tomorrow. The free agent has no limit.
- **Customers' details are encrypted** ([ADR 0014](docs/adr/0014-encryption-at-rest.md)): names,
  phones and emails they give you are stored with AES-256-GCM; the master key is in your macOS
  Keychain ("Kiakia master key"), so keep your Keychain backed up. The app connects to the database
  as a limited role, old records are deleted on a schedule, and logs never contain customer details.
  Turn on FileVault: it protects the messages too.
- **Kia's desktop alerts** only say how many customers are waiting. Tick *Names in alerts* in Kia if
  you want names and messages on your lock screen.

## Triage agent (ADR 0011)

An AI agent that looks at every customer who is waiting, decides how urgent it is
(🔴 urgent, 🟠 high, 🔵 normal, ⚪ low), says why, and drafts a reply. **It never sends anything:**
*Use this reply* copies the draft into the reply box, you edit it and press Send.
Details, privacy and safety: [docs/adr/0011-triage-agent.md](docs/adr/0011-triage-agent.md).

- **How it's an agent:** Claude gets read-only tools (`read_messages`, `get_customer_profile`, limited to
  that one customer) and decides what to read before calling `submit_triage`
  ([kiakia/adapters/anthropic/triage_agent.py](kiakia/adapters/anthropic/triage_agent.py)).
  `kiakia triage --watch` keeps running and triages new waiting chats every 15 s.
- **Free by default:** without a key, a rule-based agent does the triage
  ([kiakia/adapters/rules/triage.py](kiakia/adapters/rules/triage.py)): no cost, nothing leaves your
  laptop, tuned for wholesale messages (quotes, bulk quantities, MOQ, missing or tarnished items).
  It's less clever: replies are templates with `[gaps]`. Demo mode always uses it.
- **Claude (optional, paid):** put `ANTHROPIC_API_KEY=…` in `.env` (and `BUSINESS_CONTEXT="what you sell…"`).
  `TRIAGE_AGENT=auto|claude|rules|off` overrides the choice. `./scripts/start.sh` starts the agent either way.
- **Inbox:** *Waiting → 🧭 Most important first*. API: `GET/POST /v1/conversations/{id}/triage`,
  `GET /v1/conversations?sort=priority`. CLI: `uv run python -m kiakia.cli triage [--watch]`.

## Kia: the desktop assistant

<img src="web/public/kia.svg" alt="Kia" width="72" align="right" />

Kia is a desktop app with her own icon. She walks you through every waiting customer, most important
first: what they said, why it matters, and a suggested reply next to the box. Press **Use this**, edit
it and press **Send** (⌘↵), or **Skip**. She never sends by herself, and Kiakia refuses a reply that
still has a `[gap]` like `[price]`. Replies your AI assistant proposed (MCP) show up here too.
Type to her: *"who's waiting"*, *"numbers"*, *"next"*, *"back"*, or a customer's name.
She tells you (🔔) when someone new writes. Free and offline: she uses the triage agent's drafts
(ADR 0011), not a chat AI.

- **Install (macOS):** `./desktop/make-kia-app.sh`. It puts `Kia.app` in `~/Applications` and Kia on
  your Desktop. Drag it to the Dock to pin it.
- **Clicking Kia** opens her window (a Chrome app window, otherwise your browser) at
  `http://localhost:5173/#kia`. If Kiakia isn't running, she first starts `./scripts/start.sh` in a
  Terminal window. macOS asks once to let Kia control Terminal, because it doesn't let new apps open
  files in Documents directly. Stop Kiakia with Ctrl+C in that window.
- Code: [web/src/views/Kia.tsx](web/src/views/Kia.tsx), [desktop/make-kia-app.sh](desktop/make-kia-app.sh).

## MCP server: use Kiakia from Claude Desktop, Cursor or ChatGPT (ADR 0013)

An MCP server is "an API for AI assistants": the assistant sees Kiakia's tools and calls them when
you ask things like *"who is waiting, and what should I say to them?"*. It's free: no API key, your
assistant's own plan pays for the model. Details and privacy: [docs/adr/0013-mcp-server.md](docs/adr/0013-mcp-server.md).

| Tool | What it does |
|---|---|
| `list_waiting_conversations` | who is waiting, most important first |
| `read_conversation` | the messages of one chat |
| `get_suggested_reply` | priority, reason and a draft reply (the triage agent) |
| `propose_reply` | puts a reply in Kiakia for you to send: **assistants can't send** |
| `find_customers` | find a customer by name, with their chats (never phone or email) |
| `inbox_stats` | waiting count, response rate, median first-reply time |

**Set up Claude Desktop** (the database must be running: `docker compose up -d`):

1. Find two paths: `which uv` and `pwd` (inside this folder).
2. In Claude Desktop: *Settings → Developer → Edit Config*. Add this to `claude_desktop_config.json`
   (keep anything already there) and put in your two paths:
   ```json
   {
     "mcpServers": {
       "kiakia": {
         "command": "/ABSOLUTE/PATH/TO/uv",
         "args": ["--directory", "/ABSOLUTE/PATH/TO/kiakia", "run", "python", "-m", "kiakia.mcp_server"]
       }
     }
   }
   ```
   To try it on the fake demo customers instead, add
   `"env": {"KIAKIA_DEMO": "1", "POSTGRES_DB": "kiakia_demo"}` next to `"args"` (start demo mode once
   first so the demo database exists; replies then go nowhere).
3. Quit Claude Desktop completely (⌘Q) and open it again. If macOS asks whether Claude may use your
   Documents folder, allow it. The tools appear under the 🔨 / *Search and tools* menu.
4. Ask: *"Who is waiting on Kiakia? Suggest a reply for the most important one."*

Test it without any assistant: `npx @modelcontextprotocol/inspector uv run python -m kiakia.mcp_server`.
Code: [kiakia/mcp_server.py](kiakia/mcp_server.py); tests: [tests/integration/test_mcp_server.py](tests/integration/test_mcp_server.py).

## Email channel (ADR 0010)

Customers can also write to the business by email; replies from the inbox go out by email.
Details and the security choices: [docs/adr/0010-email-channel.md](docs/adr/0010-email-channel.md).

1. Use a **mailbox made for the business** (e.g. a new Gmail account), not your personal one.
2. Gmail: turn on **2-Step Verification**, then create an **app password** at
   https://myaccount.google.com/apppasswords. Never use the normal password.
3. In `.env`: `EMAIL_ADDRESS=…`, `EMAIL_APP_PASSWORD=…` (and optionally `EMAIL_DISPLAY_NAME=Ada's Bags`).
4. `./scripts/start.sh` now also runs the email watcher. Or run it alone:
   `uv run python -m kiakia.cli watch --channel email`.

Only mail that arrives **after** the first connection is imported (your old mail is never read),
the inbox is opened read-only, and newsletters, auto-replies and no-reply senders are ignored.

## PR review agent (ADR 0012)

Every pull request to `main` is reviewed by Claude in GitHub Actions
([.github/workflows/pr-review.yml](.github/workflows/pr-review.yml)), against our own rules:
correctness, security, Clean Architecture layers, migrations, `openapi.yaml` and UI types in sync,
tests, and personal data (NDPA). Why and how: [docs/adr/0012-pr-review-agent.md](docs/adr/0012-pr-review-agent.md).

**What you see on the PR:** a review with a verdict (approved or changes requested), a checklist,
and findings marked 🔴 blocking, 🟠 should fix or ⚪ nit, with inline comments on the code.

**When it merges (squash):** the verdict is approve, nothing is blocking, `ci.yml` has passed, the
PR is from this repository (never a fork), it is not a draft, it has no `do-not-merge` or
`skip-auto-merge` label, and it doesn't change `.github/workflows/` or `.github/pr-review/`
(you merge those yourself). If GitHub auto-merge is turned on, it uses that, so branch protection
has the final say.

**Turning it off:**

| To stop... | Do this |
|---|---|
| one PR from being merged | add the label `do-not-merge` (or `skip-auto-merge`) |
| all automatic merges, keep reviews | repository variable `PR_AUTO_MERGE` = `off` |
| the whole agent | repository variable `PR_REVIEW_AGENT` = `off`, or disable "PR review agent" in the Actions tab |

Variables live in *Settings → Secrets and variables → Actions → Variables*.

**What it needs:**
- Secret `ANTHROPIC_API_KEY` (*Settings → Secrets and variables → Actions*). Without it the
  workflow only prints a warning.
- Permissions are set in the workflow, least privilege: the Claude job can only **read**; the
  gate job has `contents: write` (merge) and `pull-requests: write` (review and comments), plus
  read-only `checks`/`statuses` to see CI.
- Optional: `PR_REVIEW_MODEL` variable (default `claude-opus-5-5`); "Allow auto-merge" in the
  repository settings and branch protection on `main` requiring `test` and `web`.

## Week 1: Telegram importer

### Which API and why

**[Telegram Bot API](https://core.telegram.org/bots/api)**, method `getUpdates`.

- **Real customer messaging:** it's one of the channels Kiakia will support, so this is real
  product work, not a throwaway exercise.
- **Free, with instant access:** create a bot with @BotFather in 2 minutes. No business verification
  or app review (unlike Meta, which comes next as a second adapter).
- **Runs fully locally:** we *poll* for messages, so no public URL or webhook is needed.
- **Real-world behaviour to handle:** rate limits (HTTP 429 with `retry_after`), several message
  kinds (text, voice notes, photos…), edits, and group chats we must ignore.

### Architecture (Clean Architecture / Ports and Adapters)

```
cli.py (commands + printing) → bootstrap.py (composition root: wires adapters into use cases)
  └─ application/   ImportMessages, ListWaitingCustomers      ← depend only on ports
       └─ domain/   Message, Sender, WaitingCustomer + PORTS  ← no dependencies at all
            ▲ implemented by
  adapters/telegram/  client (HTTP) + parser (JSON → domain) + source
  adapters/postgres/  repository: the ONLY code with SQL
  infrastructure/     resilient HTTP: timeouts, retries + backoff + jitter, rate limit
migrations/           Alembic: versioned database schema
```

| Assignment part | Where |
|---|---|
| API client (timeouts, retries, rate limit) | [kiakia/infrastructure/http.py](kiakia/infrastructure/http.py), [kiakia/adapters/telegram/client.py](kiakia/adapters/telegram/client.py) |
| Parser (clean model, bad records never crash) | [kiakia/adapters/telegram/parser.py](kiakia/adapters/telegram/parser.py), [kiakia/domain/models.py](kiakia/domain/models.py) |
| Repository layer (one place for DB access) | [kiakia/adapters/postgres/repository.py](kiakia/adapters/postgres/repository.py) |
| Schema | [migrations/versions/0001_initial_schema.py](migrations/versions/0001_initial_schema.py) |
| PostgreSQL in Docker | [docker-compose.yml](docker-compose.yml) |
| Idempotency | Unique key `(channel, chat id, message id)` + upserts; "save first, move cursor second" in [kiakia/application/import_messages.py](kiakia/application/import_messages.py) |
| Tests | [tests/unit](tests/unit) (no network or DB), [tests/integration](tests/integration) (real Postgres) |

### How to run

Requirements: [uv](https://docs.astral.sh/uv/) (installs Python 3.12 and all packages), Docker (with Compose), a Telegram bot token from @BotFather.

```bash
# 1. Settings: copy the example and fill in a DB password + your bot token
cp .env.example .env

# 2. Start PostgreSQL (port 55432, to avoid clashing with a local Postgres)
docker compose up -d
#    no "docker compose" (e.g. Colima)? -> brew install docker-compose, then: docker-compose up -d

# 3. Install Python 3.12 + all packages, exactly as pinned in uv.lock
uv sync

# 4. Create the tables (database migrations)
uv run alembic upgrade head

# 5. Import: start small, then everything
uv run python -m kiakia.cli import --limit 10
uv run python -m kiakia.cli import

# 6. See the results
uv run python -m kiakia.cli stats      # what's in the database
uv run python -m kiakia.cli waiting    # customers still waiting for a reply

# 7. Tests (integration tests need step 2 running; otherwise they're skipped)
uv run pytest
```

Run the import as often as you like: a second run never creates duplicates.

### Run the web API (Assignment 2)

The API contract is [openapi.yaml](openapi.yaml), written **before** the code
([decision records](docs/adr/README.md)).

```bash
uv run uvicorn kiakia.api.app:create_app_from_env --factory --reload
```

Then open <http://localhost:8000/docs> to browse and try the API (it shows `openapi.yaml` itself).

| Endpoint | What it does |
|---|---|
| `GET /v1/conversations` | List with filters (`status`, `channel`, `q`, `sort`) and cursor pagination |
| `GET /v1/conversations/{id}` | One conversation with details |
| `GET /v1/conversations/{id}/messages` | Its messages, newest first, paginated |
| `POST /v1/conversations/{id}/replies` | Reply to the customer through Telegram. **Idempotent**: send an `Idempotency-Key` header; retries never message the customer twice |
| `PATCH /v1/conversations/{id}` | Mark resolved / reopen, set a category (enquiry, order, complaint, other) |
| `GET /v1/messages` | All messages across conversations, newest first (filter by platform, direction, dates) |
| `GET /v1/customers`, `GET /v1/customers/{id}` | The customer list (search, consent filters) and one customer with their consent history |
| `POST /v1/customers/{id}/consent` | Record that we asked, or the customer's YES / NO / withdrawal (details only with a YES) |
| `GET /v1/stats` | Dashboard numbers for a period: response rate, typical reply time, per platform, per category |
| `GET /health` | API + database health (same as `/health/ready`) |
| `GET /health/live` | the API process answers (no database call) |

Lint the contract: `npx @redocly/cli@2.83.0 lint openapi.yaml` (Node 22, see `.nvmrc`).

### Run the web inbox (Assignment 2)

The UI is built **only** from `openapi.yaml`: its TypeScript types are generated from the contract
([ADR 0005](docs/adr/0005-fastapi-and-react.md)). Design: [docs/ui/UI_DESIGN.md](docs/ui/UI_DESIGN.md).

```bash
# Terminal 1: the API
uv run uvicorn kiakia.api.app:create_app_from_env --factory --reload

# Terminal 2: the web app (Node 22, see .nvmrc)
cd web
npm install
npm run dev          # open http://localhost:5173
```

| Screen | What you can do |
|---|---|
| 📊 Dashboard | Red/green "customers waiting" light, longest wait, response rate, typical reply time, messages per platform, categories |
| 📥 Inbox | Filter by status, platform, date, category, search; open a chat; reply; mark resolved; label it |
| 📡 Messages by platform | Per-platform numbers and every message, newest first |
| 👥 Customers | Everyone who wrote, their platforms, "first came from", saved details **only with their YES**, consent badges and the full consent history ([ADR 0007](docs/adr/0007-customer-list-with-recorded-consent.md)) |

Web checks: `npm run check:api` (types match the contract), `npm run typecheck`, `npm test`, `npm run build`.

### Quality checks

```bash
uv run ruff check .        # lint (incl. security rules)
uv run ruff format .       # format
uv run mypy                # strict type checking
uv run pytest              # unit + integration + contract tests (incl. Schemathesis)
```

The same checks run automatically on GitHub for every push and pull request
([.github/workflows/ci.yml](.github/workflows/ci.yml)).

### What's in the database

| Table | Holds |
|---|---|
| `contacts` | A customer |
| `contact_identities` | That customer's id on a channel (e.g. Telegram user id); unique per channel |
| `conversations` | One chat thread; `last_inbound_at` / `last_outbound_at` drive the waiting list |
| `messages` | Every message; unique on `(channel, external_chat_id, external_message_id)`; times in UTC |
| `sync_cursors` | Where each source continues from (Telegram's update offset) |
| `import_runs` | One row per import: status, seen, saved, bad, error |
| `rejected_updates` | Dead letter: updates we couldn't parse, with the original JSON, so nothing is lost |
| `alembic_version` | Which migration the database is at |

### Surprising things in the data

- **Telegram forgets messages once you confirm them.** `getUpdates` keeps updates for only
  about 24 hours, and asking with a higher `offset` **deletes** the older ones. So the order matters:
  **save to the database first, then move the cursor**. If we crash in between, the next run fetches
  the same messages again, and the unique key stops duplicates.
- **A message id is NOT unique on its own:** every chat counts from 1. The real key is
  *chat id + message id*.
- **Every new customer's first message is `/start`**, which Telegram sends automatically when they
  press Start. It's stored like any text message for now; later it can be shown as "started a chat".
- **Edits arrive as a separate `edited_message` update with the same `message_id`.** Our upsert
  simply replaces the text, which is exactly the right behaviour.
- **A photo arrives as a list of sizes.** We keep the largest one's `file_id`.
- **Voice notes have no text**, only a `file_id`. We store it so week 5 can download and transcribe it.
  In the waiting list they appear as `[voice]`.
- **Dates are unix timestamps (UTC).** We store UTC and show times in Africa/Lagos time.
- **Group chats also arrive at the bot**, but they aren't customer conversations, so they're ignored
  (and counted).
- **Telegram sends its rate-limit hint in the JSON body** (`parameters.retry_after`), not only the
  standard `Retry-After` header, so the client reads both.

### Security

- The bot token and DB password live only in `.env` (git-ignored). `.env.example` has placeholders.
- Settings are validated at startup (pydantic-settings); secrets are `SecretStr`, masked in logs and errors.
- The database only accepts connections from this machine (`127.0.0.1`).
- The token is part of Telegram's URL, so URLs are never logged or shown in errors.
- All SQL is parameterised. Test fixtures contain fake data only.

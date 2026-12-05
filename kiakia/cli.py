"""Kiakia command line: parses commands and prints results. Nothing else.

It never builds adapters itself: it asks kiakia.bootstrap (the composition root)
for ready-made use cases, so the future web API can reuse the same wiring.

    python -m kiakia.cli import --limit 10   # start small
    python -m kiakia.cli import              # everything pending
    python -m kiakia.cli watch               # keep importing live (Ctrl+C to stop)
    python -m kiakia.cli watch --channel email   # the same for the email inbox (docs/adr/0010)
    python -m kiakia.cli waiting             # customers still waiting for a reply
    python -m kiakia.cli triage              # triage agent: prioritise waiting chats + draft replies
    python -m kiakia.cli triage --watch      # keep doing it as new messages arrive (docs/adr/0011)
    python -m kiakia.cli stats               # what's in the database
"""

import argparse
import logging
import shlex
import sys
import time
from contextlib import ExitStack
from datetime import UTC, datetime, timedelta

from kiakia.application.import_messages import ImportMessages
from kiakia.application.triage import TriageWaiting
from kiakia.application.watch import WatchMessages
from kiakia.bootstrap import app, default_agent
from kiakia.config import ConfigError, Settings, load_settings
from kiakia.demo_seed import seed
from kiakia.domain.errors import AgentUnavailable, KiakiaError, SourceRejectedRequest, StorageUnavailable
from kiakia.domain.models import Channel, Priority, Triage
from kiakia.infrastructure.logs import setup_logging

IMPORT_CHANNELS = (Channel.TELEGRAM.value, Channel.EMAIL.value)
_NAMES = {Channel.TELEGRAM: "Telegram", Channel.EMAIL: "the email inbox"}


def _settings_for(channel: Channel) -> Settings:
    return load_settings(require_telegram=channel is Channel.TELEGRAM)


def cmd_import(args: argparse.Namespace) -> None:
    channel = Channel(args.channel)
    with app(_settings_for(channel)) as services:
        importer = services.import_messages(channel=channel)
        try:
            s = importer.run(max_records=args.limit)
        finally:
            _close_source(importer)
    print(
        f"Imported from {s.source}: {s.seen} updates in {s.batches} batch(es) -> "
        f"{s.saved} messages saved, {s.ignored} ignored, {s.bad} bad (kept in rejected_updates)."
    )


def _close_source(importer: ImportMessages) -> None:
    """Sources that keep a connection open (the email inbox) are closed when we're done."""
    close = getattr(importer.source, "close", None)
    if callable(close):
        close()


def _ago(delta: timedelta) -> str:
    minutes = int(delta.total_seconds() // 60)
    if minutes < 60:
        return f"{minutes} min"
    hours, minutes = divmod(minutes, 60)
    if hours < 48:
        return f"{hours} h {minutes} min"
    return f"{hours // 24} days"


def cmd_watch(args: argparse.Namespace) -> None:
    """Keep importing new messages live (long polling). Stop with Ctrl+C."""
    channel = Channel(args.channel)
    settings = _settings_for(channel)
    print(f"👀 Watching {_NAMES[channel]} for new messages (Ctrl+C to stop)…", flush=True)
    with ExitStack() as connection:

        def fresh_importer() -> ImportMessages:
            """Close the old (maybe dead) database connection and open a new one."""
            connection.close()  # also closes the old mailbox connection, if any
            services = connection.enter_context(app(settings))
            importer = services.import_messages(wait_seconds=25, channel=channel)
            connection.callback(_close_source, importer)
            return importer

        try:
            watcher = WatchMessages(fresh_importer(), sleep=time.sleep, reconnect=fresh_importer)
            watcher.run(on_saved=lambda n: print(f"📩 {n} new message(s) saved", flush=True))
        except KeyboardInterrupt:
            print("\nStopped watching.")


def cmd_seed_demo(args: argparse.Namespace) -> None:
    """Reset the DEMO database and fill it with fake customers (ADR 0008)."""
    settings = load_settings(require_telegram=False)
    if not settings.demo_mode:
        raise ConfigError("seed-demo only runs in demo mode: set KIAKIA_DEMO=1 and POSTGRES_DB=kiakia_demo")
    with app(settings, owner=True) as services:  # TRUNCATE needs the owner, not the app role
        n = seed(services.store)
    print(f"🎬 Demo database '{settings.db_name}' filled with {n} fake customers.")


def cmd_waiting(args: argparse.Namespace) -> None:
    settings = load_settings(require_telegram=False)
    with app(settings) as services:
        waiting = services.list_waiting_customers().run()
    now = datetime.now(UTC)
    if not waiting:
        print("Nobody is waiting. Every customer has a reply. 🎉")
        return
    print(f"{len(waiting)} customer(s) waiting for a reply (oldest first):\n")
    for w in waiting:
        local = w.waiting_since.astimezone(settings.business_tz)  # stored in UTC, shown locally
        preview = (w.last_message_preview or "")[:50]
        print(
            f"  ⏳ {w.contact_name[:24]:24}  {w.channel.value:9}  waiting {_ago(w.waited(now)):>12}"
            f'  (since {local:%d %b %H:%M})  "{preview}"'
        )


log = logging.getLogger("kiakia.cli")

_PRIORITY_ICON = {Priority.URGENT: "🔴", Priority.HIGH: "🟠", Priority.NORMAL: "🔵", Priority.LOW: "⚪"}


def _print_triage(t: Triage) -> None:
    d = t.decision
    print(
        f"  {_PRIORITY_ICON[d.priority]} #{t.conversation_id:<5} {d.priority.value:7} {d.reason}", flush=True
    )


def cmd_triage(args: argparse.Namespace) -> None:
    """The triage agent: priority + a suggested reply for waiting chats. It never sends anything."""
    settings = load_settings(require_telegram=False)
    if not args.watch:
        with app(settings) as services:
            stats = services.triage_waiting().run(limit=args.limit, on_triaged=_print_triage)
        print(
            f"Triaged {stats.triaged} conversation(s), {stats.failed} failed. "
            "The suggested replies wait for you in the inbox."
        )
        return
    print(
        f"🧭 Triage agent watching for waiting customers every {args.every} s (Ctrl+C to stop)…", flush=True
    )
    delay = float(args.every)
    with ExitStack() as connection:

        def fresh_pass() -> TriageWaiting:
            connection.close()  # a dead database connection is replaced, not reused
            return connection.enter_context(app(settings)).triage_waiting()

        try:
            triage = fresh_pass()
            while True:
                try:
                    triage.run(limit=args.limit, on_triaged=_print_triage)
                    delay = float(args.every)
                except AgentUnavailable as exc:
                    delay = min(300.0, delay * 2)  # e.g. no API key or rate limited: back off
                    print(f"⚠ {exc} Retrying in {delay:.0f} s.", file=sys.stderr, flush=True)
                except Exception as exc:
                    # A database problem, or anything unexpected (review ERR-9): never stop for good.
                    delay = min(60.0, delay * 2)
                    if isinstance(exc, StorageUnavailable):
                        print(
                            f"⚠ Database problem ({exc}); retrying in {delay:.0f} s.",
                            file=sys.stderr,
                            flush=True,
                        )
                    else:
                        log.exception("Unexpected error in the triage agent; retrying in %.0f s", delay)
                    time.sleep(delay)
                    try:
                        triage = fresh_pass()
                    except Exception as again:
                        print(f"⚠ Still can't start a pass ({again}).", file=sys.stderr, flush=True)
                    continue
                time.sleep(delay)
        except KeyboardInterrupt:
            print("\nStopped the triage agent.")


def cmd_stats(args: argparse.Namespace) -> None:
    with app(load_settings(require_telegram=False)) as services:
        st = services.get_inbox_stats().run()
    print(f"Contacts: {st.contacts}   Conversations: {st.conversations}   Messages: {st.messages}")
    for kind, n in st.by_kind.items():
        print(f"  {kind.value:9} {n}")


def agent_label(settings: Settings) -> str:
    """Which triage agent this setup uses, in words for start.sh (review ARC-14)."""
    agent = default_agent(settings)
    if agent is None:
        return "off"
    if not agent.paid:
        return "free rule-based agent, offline"
    if not getattr(agent, "has_credentials", True):
        return f"{agent.name}: not signed in, run `ant auth login` or set ANTHROPIC_API_KEY"
    return f"Claude ({agent.name})"


def cmd_start_env(args: argparse.Namespace) -> None:
    """What scripts/start.sh needs from the settings, as shell-quoted lines it can `eval` safely.

    start.sh used to `source .env`, which runs the file as shell code: a $ or a backtick in a
    password was executed (review ARC-14). Now Python reads and checks .env, and the values come
    back quoted. Only these few are printed, and none are exported to child processes.
    """
    settings = load_settings(require_telegram=False)
    if args.demo:
        settings = settings.model_copy(update={"demo_mode": True, "db_name": "kiakia_demo"})
    values = {
        "POSTGRES_USER": settings.db_user,
        "POSTGRES_PASSWORD": settings.db_password.get_secret_value(),
        "POSTGRES_DB": settings.db_name,
        "POSTGRES_PORT": str(settings.db_port),
        "EMAIL_ADDRESS": settings.email_address,
        "KIAKIA_AGENT": agent_label(settings),
    }
    for name, value in values.items():
        print(f"{name}={shlex.quote(value)}")


def cmd_secure_data(args: argparse.Namespace) -> None:
    """Idempotent; scripts/start.sh runs it on every start (ADR 0014)."""
    settings = load_settings(require_telegram=False)
    with app(settings) as services:
        encrypted = services.store.encrypt_existing()
        purged = services.store.purge_expired(settings.dead_letter_days, settings.run_history_days)
    print(
        f"🔐 {encrypted} customer record(s) newly encrypted; expired records deleted: "
        + ", ".join(f"{n} {table}" for table, n in purged.items())
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="kiakia", description="Kiakia: every customer, answered fast.")
    parser.add_argument("-v", "--verbose", action="store_true", help="show debug logs")
    sub = parser.add_subparsers(dest="command", required=True)
    p_import = sub.add_parser("import", help="fetch new messages and store them")
    p_import.add_argument("--limit", type=int, default=None, help="stop after N updates (start small)")
    p_import.add_argument("--channel", choices=IMPORT_CHANNELS, default="telegram")
    p_import.set_defaults(func=cmd_import)
    p_watch = sub.add_parser("watch", help="keep importing new messages live (Ctrl+C to stop)")
    p_watch.add_argument("--channel", choices=IMPORT_CHANNELS, default="telegram")
    p_watch.set_defaults(func=cmd_watch)
    sub.add_parser("waiting", help="customers still waiting for a reply").set_defaults(func=cmd_waiting)
    p_triage = sub.add_parser("triage", help="triage agent: prioritise waiting chats and draft replies")
    p_triage.add_argument("--watch", action="store_true", help="keep running as new messages arrive")
    p_triage.add_argument("--every", type=int, default=15, choices=range(5, 3601), metavar="SECONDS")
    p_triage.add_argument("--limit", type=int, default=20, help="at most N conversations per pass")
    p_triage.set_defaults(func=cmd_triage)
    sub.add_parser("seed-demo", help="demo mode only: reset + fill the demo database").set_defaults(
        func=cmd_seed_demo
    )
    sub.add_parser("stats", help="what's in the database").set_defaults(func=cmd_stats)
    p_env = sub.add_parser("start-env", help="for scripts/start.sh: checked settings as shell-quoted lines")
    p_env.add_argument("--demo", action="store_true")
    p_env.set_defaults(func=cmd_start_env)
    sub.add_parser(
        "secure-data", help="encrypt details stored before ADR 0014 and delete expired records"
    ).set_defaults(func=cmd_secure_data)
    args = parser.parse_args(argv)

    setup_logging(logging.DEBUG if args.verbose else logging.INFO)  # redacts customer details (SEC-10)
    logging.getLogger("urllib3").setLevel(logging.WARNING)  # its debug logs would show URLs (token!)
    try:
        args.func(args)
    except (KiakiaError, ConfigError) as exc:
        print(f"Error: {exc}", file=sys.stderr)  # clear message, no stack trace, no secrets
        # 2 = retrying can't help (bad settings, a refused token or password): start.sh then stops
        # restarting it. 1 = maybe temporary: start.sh starts it again (review ERR-9).
        return 2 if isinstance(exc, (ConfigError, SourceRejectedRequest)) else 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""Use case: keep importing new messages, live ("kiakia watch").

Each cycle runs ImportMessages with long polling, so it waits quietly until a message
arrives. If the channel or the database has a problem, it waits a little (5 s, 10 s,
20 s … up to 60 s) and tries again, instead of crashing. After a database problem it also
asks for a fresh connection (`reconnect`), because the old one is dead. An unexpected error
(a bug, an odd message) is logged and treated the same way. Only a bad token stops it, because
retrying can't fix that.
"""

import logging
from collections.abc import Callable
from dataclasses import dataclass

from kiakia.domain.errors import KiakiaError, SourceRejectedRequest, StorageUnavailable

from .import_messages import ImportMessages

log = logging.getLogger(__name__)


@dataclass
class WatchStats:
    cycles: int = 0
    saved: int = 0
    errors: int = 0


class WatchMessages:
    def __init__(
        self,
        importer: ImportMessages,
        sleep: Callable[[float], None],
        base_backoff: float = 5.0,
        max_backoff: float = 60.0,
        reconnect: Callable[[], ImportMessages] | None = None,
    ):
        self.importer = importer
        self.reconnect = reconnect
        self.sleep = sleep
        self.base_backoff = base_backoff
        self.max_backoff = max_backoff

    def run(self, max_cycles: int | None = None, on_saved: Callable[[int], None] | None = None) -> WatchStats:
        stats = WatchStats()
        failures = 0
        while max_cycles is None or stats.cycles < max_cycles:
            stats.cycles += 1
            try:
                summary = self.importer.run(record_empty=False)
            except SourceRejectedRequest as exc:
                if "409" not in str(exc) and "Conflict" not in str(exc):
                    raise  # e.g. a wrong bot token: retrying won't help
                # 409 = another `import` is polling Telegram at the same time; wait and retry.
                log.warning("Another import is running at the same time; retrying shortly")
                failures += 1
                stats.errors += 1
                self.sleep(self.base_backoff)
                continue
            except Exception as exc:
                # Anything else, even a bug or an odd message, must not stop the watcher for good
                # (review ERR-9): log it, wait, start again on a fresh connection.
                failures += 1
                stats.errors += 1
                delay = min(self.max_backoff, self.base_backoff * 2 ** (failures - 1))
                if isinstance(exc, KiakiaError):
                    log.warning("Import problem (%s); retrying in %.0f s", exc, delay)
                else:
                    log.exception("Unexpected error while importing; retrying in %.0f s", delay)
                self.sleep(delay)
                fresh_connection = isinstance(exc, StorageUnavailable) or not isinstance(exc, KiakiaError)
                if fresh_connection and self.reconnect is not None:
                    try:
                        self.importer = self.reconnect()  # the old connection may be dead or broken
                    except Exception as again:
                        log.warning("Couldn't reconnect yet (%s)", again)
                continue
            failures = 0
            if summary.saved:
                stats.saved += summary.saved
                if on_saved:
                    on_saved(summary.saved)
        return stats

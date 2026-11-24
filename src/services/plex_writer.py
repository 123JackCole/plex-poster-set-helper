"""One shared gate for every write this app sends to Plex.

Why: uploads and label edits from several worker threads used to hit Plex
back to back (several PUTs per second). That locked the Plex database
("Waited over 10 seconds for a busy database") and broke playback.

The gate:
- lets one write through at a time, at most one per `interval` seconds;
- retries a write that failed because Plex was busy (HTTP 500/503 or
  "busy database"), backing off 5 s, 15 s, 45 s, then gives up on that item;
- in dry-run mode, counts what would have been written and sends nothing;
- keeps counters for the end-of-run summary.
"""

import threading
import time
from collections import Counter

from ..core.logger import get_logger

BACKOFF_SECONDS = (5, 15, 45)


def _is_busy_error(exc: Exception) -> bool:
    text = str(exc).lower()
    return "busy database" in text or "(500)" in text or "(503)" in text or "timed out" in text


class PlexWriteGate:
    """Serialise and pace Plex writes across threads."""

    def __init__(self, interval: float = 1.0, dry_run: bool = False):
        self.interval = max(0.0, float(interval or 0))
        self.dry_run = dry_run
        self.stats = Counter()
        self._lock = threading.Lock()
        self._last_write = 0.0
        self.logger = get_logger()

    def write(self, kind: str, description: str, func, *args, **kwargs):
        """Run one Plex write through the gate.

        Args:
            kind: Counter name, e.g. "upload" or "label".
            description: Human-readable target, for the log.
            func: The plexapi call that writes.

        Returns:
            The call's result, or None in dry-run mode.

        Raises:
            The last exception if the write still fails after the retries,
            or at once for errors that are not "Plex is busy".
        """
        if self.dry_run:
            self.stats[f"would_{kind}"] += 1
            self.logger.debug(f"DRY-RUN would {kind}: {description}")
            return None

        last_exc = None
        for attempt in range(len(BACKOFF_SECONDS) + 1):
            if attempt:
                delay = BACKOFF_SECONDS[attempt - 1]
                self.stats["retries"] += 1
                self.logger.warning(f"Plex busy, retry {attempt}/{len(BACKOFF_SECONDS)} in {delay}s: {kind} {description}")
                time.sleep(delay)
            with self._lock:
                wait = self._last_write + self.interval - time.monotonic()
                if wait > 0:
                    time.sleep(wait)
                try:
                    result = func(*args, **kwargs)
                    self.stats[kind] += 1
                    self.stats["plex_writes"] += 1
                    return result
                except Exception as exc:  # noqa: BLE001 - classify below
                    last_exc = exc
                    if not _is_busy_error(exc):
                        self.stats[f"{kind}_errors"] += 1
                        raise
                    self.stats["busy_errors"] += 1
                finally:
                    self._last_write = time.monotonic()
        self.stats["gave_up"] += 1
        self.logger.error(f"Gave up after {len(BACKOFF_SECONDS)} retries: {kind} {description}: {last_exc}")
        raise last_exc

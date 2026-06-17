"""Standard-library ``logging`` integration for WardenPoint.

Attach :class:`WardenPointHandler` to any logger and error-level records get
paged through WardenPoint — phone call, Telegram voice, escalation chain, the
lot — with one line of setup::

    import logging
    from wardenpoint import WardenPointHandler

    logging.getLogger().addHandler(WardenPointHandler(group="oncall"))

    logging.error("payments DB is down")        # -> pages on-call

The handler is built to be invisible to the host application:

* **Non-blocking** — each record is handed to a background worker thread; the
  ``logging`` call returns immediately. The queue is bounded, so a delivery
  backlog drops records instead of growing without limit or stalling your app.
  Dropped-record counts ride along on the next successful alert.
* **Throttled** — the same error pages at most once per ``throttle_window``
  seconds, with the suppressed-repeat count attached to the next alert. Dedup
  keys on the message *template* (``record.msg``), so it works best with
  ``%``-style logging (``log.error("user %s failed", uid)``); pre-formatted
  f-strings are each unique and therefore not deduplicated.
* **Self-contained** — it never raises into your code, delivery failures go to
  ``stderr``, and it ignores its own and the HTTP client's log records so a
  failed delivery can't trigger a feedback loop. The throttle table is bounded.
"""

from __future__ import annotations

import atexit
import logging
import queue
import sys
import threading
import time
import traceback as _tb
from typing import Any, Optional

from .client import WardenPoint

# A delivery failure must not re-enter emit() and loop, so we never page on
# records coming from our own stack or the HTTP client.
_IGNORED_ROOTS = frozenset(
    {"wardenpoint", "httpx", "httpcore", "urllib3", "asyncio"}
)

# logging level -> WardenPoint priority (low | normal | high | critical)
_DEFAULT_PRIORITY_MAP = {
    logging.CRITICAL: "critical",
    logging.ERROR: "high",
    logging.WARNING: "normal",
    logging.INFO: "low",
    logging.DEBUG: "low",
}

_MESSAGE_MAX = 4096


class WardenPointHandler(logging.Handler):
    """A :class:`logging.Handler` that pages on-call through WardenPoint.

    Args:
        recipient: Recipient UUID or exact name to page. Mutually exclusive
            with ``group``; exactly one is required.
        group: Recipient-group UUID to page.
        api_key / base_url: Forwarded to a new :class:`WardenPoint` client when
            ``client`` is not supplied. ``api_key`` falls back to
            ``WARDENPOINT_API_KEY``.
        client: Reuse an existing :class:`WardenPoint` client instead of
            building one.
        level: Minimum level to page on (default :data:`logging.ERROR`).
        priority_map: Override the level→priority mapping.
        throttle_window: Seconds during which an identical error pages only
            once. ``0`` disables throttling.
        include_traceback: Attach the formatted traceback when the record
            carries ``exc_info``.
        queue_size: Bounded background-queue capacity; excess records are
            dropped (and counted) rather than blocking the logging call.
        seen_max: Cap on the throttle table; stale entries are evicted first.
        timeout: Per-request timeout for an owned client.
    """

    def __init__(
        self,
        *,
        recipient: Optional[str] = None,
        group: Optional[str] = None,
        api_key: Optional[str] = None,
        base_url: Optional[str] = None,
        client: Optional[WardenPoint] = None,
        level: int = logging.ERROR,
        priority_map: Optional[dict] = None,
        throttle_window: float = 300.0,
        include_traceback: bool = True,
        queue_size: int = 1000,
        seen_max: int = 4096,
        timeout: float = 10.0,
    ) -> None:
        super().__init__(level=level)
        if bool(recipient) == bool(group):
            raise ValueError(
                "WardenPointHandler requires exactly one of recipient= or group="
            )
        self._recipient = recipient
        self._group = group
        self._client = client or WardenPoint(
            api_key=api_key, base_url=base_url, timeout=timeout
        )
        self._owns_client = client is None
        self._client_timeout = float(timeout)
        self._priority_map = dict(priority_map or _DEFAULT_PRIORITY_MAP)
        self._throttle_window = float(throttle_window)
        self._include_tb = include_traceback
        self._seen_max = max(1, seen_max)

        # A misconfigured pager is the worst failure mode for this product, so
        # surface it loudly once instead of failing silently per record. The
        # "wardenpoint" logger is in _IGNORED_ROOTS, so this can't re-page.
        if self._owns_client and not self._client.api_key:
            logging.getLogger("wardenpoint").warning(
                "WardenPointHandler has no API key (pass api_key= or set "
                "WARDENPOINT_API_KEY); alerts will fail until it is configured."
            )

        self._seen: dict[Any, tuple[float, int]] = {}
        self._lock = threading.Lock()  # guards _seen and _dropped
        self._dropped = 0
        self._queue: "queue.Queue[Any]" = queue.Queue(maxsize=max(1, queue_size))
        self._stop = threading.Event()

        self._worker = threading.Thread(
            target=self._run, name="wardenpoint-logging", daemon=True
        )
        self._worker.start()
        atexit.register(self.close)

    # -- logging.Handler API ----------------------------------------------

    def emit(self, record: logging.LogRecord) -> None:
        try:
            if _root_of(record.name) in _IGNORED_ROOTS:
                return
            suppressed = self._throttle(record)
            if suppressed is None:
                return  # identical error already paged within the window

            priority = self._priority(record.levelno)
            with self._lock:
                dropped, self._dropped = self._dropped, 0
            # Format eagerly so we never hold the LogRecord (and its exc_info →
            # frame locals) on the queue; only primitives travel to the worker.
            message = self._format(record, suppressed, dropped)
            try:
                self._queue.put_nowait((record.name, message, priority))
            except queue.Full:
                with self._lock:
                    self._dropped += dropped + 1  # restore + count this one
        except Exception:  # logging handlers must never raise into the app
            self.handleError(record)

    def close(self) -> None:
        if self._stop.is_set():
            return
        self._stop.set()
        # Best-effort drain: the worker keeps sending until the queue empties,
        # bounded so a stuck delivery can't hang interpreter shutdown.
        self._worker.join(timeout=max(self._client_timeout, 5.0) + 1.0)
        if self._owns_client:
            try:
                self._client.close()
            except Exception:  # pragma: no cover
                pass
        super().close()

    # -- internals ---------------------------------------------------------

    def _throttle(self, record: logging.LogRecord) -> Optional[int]:
        """Return the suppressed-repeat count to report, or ``None`` to drop.

        Keyed on the unformatted message template (``record.msg``) so the same
        ``%``-style error dedups even when its interpolated arguments differ.
        """
        if self._throttle_window <= 0:
            return 0
        exc_type = (
            record.exc_info[0].__name__
            if record.exc_info and record.exc_info[0]
            else ""
        )
        fingerprint = (record.name, record.levelno, str(record.msg), exc_type)
        now = time.monotonic()
        with self._lock:
            prev = self._seen.get(fingerprint)
            if prev and now - prev[0] < self._throttle_window:
                self._seen[fingerprint] = (prev[0], prev[1] + 1)
                return None
            suppressed = prev[1] if prev else 0
            self._evict(now)
            self._seen[fingerprint] = (now, 0)
            return suppressed

    def _evict(self, now: float) -> None:
        """Bound the throttle table — caller holds ``self._lock``."""
        if len(self._seen) < self._seen_max:
            return
        cutoff = now - self._throttle_window
        # Stale entries can never dedup again, so drop them first.
        self._seen = {k: v for k, v in self._seen.items() if v[0] >= cutoff}
        while len(self._seen) >= self._seen_max:
            oldest = min(self._seen, key=lambda k: self._seen[k][0])
            del self._seen[oldest]

    def _priority(self, levelno: int) -> str:
        if levelno in self._priority_map:
            return self._priority_map[levelno]
        chosen = "high"
        for lvl in sorted(self._priority_map):
            if lvl <= levelno:
                chosen = self._priority_map[lvl]
        return chosen

    def _format(self, record: logging.LogRecord, suppressed: int, dropped: int) -> str:
        parts = [
            f"[{record.levelname}] {record.getMessage()}",
            "",
            f"Logger: {record.name}",
        ]
        if self._include_tb and record.exc_info and record.exc_info[0]:
            parts += ["", "".join(_tb.format_exception(*record.exc_info)).rstrip()]
        if suppressed:
            parts += [
                "",
                f"(+{suppressed} more of this error in the last "
                f"{int(self._throttle_window)}s)",
            ]
        if dropped:
            parts += ["", f"(+{dropped} record(s) dropped — delivery backlog)"]
        return "\n".join(parts)[:_MESSAGE_MAX]

    def _run(self) -> None:
        while True:
            try:
                item = self._queue.get(timeout=0.5)
            except queue.Empty:
                if self._stop.is_set():
                    return
                continue
            try:
                logger_name, message, priority = item
                try:
                    if self._group:
                        self._client.alerts.send_to_group(
                            group=self._group, message=message, priority=priority
                        )
                    else:
                        self._client.alerts.send(
                            recipient=self._recipient, message=message, priority=priority
                        )
                except Exception:
                    _report_delivery_error(logger_name)
            finally:
                self._queue.task_done()


def _root_of(name: Optional[str]) -> str:
    return (name or "").split(".", 1)[0]


def _report_delivery_error(logger_name: str) -> None:
    """Surface a worker delivery failure on stderr without using ``logging``.

    Mirrors :meth:`logging.Handler.handleError` (which we can't call from the
    worker — we deliberately don't carry the record) but routes nowhere near
    ``logging`` so a delivery failure can never feed back into ``emit()``.
    """
    if not logging.raiseExceptions or sys.stderr is None:  # pragma: no cover
        return
    try:
        sys.stderr.write(
            f"--- WardenPointHandler: failed to deliver alert "
            f"(from {logger_name!r}) ---\n"
        )
        _tb.print_exc(file=sys.stderr)
    except Exception:  # pragma: no cover - stderr itself is broken
        pass

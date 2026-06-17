import logging

import pytest

from wardenpoint import WardenPointHandler


class _FakeAlerts:
    def __init__(self, fail=False):
        self.calls = []
        self._fail = fail

    def send(self, *, recipient, message, priority=None):
        if self._fail:
            raise RuntimeError("delivery boom")
        self.calls.append(("recipient", recipient, message, priority))

    def send_to_group(self, *, group, message, priority=None):
        if self._fail:
            raise RuntimeError("delivery boom")
        self.calls.append(("group", group, message, priority))


class _FakeClient:
    def __init__(self, fail=False):
        self.alerts = _FakeAlerts(fail=fail)

    def close(self):
        pass


def _handler(logger_name, **kwargs):
    """Build a handler on a fresh, isolated logger and return both."""
    client = kwargs.pop("client", None) or _FakeClient()
    kwargs.setdefault("group", "g-uuid")
    h = WardenPointHandler(client=client, **kwargs)
    logger = logging.getLogger(logger_name)
    logger.handlers = []
    logger.addHandler(h)
    logger.setLevel(logging.DEBUG)
    logger.propagate = False
    return logger, h, client


def test_requires_exactly_one_target():
    with pytest.raises(ValueError):
        WardenPointHandler(client=_FakeClient())  # neither
    with pytest.raises(ValueError):
        WardenPointHandler(client=_FakeClient(), recipient="r", group="g")  # both


def test_pages_group_on_error():
    logger, h, client = _handler("t.group")
    try:
        logger.error("payments DB is down")
        h._queue.join()
    finally:
        h.close()
    assert len(client.alerts.calls) == 1
    kind, target, message, priority = client.alerts.calls[0]
    assert (kind, target, priority) == ("group", "g-uuid", "high")
    assert "payments DB is down" in message
    assert "Logger: t.group" in message


def test_pages_recipient():
    logger, h, client = _handler("t.recipient", group=None, recipient="Ops On-Call")
    try:
        logger.error("boom")
        h._queue.join()
    finally:
        h.close()
    assert client.alerts.calls[0][:2] == ("recipient", "Ops On-Call")


def test_below_handler_level_is_not_paged():
    logger, h, client = _handler("t.level")  # level defaults to ERROR
    try:
        logger.info("just fyi")
        logger.warning("hmm")
        h._queue.join()
    finally:
        h.close()
    assert client.alerts.calls == []


def test_throttles_duplicate_errors():
    logger, h, client = _handler("t.throttle", throttle_window=300)
    try:
        for _ in range(5):
            logger.error("flapping %s", "db")  # same template -> one fingerprint
        h._queue.join()
    finally:
        h.close()
    assert len(client.alerts.calls) == 1


def test_throttle_window_zero_disables_dedup():
    logger, h, client = _handler("t.nothrottle", throttle_window=0)
    try:
        for _ in range(3):
            logger.error("repeat")
        h._queue.join()
    finally:
        h.close()
    assert len(client.alerts.calls) == 3


def test_ignores_internal_loggers_no_feedback_loop():
    logger, h, client = _handler("wardenpoint.internal")
    try:
        logger.error("a delivery failure logged this")
        h._queue.join()
    finally:
        h.close()
    assert client.alerts.calls == []


def test_includes_traceback_when_exc_info():
    logger, h, client = _handler("t.tb")
    try:
        try:
            raise ValueError("kaboom")
        except ValueError:
            logger.error("handler failed", exc_info=True)
        h._queue.join()
    finally:
        h.close()
    message = client.alerts.calls[0][2]
    assert "Traceback" in message
    assert "ValueError: kaboom" in message


def test_priority_mapping():
    logger, h, client = _handler("t.prio")
    try:
        logger.critical("the building is on fire")
        h._queue.join()
    finally:
        h.close()
    assert client.alerts.calls[0][3] == "critical"


def test_delivery_failure_never_raises_into_app():
    logger, h, _ = _handler("t.fail", client=_FakeClient(fail=True))
    try:
        # Must not raise even though the worker's send() throws.
        logger.error("boom")
        h._queue.join()
    finally:
        h.close()


def test_delivery_failure_reported_on_stderr(capsys):
    logger, h, _ = _handler("t.failerr", client=_FakeClient(fail=True))
    try:
        logger.error("boom")
        h._queue.join()
    finally:
        h.close()
    err = capsys.readouterr().err
    # Surfaced on stderr, never back through logging (no feedback loop).
    assert "WardenPointHandler: failed to deliver alert" in err
    assert "t.failerr" in err


def test_dropped_count_surfaced_on_next_alert():
    logger, h, client = _handler("t.dropped")
    try:
        # Simulate a prior delivery backlog that shed records.
        h._dropped = 5
        logger.error("after a backlog")
        h._queue.join()
    finally:
        h.close()
    assert "5 record(s) dropped" in client.alerts.calls[0][2]


def test_suppressed_count_surfaced_after_window(monkeypatch):
    import wardenpoint.logging as wlog

    clock = [1000.0]
    monkeypatch.setattr(wlog.time, "monotonic", lambda: clock[0])

    logger, h, client = _handler("t.supp", throttle_window=300)
    try:
        logger.error("flap %s", "a")  # paged, count resets to 0
        logger.error("flap %s", "b")  # within window -> suppressed (+1)
        logger.error("flap %s", "c")  # within window -> suppressed (+1)
        clock[0] += 301               # window elapses
        logger.error("flap %s", "d")  # paged again, carries the suppressed count
        h._queue.join()
    finally:
        h.close()
    assert len(client.alerts.calls) == 2
    assert "+2 more of this error" in client.alerts.calls[1][2]


def test_seen_table_is_bounded(monkeypatch):
    import wardenpoint.logging as wlog

    clock = [1000.0]
    monkeypatch.setattr(wlog.time, "monotonic", lambda: clock[0])

    logger, h, client = _handler("t.bound", throttle_window=300, seen_max=8)
    try:
        # Far more distinct fingerprints than seen_max, all within the window
        # (clock frozen) so eviction must fall back to dropping the oldest.
        for i in range(100):
            logger.error("unique error number %d", i)
        h._queue.join()
    finally:
        h.close()
    assert len(h._seen) <= h._seen_max


def test_warns_once_when_owned_client_has_no_api_key(monkeypatch, caplog):
    monkeypatch.delenv("WARDENPOINT_API_KEY", raising=False)
    with caplog.at_level(logging.WARNING, logger="wardenpoint"):
        h = WardenPointHandler(group="g-uuid")  # owns the client, no key
    h.close()
    assert any("no API key" in r.getMessage() for r in caplog.records)

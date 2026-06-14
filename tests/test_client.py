import json

import httpx
import pytest
import respx

from wardenpoint import APIError, WardenPoint, WardenPointError

BASE = "https://api.test/api/v1"
UUID = "a1a986ad-ae0c-4e0b-b485-6b3e608950cf"


def _client():
    return WardenPoint(api_key="test-key", base_url=BASE)


@respx.mock
def test_send_alert_by_uuid():
    route = respx.post(f"{BASE}/notifications/send").mock(
        return_value=httpx.Response(202, json={"id": "n1", "status": "queued"})
    )
    res = _client().alerts.send(recipient=UUID, message="boom", priority="high")

    assert res["id"] == "n1"
    req = route.calls.last.request
    assert req.headers["authorization"] == "Bearer test-key"
    assert json.loads(req.content) == {
        "recipient_uuid": UUID,
        "message": "boom",
        "priority": "high",
    }


@respx.mock
def test_send_resolves_name_to_uuid():
    respx.get(f"{BASE}/recipients?per_page=200").mock(
        return_value=httpx.Response(200, json={"data": [{"uuid": "u1", "name": "Ops On-Call"}]})
    )
    send = respx.post(f"{BASE}/notifications/send").mock(
        return_value=httpx.Response(202, json={"id": "n2"})
    )
    res = _client().alerts.send(recipient="ops on-call", message="x")

    assert res["id"] == "n2"
    assert json.loads(send.calls.last.request.content)["recipient_uuid"] == "u1"


@respx.mock
def test_api_error_mapping():
    respx.post(f"{BASE}/notifications/send").mock(
        return_value=httpx.Response(422, json={"error": "Validation", "message": "bad"})
    )
    with pytest.raises(APIError) as ei:
        _client().alerts.send(recipient=UUID, message="x")
    assert ei.value.status == 422
    assert ei.value.message == "Validation"


def test_invalid_priority():
    with pytest.raises(WardenPointError):
        _client().alerts.send(recipient=UUID, message="x", priority="urgent")


def test_missing_api_key(monkeypatch):
    monkeypatch.delenv("WARDENPOINT_API_KEY", raising=False)
    wp = WardenPoint(base_url=BASE)
    with pytest.raises(WardenPointError):
        wp.alerts.list()


@respx.mock
def test_guard_pages_then_reraises():
    route = respx.post(f"{BASE}/notifications/send-to-group").mock(
        return_value=httpx.Response(202, json={"id": "g1"})
    )
    wp = _client()
    with pytest.raises(ValueError):
        with wp.guard(group="sre-group", title="nightly job"):
            raise ValueError("kaboom")

    assert route.called
    body = json.loads(route.calls.last.request.content)
    assert body["group_uuid"] == "sre-group"
    assert body["priority"] == "critical"
    assert "kaboom" in body["message"]
    assert "nightly job" in body["message"]


@respx.mock
def test_on_failure_decorator():
    route = respx.post(f"{BASE}/notifications/send").mock(
        return_value=httpx.Response(202, json={"id": "n3"})
    )
    wp = _client()

    @wp.on_failure(to=UUID, priority="high")
    def job():
        raise RuntimeError("dead")

    with pytest.raises(RuntimeError):
        job()
    assert route.called
    assert json.loads(route.calls.last.request.content)["priority"] == "high"


@respx.mock
def test_health_needs_no_key(monkeypatch):
    monkeypatch.delenv("WARDENPOINT_API_KEY", raising=False)
    respx.get(f"{BASE}/health").mock(
        return_value=httpx.Response(200, json={"status": "healthy"})
    )
    assert WardenPoint(base_url=BASE).health()["status"] == "healthy"


@respx.mock
def test_resolve_name_not_found_raises():
    respx.get(f"{BASE}/recipients").mock(
        return_value=httpx.Response(200, json={"data": [{"uuid": "u1", "name": "Ops"}]})
    )
    with pytest.raises(WardenPointError):
        _client().alerts.send(recipient="nobody", message="x")


@respx.mock
def test_uuid_passthrough_skips_recipient_list():
    # No /recipients route is mocked; respx raises on any unmocked call, so a UUID
    # that triggered a list lookup would blow up this test.
    send = respx.post(f"{BASE}/notifications/send").mock(
        return_value=httpx.Response(202, json={"id": "n1"})
    )
    _client().alerts.send(recipient=UUID, message="x")
    assert json.loads(send.calls.last.request.content)["recipient_uuid"] == UUID


def test_uuid_regex_rejects_trailing_newline():
    respx_block = respx.mock()
    with respx_block:
        respx_block.get(f"{BASE}/recipients").mock(
            return_value=httpx.Response(200, json={"data": []})
        )
        # A UUID-shaped string with a trailing newline must NOT pass through as a
        # UUID; it falls into name resolution and fails to match.
        with pytest.raises(WardenPointError):
            _client().recipients.resolve(UUID + "\n")


@respx.mock
def test_api_error_non_json_body():
    respx.get(f"{BASE}/notifications").mock(
        return_value=httpx.Response(502, text="<html>bad gateway</html>")
    )
    with pytest.raises(APIError) as ei:
        _client().alerts.list()
    assert ei.value.status == 502
    assert ei.value.message == ""
    assert "bad gateway" in ei.value.body


@respx.mock
def test_template_fire():
    route = respx.post(f"{BASE}/notifications/from-template/disk-full").mock(
        return_value=httpx.Response(202, json={"id": "t1"})
    )
    _client().templates.fire(
        "disk-full", vars={"host": "web-3"}, override={"priority": "high"}
    )
    body = json.loads(route.calls.last.request.content)
    assert body == {"vars": {"host": "web-3"}, "override": {"priority": "high"}}


@respx.mock
def test_acknowledge_and_cancel():
    ack = respx.post(f"{BASE}/notifications/{UUID}/acknowledge").mock(
        return_value=httpx.Response(200, json={"success": True})
    )
    cancel = respx.post(f"{BASE}/notifications/{UUID}/cancel").mock(
        return_value=httpx.Response(200, json={"success": True})
    )
    _client().alerts.acknowledge(UUID)
    _client().alerts.cancel(UUID)
    assert ack.called and cancel.called


@respx.mock
def test_max_attempts_zero_is_sent():
    route = respx.post(f"{BASE}/notifications/send").mock(
        return_value=httpx.Response(202, json={"id": "n1"})
    )
    _client().alerts.send(recipient=UUID, message="x", max_attempts=0)
    assert json.loads(route.calls.last.request.content)["max_attempts"] == 0


@respx.mock
def test_base_url_trailing_slash_stripped():
    route = respx.get("https://api.test/api/v1/health").mock(
        return_value=httpx.Response(200, json={"status": "healthy"})
    )
    WardenPoint(api_key="k", base_url="https://api.test/api/v1/").health()
    assert route.called


def test_on_failure_requires_target():
    with pytest.raises(WardenPointError):
        _client().on_failure()  # neither to= nor group= -> fail fast at decoration


@respx.mock
def test_guard_swallows_paging_failure_but_reraises(caplog):
    respx.post(f"{BASE}/notifications/send").mock(
        return_value=httpx.Response(500, text="boom")
    )
    wp = _client()
    with caplog.at_level("WARNING", logger="wardenpoint"):
        with pytest.raises(ValueError):
            with wp.guard(to=UUID, title="job"):
                raise ValueError("real error")
    assert any("failed to deliver alert" in r.message for r in caplog.records)

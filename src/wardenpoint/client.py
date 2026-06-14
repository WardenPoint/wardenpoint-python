"""WardenPoint API client.

Synchronous client for the WardenPoint REST API (https://wardenpoint.com/api/v1).
Authenticates with a company API key via the ``Authorization: Bearer`` header.
"""

from __future__ import annotations

import functools
import logging
import os
import re
import traceback
from contextlib import contextmanager
from typing import Any, Callable, Iterator, Optional

import httpx

from ._version import __version__
from .errors import APIError, WardenPointError

DEFAULT_BASE_URL = "https://wardenpoint.com/api/v1"
_PRIORITIES = {"low", "normal", "high", "critical"}
_MESSAGE_MAX = 4096
_UUID_RE = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)

logger = logging.getLogger("wardenpoint")


def _check_priority(priority: Optional[str]) -> None:
    if priority is not None and priority not in _PRIORITIES:
        raise WardenPointError(
            f"invalid priority {priority!r} (allowed: low, normal, high, critical)"
        )


class WardenPoint:
    """Entry point for the WardenPoint SDK.

    Args:
        api_key: API key. Falls back to ``WARDENPOINT_API_KEY``.
        base_url: API base URL. Falls back to ``WARDENPOINT_BASE_URL`` then the
            production default.
        timeout: Per-request timeout in seconds.
        verify: TLS verification. Set ``False`` only for self-hosted/staging
            endpoints with self-signed certificates.
    """

    def __init__(
        self,
        api_key: Optional[str] = None,
        *,
        base_url: Optional[str] = None,
        timeout: float = 30.0,
        verify: bool = True,
    ) -> None:
        self.api_key = api_key or os.environ.get("WARDENPOINT_API_KEY")
        self.base_url = (
            base_url or os.environ.get("WARDENPOINT_BASE_URL") or DEFAULT_BASE_URL
        ).rstrip("/")

        headers = {
            "Accept": "application/json",
            "User-Agent": f"wardenpoint-python/{__version__}",
        }
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"

        self._http = httpx.Client(
            base_url=self.base_url, timeout=timeout, verify=verify, headers=headers
        )

        self.alerts = Alerts(self)
        self.templates = Templates(self)
        self.recipients = Recipients(self)

    # -- transport ---------------------------------------------------------

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: Any = None,
        json: Any = None,
        auth: bool = True,
    ) -> Any:
        if auth and not self.api_key:
            raise WardenPointError(
                "API key required (pass api_key= or set WARDENPOINT_API_KEY)"
            )

        resp = self._http.request(method, path, params=params, json=json)

        if resp.status_code >= 400:
            message = ""
            try:
                payload = resp.json()
                message = payload.get("error") or payload.get("message") or ""
            except Exception:
                pass
            raise APIError(resp.status_code, message, resp.text)

        if not resp.content:
            return None
        try:
            return resp.json()
        except ValueError:
            return None

    def health(self) -> Any:
        """Ping the API (no authentication required)."""
        return self._request("GET", "/health", auth=False)

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> "WardenPoint":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    # -- ergonomics --------------------------------------------------------

    @contextmanager
    def guard(
        self,
        *,
        to: Optional[str] = None,
        group: Optional[str] = None,
        message: Optional[str] = None,
        title: Optional[str] = None,
        priority: str = "critical",
        reraise: bool = True,
    ) -> Iterator[None]:
        """Page on-call if the wrapped block raises.

        The alert carries the exception type, message and traceback. A failure
        to deliver the alert never masks the original exception.

        Example::

            with wp.guard(group="sre", title="nightly ETL"):
                run_etl()
        """
        _check_priority(priority)
        if not to and not group:
            raise WardenPointError("guard() requires either to= or group=")
        try:
            yield
        except Exception as exc:
            header = f"{title}: " if title else ""
            summary = message or f"{type(exc).__name__}: {exc}"
            body = f"{header}{summary}\n\n{traceback.format_exc()}"[:_MESSAGE_MAX]
            try:
                if group:
                    self.alerts.send_to_group(group=group, message=body, priority=priority)
                else:
                    self.alerts.send(recipient=to, message=body, priority=priority)
            except Exception as alert_exc:
                # Never let an alerting failure mask the real error, but do
                # surface it — a silently broken pager is worse than a noisy one.
                logger.warning(
                    "wardenpoint: failed to deliver alert from guard(): %r", alert_exc
                )
            if reraise:
                raise

    def on_failure(
        self,
        *,
        to: Optional[str] = None,
        group: Optional[str] = None,
        priority: str = "high",
        title: Optional[str] = None,
    ) -> Callable[[Callable], Callable]:
        """Decorator form of :meth:`guard` for functions/jobs."""
        if not to and not group:
            raise WardenPointError("on_failure() requires either to= or group=")

        def decorator(fn: Callable) -> Callable:
            @functools.wraps(fn)
            def wrapper(*args: Any, **kwargs: Any) -> Any:
                with self.guard(
                    to=to, group=group, priority=priority, title=title or fn.__name__
                ):
                    return fn(*args, **kwargs)

            return wrapper

        return decorator


class Alerts:
    def __init__(self, client: WardenPoint) -> None:
        self._c = client

    def send(
        self,
        *,
        recipient: str,
        message: str,
        priority: Optional[str] = None,
        max_attempts: Optional[int] = None,
    ) -> Any:
        """Send an alert to one recipient (UUID or exact name)."""
        _check_priority(priority)
        body: dict[str, Any] = {
            "recipient_uuid": self._c.recipients.resolve(recipient),
            "message": message,
        }
        if priority:
            body["priority"] = priority
        if max_attempts is not None:
            body["max_attempts"] = max_attempts
        return self._c._request("POST", "/notifications/send", json=body)

    def send_to_group(
        self, *, group: str, message: str, priority: Optional[str] = None
    ) -> Any:
        """Send an alert to every recipient in a group (group UUID)."""
        _check_priority(priority)
        body: dict[str, Any] = {"group_uuid": group, "message": message}
        if priority:
            body["priority"] = priority
        return self._c._request("POST", "/notifications/send-to-group", json=body)

    def status(self, notification_id: str) -> Any:
        return self._c._request("GET", f"/notifications/{notification_id}/status")

    def list(self) -> Any:
        return self._c._request("GET", "/notifications")

    def acknowledge(self, uuid: str) -> Any:
        return self._c._request("POST", f"/notifications/{uuid}/acknowledge")

    def cancel(self, uuid: str) -> Any:
        """Cancel a notification still in flight (before it is acknowledged)."""
        return self._c._request("POST", f"/notifications/{uuid}/cancel")


class Templates:
    def __init__(self, client: WardenPoint) -> None:
        self._c = client

    def fire(
        self,
        slug: str,
        *,
        vars: Optional[dict] = None,
        override: Optional[dict] = None,
    ) -> Any:
        """Fire a pre-configured alert template by slug."""
        body: dict[str, Any] = {}
        if vars:
            body["vars"] = vars
        if override:
            body["override"] = override
        return self._c._request(
            "POST", f"/notifications/from-template/{slug}", json=body
        )


class Recipients:
    def __init__(self, client: WardenPoint) -> None:
        self._c = client

    def list(self, *, per_page: int = 100) -> Any:
        return self._c._request("GET", "/recipients", params={"per_page": per_page})

    def resolve(self, ref: str) -> str:
        """Return a recipient UUID for a UUID (passthrough) or exact name.

        Name resolution scans a single page of up to 200 recipients; for larger
        directories pass a UUID directly.
        """
        if _UUID_RE.fullmatch(ref):
            return ref
        payload = self.list(per_page=200)
        items = payload.get("data", []) if isinstance(payload, dict) else (payload or [])
        for item in items:
            if str(item.get("name", "")).lower() == ref.lower():
                return str(item["uuid"])
        raise WardenPointError(
            f"no recipient matched {ref!r} (use a UUID or an exact name)"
        )

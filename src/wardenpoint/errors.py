"""Exception types raised by the WardenPoint SDK."""

from __future__ import annotations


class WardenPointError(Exception):
    """Base class for all SDK errors (config, resolution, validation)."""


class APIError(WardenPointError):
    """Raised for any non-2xx API response.

    Attributes:
        status: HTTP status code.
        message: Server-provided error message (``error``/``message`` field), if any.
        body: Raw response body.
    """

    def __init__(self, status: int, message: str = "", body: str = "") -> None:
        self.status = status
        self.message = message
        self.body = body
        super().__init__(f"API error {status}" + (f": {message}" if message else ""))

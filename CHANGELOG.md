# Changelog

The format follows [Keep a Changelog](https://keepachangelog.com/); the project
adheres to [Semantic Versioning](https://semver.org/).

## [Unreleased]

## [0.2.0] - 2026-06-17

### Added
- `WardenPointHandler` — a standard-library `logging.Handler` that pages
  on-call through WardenPoint on `ERROR`-level records (configurable). One line
  to wire up: `logging.getLogger().addHandler(WardenPointHandler(group="oncall"))`.
  Non-blocking (records go to a background worker thread over a bounded queue),
  throttled per error fingerprint (`throttle_window`, default 300s, with a
  suppressed-repeat count), and bulletproof — it never raises into the host
  application and ignores its own/HTTP-client log records to avoid feedback loops.

## [0.1.0] - 2026-06-15

### Added
- Initial SDK: `WardenPoint` client with `alerts.send` / `send_to_group`,
  `templates.fire`, `alerts.status` / `list` / `acknowledge` / `cancel`,
  `recipients.list`, and `health`.
- `guard()` context manager and `on_failure()` decorator that page on-call
  (with the exception + traceback) when wrapped code raises, then re-raise.
- Recipient `recipient=` accepts a UUID or an exact name (resolved via the API).
- Config via arguments or `WARDENPOINT_API_KEY` / `WARDENPOINT_BASE_URL`;
  `verify=False` for self-hosted/staging.
- `APIError` / `WardenPointError`.

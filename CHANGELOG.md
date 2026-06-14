# Changelog

The format follows [Keep a Changelog](https://keepachangelog.com/); the project
adheres to [Semantic Versioning](https://semver.org/).

## [Unreleased]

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

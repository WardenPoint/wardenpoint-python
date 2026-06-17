"""Get paged when your app logs an error — the one-line demo.

Wire WardenPoint into stdlib logging, then a normal ``logging.error(...)`` pages
on-call (phone call, Telegram voice, escalation chain — however that recipient
is configured).

Run it::

    export WARDENPOINT_API_KEY=wp_...
    python examples/log_pager.py "Ops On-Call"      # recipient name or UUID

Only ERROR and above page; INFO/WARNING are ignored by the handler's level.
The background worker is drained on exit, so the alert goes out even though the
script finishes immediately after logging.
"""

import logging
import sys

from wardenpoint import WardenPointHandler

target = sys.argv[1] if len(sys.argv) > 1 else "Ops On-Call"

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

# One line: every ERROR+ record now pages on-call through WardenPoint.
logging.getLogger().addHandler(
    WardenPointHandler(recipient=target)  # use group="<group-uuid>" for a rotation
)

logging.info("worker started — only ERROR and above will page on-call")

try:
    process_payment_batch()  # noqa: F821 — pretend this is your real job
except NameError:
    # Stand-in for a real failure so the demo actually pages someone.
    logging.error("payment batch worker crashed", exc_info=True)

logging.info("done — check your phone")

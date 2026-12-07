"""Constants shared by the worker and its container health check.

Kept free of heavy imports (metrics, redis) so ``python -m app healthcheck worker``
stays fast and side-effect free.
"""

from __future__ import annotations

import os
from pathlib import Path

HEARTBEAT_FILE = Path(os.environ.get("WORKER_HEARTBEAT_FILE", "/tmp/worker-heartbeat"))  # noqa: S108
LIVENESS_TTL_SECONDS = 30

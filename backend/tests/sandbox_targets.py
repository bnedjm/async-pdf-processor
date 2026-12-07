"""Top-level functions executed inside sandbox children by tests (must be importable)."""

from __future__ import annotations

import os
import signal
import time


def add(a: int, b: int) -> int:
    return a + b


def sleep_forever() -> None:
    while True:
        time.sleep(1)


def busy_loop() -> None:
    x = 0
    while True:
        x += 1


def allocate(mb: int) -> int:
    blob = bytearray(mb * 1024 * 1024)
    return len(blob)


def die() -> None:
    os.kill(os.getpid(), signal.SIGKILL)

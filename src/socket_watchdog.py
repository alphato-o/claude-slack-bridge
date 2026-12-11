"""
socket_watchdog.py: Exit the daemon when Slack Socket Mode stays down too long.

slack_bolt reconnects on its own, but it can get stuck: on 2026-09-24 the
session went stale and every reconnect attempt failed (TimeoutError, DNS
errors) for ~52 hours while the process stayed alive. Docker's
``restart: unless-stopped`` only acts when the process exits, so the bridge
was silently deaf until someone restarted it by hand.

This watchdog polls the Socket Mode client and, once it has been disconnected
for longer than the grace period, exits the process so Docker brings up a
fresh one.
"""

import asyncio
import logging
import os
import time
from typing import Awaitable, Callable

logger = logging.getLogger(__name__)

# Seconds of continuous disconnection before the daemon exits. Normal session
# rotations and network blips recover within ~30s, so 10 minutes is well clear
# of those while still bounding an outage.
DEFAULT_GRACE_SECONDS = int(os.environ.get("SOCKET_WATCHDOG_GRACE_SECONDS", "600"))
DEFAULT_INTERVAL_SECONDS = int(os.environ.get("SOCKET_WATCHDOG_INTERVAL_SECONDS", "30"))


def _hard_exit() -> None:
    logging.shutdown()
    # os._exit, not sys.exit: a SystemExit raised inside asyncio.gather would
    # wait on in-flight tasks, and those may be what is hanging.
    os._exit(1)


async def run_socket_watchdog(
    is_connected: Callable[[], Awaitable[bool]],
    grace_seconds: float = DEFAULT_GRACE_SECONDS,
    interval_seconds: float = DEFAULT_INTERVAL_SECONDS,
    clock: Callable[[], float] = time.monotonic,
    exit_fn: Callable[[], None] = _hard_exit,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> None:
    """Poll ``is_connected`` and call ``exit_fn`` after ``grace_seconds`` down.

    The grace period also covers startup, so a daemon that never manages to
    connect is restarted too.
    """
    last_ok = clock()
    was_down = False
    while True:
        await sleep(interval_seconds)
        try:
            ok = await is_connected()
        except Exception as exc:
            logger.warning("socket watchdog: connectivity check failed: %s", exc)
            ok = False

        now = clock()
        if ok:
            if was_down:
                logger.info("socket watchdog: Socket Mode reconnected after %.0fs down.", now - last_ok)
            last_ok = now
            was_down = False
            continue

        down_for = now - last_ok
        if not was_down:
            logger.warning("socket watchdog: Socket Mode disconnected; exiting if still down after %ds.", grace_seconds)
            was_down = True
        if down_for >= grace_seconds:
            logger.error(
                "socket watchdog: Socket Mode down for %.0fs (limit %ds); exiting so Docker restarts the daemon.",
                down_for, grace_seconds,
            )
            exit_fn()
            return

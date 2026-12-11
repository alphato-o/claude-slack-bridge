"""Tests for the Socket Mode watchdog that exits a daemon stuck disconnected."""

import asyncio

from socket_watchdog import run_socket_watchdog


class _Stop(BaseException):
    """Ends a run. BaseException so the watchdog's ``except Exception`` can't swallow it."""


def _run(states, grace=100, interval=30):
    """Drive the watchdog through a scripted sequence of connectivity states.

    Returns the fake clock time at which exit_fn fired, or None if the
    sequence ran out first.
    """
    t = [0.0]
    it = iter(states)
    exited = []

    async def sleep(s):
        t[0] += s

    async def is_connected():
        try:
            v = next(it)
        except StopIteration:
            raise _Stop
        if isinstance(v, Exception):
            raise v
        return v

    async def go():
        try:
            await run_socket_watchdog(
                is_connected, grace_seconds=grace, interval_seconds=interval,
                clock=lambda: t[0], exit_fn=lambda: exited.append(t[0]), sleep=sleep,
            )
        except _Stop:
            pass

    asyncio.run(asyncio.wait_for(go(), timeout=5))
    return exited[0] if exited else None


def test_stays_up_while_connected():
    assert _run([True] * 20, grace=100) is None


def test_exits_after_grace_period_down():
    # Connected at t=30, then down from t=60 on: exits once 100s past t=30.
    assert _run([True] + [False] * 10, grace=100) == 150


def test_brief_blip_does_not_exit():
    states = [True, False, False, True] + [True] * 5
    assert _run(states + [False] * 3, grace=100) is None


def test_never_connecting_exits():
    assert _run([False] * 10, grace=100) == 120


def test_check_error_counts_as_down():
    assert _run([True] + [RuntimeError("boom")] * 10, grace=100) == 150

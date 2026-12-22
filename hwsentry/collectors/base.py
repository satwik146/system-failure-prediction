"""Collector base class.

Each collector owns its cadence and its failure modes. A wedged `ipmitool`
must not stall SMART polling, and a drive that starts timing out must not take
the loop down. So every collector runs as an independent task with drift-free
scheduling and exponential backoff on repeated failure.
"""

from __future__ import annotations

import abc
import asyncio
import logging
import random
import time
from collections.abc import Awaitable, Callable

from hwsentry.models import Sample

log = logging.getLogger(__name__)

Emit = Callable[[Sample], Awaitable[None]]

MAX_BACKOFF_S = 300.0


class Collector(abc.ABC):
    """Polls one data source on a fixed interval."""

    name: str = "collector"

    def __init__(self, interval_s: float) -> None:
        self.interval_s = max(1.0, float(interval_s))
        self.failures = 0
        self.last_success: float = 0.0

    async def probe(self) -> bool:
        """Cheap check for whether this source exists on this host."""
        return True

    @abc.abstractmethod
    async def collect(self) -> list[Sample]:
        """Poll once.

        Per-entity errors must not raise: record them on the Sample via
        `collect_error` so one bad drive still yields an observation the
        detector can reason about. Raise only when the whole source failed.
        """

    async def run(self, emit: Emit, stop: asyncio.Event) -> None:
        """Poll forever, emitting Samples until `stop` is set.

        Scheduling is absolute rather than sleep(interval) so collection cost
        does not accumulate as drift. If a poll overruns its interval we skip
        ahead instead of queueing a backlog.
        """
        # Stagger startup so SMART and IPMI do not both fire at t=0.
        await self._sleep(random.uniform(0, min(5.0, self.interval_s)), stop)
        next_at = time.monotonic()

        while not stop.is_set():
            started = time.monotonic()
            try:
                samples = await self.collect()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.failures += 1
                delay = self._backoff()
                log.warning(
                    "%s: collect failed (%d consecutive), retrying in %.0fs: %s",
                    self.name, self.failures, delay, exc,
                )
                await self._sleep(delay, stop)
                next_at = time.monotonic()
                continue

            if self.failures:
                log.info("%s: recovered after %d failures", self.name,
                         self.failures)
            self.failures = 0
            self.last_success = time.time()

            for sample in samples:
                await emit(sample)

            elapsed = time.monotonic() - started
            if elapsed > self.interval_s:
                log.warning("%s: poll took %.1fs, exceeds %.1fs interval",
                            self.name, elapsed, self.interval_s)

            next_at += self.interval_s
            now = time.monotonic()
            if next_at <= now:  # overran: resync rather than build a backlog
                next_at = now + self.interval_s
            await self._sleep(next_at - now, stop)

    def _backoff(self) -> float:
        """Exponential backoff with jitter, floored at the poll interval."""
        base = min(self.interval_s * 2 ** (self.failures - 1), MAX_BACKOFF_S)
        return max(self.interval_s, base) * random.uniform(0.8, 1.2)

    @staticmethod
    async def _sleep(seconds: float, stop: asyncio.Event) -> None:
        """Interruptible sleep: returns early when shutdown is requested."""
        if seconds <= 0:
            return
        try:
            await asyncio.wait_for(stop.wait(), seconds)
        except asyncio.TimeoutError:
            pass


"""IPMI chassis telemetry via `ipmitool`.

Three constraints shape this collector:

* The local KCS interface is slow and effectively single-threaded. Every call
  goes through `exec.ipmi_lock`, so the worst case is serial, not garbage.
* Enumerating the SDR repository costs ~2s. Dumping it once to disk and
  passing `-S` cuts that to ~200ms, which is what makes a 15s cadence viable.
* The SEL is a log, not a gauge. It is polled on its own slower interval and
  only records newer than the last seen id become events.

Everything lands in a single Sample (`entity="chassis"`), because the chassis
is one thermal and electrical system: a fan failure and a CPU temperature rise
are the same event seen twice, and the detector should see them together.
"""

from __future__ import annotations

import logging
import os
import re
import time
from pathlib import Path

from hwsentry import exec as ex
from hwsentry.collectors.base import Collector
from hwsentry.config import IpmiConfig
from hwsentry.models import Kind, Sample

log = logging.getLogger(__name__)

# Sensor status field -> numeric severity. Discrete sensors report "ns" when
# they simply have no reading, which is not a fault.
STATUS_LEVEL: dict[str, int] = {
    "ok": 0,
    "ns": 0,
    "nr": 0,
    "nc": 1,  # non-critical threshold crossed
    "cr": 2,  # critical
    "nf": 3,  # non-recoverable
}

# Reading unit -> (metric suffix, canonical unit). Anything else is skipped:
# an unparsed unit is better dropped than modelled as a bare number.
UNITS: list[tuple[str, str, str]] = [
    ("degrees c", "temp_c", "C"),
    ("rpm", "rpm", "RPM"),
    ("volts", "volts", "V"),
    ("watts", "watts", "W"),
    ("amps", "amps", "A"),
    ("percent", "pct", "%"),
]

_SLUG_RE = re.compile(r"[^a-z0-9]+")

# `<number> <unit>` at the start of a field, e.g. "45 degrees C", "3600 RPM".
_READING_RE = re.compile(r"^\s*(-?\d+(?:\.\d+)?)\s*(.*)$")

# `Instantaneous power reading:   210 Watts`
_DCMI_RE = re.compile(r"^\s*([A-Za-z][^:]*?)\s*:\s*(-?\d+(?:\.\d+)?)")

# Do not retry a failing `sdr dump` on every poll; an unwritable cache path
# would otherwise cost a locked subprocess spawn every interval.
SDR_RETRY_S = 300.0

# `chassis status` flag -> metric name. All are 0 == nominal.
CHASSIS_FLAGS: dict[str, str] = {
    "system power": "power_on",
    "power overload": "power_overload",
    "main power fault": "main_power_fault",
    "power control fault": "power_control_fault",
    "drive fault": "drive_fault",
    "cooling/fan fault": "fan_fault",
}


class IpmiCollector(Collector):
    """Polls the BMC once per interval, emitting one chassis Sample."""

    name = "ipmi"

    def __init__(self, cfg: IpmiConfig) -> None:
        super().__init__(cfg.interval_s)
        self.cfg = cfg
        self.binary = ex.which(cfg.ipmitool) or cfg.ipmitool
        self._sdr_attempt_at = 0.0
        self._slow_at = 0.0  # SEL + chassis status share a slower cadence
        self._last_sel_id: int | None = None
        # Turned off permanently if the BMC has no DCMI support: retrying a
        # ~1s locked call forever for a guaranteed error is pure overhead.
        self._power_ok = cfg.read_power

    async def probe(self) -> bool:
        if ex.which(self.cfg.ipmitool) is None:
            log.warning("ipmi: %s not found; disabling", self.cfg.ipmitool)
            return False
        try:
            await self._run(["mc", "info"])
        except (ex.CommandError, ex.CommandTimeout) as exc:
            # No BMC, no kernel driver, or no privileges. All three mean the
            # same thing here: this host has nothing for us to read.
            log.warning("ipmi: BMC not reachable, disabling: %s", exc)
            return False
        return True

    async def _run(self, args: list[str]) -> str:
        """Run one ipmitool command under the process-wide KCS lock."""
        async with ex.ipmi_lock:
            _, out, _ = await ex.run([self.binary, *args], self.cfg.timeout_s)
        return out

    async def collect(self) -> list[Sample]:
        sample = Sample(entity="chassis", entity_class="ipmi", source="ipmi")

        text = await self._read_sensors()
        _parse_sensors(sample, text)
        if not sample.metrics:
            # A BMC that answers but reports nothing is a failure of the whole
            # source, not a per-entity problem: let backoff slow us down.
            raise RuntimeError("ipmi: sdr returned no usable readings")

        # Everything below is supplementary. A BMC that lacks DCMI or refuses
        # the SEL should still yield its sensor readings.
        if self._power_ok:
            await self._poll_power(sample)

        now = time.monotonic()
        if now - self._slow_at >= self.cfg.sel_interval_s:
            self._slow_at = now
            await self._poll_chassis(sample)
            if self.cfg.read_sel:
                await self._poll_sel(sample)

        return [sample]

    async def _read_sensors(self) -> str:
        """Read all sensors, using the cached SDR repository when possible."""
        cache = await self._ensure_sdr_cache()
        args = ["-c"]
        if cache:
            args += ["-S", cache]
        args.append("sdr")
        try:
            return await self._run(args)
        except (ex.CommandError, ex.CommandTimeout):
            if not cache:
                raise
            # A stale cache (hardware replaced, BMC reflashed) makes every
            # reading fail. Drop it and let the next poll rebuild it.
            log.warning("ipmi: sdr read failed with cache %s; invalidating",
                        cache)
            self._invalidate_sdr_cache(cache)
            return await self._run(["-c", "sdr"])

    async def _ensure_sdr_cache(self) -> str | None:
        """Return a usable SDR cache path, dumping one if needed.

        Returns None when caching is unavailable, in which case the caller just
        pays the full enumeration cost. Failure here is never fatal.
        """
        path = self.cfg.sdr_cache
        if not path:
            return None
        try:
            age = time.time() - os.stat(path).st_mtime
            if age < self.cfg.sdr_cache_ttl_s:
                return path
        except OSError:
            pass  # missing or unreadable: fall through and try to build it

        now = time.monotonic()
        if now - self._sdr_attempt_at < SDR_RETRY_S:
            return None
        self._sdr_attempt_at = now

        try:
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            # Dump to a temp path and rename: a truncated cache is worse than
            # no cache, and a poll could be reading the old one right now.
            tmp = f"{path}.tmp"
            await self._run(["sdr", "dump", tmp])
            os.replace(tmp, path)
        except (ex.CommandError, ex.CommandTimeout, OSError) as exc:
            log.warning("ipmi: sdr cache %s unavailable, using slow path: %s",
                        path, exc)
            return None
        log.info("ipmi: cached SDR repository to %s", path)
        return path

    @staticmethod
    def _invalidate_sdr_cache(path: str) -> None:
        try:
            os.unlink(path)
        except OSError:
            pass

    async def _poll_power(self, sample: Sample) -> None:
        """Chassis-level power draw via DCMI. Optional on most BMCs."""
        try:
            text = await self._run(["dcmi", "power", "reading"])
        except (ex.CommandError, ex.CommandTimeout) as exc:
            self._power_ok = False
            log.info("ipmi: no DCMI power reading, disabling: %s", exc)
            return
        for line in text.splitlines():
            match = _DCMI_RE.match(line)
            if not match:
                continue
            label = _slug(match.group(1))
            if not label.endswith("power_reading"):
                continue
            # "instantaneous", "minimum_during_sampling_period", etc.
            sample.add(f"dcmi_{label}", float(match.group(2)), Kind.GAUGE, "W")

    async def _poll_chassis(self, sample: Sample) -> None:
        """Latched fault flags. Cheap, and unambiguous when they trip."""
        try:
            text = await self._run(["chassis", "status"])
        except (ex.CommandError, ex.CommandTimeout) as exc:
            log.debug("ipmi: chassis status unavailable: %s", exc)
            return
        for line in text.splitlines():
            key, _, value = line.partition(":")
            name = CHASSIS_FLAGS.get(key.strip().lower())
            if name is None:
                continue
            state = value.strip().lower()
            sample.add(name, 1 if state in ("true", "on", "yes") else 0,
                       Kind.STATE)

    async def _poll_sel(self, sample: Sample) -> None:
        """Attach System Event Log records added since the last poll.

        First poll only records the high-water mark. Replaying a log that may
        hold months of history as "just happened" would be actively misleading.
        """
        try:
            text = await self._run(["-c", "sel", "list", "last", "20"])
        except (ex.CommandError, ex.CommandTimeout) as exc:
            log.debug("ipmi: sel unavailable: %s", exc)
            return

        newest = self._last_sel_id
        fresh: list[str] = []
        for line in text.splitlines():
            fields = [f.strip() for f in line.split(",")]
            if len(fields) < 2:
                continue
            try:
                record_id = int(fields[0], 16)
            except ValueError:
                continue
            if newest is None or record_id > newest:
                newest = record_id
            if self._last_sel_id is not None and record_id > self._last_sel_id:
                fresh.append(" | ".join(fields[1:]))

        if fresh:
            sample.events.extend(fresh)
            log.info("ipmi: %d new SEL record(s)", len(fresh))
        sample.add("sel_new_records", len(fresh), Kind.GAUGE)
        self._last_sel_id = newest

def _slug(name: str) -> str:
    """`CPU1 Temp` -> `cpu1_temp`. Metric names must be stable across polls."""
    return _SLUG_RE.sub("_", name.strip().lower()).strip("_")


def _parse_sensors(sample: Sample, text: str) -> None:
    """Parse `ipmitool -c sdr` CSV rows.

    Row shape: `name,reading,status`. The reading is either `<n> <unit>` for a
    threshold sensor, `0x0` style for a discrete one, or `no reading` / `ns`
    when the sensor is not present in this configuration.

    Two metrics come out of each usable row: the value itself, and a `_state`
    metric holding the BMC's own threshold verdict. The second matters because
    the BMC knows each sensor's factory limits and we do not.
    """
    for line in text.splitlines():
        fields = line.split(",")
        if len(fields) < 3:
            continue
        name = _slug(fields[0])
        if not name:
            continue
        reading = fields[1].strip()
        status = fields[2].strip().lower()

        level = STATUS_LEVEL.get(status)
        if level is None:
            level = 1  # unknown status text: mildly suspicious, not nominal
        sample.add(f"{name}_state", level, Kind.STATE)

        match = _READING_RE.match(reading)
        if not match:
            continue
        unit_text = match.group(2).strip().lower()
        for prefix, suffix, unit in UNITS:
            if unit_text.startswith(prefix):
                metric = name if name.endswith(suffix) else f"{name}_{suffix}"
                sample.add(metric, float(match.group(1)), Kind.GAUGE, unit)
                break


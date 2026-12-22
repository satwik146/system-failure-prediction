"""SMART collection via `smartctl --json`.

Parsing JSON rather than the human-readable table is deliberate: the text
layout differs between smartmontools releases and between ATA and NVMe, while
`-j` is stable and typed.

Two things matter more than the parsing itself:

* Never treat a non-zero exit as failure (see exec.SMART_FATAL). Bits 3-5 are
  exactly the findings we are looking for.
* Never wake a sleeping drive. `--nocheck=standby` makes smartctl bail out
  instead of spinning up a parked disk, which would both add latency and cost
  the drive a load cycle every poll.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time

from hwsentry import exec as ex
from hwsentry.collectors.base import Collector
from hwsentry.config import SmartConfig
from hwsentry.models import Kind, Sample

log = logging.getLogger(__name__)

# Max concurrent smartctl processes. Drives are independent, but a chassis with
# 60 bays should not fork 60 processes at once.
MAX_PARALLEL = 8

# ATA attribute id -> (metric name, kind). Raw values only; the normalised
# value is emitted separately as attr<id>_norm for every attribute we see.
ATA_ATTRS: dict[int, tuple[str, Kind]] = {
    1: ("read_error_rate", Kind.COUNTER),
    5: ("reallocated_sectors", Kind.COUNTER),
    7: ("seek_error_rate", Kind.COUNTER),
    9: ("power_on_hours", Kind.COUNTER),
    10: ("spin_retry_count", Kind.COUNTER),
    12: ("power_cycles", Kind.COUNTER),
    184: ("end_to_end_errors", Kind.COUNTER),
    187: ("reported_uncorrect", Kind.COUNTER),
    188: ("command_timeouts", Kind.COUNTER),
    190: ("airflow_temp_c", Kind.GAUGE),
    194: ("temperature_c", Kind.GAUGE),
    196: ("realloc_events", Kind.COUNTER),
    197: ("pending_sectors", Kind.COUNTER),
    198: ("offline_uncorrectable", Kind.COUNTER),
    199: ("crc_errors", Kind.COUNTER),
    231: ("ssd_life_left", Kind.GAUGE),
    233: ("media_wearout", Kind.GAUGE),
    241: ("lbas_written", Kind.COUNTER),
}

# NVMe health log page -> (metric name, kind).
NVME_FIELDS: dict[str, tuple[str, Kind]] = {
    "critical_warning": ("critical_warning", Kind.STATE),
    "temperature": ("temperature_c", Kind.GAUGE),
    "available_spare": ("available_spare_pct", Kind.GAUGE),
    "available_spare_threshold": ("available_spare_threshold", Kind.GAUGE),
    "percentage_used": ("percentage_used", Kind.GAUGE),
    "data_units_read": ("data_units_read", Kind.COUNTER),
    "data_units_written": ("data_units_written", Kind.COUNTER),
    "media_errors": ("media_errors", Kind.COUNTER),
    "num_err_log_entries": ("err_log_entries", Kind.COUNTER),
    "unsafe_shutdowns": ("unsafe_shutdowns", Kind.COUNTER),
    "power_cycles": ("power_cycles", Kind.COUNTER),
    "power_on_hours": ("power_on_hours", Kind.COUNTER),
    "controller_busy_time": ("controller_busy_min", Kind.COUNTER),
    "warning_temp_time": ("warning_temp_min", Kind.COUNTER),
    "critical_comp_time": ("critical_temp_min", Kind.COUNTER),
}

class SmartCollector(Collector):
    """Polls every discovered block device once per interval."""

    name = "smart"

    def __init__(self, cfg: SmartConfig) -> None:
        super().__init__(cfg.interval_s)
        self.cfg = cfg
        self.binary = ex.which(cfg.smartctl) or cfg.smartctl
        self._devices: list[tuple[str, str]] = []  # (path, type) from --scan-open
        self._scanned_at = 0.0
        self._sem = asyncio.Semaphore(MAX_PARALLEL)

    async def probe(self) -> bool:
        if ex.which(self.cfg.smartctl) is None:
            log.warning("smart: %s not found; disabling", self.cfg.smartctl)
            return False
        return True

    async def collect(self) -> list[Sample]:
        devices = await self._ensure_devices()
        if not devices:
            return []
        results = await asyncio.gather(
            *(self._poll(path, dtype) for path, dtype in devices),
            return_exceptions=True,
        )
        samples: list[Sample] = []
        for item in results:
            if isinstance(item, Sample):
                samples.append(item)
            elif isinstance(item, BaseException):
                # One device blowing up is not a source failure.
                log.warning("smart: device poll failed: %s", item)
        return samples

    async def _ensure_devices(self) -> list[tuple[str, str]]:
        """Return the device list, rescanning periodically for hotplug."""
        if self.cfg.devices:
            return [self._split_spec(spec) for spec in self.cfg.devices]
        stale = time.monotonic() - self._scanned_at > self.cfg.rescan_every_s
        if self._devices and not stale:
            return self._devices
        try:
            self._devices = await self._scan()
        except (ex.CommandError, ex.CommandTimeout) as exc:
            if self._devices:
                log.warning("smart: rescan failed, keeping %d known devices: %s",
                            len(self._devices), exc)
                self._scanned_at = time.monotonic()
                return self._devices
            raise  # nothing to work with: let the backoff handle it
        self._scanned_at = time.monotonic()
        log.info("smart: %d device(s): %s", len(self._devices),
                 ", ".join(p for p, _ in self._devices))
        return self._devices

    @staticmethod
    def _split_spec(spec: str) -> tuple[str, str]:
        """`/dev/bus/0 -d megaraid,8` style specs, or a bare path."""
        if " -d " in spec:
            path, _, dtype = spec.partition(" -d ")
            return path.strip(), dtype.strip()
        return spec.strip(), "auto"

    async def _scan(self) -> list[tuple[str, str]]:
        argv = [self.binary, "--scan-open", "-j"]
        _, out, _ = await ex.run(argv, self.cfg.timeout_s,
                                 mask_ok=ex.SMART_FATAL)
        data = _load_json(out)
        found: list[tuple[str, str]] = []
        for dev in data.get("devices", []):
            path = dev.get("name")
            if not path:
                continue
            found.append((path, dev.get("type") or "auto"))
        return found

    async def _poll(self, path: str, dtype: str) -> Sample:
        """Poll one device. Never raises for device-level problems."""
        argv = [self.binary, "-j", "-a", f"--nocheck={self.cfg.nocheck}"]
        if dtype and dtype != "auto":
            argv += ["-d", dtype]
        argv.append(path)

        sample = Sample(entity=path, entity_class="sata", source="smart")
        sample.attrs["device"] = path
        try:
            async with self._sem:
                rc, out, _ = await ex.run(argv, self.cfg.timeout_s,
                                          mask_ok=ex.SMART_FATAL)
        except (ex.CommandError, ex.CommandTimeout) as exc:
            sample.collect_error = str(exc)
            return sample

        data = _load_json(out)
        self._fill(sample, data, rc)
        return sample

    def _fill(self, sample: Sample, data: dict, rc: int) -> None:
        # Identity first: the serial is the stable key across path changes.
        serial = str(data.get("serial_number") or "").strip()
        if serial:
            sample.entity = serial
        sample.attrs["model"] = data.get("model_name", "")
        sample.attrs["firmware"] = data.get("firmware_version", "")
        proto = str(data.get("device", {}).get("protocol", "")).lower()
        sample.entity_class = "nvme" if "nvme" in proto else "sata"

        # Health verdict: prefer the parsed JSON, fall back to the exit bit.
        status = data.get("smart_status", {})
        passed = status.get("passed")
        sample.health_failed = (
            passed is False or bool(rc & ex.SMART_HEALTH_FAILED)
        )
        sample.add("prefail_below", 1 if rc & ex.SMART_PREFAIL_BELOW else 0,
                   Kind.STATE)
        sample.add("prefail_past", 1 if rc & ex.SMART_PREFAIL_PAST else 0,
                   Kind.STATE)

        # `--nocheck=standby` exits early on a parked drive: no data, not an
        # error. Flag it so the featurizer holds the previous value instead of
        # treating the gap as a change.
        power = str(data.get("power_mode", "")).lower()
        if power and ("standby" in power or "sleep" in power):
            sample.attrs["standby"] = True

        if sample.entity_class == "nvme":
            _parse_nvme(sample, data)
        else:
            _parse_ata(sample, data)

        # Composite temperature is reported outside the attribute table too.
        temp = data.get("temperature", {}).get("current")
        if temp is not None and "temperature_c" not in sample.metrics:
            sample.add("temperature_c", temp, Kind.GAUGE, "C")

        # The error log count is the single best "something is going wrong now"
        # signal on ATA: it moves before reallocations do.
        errlog = data.get("ata_smart_error_log", {}).get("summary", {})
        if "count" in errlog:
            sample.add("ata_error_count", errlog["count"], Kind.COUNTER)


def _load_json(out: str) -> dict:
    """Parse smartctl JSON, tolerating leading warnings.

    smartctl sometimes prints a warning line before the JSON document (device
    firmware quirks, unsupported options). Rather than lose the whole poll, cut
    to the first brace and try again.
    """
    text = out.strip()
    if not text:
        return {}
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    start = text.find("{")
    if start > 0:
        try:
            return json.loads(text[start:])
        except json.JSONDecodeError:
            pass
    log.warning("smart: unparseable JSON (%d bytes): %s", len(text), text[:200])
    return {}


def _parse_ata(sample: Sample, data: dict) -> None:
    """Walk the ATA attribute table.

    Every attribute contributes its normalised value (attr<id>_norm), because
    the vendor's own 0-253 scale is the only cross-model comparable signal.
    Attributes we understand additionally contribute their raw value under a
    readable name, which is what the rules engine keys on.
    """
    table = data.get("ata_smart_attributes", {}).get("table", [])
    for entry in table:
        try:
            attr_id = int(entry.get("id"))
        except (TypeError, ValueError):
            continue

        # Normalised value: lower is worse, 0-253, vendor-scaled.
        sample.add(f"attr{attr_id}_norm", entry.get("value"), Kind.GAUGE)

        mapped = ATA_ATTRS.get(attr_id)
        if mapped is None:
            continue
        name, kind = mapped
        raw = entry.get("raw", {})
        value = raw.get("value")
        if attr_id in (190, 194):
            # Temperature raw values pack min/max into the high bytes on many
            # drives; the low 8 bits hold the current reading in Celsius.
            value = _ata_temp(raw)
        sample.add(name, value, kind, "C" if name.endswith("_c") else "")


def _ata_temp(raw: dict) -> float | None:
    """Extract Celsius from a temperature attribute's raw value."""
    text = str(raw.get("string") or "").strip()
    if text:
        head = text.split()[0]
        try:
            return float(head)
        except ValueError:
            pass
    value = raw.get("value")
    if not isinstance(value, (int, float)):
        return None
    # Values above ~200 are packed min/max triples, not a real temperature.
    return float(int(value) & 0xFF) if value > 200 else float(value)


def _parse_nvme(sample: Sample, data: dict) -> None:
    """Walk the NVMe health information log.

    Flatter than ATA: no vendor-scaled normalisation, just typed fields. The
    two that matter for a few-minutes warning window are `critical_warning`
    (a bitfield the controller sets when it is already in trouble) and
    `media_errors` (unrecoverable data integrity events).
    """
    log_page = data.get("nvme_smart_health_information_log", {})
    for key, (name, kind) in NVME_FIELDS.items():
        if key not in log_page:
            continue
        value = log_page[key]
        unit = ""
        if name == "temperature_c":
            value = _nvme_temp(value)
            unit = "C"
        elif name.endswith("_min"):
            unit = "min"
        elif name.endswith("_pct"):
            unit = "%"
        sample.add(name, value, kind, unit)

    # Per-sensor temperatures land in sibling keys (temperature_sensor_1..8).
    for idx in range(1, 9):
        key = f"temperature_sensor_{idx}"
        if key in log_page:
            sample.add(f"temp_sensor{idx}_c", _nvme_temp(log_page[key]),
                       Kind.GAUGE, "C")

    # The controller's own verdict, exposed separately from the health log.
    spare = log_page.get("available_spare")
    threshold = log_page.get("available_spare_threshold")
    if isinstance(spare, (int, float)) and isinstance(threshold, (int, float)):
        sample.add("spare_margin_pct", float(spare) - float(threshold),
                   Kind.GAUGE, "%")


def _nvme_temp(value: object) -> float | None:
    """Normalise an NVMe temperature to Celsius.

    smartctl converts the controller's Kelvin values for us, but firmware and
    smartmontools versions disagree often enough that a value in the 250-400
    range is worth reading as Kelvin rather than trusting as Celsius.
    """
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    temp = float(value)
    return temp - 273.15 if temp > 200.0 else temp



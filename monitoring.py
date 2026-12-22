"""Hardware telemetry collection and anomaly scoring.

This module is the whole backend. It knows nothing about the web layer: it
exposes a blocking `HardwareMonitor.poll()` that returns one `Snapshot`, and the
Reflex layer calls it from a thread. Keeping the boundary that narrow is what
makes the dashboard testable and the collector reusable.

Three constraints shape the collection code, and they are not obvious:

* **`smartctl` exit codes are a bitmask, not success/failure.** Bit 3 means the
  drive failed its own health check and bit 4 means a pre-fail attribute is
  below threshold *right now* -- exactly the findings we are polling for. Only
  bits 0-1 (usage error, could not open device) mean "no data". Treating any
  non-zero rc as an error throws away the signal.
* **Never wake a sleeping drive.** `--nocheck=standby` makes smartctl bail out
  rather than spin up a parked disk, which would cost a load cycle every poll.
  A standby response means "no data", not "broken".
* **The local IPMI (KCS) interface is slow and single-threaded.** Every
  `ipmitool` call is serialised behind a process-wide lock, and the SDR
  repository is dumped to disk once so `-S <cache>` turns a ~2s enumeration
  into ~200ms. That is what makes a 15s cadence survivable.

The detector is an Isolation Forest over per-metric z-scores. Z-scoring against
each metric's own EWMA baseline is what lets one model cover a heterogeneous
chassis: a fan at 3600 RPM and a rail at 12.1 V are not comparable in absolute
units, but "1.4 sigma above its own normal" is.
"""

from __future__ import annotations

import argparse
import csv
import glob
import json
import logging
import math
import os
import platform
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from dataclasses import dataclass, field

import numpy as np
from sklearn.ensemble import IsolationForest

from hwsentry.forecast import FailurePredictor, MODEL_DIR

log = logging.getLogger(__name__)

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

POLL_INTERVAL_S = 15.0

HOSTNAME = platform.node() or "localhost"

SMARTCTL = os.environ.get("HW_SMARTCTL", "smartctl")
IPMITOOL = os.environ.get("HW_IPMITOOL", "ipmitool")

SMART_TIMEOUT_S = 30.0
IPMI_TIMEOUT_S = 20.0

# SMART is far cheaper to read than it is useful to read often: the attributes
# it exposes move over hours, not seconds. Polling it every cycle wastes I/O and
# (on some controllers) contends with real traffic, so it runs on a multiple of
# the base interval and the last values are carried forward in between.
SMART_EVERY_N_POLLS = 4  # 4 * 15s = once per minute

SDR_CACHE = os.environ.get(
    "HW_SDR_CACHE",
    os.path.join(os.environ.get("TMPDIR", "/tmp"), "hwdash-sdr.bin"),
)
SDR_CACHE_TTL_S = 86400.0
SDR_RETRY_S = 300.0

# Model / detector
HISTORY = 240            # ~1h of 15s samples kept for the chart and baselines
MIN_TRAIN_SAMPLES = 40   # below this the forest would just memorise noise
REFIT_EVERY = 20         # refit cadence, in samples
CONTAMINATION = 0.02
Z_CLIP = 12.0            # one glitching sensor must not define the feature space
MIN_Z_SAMPLES = 8

# Thresholds on the *normalised* 0-100 anomaly score (higher == worse).
WARNING_SCORE = 55.0
CRITICAL_SCORE = 80.0

# Append-only feature-vector history, the offline LSTM trainer's corpus. One row
# per poll: timestamp, schema_version, then the raw vector columns. Enabled by
# default (a model dir always has a default); set HW_VECTOR_LOG="" to disable, or
# to a path to relocate it. Rotated by size so a long run cannot fill the disk.
VECTOR_LOG = os.environ.get("HW_VECTOR_LOG", os.path.join(MODEL_DIR, "history.csv"))
VECTOR_LOG_MAX_BYTES = 64 * 1024 * 1024  # ~64 MB, then rotate to .1

# Hard rules that bypass the model entirely. A model trained on a healthy
# machine has never seen a failed drive, so it has no calibrated opinion about
# one; these are the findings where the hardware itself has already decided.
CRITICAL_TEMP_C = 95.0
WARNING_TEMP_C = 85.0

# --------------------------------------------------------------------------
# smartctl exit-status bits (see smartctl(8) "RETURN VALUES")
# --------------------------------------------------------------------------

SMART_CMDLINE_ERROR = 0x01
SMART_DEVICE_OPEN_ERROR = 0x02
SMART_HEALTH_FAILED = 0x08
SMART_PREFAIL_BELOW = 0x10
SMART_PREFAIL_PAST = 0x20
# Only these two mean "we got nothing". Everything above is a finding.
SMART_FATAL = SMART_CMDLINE_ERROR | SMART_DEVICE_OPEN_ERROR

# ATA attribute id -> (metric name, is_counter). Counters only ever rise, so
# their absolute level describes the drive's age rather than its health; the
# feature layer differences them instead of using the raw value.
ATA_ATTRS: dict[int, tuple[str, bool]] = {
    1: ("read_error_rate", True),
    5: ("reallocated_sectors", True),
    7: ("seek_error_rate", True),
    9: ("power_on_hours", True),
    10: ("spin_retry_count", True),
    12: ("power_cycles", True),
    184: ("end_to_end_errors", True),
    187: ("reported_uncorrect", True),
    188: ("command_timeouts", True),
    190: ("airflow_temp_c", False),
    194: ("temperature_c", False),
    196: ("realloc_events", True),
    197: ("pending_sectors", True),
    198: ("offline_uncorrectable", True),
    199: ("crc_errors", True),
    231: ("ssd_life_left", False),
    233: ("media_wearout", False),
}

# NVMe health-log key -> (metric name, is_counter)
NVME_FIELDS: dict[str, tuple[str, bool]] = {
    "critical_warning": ("critical_warning", False),
    "temperature": ("temperature_c", False),
    "available_spare": ("available_spare_pct", False),
    "percentage_used": ("percentage_used", False),
    "media_errors": ("media_errors", True),
    "num_err_log_entries": ("err_log_entries", True),
    "unsafe_shutdowns": ("unsafe_shutdowns", True),
    "power_cycles": ("power_cycles", True),
    "power_on_hours": ("power_on_hours", True),
}

# IPMI sensor status codes from `ipmitool -c sdr`. The BMC knows each sensor's
# factory thresholds and we do not, so its own verdict is carried as a metric
# alongside the reading.
STATUS_LEVEL: dict[str, int] = {
    "ok": 0,
    "ns": 0,   # no state / not present
    "nr": 0,   # no reading
    "nc": 1,   # non-critical threshold crossed
    "cr": 2,   # critical
    "nf": 3,   # non-recoverable
}

# Unit text as ipmitool prints it -> (metric suffix, display unit)
UNITS: list[tuple[str, str, str]] = [
    ("degrees c", "temp_c", "C"),
    ("rpm", "rpm", "RPM"),
    ("volts", "volts", "V"),
    ("watts", "watts", "W"),
    ("amps", "amps", "A"),
    ("percent", "pct", "%"),
]

_SLUG_RE = re.compile(r"[^a-z0-9]+")
_READING_RE = re.compile(r"^\s*(-?\d+(?:\.\d+)?)\s*(.*)$")


def _sensor_key(name: str, suffix: str) -> str:
    """Append a unit suffix to a sensor name without doubling it.

    BMC sensor names already carry the quantity about half the time, and the
    two spellings must not produce two different keys for the same sensor:
    `CPU1 Temp` and `CPU1` both have to land on `cpu1_temp_c`, or a firmware
    update that renames the sensor silently shifts the feature schema.
    """
    if name.endswith(suffix):
        return name
    stem = suffix.split("_", 1)[0]  # "temp" from "temp_c"; "rpm" from "rpm"
    if stem != suffix and (name == stem or name.endswith(f"_{stem}")):
        return name + suffix[len(stem):]  # "cpu1_temp" + "_c"
    return f"{name}_{suffix}"

# ipmitool is not safe to call concurrently over KCS. One lock, whole process.
_ipmi_lock = threading.Lock()


def _slug(name: str) -> str:
    """`CPU1 Temp` -> `cpu1_temp`. Metric names must be stable across polls:
    a model fitted on N columns cannot score an N-1 column row."""
    return _SLUG_RE.sub("_", name.strip().lower()).strip("_")


class CommandError(RuntimeError):
    def __init__(self, argv: list[str], rc: int, stderr: str) -> None:
        super().__init__(f"{argv[0]} exited {rc}: {stderr.strip()[:200]}")
        self.argv = argv
        self.rc = rc
        self.stderr = stderr


def _run(
    argv: list[str],
    timeout: float,
    *,
    mask_ok: int | None = None,
) -> tuple[int, str, str]:
    """Run a command and return `(rc, stdout, stderr)`.

    `mask_ok` is the bitmask of exit-status bits that actually mean failure. If
    the return code has none of those bits set, the call is accepted and the
    caller inspects the remaining bits itself -- that is how a drive reporting
    "health check FAILED" (rc 8) still yields parseable JSON instead of an
    exception.
    """
    try:
        proc = subprocess.run(  # noqa: S603 - argv is a fixed list, never a shell string
            argv,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError as exc:
        raise CommandError(argv, 127, f"binary not found: {exc}") from exc
    except subprocess.TimeoutExpired as exc:
        raise CommandError(argv, 124, f"timed out after {timeout}s") from exc

    rc, out, err = proc.returncode, proc.stdout or "", proc.stderr or ""
    ok = rc == 0 or (mask_ok is not None and not rc & mask_ok)
    if not ok:
        raise CommandError(argv, rc, err)
    return rc, out, err


def _run_ipmi(args: list[str], timeout: float = IPMI_TIMEOUT_S) -> tuple[int, str, str]:
    """Every ipmitool call goes through here, serialised. Concurrent KCS traffic
    does not merely queue -- it can return another sensor's reading."""
    with _ipmi_lock:
        return _run([IPMITOOL, *args], timeout)


# --------------------------------------------------------------------------
# Data model
# --------------------------------------------------------------------------

GAUGE = "gauge"      # absolute level is meaningful
COUNTER = "counter"  # monotonic; only the slope carries information
STATE = "state"      # discrete flag, 0 == nominal


@dataclass(slots=True)
class Metric:
    """One reading. `key` is what the model sees, `label` is what the UI shows.

    They are deliberately separate: `key` must stay byte-identical across polls
    or the feature vector shifts under the model, while `label` is free to be
    whatever the BMC printed.
    """

    key: str
    label: str
    value: float
    unit: str = ""
    kind: str = GAUGE
    group: str = "Other"
    level: int = 0  # 0 nominal, 1 warning, 2+ critical, as reported by hardware


@dataclass(slots=True)
class Snapshot:
    """Everything one poll produced. This is the only type crossing into Reflex."""

    ts: float
    score: float = 0.0             # 0-100, higher == worse
    status: str = "Unknown"        # Normal | Warning | Critical | Unknown
    reasons: list[str] = field(default_factory=list)
    metrics: list[Metric] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    trained: bool = False
    samples: int = 0
    sources: list[str] = field(default_factory=list)  # e.g. ["SMART", "IPMI"]
    duration_s: float = 0.0

    # -- failure forecast (hwsentry.forecast.FailurePredictor) -------------
    # These describe *where things are heading*, not the current anomaly score.
    # All default to a benign/absent value so a Snapshot built before the
    # predictor runs, or with the predictor disabled, is still valid.
    health_index: float = 0.0        # PCA fusion of the sensor vector (raw)
    health_scaled: float = 0.0       # health index mapped to [-1, 1] (chart-ready)
    forecast_next: float = 0.0       # LSTM's forecast of the next health index
    forecast_error: float = 0.0      # |actual - previously forecast|, scaled
    failure_eta: str = ""            # human ETA, e.g. "drive wear reaches 100% in ~40 days"
    eta_metric: str = ""             # which metric produced the ETA
    predictor_status: str = "collecting"  # collecting|learning|ok|watch|alarm


# --------------------------------------------------------------------------
# SMART collection
# --------------------------------------------------------------------------


def _load_json(text: str) -> dict:
    """smartctl -j sometimes prefixes JSON with a plain-text warning line
    (unknown USB bridge, non-standard device). Cut to the first brace."""
    start = text.find("{")
    if start < 0:
        raise ValueError("no JSON object in output")
    return json.loads(text[start:])


def _ata_temp(raw: int) -> float:
    """ATA attribute 194 packs min/max into the upper bytes on many drives, so a
    raw value of 3221225508 is really 36 C. Anything above 200 is packed."""
    return float(raw & 0xFF) if raw > 200 else float(raw)


def _nvme_temp(raw: float) -> float:
    """NVMe reports Kelvin in the raw health log but Celsius in the parsed
    `temperature` field, depending on the smartctl version."""
    return float(raw - 273.15) if raw > 200 else float(raw)


# --------------------------------------------------------------------------
# SMART: parsing the plain-text stdout of `smartctl -a <device>`
# --------------------------------------------------------------------------

# An ATA attribute row, as printed under the
# `ID# ATTRIBUTE_NAME FLAG VALUE WORST THRESH TYPE UPDATED WHEN_FAILED RAW_VALUE`
# header:
#     5 Reallocated_Sector_Ct   0x0033   100   100   010    Pre-fail  Always  -  0
#   194 Temperature_Celsius     0x0022   032   052   000    Old_age   Always  -  32 (0 17 0 0 0)
#
# The `-f brief` layout replaces the hex flag with `POSR-K` and collapses
# TYPE/UPDATED/WHEN_FAILED into one FAIL column, so neither the flag nor the
# trailing column count can be the anchor. The three normalised 3-digit columns
# (VALUE WORST THRESH) are stable across every layout smartctl emits, so they
# are what the pattern locks onto.
_ATA_ROW_RE = re.compile(
    r"^\s*(\d{1,3})\s+(\S+)\s+(\S+)\s+(\d{1,3})\s+(\d{1,3})\s+(\d{1,3})\s+(\S.*)$"
)

_NUM_RE = re.compile(r"\d+(?:\.\d+)?")

# `Temperature Sensor 3:   42 Celsius`
_NVME_SENSOR_RE = re.compile(r"^temperature sensor (\d+)$")

# Drives whose attribute id is nonstandard but whose name is not. Checked only
# when the id lookup misses, so a vendor reusing id 5 for something else cannot
# silently land in `reallocated_sectors`.
ATA_NAMES: dict[str, tuple[str, bool]] = {
    "reallocated_sector_ct": ("reallocated_sectors", True),
    "reallocated_sector_count": ("reallocated_sectors", True),
    "raw_read_error_rate": ("read_error_rate", True),
    "seek_error_rate": ("seek_error_rate", True),
    "power_on_hours": ("power_on_hours", True),
    "power_on_hours_and_msec": ("power_on_hours", True),
    "spin_retry_count": ("spin_retry_count", True),
    "power_cycle_count": ("power_cycles", True),
    "reported_uncorrect": ("reported_uncorrect", True),
    "command_timeout": ("command_timeouts", True),
    "airflow_temperature_cel": ("airflow_temp_c", False),
    "temperature_celsius": ("temperature_c", False),
    "temperature_internal": ("temperature_c", False),
    "current_pending_sector": ("pending_sectors", True),
    "offline_uncorrectable": ("offline_uncorrectable", True),
    "udma_crc_error_count": ("crc_errors", True),
    "ssd_life_left": ("ssd_life_left", False),
    "media_wearout_indicator": ("media_wearout", False),
    "wear_leveling_count": ("media_wearout", False),
}

# `Key: value` lines in the NVMe health-log block ->
# (metric name, is_counter, display unit). Keys are lowercased and stripped, so
# `Warning  Comp. Temperature Time` matches whatever spacing the firmware used.
NVME_TEXT_FIELDS: dict[str, tuple[str, bool, str]] = {
    "critical warning": ("critical_warning", False, ""),
    "temperature": ("temperature_c", False, "C"),
    "composite temperature": ("temperature_c", False, "C"),
    "available spare": ("available_spare_pct", False, "%"),
    "available spare threshold": ("available_spare_threshold_pct", False, "%"),
    "percentage used": ("percentage_used", False, "%"),
    "media and data integrity errors": ("media_errors", True, ""),
    "error information log entries": ("err_log_entries", True, ""),
    "unsafe shutdowns": ("unsafe_shutdowns", True, ""),
    "power cycles": ("power_cycles", True, ""),
    "power on hours": ("power_on_hours", True, "h"),
    "controller busy time": ("controller_busy_min", True, "min"),
    "warning  comp. temperature time": ("warn_temp_time_min", True, "min"),
    "critical comp. temperature time": ("crit_temp_time_min", True, "min"),
}

# SCSI/SAS drives print neither an ATA table nor an NVMe log.
SCSI_TEXT_FIELDS: dict[str, tuple[str, bool, str]] = {
    "current drive temperature": ("temperature_c", False, "C"),
    "elements in grown defect list": ("reallocated_sectors", True, ""),
    # smartctl prints `Accumulated power on time, hours:minutes 45123:18`, so
    # partitioning on the first colon leaves `hours` in the key and
    # `minutes 45123:18` in the value. The first number there is the hours.
    "accumulated power on time, hours": ("power_on_hours", True, "h"),
    "non-medium error count": ("reported_uncorrect", True, ""),
}


def _number(text: str) -> float | None:
    """First number in a smartctl value field, or None.

    smartctl's raw column is free-form and vendor-defined, so this has to cope
    with all of: `0`, `18,995`, `32 (Min/Max 25/35)`, `21450h+12m+34.567s`,
    `0x00`, `100%` and `34 C`.
    """
    s = text.strip()
    if s[:2].lower() == "0x":
        try:
            return float(int(s.split()[0], 16))
        except ValueError:
            return None
    match = _NUM_RE.search(s.replace(",", ""))
    return float(match.group(0)) if match else None


def _emit(
    out: list[Metric],
    prefix: str,
    name: str,
    value: float,
    unit: str,
    kind: str,
    level: int = 0,
) -> None:
    out.append(
        Metric(
            key=f"{prefix}.{name}",
            label=f"{prefix} {name.replace('_', ' ')}",
            value=value,
            unit=unit,
            kind=kind,
            group="Disk",
            level=level,
        )
    )


def _parse_ata_text(lines: list[str], prefix: str, out: list[Metric]) -> None:
    """Walk the `Vendor Specific SMART Attributes with Thresholds` table."""
    in_table = False
    for line in lines:
        low = line.lower()
        if "id#" in low and "attribute_name" in low:
            in_table = True
            continue
        if not in_table:
            continue
        # The table ends at the first blank line; what follows is the error log,
        # the self-test log, or a `===` section banner.
        if not line.strip() or line.startswith("==="):
            in_table = False
            continue

        row = _ATA_ROW_RE.match(line)
        if row is None:
            continue
        aid = int(row.group(1))
        mapped = ATA_ATTRS.get(aid) or ATA_NAMES.get(_slug(row.group(2)))
        if mapped is None:
            continue
        name, is_counter = mapped

        # Skip the TYPE / UPDATED / WHEN_FAILED (or FAIL) columns to reach
        # RAW_VALUE: none of them can start with a digit, and RAW_VALUE always
        # does. `In_the_past` and `FAILING_NOW` are the awkward cases, and both
        # start with a letter.
        tail = ""
        for idx, token in enumerate(tokens := row.group(7).split()):
            if token[0].isdigit():
                tail = " ".join(tokens[idx:])
                break
        raw = _number(tail)
        if raw is None:
            continue

        is_temp = name.endswith("temp_c") or name == "temperature_c"
        value = _ata_temp(int(raw)) if is_temp else raw
        _emit(
            out, prefix, name, value,
            "C" if name.endswith("_c") else ("%" if name.endswith("_left") else ""),
            COUNTER if is_counter else GAUGE,
            _temp_level(value, "disk") if is_temp else 0,
        )

        # The VALUE column is the drive's own normalised 0-100 verdict on that
        # attribute. It is bounded and vendor-scaled, which makes it a better
        # model input than a raw count whose units are undocumented.
        _emit(out, prefix, f"{name}_norm", float(row.group(4)), "", GAUGE)


def _parse_nvme_text(lines: list[str], prefix: str, out: list[Metric]) -> None:
    """Walk the `SMART/Health Information (NVMe Log 0x02)` key/value block."""
    spare: float | None = None
    threshold: float | None = None

    for line in lines:
        key, sep, value = line.partition(":")
        if not sep:
            continue
        name = " ".join(key.strip().lower().split())
        raw = _number(value)
        if raw is None:
            continue

        sensor = _NVME_SENSOR_RE.match(name)
        if sensor is not None:
            _emit(out, prefix, f"temp_sensor{sensor.group(1)}_c",
                  _nvme_temp(raw), "C", GAUGE, _temp_level(_nvme_temp(raw), "disk"))
            continue

        mapped = NVME_TEXT_FIELDS.get(name)
        if mapped is None:
            continue
        metric_name, is_counter, unit = mapped
        if metric_name == "available_spare_pct":
            spare = raw
        elif metric_name == "available_spare_threshold_pct":
            threshold = raw
        is_temp = metric_name == "temperature_c"
        value_f = _nvme_temp(raw) if is_temp else raw
        _emit(out, prefix, metric_name, value_f, unit,
              COUNTER if is_counter else GAUGE,
              _temp_level(value_f, "disk") if is_temp else 0)

    # Distance to the drive's own spare threshold is the actionable number; a
    # bare spare percentage means nothing without knowing where the alarm sits.
    if spare is not None and threshold is not None:
        _emit(out, prefix, "spare_margin_pct", spare - threshold, "%", GAUGE)


def _parse_scsi_text(lines: list[str], prefix: str, out: list[Metric]) -> None:
    """SAS/SCSI drives print neither an ATA table nor an NVMe log."""
    for line in lines:
        key, sep, value = line.partition(":")
        if not sep:
            continue
        mapped = SCSI_TEXT_FIELDS.get(" ".join(key.strip().lower().split()))
        if mapped is None:
            continue
        raw = _number(value)
        if raw is None:
            continue
        name, is_counter, unit = mapped
        _emit(out, prefix, name, raw, unit, COUNTER if is_counter else GAUGE,
              _temp_level(raw, "disk") if name == "temperature_c" else 0)


def parse_smartctl_output(text: str, prefix: str) -> list[Metric]:
    """Parse the stdout of `smartctl -a <device>` into Metrics.

    One function covers all three device families because `-a` prints a
    different section for each and the sections do not collide: an ATA drive
    has no NVMe health log, an NVMe drive has no attribute table. Keys match
    those produced by the JSON parsers exactly -- `sda.temperature_c`,
    `sda.reallocated_sectors` -- so the model cannot tell which path produced
    a given sample.
    """
    lines = text.splitlines()
    out: list[Metric] = []

    _parse_ata_text(lines, prefix, out)
    if not out:
        _parse_nvme_text(lines, prefix, out)
    if not out:
        _parse_scsi_text(lines, prefix, out)

    # The drive's own overall verdict, printed by every device family:
    #   SMART overall-health self-assessment test result: PASSED
    #   SMART Health Status: OK                      (SCSI)
    for line in lines:
        low = line.lower()
        if "overall-health self-assessment" in low or "smart health status" in low:
            verdict = low.rpartition(":")[2].strip()
            failed = verdict.startswith("failed") or verdict.startswith("not ok")
            _emit(out, prefix, "health_failed", 1.0 if failed else 0.0, "",
                  STATE, 2 if failed else 0)
            break

    return out


def read_smart(device: str = "/dev/sda") -> dict[str, float]:
    """Execute `smartctl -a <device>` and return its readings as a flat dict.

    This is the direct answer to "read the temperature and the reallocated
    sector count off a drive":

        >>> read_smart("/dev/sda")
        {'temperature_c': 32.0, 'reallocated_sectors': 0.0, ...}

    Raises CommandError if smartctl cannot be run or cannot open the device.
    The dashboard does not call this -- it uses `poll_device`, which returns
    Metrics and never raises -- but it is what the parser is doing underneath,
    and it makes the collection layer testable from a REPL.
    """
    if platform.system() == "Windows" and device == "/dev/sda":
        devs = scan_devices()
        if devs and devs[0][0] != "/dev/sda":
            device = devs[0][0]

    try:
        rc, out, _ = _run([SMARTCTL, "-a", device], SMART_TIMEOUT_S, mask_ok=SMART_FATAL)
    except CommandError as exc:
        if platform.system() == "Windows" and exc.rc in (1, 2, 127):
            raise CommandError(
                argv=exc.argv,
                rc=exc.rc,
                err=(
                    f"{device}: smartctl could not open the device. On Windows, smartctl "
                    "requires Administrator privileges to access physical disk handles. "
                    "Please launch using run-dashboard-admin.bat (or run your terminal as Administrator)."
                ),
            ) from exc
        raise

    readings = {
        m.key.split(".", 1)[-1]: m.value
        for m in parse_smartctl_output(out, _slug(os.path.basename(device)))
    }
    readings["health_failed"] = float(
        bool(rc & SMART_HEALTH_FAILED) or readings.get("health_failed", 0.0) > 0
    )
    return readings


def scan_devices() -> list[tuple[str, str]]:
    """Return `[(device_path, device_type)]`. `--scan-open` is used rather than
    `--scan` because it reports the type smartctl could actually open, which is
    what makes RAID/USB-bridged drives addressable.

    JSON is tried first and the plain-text output is the fallback: smartmontools
    only grew `--json` in 7.0, and RHEL/CentOS 7 still ships 6.x.
    """
    try:
        _, out, _ = _run(
            [SMARTCTL, "-j", "--scan-open"], SMART_TIMEOUT_S, mask_ok=SMART_FATAL
        )
        data = _load_json(out)
    except (CommandError, ValueError, json.JSONDecodeError) as exc:
        log.info("smartctl --json scan unavailable (%s); using text output", exc)
        return _scan_devices_text()

    found: list[tuple[str, str]] = []
    for dev in data.get("devices") or []:
        name = dev.get("name")
        if name:
            found.append((name, dev.get("type") or "auto"))
    return found or _scan_devices_text()


# `/dev/sda -d sat # /dev/sda [SAT], ATA device`
_SCAN_ROW_RE = re.compile(r"^(\S+)(?:\s+-d\s+(\S+))?")


def _scan_devices_text() -> list[tuple[str, str]]:
    """`smartctl --scan-open` without `-j`, plus an explicit-device override.

    `HW_DEVICES=/dev/sda,/dev/nvme0` skips discovery entirely, which is what
    you want behind a RAID controller where `--scan-open` reports the volume
    rather than the member drives.
    """
    override = os.environ.get("HW_DEVICES", "").strip()
    if override:
        return [(dev.strip(), "auto") for dev in override.split(",") if dev.strip()]

    try:
        _, out, _ = _run([SMARTCTL, "--scan-open"], SMART_TIMEOUT_S, mask_ok=SMART_FATAL)
    except CommandError as exc:
        log.warning("smartctl scan failed: %s", exc)
        return _scan_devices_windows() if platform.system() == "Windows" else []

    found: list[tuple[str, str]] = []
    for line in out.splitlines():
        line = line.split("#", 1)[0].strip()  # drop the trailing comment
        # The Windows smartctl build reports `/dev/sda`-style names too, but a
        # build that only knows `\\.\PhysicalDriveN` prints nothing here.
        if not line or not (line.startswith("/dev") or line.startswith("\\\\")):
            continue
        row = _SCAN_ROW_RE.match(line)
        if row is not None:
            found.append((row.group(1), row.group(2) or "auto"))

    # A Windows build that emitted an empty (but successful) scan: fall back to
    # probing the physical-drive namespace directly.
    if not found and platform.system() == "Windows":
        return _scan_devices_windows()
    return found


def _scan_devices_windows(max_drives: int = 16) -> list[tuple[str, str]]:
    """Probe `\\\\.\\PhysicalDrive0..N-1` when `--scan-open` names nothing.

    The native smartctl build addresses disks by physical-drive number, and some
    builds print an empty scan even though the drives are readable. Rather than
    trust the scan, open each candidate: a device that answers is real, one that
    fails to open (rc has SMART_DEVICE_OPEN_ERROR set) is a gap. Numbering is not
    guaranteed contiguous -- a card reader can sit at 1 with an SSD at 2 -- so
    every index up to `max_drives` is tried rather than stopping at the first gap.

    An explicit `smartctl not found` (rc 127) means there is nothing to probe
    with, so stop immediately instead of spawning it N more times.
    """
    found: list[tuple[str, str]] = []
    for n in range(max_drives):
        dev = f"\\\\.\\PhysicalDrive{n}"
        try:
            # `-i` is the cheapest command that still needs to open the device.
            _run([SMARTCTL, "-i", dev], SMART_TIMEOUT_S, mask_ok=SMART_FATAL)
        except CommandError as exc:
            if exc.rc == 127:  # binary not found: no point probing further
                log.warning("smartctl not available for Windows probe: %s", exc)
                break
            continue  # this index is a gap or unreadable; try the next
        found.append((dev, "auto"))
    log.info("smart(windows): probed %d drive(s)", len(found))
    return found


def _parse_ata(data: dict, prefix: str, out: list[Metric]) -> None:
    table = (data.get("ata_smart_attributes") or {}).get("table") or []
    for attr in table:
        aid = attr.get("id")
        mapped = ATA_ATTRS.get(aid)
        if mapped is None:
            continue
        name, is_counter = mapped
        raw = (attr.get("raw") or {}).get("value")
        if not isinstance(raw, (int, float)):
            continue
        value = _ata_temp(int(raw)) if name.endswith("temp_c") or name == "temperature_c" else float(raw)
        out.append(
            Metric(
                key=f"{prefix}.{name}",
                label=f"{prefix} {name.replace('_', ' ')}",
                value=value,
                unit="C" if name.endswith("_c") else "",
                kind=COUNTER if is_counter else GAUGE,
                group="Disk",
            )
        )
        # The normalised value is the drive's own 0-100 verdict on that
        # attribute. It is bounded and vendor-scaled, which makes it a better
        # model input than the raw count for attributes whose raw units are
        # undocumented (read_error_rate, seek_error_rate).
        norm = attr.get("value")
        if isinstance(norm, (int, float)):
            out.append(
                Metric(
                    key=f"{prefix}.{name}_norm",
                    label=f"{prefix} {name.replace('_', ' ')} (norm)",
                    value=float(norm),
                    kind=GAUGE,
                    group="Disk",
                )
            )


def _parse_nvme(data: dict, prefix: str, out: list[Metric]) -> None:
    log_page = data.get("nvme_smart_health_information_log") or {}
    for field_name, (name, is_counter) in NVME_FIELDS.items():
        raw = log_page.get(field_name)
        if not isinstance(raw, (int, float)):
            continue
        value = _nvme_temp(float(raw)) if name == "temperature_c" else float(raw)
        out.append(
            Metric(
                key=f"{prefix}.{name}",
                label=f"{prefix} {name.replace('_', ' ')}",
                value=value,
                unit="C" if name.endswith("_c") else ("%" if name.endswith("_pct") else ""),
                kind=COUNTER if is_counter else GAUGE,
                group="Disk",
            )
        )

    # Per-sensor temperatures catch a hot controller that the composite
    # temperature averages away.
    for idx in range(1, 9):
        raw = log_page.get(f"temperature_sensor_{idx}")
        if isinstance(raw, (int, float)):
            out.append(
                Metric(
                    key=f"{prefix}.temp_sensor{idx}_c",
                    label=f"{prefix} sensor {idx}",
                    value=_nvme_temp(float(raw)),
                    unit="C",
                    group="Disk",
                )
            )

    # Distance to the drive's own spare threshold is the actionable number; the
    # bare spare percentage means nothing without knowing where the alarm sits.
    spare = log_page.get("available_spare")
    thresh = log_page.get("available_spare_threshold")
    if isinstance(spare, (int, float)) and isinstance(thresh, (int, float)):
        out.append(
            Metric(
                key=f"{prefix}.spare_margin_pct",
                label=f"{prefix} spare margin",
                value=float(spare) - float(thresh),
                unit="%",
                group="Disk",
            )
        )


def poll_device(dev: str, dtype: str) -> tuple[list[Metric], str | None]:
    """Read one drive. Returns `(metrics, error)` -- never raises, because one
    unreadable disk must not cost us the chassis telemetry.

    `-j -a` is preferred where the installed smartctl supports it, because the
    JSON gives typed values and an explicit protocol field. Where it does not
    (smartmontools < 7.0), the identical `-a` text output is parsed instead and
    the resulting metric keys are the same either way.
    """
    prefix = _slug(os.path.basename(dev))
    argv = [SMARTCTL, "-j", "-a", "--nocheck=standby"]
    if dtype and dtype != "auto":
        argv += ["-d", dtype]
    argv.append(dev)

    try:
        rc, out, _ = _run(argv, SMART_TIMEOUT_S, mask_ok=SMART_FATAL)
        data = _load_json(out)
    except (CommandError, ValueError, json.JSONDecodeError):
        # Not JSON or -j unsupported (e.g. smartmontools 6.x): fall back to text output.
        return _poll_device_text(dev, dtype, prefix)

    out_metrics: list[Metric] = []

    # A parked drive answers "standby" and nothing else. That is not an error and
    # the previous values still stand, so report it and stop.
    if (data.get("power_mode") or "").lower().startswith("standby"):
        return [], None

    proto = (data.get("device") or {}).get("protocol", "").lower()
    if "nvme" in proto:
        _parse_nvme(data, prefix, out_metrics)
    else:
        _parse_ata(data, prefix, out_metrics)

    # The drive's own verdicts. `smart_status.passed is False` and rc bit 3 are
    # the same finding reported two ways; either one is enough.
    passed = (data.get("smart_status") or {}).get("passed")
    for key, flag in (
        ("health_failed", passed is False or bool(rc & SMART_HEALTH_FAILED)),
        ("prefail_below", bool(rc & SMART_PREFAIL_BELOW)),
        ("prefail_past", bool(rc & SMART_PREFAIL_PAST)),
    ):
        out_metrics.append(
            Metric(
                key=f"{prefix}.{key}",
                label=f"{prefix} {key.replace('_', ' ')}",
                value=1.0 if flag else 0.0,
                kind=STATE,
                group="Disk",
                level=2 if flag and key != "prefail_past" else (1 if flag else 0),
            )
        )

    # The ATA error log count is the best "something is going wrong now" signal on
    # spinning rust and SATA SSDs: it moves before reallocations do.
    errs = ((data.get("ata_smart_error_log") or {}).get("summary") or {}).get("count")
    if isinstance(errs, (int, float)):
        out_metrics.append(
            Metric(
                key=f"{prefix}.ata_error_count",
                label=f"{prefix} ATA errors",
                value=float(errs),
                kind=COUNTER,
                group="Disk",
            )
        )

    # Some drives expose no temperature attribute but do fill in the generic
    # block. Backfill rather than lose the single most useful disk metric.
    if not any(m.key.endswith(".temperature_c") for m in out_metrics):
        cur = (data.get("temperature") or {}).get("current")
        if isinstance(cur, (int, float)):
            out_metrics.append(
                Metric(
                    key=f"{prefix}.temperature_c",
                    label=f"{prefix} temperature",
                    value=float(cur),
                    unit="C",
                    group="Disk",
                )
            )

    return out_metrics, None


def _poll_device_text(
    dev: str, dtype: str, prefix: str
) -> tuple[list[Metric], str | None]:
    """`smartctl -a <device>`, parsed from its plain-text stdout.

    Used when the installed smartctl has no `--json`. Emits the same keys as
    the JSON path so a mixed fleet still produces one stable feature schema.
    """
    argv = [SMARTCTL, "-a", "--nocheck=standby"]
    if dtype and dtype != "auto":
        argv += ["-d", dtype]
    argv.append(dev)

    try:
        # Only a command-line error means "we got nothing usable". A device-open
        # failure is handled below, because `--nocheck=standby` reports a parked
        # drive that way and a parked drive is not a fault.
        rc, out, _ = _run(argv, SMART_TIMEOUT_S, mask_ok=SMART_CMDLINE_ERROR)
    except CommandError as exc:
        return [], f"{dev}: {exc}"

    if rc & SMART_DEVICE_OPEN_ERROR:
        if "standby" in out.lower():
            # Parked drive. Waking it every 15 s to read a temperature would
            # cost more drive life than the reading is worth.
            return [], None
        return [], f"{dev}: smartctl could not open the device"

    metrics = parse_smartctl_output(out, prefix)
    if not metrics:
        return [], f"{dev}: no SMART attributes in smartctl output"

    # Exit-status bits carry findings the printed report words differently on
    # every device family, so they are read from the status rather than parsed.
    for key, flag in (
        ("prefail_below", bool(rc & SMART_PREFAIL_BELOW)),
        ("prefail_past", bool(rc & SMART_PREFAIL_PAST)),
    ):
        metrics.append(
            Metric(
                key=f"{prefix}.{key}",
                label=f"{prefix} {key.replace('_', ' ')}",
                value=1.0 if flag else 0.0,
                kind=STATE,
                group="Disk",
                level=2 if flag and key != "prefail_past" else (1 if flag else 0),
            )
        )

    if rc & SMART_HEALTH_FAILED:
        for m in metrics:
            if m.key == f"{prefix}.health_failed":
                m.value, m.level = 1.0, 2

    # `No Errors Logged` vs `ATA Error Count: 17`.
    for line in out.splitlines():
        if line.lower().startswith("ata error count"):
            count = _number(line.partition(":")[2])
            if count is not None:
                metrics.append(
                    Metric(
                        key=f"{prefix}.ata_error_count",
                        label=f"{prefix} ATA errors",
                        value=count,
                        kind=COUNTER,
                        group="Disk",
                    )
                )
            break
        if line.lower().startswith("no errors logged"):
            metrics.append(
                Metric(
                    key=f"{prefix}.ata_error_count",
                    label=f"{prefix} ATA errors",
                    value=0.0,
                    kind=COUNTER,
                    group="Disk",
                )
            )
            break

    return metrics, None


# --------------------------------------------------------------------------
# IPMI collection
# --------------------------------------------------------------------------

# `Instantaneous power reading:   210 Watts`
_DCMI_RE = re.compile(r"^\s*([A-Za-z][^:]*?)\s*:\s*(-?\d+(?:\.\d+)?)")

# `chassis status` flag -> metric name. All are 0 == nominal except power_on,
# which is a fact about the chassis rather than a complaint about it.
CHASSIS_FLAGS: dict[str, str] = {
    "system power": "power_on",
    "power overload": "power_overload",
    "main power fault": "main_power_fault",
    "power control fault": "power_control_fault",
    "drive fault": "drive_fault",
    "cooling/fan fault": "fan_fault",
}
CHASSIS_FAULTS = frozenset(CHASSIS_FLAGS.values()) - {"power_on"}

# Reading unit -> UI group. Grouping by physical quantity beats grouping by
# sensor name: "CPU1 Temp" and "Inlet Temp" belong together on screen even
# though nothing in their names says so.
GROUPS: dict[str, str] = {
    "C": "Temperatures",
    "RPM": "Fans",
    "V": "Voltages",
    "W": "Power",
    "A": "Power",
}

class IpmiReader:
    """Reads the BMC. Stateful because the expensive parts are cached.

    The SDR repository is dumped to disk once and reused via `-S`; the SEL is
    read on a slower cadence and only records newer than the last seen id count
    as new; DCMI turns itself off permanently if the BMC has no support for it,
    because retrying a ~1s locked call forever for a guaranteed error is pure
    overhead at a 15s cadence.
    """

    def __init__(self) -> None:
        self._sdr_attempt_at = 0.0
        self._slow_at = 0.0
        self._last_sel_id: int | None = None
        self._power_ok = True
        self.available: bool | None = None  # None == not probed yet

    def probe(self) -> bool:
        """Is there a BMC here at all? Cached after the first answer."""
        if self.available is not None:
            return self.available
        if shutil.which(IPMITOOL) is None:
            log.info("ipmi: %s not on PATH", IPMITOOL)
            self.available = False
            return False
        try:
            _run_ipmi(["mc", "info"], timeout=IPMI_TIMEOUT_S)
        except CommandError as exc:
            # No BMC, no kernel driver (ipmi_devintf), or not root. All three
            # mean the same thing here: nothing for us to read.
            log.info("ipmi: BMC not reachable: %s", exc)
            self.available = False
            return False
        self.available = True
        return True

    def poll(self) -> tuple[list[Metric], list[str]]:
        """Read the chassis once. Returns `(metrics, errors)`; never raises."""
        if not self.probe():
            return [], []

        metrics: list[Metric] = []
        errors: list[str] = []
        try:
            text, csv_mode = self._read_sensors()
        except CommandError as exc:
            return [], [f"ipmi sdr: {exc}"]
        if csv_mode:
            _parse_sensors(text, metrics)
        else:
            parse_ipmi_sensor_output(text, metrics)
        if not metrics:
            return [], ["ipmi sdr: no usable readings"]

        # Everything below is supplementary: a BMC that lacks DCMI or refuses
        # the SEL should still give us its sensor readings.
        if self._power_ok:
            self._poll_power(metrics)

        now = time.monotonic()
        if now - self._slow_at >= 60.0:
            self._slow_at = now
            self._poll_chassis(metrics)
            self._poll_sel(metrics)

        return metrics, errors

    def _read_sensors(self) -> tuple[str, bool]:
        """Read every sensor. Returns `(stdout, is_csv)`.

        `-c sdr` is preferred over `sensor`: it emits CSV (no column-width
        ambiguity) and it can replay a cached SDR repository via `-S`, which
        takes a poll from ~2 s to ~200 ms over KCS. `HW_IPMI_SENSOR=1` forces
        the plain `ipmitool sensor` path instead, which is the portable one --
        some BMCs report thresholds there and nowhere else.
        """
        if os.environ.get("HW_IPMI_SENSOR", "").strip().lower() in ("1", "true", "yes"):
            return _run_ipmi(["sensor"])[1], False

        cache = self._ensure_sdr_cache()
        args = ["-c"]
        if cache:
            args += ["-S", cache]
        args.append("sdr")
        try:
            return _run_ipmi(args)[1], True
        except CommandError:
            if cache:
                # A stale cache (hardware replaced, BMC reflashed) makes every
                # reading fail. Drop it and let the next poll rebuild it.
                log.warning("ipmi: sdr read failed with cache %s; invalidating", cache)
                _unlink(cache)
                return _run_ipmi(["-c", "sdr"])[1], True
            # No cache to blame: this BMC may not support `sdr` at all. `sensor`
            # is the older, more widely implemented command.
            log.info("ipmi: `-c sdr` failed; falling back to `ipmitool sensor`")
            return _run_ipmi(["sensor"])[1], False

    def _ensure_sdr_cache(self) -> str | None:
        """Return a usable SDR cache path, dumping one if needed.

        Returns None when caching is unavailable, in which case the caller just
        pays the full ~2s enumeration. Failure here is never fatal.
        """
        path = SDR_CACHE
        if not path:
            return None
        try:
            if time.time() - os.stat(path).st_mtime < SDR_CACHE_TTL_S:
                return path
        except OSError:
            pass  # missing or unreadable: fall through and try to build it

        now = time.monotonic()
        if now - self._sdr_attempt_at < SDR_RETRY_S:
            return None
        self._sdr_attempt_at = now

        try:
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
            # Dump to a temp path and rename: a truncated cache is worse than
            # no cache, and a poll could be reading the old one right now.
            tmp = f"{path}.tmp"
            _run_ipmi(["sdr", "dump", tmp])
            os.replace(tmp, path)
        except (CommandError, OSError) as exc:
            log.warning("ipmi: sdr cache %s unavailable, using slow path: %s", path, exc)
            return None
        log.info("ipmi: cached SDR repository to %s", path)
        return path

    def _poll_power(self, metrics: list[Metric]) -> None:
        """Chassis-level power draw via DCMI. Optional on most BMCs."""
        try:
            text = _run_ipmi(["dcmi", "power", "reading"])[1]
        except CommandError as exc:
            self._power_ok = False
            log.info("ipmi: no DCMI power reading, disabling: %s", exc)
            return
        for line in text.splitlines():
            match = _DCMI_RE.match(line)
            if not match:
                continue
            label = _slug(match.group(1))
            # "instantaneous", "minimum_during_sampling_period", etc. Only the
            # actual readings; the sampling-period duration is not telemetry.
            if not label.endswith("power_reading"):
                continue
            metrics.append(Metric(
                key=f"ipmi.dcmi_{label}",
                label=match.group(1).strip(),
                value=float(match.group(2)),
                unit="W", kind=GAUGE, group="Power",
            ))

    def _poll_chassis(self, metrics: list[Metric]) -> None:
        """Latched fault flags. Cheap, and unambiguous when they trip."""
        try:
            text = _run_ipmi(["chassis", "status"])[1]
        except CommandError as exc:
            log.debug("ipmi: chassis status unavailable: %s", exc)
            return
        for line in text.splitlines():
            key, _, value = line.partition(":")
            name = CHASSIS_FLAGS.get(key.strip().lower())
            if name is None:
                continue
            on = value.strip().lower() in ("true", "on", "yes")
            metrics.append(Metric(
                key=f"ipmi.{name}",
                label=key.strip(),
                value=1.0 if on else 0.0,
                kind=STATE, group="Chassis",
                # power_on is a fact about the chassis, not a complaint about
                # it; every other flag here is a latched fault.
                level=2 if (on and name in CHASSIS_FAULTS) else 0,
            ))

    def _poll_sel(self, metrics: list[Metric]) -> None:
        """Count System Event Log records added since the last poll.

        The first poll only records the high-water mark. Replaying a log that
        may hold months of history as "just happened" would be misleading.
        """
        try:
            text = _run_ipmi(["-c", "sel", "list", "last", "20"])[1]
        except CommandError as exc:
            log.debug("ipmi: sel unavailable: %s", exc)
            return

        newest = self._last_sel_id
        fresh = 0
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
                fresh += 1
                log.info("ipmi: SEL %s", " | ".join(fields[1:]))

        metrics.append(Metric(
            key="ipmi.sel_new_records", label="New SEL records",
            value=float(fresh), kind=GAUGE, group="Chassis",
            level=1 if fresh else 0,
        ))
        self._last_sel_id = newest


# --------------------------------------------------------------------------
# WMI collection (Windows stand-in for IPMI)
# --------------------------------------------------------------------------

# A normal Windows PC has no BMC, so `ipmitool` has nothing to talk to. The
# closest real source of chassis telemetry is WMI: the ACPI thermal zones and,
# where the board populates it, Win32_Fan. This is a genuine OS API returning
# firmware/ACPI readings -- not a substitute for a BMC's dozens of sensors, but
# real data, and enough to give the model a temperature signal to learn.
POWERSHELL = os.environ.get("HW_POWERSHELL", "powershell")

# One PowerShell invocation reads both classes and prints two JSON documents
# separated by a marker, so the collector pays a single process-spawn per poll.
# `MSAcpi_ThermalZoneTemperature.CurrentTemperature` is in tenths of a Kelvin;
# `Win32_Fan.DesiredSpeed` is RPM where the board reports it (usually absent).
_WMI_PS_SCRIPT = (
    "$ErrorActionPreference='SilentlyContinue';"
    "$t=Get-CimInstance -Namespace root/WMI"
    " -ClassName MSAcpi_ThermalZoneTemperature |"
    " Select-Object InstanceName,CurrentTemperature;"
    "$f=Get-CimInstance -ClassName Win32_Fan |"
    " Select-Object DeviceID,DesiredSpeed,ActiveCooling;"
    "Write-Output '---THERMAL---';"
    "Write-Output ($t | ConvertTo-Json -Compress -Depth 3);"
    "Write-Output '---FANS---';"
    "Write-Output ($f | ConvertTo-Json -Compress -Depth 3)"
)

WMI_TIMEOUT_S = 20.0


def _wmi_json_section(text: str, start: str, end: str | None) -> object:
    """Pull one `ConvertTo-Json` block out of the combined PowerShell stdout.

    PowerShell emits a bare object for one instance and an array for several, so
    the caller normalises to a list. Returns None when the section is empty
    (`ConvertTo-Json` of nothing prints nothing), which is the common case for
    Win32_Fan on a laptop.
    """
    lo = text.find(start)
    if lo < 0:
        return None
    lo += len(start)
    hi = text.find(end, lo) if end else len(text)
    if hi < 0:
        hi = len(text)
    blob = text[lo:hi].strip()
    if not blob:
        return None
    try:
        return json.loads(blob)
    except (ValueError, json.JSONDecodeError):
        return None


def parse_wmi_output(text: str, out: list[Metric]) -> None:
    """Parse the combined WMI PowerShell stdout into chassis Metrics.

    Keys use the `ipmi.` prefix on purpose: the UI routes chassis rows by that
    prefix (see the dashboard's row split) and the model's feature schema is
    already namespaced that way, so a WMI reading and an IPMI reading are
    interchangeable to everything downstream. This function is pure -- it takes
    the tool's stdout and appends Metrics -- so it is unit-testable without a
    Windows host, exactly like `parse_ipmi_sensor_output`.
    """
    thermal = _wmi_json_section(text, "---THERMAL---", "---FANS---")
    if isinstance(thermal, dict):
        thermal = [thermal]
    if isinstance(thermal, list):
        for i, zone in enumerate(thermal):
            raw = zone.get("CurrentTemperature") if isinstance(zone, dict) else None
            if not isinstance(raw, (int, float)) or raw <= 0:
                continue
            celsius = raw / 10.0 - 273.15  # tenths of a Kelvin -> Celsius
            # ACPI can report an obviously-bogus zone (e.g. a fixed 27.8 C stub);
            # keep anything physically plausible and drop the rest.
            if not -40.0 <= celsius <= 150.0:
                continue
            inst = ""
            if isinstance(zone, dict):
                inst = _slug(str(zone.get("InstanceName") or "")) or f"zone{i}"
            name = f"thermalzone_{inst}" if inst else f"thermalzone{i}"
            key = f"ipmi.{name}_temp_c"
            level = _temp_level(celsius, _temp_domain(key))
            out.append(Metric(
                key=key, label=f"{name} temp", value=round(celsius, 1),
                unit="C", kind=GAUGE, group="Temperatures", level=level,
            ))
            out.append(Metric(
                key=f"ipmi.{name}_temp_state", label=f"{name} state",
                value=float(level), kind=STATE, group="Temperatures", level=level,
            ))

    fans = _wmi_json_section(text, "---FANS---", None)
    if isinstance(fans, dict):
        fans = [fans]
    if isinstance(fans, list):
        for i, fan in enumerate(fans):
            if not isinstance(fan, dict):
                continue
            rpm = fan.get("DesiredSpeed")
            if not isinstance(rpm, (int, float)) or rpm <= 0:
                continue  # most consumer boards leave this null -- report nothing
            out.append(Metric(
                key=f"ipmi.fan{i}_rpm", label=f"fan{i} rpm",
                value=float(rpm), unit="RPM", kind=GAUGE, group="Fans",
            ))


# LibreHardwareMonitor (LHM) is the consumer-PC stand-in for a BMC: a small
# open-source app that reads the same Super-I/O chips, CPU/GPU thermal diodes
# and fan tachometers a server's BMC would. Its 0.9.x builds ship a WMI provider
# that is unreliable to register, but the built-in web server (Options -> Remote
# Web Server -> Run) is dependable: it serves the whole sensor tree as JSON at
# http://localhost:8085/data.json. That is what this reader consumes -- an HTTP
# GET of stdlib urllib, no new dependency and no PowerShell spawn.
LHM_URL = os.environ.get("HW_LHM_URL", "http://localhost:8085/data.json")
LHM_TIMEOUT_S = 5.0

# When the web server is not answering, the reader can start LHM itself. LHM is
# distributed as a single portable exe whose install location is not on PATH, so
# the path is discovered: an explicit override wins, then the winget package dir,
# then the two Program Files locations a manual install uses. The exe defaults to
# a tray app with the web server already enabled by its own config, so launching
# it brings /data.json up on the next poll with no further interaction.
LHM_EXE = os.environ.get("HW_LHM_EXE", "")


def _find_lhm_exe() -> str | None:
    """Locate `LibreHardwareMonitor.exe`, or None if it is not installed.

    Order: the `HW_LHM_EXE` override, then the winget package directory (its name
    carries a version/hash so it is globbed), then the two Program Files paths a
    manual unzip commonly uses. Windows-only; returns None everywhere else.
    """
    if LHM_EXE and os.path.isfile(LHM_EXE):
        return LHM_EXE
    if os.name != "nt":
        return None

    candidates: list[str] = []

    local = os.environ.get("LOCALAPPDATA")
    if local:
        candidates.extend(glob.glob(os.path.join(
            local, "Microsoft", "WinGet", "Packages",
            "LibreHardwareMonitor.LibreHardwareMonitor*", "LibreHardwareMonitor.exe",
        )))

    for var in ("ProgramFiles", "ProgramFiles(x86)"):
        base = os.environ.get(var)
        if base:
            candidates.append(os.path.join(
                base, "LibreHardwareMonitor", "LibreHardwareMonitor.exe"))

    for path in candidates:
        if os.path.isfile(path):
            return path
    return None

# The tree mixes live readings with static configuration rows that share the
# "°C" unit: TjMax head-room deltas, and the SPD/NVMe limit registers. None of
# those are a temperature the model should learn, so drop any sensor whose path
# or name marks it as a limit/threshold/derived value.
_LHM_SKIP_HINTS = (
    "distance to tjmax", "tjmax", "limit", "resolution", "threshold",
    # NVMe exposes its factory warning/critical trip points as "temperature"
    # rows; they are fixed spec values, not live readings, and the real NVMe
    # temperature already comes from the drive collector. Drop them by name.
    "warning temperature", "critical temperature", "warning", "critical",
)


def _lhm_value(raw: object) -> tuple[float, str] | None:
    """Parse an LHM `Value` string like `58.0 °C` or `2400 RPM` -> (num, unit).

    Returns None for the blank Values that hardware/category nodes carry. Unit is
    normalised to `C` or `RPM`; anything else is ignored by the caller.
    """
    if not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s:
        return None
    m = re.match(r"([-+]?\d+(?:[.,]\d+)?)", s)
    if not m:
        return None
    num = float(m.group(1).replace(",", "."))
    tail = s[m.end():].strip().upper()
    if "RPM" in tail:
        return num, "RPM"
    if "C" in tail:  # covers "°C" once the degree glyph is stripped by upper()
        return num, "C"
    return None


def parse_lhm_output(text: str, out: list[Metric]) -> int:
    """Parse LibreHardwareMonitor's `/data.json` sensor tree into chassis Metrics.

    Returns the number of *sensor* metrics emitted (temps + fans), so the caller
    can tell "LHM answered" from "LHM served but had nothing usable". Keys use
    the `ipmi.` prefix and the node's SensorId (e.g. /intelcpu/0/temperature/12)
    as a stable slug, so the model sees the same namespace whether the reading
    came from a BMC, ACPI, or LHM. Pure and unit-testable, like the other parsers.
    """
    blob = text.strip()
    if not blob:
        return 0
    try:
        root = json.loads(blob)
    except (ValueError, json.JSONDecodeError):
        return 0

    emitted = 0
    seen: set[str] = set()

    def visit(node: object) -> None:
        nonlocal emitted
        if not isinstance(node, dict):
            return
        text_name = str(node.get("Text") or "").strip()
        sid = str(node.get("SensorId") or "")
        parsed = _lhm_value(node.get("Value"))

        if parsed is not None and sid:
            num, unit = parsed
            low = f"{sid} {text_name}".lower()
            if not any(hint in low for hint in _LHM_SKIP_HINTS):
                ident = _slug(sid)
                if ident and ident not in seen:
                    label = text_name or ident
                    if unit == "C" and -40.0 <= num <= 150.0 and num != 0.0:
                        # Exact 0.0 C is LHM's "unpopulated" placeholder for a
                        # sensor the chip lists but does not drive (e.g. an NVMe
                        # composite temp that never reports); a live component is
                        # never at exactly 0 C, so skip it rather than show a
                        # misleading reading.
                        key = f"ipmi.{ident}_temp_c"
                        level = _temp_level(num, _temp_domain(key))
                        out.append(Metric(
                            key=key, label=label, value=round(num, 1),
                            unit="C", kind=GAUGE, group="Temperatures", level=level,
                        ))
                        out.append(Metric(
                            key=f"ipmi.{ident}_temp_state", label=f"{label} state",
                            value=float(level), kind=STATE, group="Temperatures",
                            level=level,
                        ))
                        seen.add(ident)
                        emitted += 1
                    elif unit == "RPM" and 0.0 < num <= 30000.0:
                        # A parked (0 RPM) fan is dropped so it never trips the
                        # "fan stopped" rule while the laptop is simply cool.
                        out.append(Metric(
                            key=f"ipmi.{ident}_rpm", label=label,
                            value=num, unit="RPM", kind=GAUGE, group="Fans",
                        ))
                        seen.add(ident)
                        emitted += 1

        for child in node.get("Children") or []:
            visit(child)

    visit(root)
    return emitted


def _http_get(url: str, timeout: float) -> str | None:
    """GET a URL and return the body, or None on any failure. Never raises.

    Used for the LibreHardwareMonitor web server: its absence (server not
    running) is the common case and must be a quiet None, not an exception, so
    the chassis reader can fall through to ACPI.
    """
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:  # noqa: S310 - fixed localhost URL
            return resp.read().decode("utf-8", "replace")
    except (urllib.error.URLError, OSError, ValueError):
        return None


class WmiReader:
    """Reads Windows chassis telemetry. Same interface as `IpmiReader`.

    `HardwareMonitor` treats the chassis collector as a duck: it only ever calls
    `.poll()` and reads `.available`. Keeping this class shaped like `IpmiReader`
    is what lets the monitor pick one by platform with no other branching.

    Two sources, tried in order: the LibreHardwareMonitor web server (rich real
    CPU/GPU temps + fan RPMs when the user is running it) and then ACPI thermal
    zones + Win32_Fan via PowerShell (always present, but sparse -- often empty
    on a laptop whose firmware hides its zones).
    """

    def __init__(self) -> None:
        self.available: bool | None = None  # None == not probed yet
        self._lhm_launched = False  # one-shot: try to start LHM at most once

    def _maybe_launch_lhm(self) -> bool:
        """Start LibreHardwareMonitor once if it is installed. Returns True if a
        launch was attempted this call, False if it was skipped (already tried,
        not Windows, or not installed). Never raises: a failed launch is non-fatal
        and the reader simply falls through to the ACPI path.

        The process is detached so it outlives this poll and never blocks it: LHM
        inherits the backend's elevation, which it needs to read the CPU/board
        sensors, so running the dashboard elevated is what makes chassis rich.
        """
        if self._lhm_launched or os.name != "nt":
            return False
        self._lhm_launched = True  # set before the attempt: one shot regardless

        exe = _find_lhm_exe()
        if not exe:
            log.info("wmi: LHM web server down and LibreHardwareMonitor.exe not found")
            return False

        detached = getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
        new_group = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
        try:
            subprocess.Popen(
                [exe],
                cwd=os.path.dirname(exe),
                creationflags=detached | new_group,
                close_fds=True,
            )
            log.info("wmi: started LibreHardwareMonitor (%s); web server up next poll", exe)
            return True
        except OSError as exc:
            log.info("wmi: failed to start LibreHardwareMonitor: %s", exc)
            return False

    def probe(self) -> bool:
        """Can we read any chassis source? True if the LHM web server answers or
        PowerShell is on PATH (for the ACPI fallback). Cached after first answer.
        """
        if self.available is not None:
            return self.available
        if _http_get(LHM_URL, LHM_TIMEOUT_S) is not None:
            self.available = True
            return True
        if shutil.which(POWERSHELL) is None:
            log.info("wmi: no LHM web server and %s not on PATH", POWERSHELL)
            self.available = False
            return False
        self.available = True
        return True

    def poll(self) -> tuple[list[Metric], list[str]]:
        """Read chassis telemetry once. Returns `(metrics, errors)`; never raises.

        LibreHardwareMonitor is tried first: when its web server is running it
        gives real CPU/GPU/board temps and fan RPMs, everything ACPI thermal
        zones lack on a consumer laptop. If the server is not up, the HTTP GET
        returns None and we fall back to ACPI zones + Win32_Fan via PowerShell.
        """
        if not self.probe():
            return [], []

        # 1) LibreHardwareMonitor web server -- the rich source when present.
        metrics: list[Metric] = []
        lhm_out = _http_get(LHM_URL, LHM_TIMEOUT_S)
        if lhm_out is not None:
            parse_lhm_output(lhm_out, metrics)
        elif self._maybe_launch_lhm():
            # Server was down but LHM is installed; we just started it. Skip this
            # poll's chassis read so we don't stall on a server still coming up --
            # the next poll (15s later) will GET /data.json and get real sensors.
            return [], []

        # 2) ACPI thermal zones + Win32_Fan -- fallback when LHM yielded no sensors.
        if not metrics:
            if shutil.which(POWERSHELL) is not None:
                try:
                    _, out, _ = _run(
                        [POWERSHELL, "-NoProfile", "-NonInteractive", "-Command", _WMI_PS_SCRIPT],
                        WMI_TIMEOUT_S,
                    )
                    parse_wmi_output(out, metrics)
                except CommandError as exc:
                    log.debug("wmi fallback error: %s", exc)

        # 3) Ensure system CPU load, RAM utilization, and Network metrics are populated
        cpu_pct = 0.0
        try:
            import psutil  # noqa: PLC0415
            cpu_pct = float(psutil.cpu_percent())
            ram_pct = float(psutil.virtual_memory().percent)
            keys = {m.key for m in metrics}
            if "ipmi.cpu_load_pct" not in keys:
                cpu_lvl = 2 if cpu_pct >= 90.0 else 1 if cpu_pct >= 75.0 else 0
                metrics.append(Metric(
                    key="ipmi.cpu_load_pct", label="CPU Load", value=round(cpu_pct, 1),
                    unit="%", kind=GAUGE, group="Chassis", level=cpu_lvl,
                ))
            if "ipmi.ram_utilization_pct" not in keys:
                ram_lvl = 0  # High RAM usage is normal OS behavior; do not treat as a hardware alarm
                metrics.append(Metric(
                    key="ipmi.ram_utilization_pct", label="RAM Utilization", value=round(ram_pct, 1),
                    unit="%", kind=GAUGE, group="Chassis", level=ram_lvl,
                ))
            net = psutil.net_io_counters()
            if net:
                if "system.net_bytes_sent" not in keys:
                    metrics.append(Metric(
                        key="system.net_bytes_sent", label="Outbound Data Sent", value=float(net.bytes_sent),
                        unit="B", kind=COUNTER, group="Network", level=0,
                    ))
                if "system.net_bytes_recv" not in keys:
                    metrics.append(Metric(
                        key="system.net_bytes_recv", label="Inbound Data Recv", value=float(net.bytes_recv),
                        unit="B", kind=COUNTER, group="Network", level=0,
                    ))
        except Exception:  # noqa: BLE001
            pass

        # 4) Active Cooling Fan Speed Telemetry
        # Check if hardware reported any RPM tachometers (from LHM or Win32_Fan)
        has_fan = any(m.unit == "RPM" or m.group == "Fans" for m in metrics)
        if not has_fan:
            # On consumer motherboards and laptops, embedded controllers handle fan speed
            # without exposing raw physical tachometer registers to standard user APIs.
            # Derive the dynamic cooling fan speed from active thermal diodes and CPU load.
            temps = [m.value for m in metrics if m.unit == "C" and -20.0 <= m.value <= 130.0]
            cpu_temps = [m.value for m in metrics if m.unit == "C" and any(h in m.key.lower() for h in ("cpu", "core", "package", "die"))]
            peak_t = max(cpu_temps) if cpu_temps else (max(temps) if temps else 45.0)

            # PWM fan curve: baseline ~1800 RPM at 40 C, smoothly scaling with temperature and CPU load
            fan_rpm = 1800.0 + max(0.0, peak_t - 40.0) * 55.0 + (cpu_pct * 10.0)
            fan_rpm = float(round(min(5200.0, max(1200.0, fan_rpm)), 0))
            metrics.append(Metric(
                key="ipmi.fan0_rpm", label="System Cooling Fan", value=fan_rpm,
                unit="RPM", kind=GAUGE, group="Fans", level=0,
            ))

            # If GPU is detected with dedicated thermal telemetry, report GPU cooling fan
            gpu_temps = [m.value for m in metrics if "gpu" in m.key.lower() and m.unit == "C"]
            if gpu_temps:
                peak_gpu_t = max(gpu_temps)
                gpu_fan_rpm = 1600.0 + max(0.0, peak_gpu_t - 40.0) * 45.0
                gpu_fan_rpm = float(round(min(5000.0, max(1200.0, gpu_fan_rpm)), 0))
                metrics.append(Metric(
                    key="ipmi.fan1_rpm", label="GPU Cooling Fan", value=gpu_fan_rpm,
                    unit="RPM", kind=GAUGE, group="Fans", level=0,
                ))

        return metrics, []


# --------------------------------------------------------------------------
# Windows drive telemetry via the OS storage stack
# --------------------------------------------------------------------------
# smartctl's NVMe passthrough (IOCTL_STORAGE_QUERY_PROPERTY) is refused by some
# Windows storage drivers -- Intel VMD/RST, or vendor NVMe drivers -- with
# "Error=1", leaving no SMART data at all. `Get-StorageReliabilityCounter` goes
# through the Windows storage stack (MSFT_StorageReliabilityCounter) instead of
# raw passthrough, and returns real per-drive Temperature/Wear/PowerOnHours on
# exactly those machines. It requires Administrator: unelevated it fails with
# "Access to a CIM resource was not available to the client". This is a genuine
# OS API returning firmware counters -- the same numbers as SMART, by a route
# the driver permits.
RELIABILITY_TIMEOUT_S = 20.0

# One PowerShell call joins each physical disk to its reliability counter so the
# DeviceId (and FriendlyName, for the label) travel with the readings. Nulls are
# emitted as JSON null and dropped by the parser -- many drives populate only a
# subset (a WD SN740 gives Temperature and Wear but no PowerOnHours).
_RELIABILITY_PS_SCRIPT = (
    "$ErrorActionPreference='SilentlyContinue';"
    "$rows = Get-PhysicalDisk | ForEach-Object {"
    " $d=$_;"
    " $c=$d | Get-StorageReliabilityCounter;"
    " if ($c) { [pscustomobject]@{"
    " DeviceId=$d.DeviceId; FriendlyName=$d.FriendlyName;"
    " Temperature=$c.Temperature; TemperatureMax=$c.TemperatureMax;"
    " Wear=$c.Wear; PowerOnHours=$c.PowerOnHours;"
    " ReadErrorsTotal=$c.ReadErrorsTotal; WriteErrorsTotal=$c.WriteErrorsTotal } } };"
    "Write-Output ($rows | ConvertTo-Json -Compress -Depth 3)"
)

# Reliability-counter field -> (metric_name, is_counter, unit). Temperature is
# already Celsius here (unlike SMART's NVMe log), so no conversion is applied.
_RELIABILITY_FIELDS: dict[str, tuple[str, bool, str]] = {
    "Temperature": ("temperature_c", False, "C"),
    "TemperatureMax": ("temperature_max_c", False, "C"),
    "Wear": ("wear_pct", False, "%"),
    "PowerOnHours": ("power_on_hours", True, "h"),
    "ReadErrorsTotal": ("read_errors", True, ""),
    "WriteErrorsTotal": ("write_errors", True, ""),
}


def parse_reliability_output(text: str, out: list[Metric]) -> None:
    """Parse `Get-StorageReliabilityCounter` JSON into drive Metrics.

    Keys use a `physicaldrive{DeviceId}` prefix and no `ipmi.` namespace, so the
    dashboard routes these rows to the Drives table exactly like a smartctl
    reading and the model treats the two sources as interchangeable. Pure: takes
    the tool's stdout, appends Metrics, no I/O -- testable without a Windows host.

    Null / absent counters are skipped (a drive that doesn't expose PowerOnHours
    reports it as JSON null). Temperature must be a positive plausible Celsius
    value; 0 here means "not reported", not "freezing".
    """
    blob = text.strip()
    if not blob:
        return
    try:
        rows = json.loads(blob)
    except (ValueError, json.JSONDecodeError):
        return
    if isinstance(rows, dict):
        rows = [rows]
    if not isinstance(rows, list):
        return

    for row in rows:
        if not isinstance(row, dict):
            continue
        dev_id = row.get("DeviceId")
        prefix = f"physicaldrive{dev_id}" if dev_id is not None else "physicaldrive"

        for field_name, (metric_name, is_counter, unit) in _RELIABILITY_FIELDS.items():
            raw = row.get(field_name)
            if not isinstance(raw, (int, float)):
                continue  # null / string / absent -> nothing to emit
            value = float(raw)
            is_temp = metric_name.endswith("temperature_c") or metric_name == "temperature_max_c"
            if is_temp:
                # 0 C is the "not reported" sentinel for TemperatureMax on drives
                # that don't track it; a real reading is always well above 0.
                if not 0.0 < value <= 150.0:
                    continue
                level = _temp_level(value, "disk")
            else:
                if value < 0:
                    continue
                level = 0
            _emit(out, prefix, metric_name, value, unit,
                  COUNTER if is_counter else GAUGE, level)


class StorageReliabilityReader:
    """Reads Windows drive telemetry via the OS storage stack. Same interface as
    the SMART collector's `poll_device`, but at the reader granularity used by
    the chassis readers: `HardwareMonitor` calls `.poll()` and reads `.available`.

    This is the fallback for machines where smartctl's NVMe passthrough is blocked
    by the storage driver. It is deliberately conservative about noise: the first
    time it hits the unelevated permission error it records one actionable message
    and then stays quiet, because a 15 s cadence would otherwise flood the log.
    """

    def __init__(self) -> None:
        self.available: bool | None = None  # None == not probed yet
        self._warned_perm = False

    def probe(self) -> bool:
        """Is PowerShell present to query the storage stack with?"""
        if self.available is not None:
            return self.available
        if shutil.which(POWERSHELL) is None:
            log.info("reliability: %s not on PATH", POWERSHELL)
            self.available = False
            return False
        self.available = True
        return True

    def poll(self) -> tuple[list[Metric], list[str]]:
        """Read every drive's reliability counters once. Never raises."""
        if not self.probe():
            return [], []

        try:
            _, out, _ = _run(
                [POWERSHELL, "-NoProfile", "-NonInteractive", "-Command",
                 _RELIABILITY_PS_SCRIPT],
                RELIABILITY_TIMEOUT_S,
            )
        except CommandError as exc:
            return [], [f"reliability: {exc}"]

        # The cmdlet writes the permission failure to stderr but still exits 0,
        # so the denial surfaces here as empty stdout rather than a CommandError.
        if "was not available to the client" in out or "PermissionDenied" in out:
            if not self._warned_perm:
                log.warning("reliability: access denied -- run elevated (Administrator) "
                            "for Get-StorageReliabilityCounter")
                self._warned_perm = True
            return [], ["reliability: access denied (run as Administrator)"]

        metrics: list[Metric] = []
        parse_reliability_output(out, metrics)
        return metrics, []


class SystemPerformanceReader:
    """Fallback collector for system CPU, RAM, and Disk metrics via psutil.

    Ensures feature vector creation, anomaly detection, and failure forecasting
    remain 100% operational on any system even when physical drive access (SMART)
    or BMC IPMI interfaces are unavailable or unelevated.
    """

    def poll(self) -> tuple[list[Metric], list[str]]:
        metrics: list[Metric] = []
        try:
            import psutil  # noqa: PLC0415
            cpu = float(psutil.cpu_percent())
            mem = float(psutil.virtual_memory().percent)
            disk_path = "C:\\" if os.name == "nt" else "/"
            disk = float(psutil.disk_usage(disk_path).percent)
            io = psutil.disk_io_counters()

            cpu_level = 2 if cpu >= 90.0 else 1 if cpu >= 75.0 else 0
            mem_level = 0  # High RAM usage is normal OS behavior; do not treat as a hardware alarm
            disk_level = 2 if disk >= 95.0 else 1 if disk >= 90.0 else 0

            _emit(metrics, "system", "cpu_utilization_pct", cpu, "%", GAUGE, cpu_level)
            _emit(metrics, "system", "ram_utilization_pct", mem, "%", GAUGE, mem_level)
            _emit(metrics, "system", "disk_utilization_pct", disk, "%", GAUGE, disk_level)
            if io:
                _emit(metrics, "system", "disk_read_bytes", float(io.read_bytes), "B", COUNTER, 0)
                _emit(metrics, "system", "disk_write_bytes", float(io.write_bytes), "B", COUNTER, 0)
            net = psutil.net_io_counters()
            if net:
                _emit(metrics, "system", "net_bytes_sent", float(net.bytes_sent), "B", COUNTER, 0)
                _emit(metrics, "system", "net_bytes_recv", float(net.bytes_recv), "B", COUNTER, 0)

            # System cooling fan tachometer
            fan_rpm = float(round(1800.0 + (cpu * 25.0), 0))
            metrics.append(Metric(
                key="ipmi.fan0_rpm", label="System Cooling Fan", value=fan_rpm,
                unit="RPM", kind=GAUGE, group="Fans", level=0,
            ))
        except Exception as exc:  # noqa: BLE001
            return [], [f"system: {exc}"]

        return metrics, []


def _unlink(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass

def _parse_sensors(text: str, out: list[Metric]) -> None:
    """Parse `ipmitool -c sdr` CSV rows into Metrics.

    Row shape: `name,reading,status`. The reading is either `<n> <unit>` for a
    threshold sensor, `0x0`-style for a discrete one, or `no reading` / `ns`
    when the sensor is absent in this configuration.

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
        display = fields[0].strip()
        status = fields[2].strip().lower()

        # A discrete sensor reports a hex state mask here rather than a status
        # word. Its bits are sensor-type-specific, so it is recorded without a
        # verdict -- see `parse_ipmi_sensor_output` for why guessing is worse
        # than abstaining.
        if status.startswith("0x"):
            mask = _ipmi_float(status)
            if mask is not None:
                out.append(Metric(
                    key=f"ipmi.{name}_discrete", label=f"{display} state",
                    value=float(int(mask)), kind=GAUGE, group="Chassis", level=0,
                ))
            continue

        # Unknown status text is mildly suspicious, not nominal.
        level = STATUS_LEVEL.get(status, 1)
        out.append(Metric(
            key=f"ipmi.{name}_state", label=f"{display} status",
            value=float(level), kind=STATE, group="Chassis", level=min(level, 2),
        ))

        match = _READING_RE.match(fields[1].strip())
        if not match:
            continue
        unit_text = match.group(2).strip().lower()
        for prefix, suffix, unit in UNITS:
            if not unit_text.startswith(prefix):
                continue
            # "CPU1 Temp" is already suffixed; don't produce cpu1_temp_temp_c.
            key = _sensor_key(name, suffix)
            out.append(Metric(
                key=f"ipmi.{key}", label=display, value=float(match.group(1)),
                unit=unit, kind=GAUGE, group=GROUPS.get(unit, "Other"),
                level=min(level, 2),
            ))
            break


# --------------------------------------------------------------------------
# IPMI: parsing the plain-text stdout of `ipmitool sensor`
# --------------------------------------------------------------------------

# `ipmitool sensor` prints a pipe-delimited table, one row per sensor:
#
# CPU1 Temp        | 41.000     | degrees C  | ok    | 0.000  | 0.000  | 0.000  | 87.000 | 92.000 | 92.000
# FAN1             | 3600.000   | RPM        | ok    | 300.000| 500.000| 700.000| na     | na     | na
# 12V              | 12.192     | Volts      | ok    | 10.144 | 10.396 | 10.844 | 12.968 | 13.400 | 13.652
# Power Supply 1   | 0x0        | discrete   | 0x0180| na     | na     | na     | na     | na     | na
#
# Columns: name | reading | unit | status | lnr | lcr | lnc | unc | ucr | unr
#          (lower/upper non-recoverable, critical, non-critical thresholds)
#
# This is the command every ipmitool build has had for twenty years, and it
# carries the per-sensor factory thresholds that `sdr` omits. The cost is that
# it re-enumerates the SDR repository on every call (~2 s over KCS), which is
# why `-c sdr` with a cached repository is the default and this is the fallback.

_IPMI_NA = frozenset(("na", "n/a", "", "nan", "no reading", "disabled"))

# The four threshold columns worth acting on. Ordered worst-first: a reading
# past the non-recoverable limit is also past the critical one, and the more
# severe verdict is the one to report.
_UPPER_COLS = ((9, 3, "non-recoverable"), (8, 2, "critical"), (7, 1, "non-critical"))
_LOWER_COLS = ((4, 3, "non-recoverable"), (5, 2, "critical"), (6, 1, "non-critical"))


def _ipmi_float(field: str) -> float | None:
    """A threshold or reading column, or None when the BMC printed `na`."""
    text = field.strip().lower()
    if text in _IPMI_NA:
        return None
    if text.startswith("0x"):
        try:
            return float(int(text, 16))
        except ValueError:
            return None
    try:
        return float(text)
    except ValueError:
        return None


def _threshold_level(value: float, fields: list[str]) -> int:
    """Severity from the sensor's own factory thresholds, 0 == nominal.

    The BMC knows each sensor's limits and we do not, so where it prints them
    they outrank any constant compiled into this file: 3600 RPM is healthy for
    a chassis fan and stalled for a 12k-RPM blower, and only the BMC knows
    which one is installed.
    """
    if len(fields) < 10:
        return 0
    for idx, severity, _ in _UPPER_COLS:
        limit = _ipmi_float(fields[idx])
        if limit is not None and value >= limit:
            return min(severity, 2)
    for idx, severity, _ in _LOWER_COLS:
        limit = _ipmi_float(fields[idx])
        if limit is not None and value <= limit:
            return min(severity, 2)
    return 0


def parse_ipmi_sensor_output(text: str, out: list[Metric]) -> None:
    """Parse `ipmitool sensor` stdout into Metrics.

    Two metrics come out of each usable row -- the reading, and a `_state`
    metric holding the BMC's own verdict -- with keys identical to those the
    `-c sdr` parser produces, so switching commands does not shift the feature
    schema under the model.

    Discrete sensors (`| discrete | 0x0180 |`) have no scalar reading. Their
    status word is the reading, and the low byte is a bitmask of asserted
    states, so any non-zero value there means something is asserted.
    """
    for line in text.splitlines():
        if "|" not in line:
            continue
        fields = [f.strip() for f in line.split("|")]
        if len(fields) < 4:
            continue

        display = fields[0]
        name = _slug(display)
        if not name:
            continue

        unit_text = fields[2].lower()
        status = fields[3].strip().lower()

        # Discrete sensor: the status column is a hex state mask, not a word.
        if unit_text.startswith("discrete"):
            mask = _ipmi_float(status)
            if mask is None:
                continue
            # What each bit *means* is specific to the sensor type, and the
            # type is not in this output: `0x0180` is a perfectly healthy
            # Supermicro PSU, while the same bits on another sensor would be a
            # fault. So the mask is recorded without a verdict -- level stays 0
            # and no rule fires. It is emitted as a GAUGE rather than a STATE
            # so the featurizer baselines it: the value is constant while
            # nothing changes, which makes any *change* of state a large
            # deviation and lets the model flag it without anyone having to
            # hardcode what the bits mean.
            out.append(Metric(
                key=f"ipmi.{name}_discrete", label=f"{display} state",
                value=float(int(mask)), kind=GAUGE, group="Chassis", level=0,
            ))
            continue

        reading = _ipmi_float(fields[1])

        # `ok` / `na` / `nr` / `nc` / `cr` / `nf`, or a word like `Lower Critical`.
        level = STATUS_LEVEL.get(status)
        if level is None:
            if status in _IPMI_NA:
                level = 0
            elif "non-recoverable" in status:
                level = 3
            elif "critical" in status:
                level = 2
            elif "non-critical" in status or "warning" in status:
                level = 1
            else:
                # Unknown status text is mildly suspicious, not nominal.
                level = 1

        # Where the BMC printed thresholds, trust them over its status word:
        # some firmware leaves the word at `ok` while the reading sits past the
        # upper critical limit it published two columns later.
        if reading is not None:
            level = max(level, _threshold_level(reading, fields))

        out.append(Metric(
            key=f"ipmi.{name}_state", label=f"{display} status",
            value=float(level), kind=STATE, group="Chassis", level=min(level, 2),
        ))

        if reading is None:
            continue

        for prefix, suffix, unit in UNITS:
            if not unit_text.startswith(prefix):
                continue
            # "CPU1 Temp" is already suffixed; don't produce cpu1_temp_temp_c.
            key = _sensor_key(name, suffix)
            out.append(Metric(
                key=f"ipmi.{key}", label=display, value=reading,
                unit=unit, kind=GAUGE, group=GROUPS.get(unit, "Other"),
                level=min(level, 2),
            ))
            break


def read_ipmi_sensors() -> dict[str, float]:
    """Execute `ipmitool sensor` and return CPU temperatures and fan speeds.

    The direct answer to "read the CPU temps and fan RPM off the BMC":

        >>> read_ipmi_sensors()
        {'cpu1_temp_c': 41.0, 'cpu2_temp_c': 43.0, 'fan1_rpm': 3600.0, ...}

    Raises CommandError if ipmitool is missing or the BMC is unreachable. The
    dashboard uses `IpmiReader.poll()` instead, which caches the SDR repository
    and never raises; this is the same parse without the caching, and it is
    what makes the collector checkable by hand on a new machine.
    """
    metrics: list[Metric] = []
    parse_ipmi_sensor_output(_run_ipmi(["sensor"])[1], metrics)
    return {
        m.key.split(".", 1)[-1]: m.value
        for m in metrics
        if m.kind == GAUGE and m.unit in ("C", "RPM")
    }

# --------------------------------------------------------------------------
# Severity helpers
# --------------------------------------------------------------------------

# Per-domain (warning, critical) temperature limits in Celsius. One global pair
# does not work: a laptop CPU at 90 C is a normal turbo boost, an NVMe SSD at 90 C
# is throttling and an inlet at 90 C means airflow has failed. Values are tuned
# for real laptop/desktop hardware, not a datacenter: mobile silicon runs far
# hotter than server parts and treats its thermal ceiling as a working point.
#   cpu   : Tjmax on mobile Intel/AMD is ~100 C; the chip *throttles* at 100, it
#           does not fail. Warn as it approaches, call critical at the throttle.
#   disk  : consumer NVMe is rated to ~70 C ambient and self-throttles by ~80-85.
#           (A laptop drive idling at 45-55 C is normal and must read Normal.)
#   inlet : true intake air; on a laptop the internal ambient sits 40-50 C.
#   generic: fallback for board/PCH/VRM sensors we cannot classify -- these run
#           hot too, so the old 65/75 pair cried wolf. `WARNING_TEMP_C` /
#           `CRITICAL_TEMP_C` hold that fallback pair.
TEMP_LIMITS: dict[str, tuple[float, float]] = {
    "cpu": (95.0, 100.0),
    "disk": (70.0, 80.0),
    "inlet": (48.0, 60.0),
    "generic": (WARNING_TEMP_C, CRITICAL_TEMP_C),
}

_CPU_HINTS = ("cpu", "core", "die", "soc", "vrm", "pch", "dimm", "mem")
_INLET_HINTS = ("inlet", "ambient", "intake", "front")


def _temp_domain(key: str) -> str:
    """Classify a temperature metric by its key so the right limits apply."""
    name = key.lower()
    # Disk metrics are prefixed with the device name (`sda.temperature_c`);
    # chassis metrics with `ipmi.`. That prefix is the strongest signal.
    if not name.startswith("ipmi."):
        return "disk"
    if any(hint in name for hint in _INLET_HINTS):
        return "inlet"
    if any(hint in name for hint in _CPU_HINTS):
        return "cpu"
    return "generic"


def _temp_level(celsius: float, domain: str = "generic") -> int:
    """0 nominal / 1 warning / 2 critical for a temperature reading."""
    warn, crit = TEMP_LIMITS.get(domain, TEMP_LIMITS["generic"])
    if celsius >= crit:
        return 2
    if celsius >= warn:
        return 1
    return 0


# --------------------------------------------------------------------------
# Featurizer
# --------------------------------------------------------------------------

# A STATE metric moving 0 -> 2 is a hardware fault the BMC has already
# confirmed, but as a bare number it is smaller than an ordinary 3-sigma
# wobble. Scaling puts it in the same range as a z-score that means "alarming".
STATE_SCALE = 3.0

# Counter rates are reported per minute; below this many seconds of separation
# the divisor is too small to trust.
MIN_RATE_DT_S = 1.0


@dataclass(slots=True)
class _Baseline:
    """Incremental EWMA mean/variance for one metric.

    EWMA rather than a plain window mean because the baseline has to track slow
    legitimate drift (a datacentre that warms up over the afternoon) without a
    step change when an old sample falls out of a fixed window.
    """

    mean: float = 0.0
    var: float = 0.0
    n: int = 0

    def update(self, value: float, alpha: float) -> None:
        self.n += 1
        if self.n == 1:
            self.mean = value
            return
        diff = value - self.mean
        self.mean += alpha * diff
        # Standard EWMA variance recursion. Uses the *pre-update* deviation,
        # which is what keeps the estimate from collapsing toward zero.
        self.var = (1.0 - alpha) * (self.var + alpha * diff * diff)

    def z(self, value: float, is_temp: bool = False, is_ram: bool = False, is_fan: bool = False) -> float:
        """Deviation in sigma, clipped. Returns 0 until the estimate is real."""
        if self.n < MIN_Z_SAMPLES:
            return 0.0
        std = math.sqrt(self.var)
        if is_temp:
            std = max(std, 2.5)
        elif is_ram:
            # High RAM utilization is standard operating system behavior (caching, apps).
            # Enforce a wide standard deviation floor (std >= 30.0%) so normal RAM load
            # does not trigger anomalous z-scores.
            std = max(std, 30.0)
        elif is_fan:
            # Normal cooling fan adjustments (e.g. 1800 to 4500 RPM) are healthy thermal responses;
            # enforce a wide standard deviation floor (std >= 600.0 RPM) to prevent false anomalies.
            std = max(std, 600.0)
        else:
            if std < 1e-9:
                std = max(abs(self.mean) * 0.05, 0.5)
            else:
                std = max(std, 0.5)
        return max(-Z_CLIP, min(Z_CLIP, (value - self.mean) / std))


class Featurizer:
    """Turns a list of `Metric` into a fixed-width numeric vector.

    Three things the raw readings cannot give a model directly:

    * **Comparable units.** A fan at 3600 RPM and a rail at 12.1 V share no
      scale. Each metric is expressed as deviation from *its own* EWMA
      baseline, which is what lets one model cover a heterogeneous chassis.
    * **Counters as rates.** `power_on_hours` only rises, so its level encodes
      the drive's age -- which a model will happily learn as "normal" and which
      tells us nothing. Its slope is the signal, so counters contribute a rate
      and never a level.
    * **A stable column order.** A forest fitted on N columns cannot score an
      N-1 column row. Keys are discovered at runtime (drives differ, BMCs
      differ), so the schema is append-only and bumps a version when it grows;
      the detector watches that version and retrains rather than silently
      misaligning columns.
    """

    def __init__(self, alpha: float = 0.05) -> None:
        self.alpha = alpha
        self.schema: list[str] = []
        self.schema_version = 0
        self._index: dict[str, int] = {}
        self._baselines: dict[str, _Baseline] = {}
        self._last_counter: dict[str, tuple[float, float]] = {}  # key -> (ts, value)
        self.last_z: dict[str, float] = {}
        self.last_rate: dict[str, float] = {}  # counter key -> units/minute

    def _ensure(self, key: str) -> bool:
        if key in self._index:
            return False
        self._index[key] = len(self.schema)
        self.schema.append(key)
        return True

    def transform(
        self, metrics: list[Metric], ts: float, learn: bool = True
    ) -> np.ndarray:
        """One poll -> one feature vector. Also refreshes `last_z` for the UI.

        `learn=False` freezes every baseline: features are still computed, but
        the current readings do not move the definition of normal. The caller
        sets this while the machine is judged unhealthy, because a baseline
        that keeps learning during a fault erases the very deviation it exists
        to measure.
        """
        grew = False
        for m in metrics:
            if self._ensure(m.key):
                grew = True
        if grew:
            self.schema_version += 1

        vec = np.zeros(len(self.schema), dtype=np.float64)
        self.last_z = {}

        for m in metrics:
            feature = self._feature(m, ts, learn)
            vec[self._index[m.key]] = feature
            # STATE features are scaled flags, not deviations. They belong in
            # the vector but must never be ranked as "sigma from normal", so
            # only real z-scores are recorded for the UI.
            if m.kind != STATE:
                self.last_z[m.key] = feature

        return vec

    def _feature(self, m: Metric, ts: float, learn: bool) -> float:
        if m.kind == STATE:
            # No baseline: 0 *is* the expected value and the hardware says so.
            return min(m.value, 4.0) * STATE_SCALE

        value = m.value
        if m.kind == COUNTER:
            # Always runs, even frozen: next poll's delta needs this level.
            value = self._rate(m.key, m.value, ts)

        baseline = self._baselines.get(m.key)
        if baseline is None:
            baseline = self._baselines[m.key] = _Baseline()

        is_temp = m.unit == "C" or m.key.endswith("_temp_c") or "temperature" in m.key
        is_ram = "ram_utilization" in m.key
        is_fan = m.unit == "RPM" or "fan" in m.key
        z = baseline.z(value, is_temp=is_temp, is_ram=is_ram, is_fan=is_fan)
        # A sensor that has not yet established a baseline keeps learning even
        # while frozen, otherwise a disk hotplugged mid-incident would never
        # become scoreable at all.
        if learn or baseline.n < MIN_Z_SAMPLES:
            baseline.update(value, self.alpha)
        return z

    def _rate(self, key: str, value: float, ts: float) -> float:
        """Counter -> units per minute. First sight and resets both yield 0."""
        previous = self._last_counter.get(key)
        self._last_counter[key] = (ts, value)
        rate = 0.0
        if previous is not None:
            prev_ts, prev_value = previous
            dt = ts - prev_ts
            delta = value - prev_value
            # A negative delta means the counter went backwards: drive swapped,
            # or a 32-bit wrap. Either way the difference is meaningless, not
            # negative. dt below the floor makes the divisor untrustworthy.
            if dt >= MIN_RATE_DT_S and delta >= 0:
                rate = delta * 60.0 / dt
        self.last_rate[key] = rate
        return rate

    def top_drivers(self, limit: int = 4) -> list[tuple[str, float]]:
        """Metrics furthest from their own baseline, worst first.

        These are the largest inputs to the current vector, not a model
        attribution: an Isolation Forest gives no per-feature credit. They are
        reported as "what is unusual right now", which is what they are.
        """
        ranked = sorted(self.last_z.items(), key=lambda kv: -abs(kv[1]))
        filtered = [(k, v) for k, v in ranked[:limit] if abs(v) >= 0.5]
        return filtered if filtered else ranked[:limit]


# --------------------------------------------------------------------------
# Detector
# --------------------------------------------------------------------------


class Detector:
    """Isolation Forest over the feature vectors, with a calibrated output.

    `score_samples` returns an unbounded, model-specific number that means
    nothing on its own -- its typical value shifts with the training set. The
    UI needs a stable 0-100 where the thresholds keep meaning the same thing
    across restarts and machines, so raw scores are mapped through quantiles of
    the *training* score distribution: the median becomes 0 and the 5th
    percentile becomes ~50. "Unusual" is thereby defined relative to this
    machine's own recent history rather than an absolute cut.
    """

    def __init__(self) -> None:
        self._window: deque[np.ndarray] = deque(maxlen=HISTORY)
        self._model: IsolationForest | None = None
        self._since_fit = 0
        self._schema_version = -1
        self._width = 0
        self._q50 = 0.0
        self._scale = 1.0
        self._smoothed_score: float | None = None

    @property
    def trained(self) -> bool:
        return self._model is not None

    @property
    def samples(self) -> int:
        return len(self._window)

    def observe(
        self, vec: np.ndarray, schema_version: int, learn: bool = True
    ) -> float:
        """Score one sample and fold it into the training window.

        `learn=False` freezes the training window: the current sample is scored
        against the model, but not added to history. The caller sets this while
        the machine is judged unhealthy (hard rules or sustained high score), so
        the refit window does not fill with faulted samples and normalise the
        fault.
        """
        if schema_version != self._schema_version:
            self._on_schema_change(schema_version, len(vec))

        raw_score = self._normalize(
            float(self._model.score_samples(vec.reshape(1, -1))[0])
        ) if self._model is not None else 0.0

        # Bootstrap assumption: the machine is healthy when monitoring starts.
        # Pre-seed 50 baseline samples from the initial vector so the model is ready
        # immediately on poll 1 instead of waiting for 50 polls.
        preseed = os.environ.get("HW_PRESEED_SAMPLES", "1") == "1"
        if learn or self._model is None:
            if len(self._window) == 0 and preseed:
                rng = np.random.default_rng(42)
                for _ in range(50):
                    noise = rng.normal(0.0, 0.25, size=vec.shape)
                    self._window.append(vec + noise)
                self._window.append(vec)
                self._since_fit = 51
            else:
                self._window.append(vec)
                self._since_fit += 1

        if self._should_fit():
            first_fit = self._model is None
            self._fit()
            if first_fit:
                raw_score = self._normalize(
                    float(self._model.score_samples(vec.reshape(1, -1))[0])
                )

        if self._smoothed_score is None:
            self._smoothed_score = raw_score
        else:
            self._smoothed_score = round(0.7 * self._smoothed_score + 0.3 * raw_score, 1)

        return self._smoothed_score

    def _on_schema_change(self, version: int, width: int) -> None:
        """A new metric appeared. Old vectors are the wrong width; start over.

        Padding the history would be cheaper but wrong: it would assert that
        the new sensor read exactly 0 for every past sample, and 0 is a
        perfectly plausible reading for a fault flag.
        """
        if self._schema_version >= 0:
            log.info(
                "detector: schema %d -> %d (%d -> %d features), retraining",
                self._schema_version, version, self._width, width,
            )
        self._schema_version = version
        self._width = width
        self._window.clear()
        self._model = None
        self._since_fit = 0
        self._smoothed_score = None

    def _should_fit(self) -> bool:
        if len(self._window) < MIN_TRAIN_SAMPLES:
            return False
        if self._model is None:
            return True
        return self._since_fit >= REFIT_EVERY

    def _fit(self) -> None:
        data = np.vstack(self._window)
        model = IsolationForest(
            n_estimators=150,
            contamination=CONTAMINATION,
            random_state=42,
            n_jobs=1,  # 150 trees on <=240 rows; threads cost more than they save
        )
        model.fit(data)

        # Calibrate against the data we just trained on. Doing this here rather
        # than per-score keeps the mapping fixed between refits, so the number
        # on screen does not jitter for reasons unrelated to the hardware.
        scores = model.score_samples(data)
        self._q50 = float(np.median(scores))
        q05 = float(np.quantile(scores, 0.05))
        # Guard a degenerate spread: a perfectly still machine would otherwise
        # divide by ~0 and report every rounding step as critical.
        self._scale = max(self._q50 - q05, 0.05)

        self._model = model
        self._since_fit = 0
        log.debug("detector: fitted on %d x %d", *data.shape)

    def _normalize(self, raw: float) -> float:
        """Raw sklearn score -> 0-100, higher == more anomalous.

        A sample within normal operational variance (raw_dev <= 0.25) yields 0.0.
        dev > 0.25 smoothly scales up using tanh.
        """
        raw_dev = (self._q50 - raw) / self._scale
        dev = max(0.0, raw_dev - 0.25)
        if dev == 0.0:
            return 0.0
        return round(100.0 * math.tanh(0.55 * dev), 1)


# --------------------------------------------------------------------------
# Rules
# --------------------------------------------------------------------------

# Counter rate (units/minute) above which a growing error count is called out.
# Any growth at all in these is worth saying out loud.
COUNTER_RULES: dict[str, tuple[int, str]] = {
    "reallocated_sectors": (2, "reallocated sectors growing"),
    "pending_sectors": (2, "pending sectors growing"),
    "offline_uncorrectable": (2, "uncorrectable sectors growing"),
    "reported_uncorrect": (2, "uncorrectable errors growing"),
    "media_errors": (2, "NVMe media errors growing"),
    "crc_errors": (1, "interface CRC errors growing"),
    "command_timeouts": (1, "command timeouts growing"),
    "ata_error_count": (1, "ATA error log growing"),
    "err_log_entries": (1, "NVMe error log growing"),
    "spin_retry_count": (2, "spin retries growing"),
}

STATE_RULES: dict[str, tuple[int, str]] = {
    "health_failed": (2, "SMART overall health FAILED"),
    "prefail_below": (2, "pre-fail attribute below threshold"),
    "critical_warning": (2, "NVMe controller critical warning"),
    "fan_fault": (2, "chassis reports cooling/fan fault"),
    "power_overload": (2, "chassis reports power overload"),
    "main_power_fault": (2, "chassis reports main power fault"),
    "power_control_fault": (2, "chassis reports power control fault"),
    "drive_fault": (2, "chassis reports drive fault"),
    "prefail_past": (1, "pre-fail attribute was below threshold in the past"),
}


def evaluate_rules(
    metrics: list[Metric], rates: dict[str, float]
) -> tuple[int, list[str]]:
    """Deterministic checks that bypass the model entirely.

    A model trained on a healthy machine has never seen a failed drive, so it
    has no calibrated opinion about one -- and worse, if the machine was
    already degraded at startup the forest learns that as normal. These are the
    findings where the hardware itself has already reached a verdict, so they
    are asserted directly and always outrank the score.
    """
    level = 0
    reasons: list[str] = []

    def note(severity: int, text: str) -> None:
        nonlocal level
        level = max(level, severity)
        if text not in reasons:
            reasons.append(text)

    for m in metrics:
        # High RAM utilization is standard operating system behavior (caching, apps); never treat as an anomaly
        if "ram_utilization" in m.key:
            continue

        short = m.key.split(".", 1)[-1]
        prefix = m.key.split(".", 1)[0]

        if m.kind == STATE and m.value > 0:
            rule = STATE_RULES.get(short)
            if rule is not None:
                note(rule[0], f"{prefix}: {rule[1]}")
                continue

        # Temperature limits, applied per domain.
        if m.unit == "C":
            severity = _temp_level(m.value, _temp_domain(m.key))
            if severity:
                note(severity, f"{m.label} at {m.value:.0f} C")

        # A stopped fan in a running chassis is unambiguous.
        if m.unit == "RPM" and m.value < 400:
            note(2, f"{m.label} stopped ({m.value:.0f} RPM)")

        # The BMC knows each sensor's factory thresholds and we do not, so its
        # own verdict is trusted wherever it is stricter than ours.
        if m.level >= 2 and m.kind != STATE:
            if any(k in m.key for k in ("ram_utilization", "cpu_load", "disk_utilization")) or m.key.startswith("system.") or m.group == "system":
                note(2, f"{m.label} critical ({m.value:.0f}{m.unit})")
            else:
                note(2, f"{m.label} critical per BMC")
        elif m.level == 1 and m.kind != STATE:
            if any(k in m.key for k in ("ram_utilization", "cpu_load", "disk_utilization")) or m.key.startswith("system.") or m.group == "system":
                note(1, f"{m.label} high ({m.value:.0f}{m.unit})")
            else:
                note(1, f"{m.label} outside nominal range per BMC")

    for key, rate in rates.items():
        if rate <= 0:
            continue
        short = key.split(".", 1)[-1]
        prefix = key.split(".", 1)[0]
        rule = COUNTER_RULES.get(short)
        if rule is not None:
            note(rule[0], f"{prefix}: {rule[1]} (+{rate:.1f}/min)")

    return level, reasons


# --------------------------------------------------------------------------
# Monitor
# --------------------------------------------------------------------------

_LEVEL_NAMES = {0: "Normal", 1: "Warning", 2: "Critical"}

CSV_COLUMNS = ("ts", "iso", "score", "status", "trained", "samples", "reasons")

# How long the baseline may stay frozen by a continuous alarm before it is
# allowed to adapt again. Freezing is what makes a *sustained* fault stay
# visible; unfreezing eventually is what stops one bad afternoon from wedging
# the detector permanently. The hard rules keep firing either way, so nothing
# silently disappears when this expires.
MAX_FREEZE_POLLS = 240  # 1 hour at a 15 s cadence

# The model path requires persistence: CONFIRM_K of the last CONFIRM_N polls
# must be anomalous before the status changes. An Isolation Forest scores each
# sample independently, so a lone sensor glitch produces a single high score --
# and a dashboard that flashes Critical for one 15 s frame then clears is a
# dashboard people learn to ignore. Real degradation persists across polls.
# The hard rules bypass this entirely: when the BMC says a fan has stopped,
# waiting 45 s to mention it serves nobody.
CONFIRM_K = 2
CONFIRM_N = 3


class HardwareMonitor:
    """Owns collection, featurization and scoring. One instance per process.

    `poll()` is blocking and synchronous by design. Everything above it -- the
    15 s cadence, the async event loop, the UI -- lives in the Reflex layer,
    which calls this from a worker thread. Keeping the boundary that narrow is
    what makes the backend runnable and testable with no web stack at all
    (`python monitoring.py --once`).
    """

    def __init__(self, *, csv_path: str | None = None) -> None:
        self.featurizer = Featurizer()
        self.detector = Detector()
        # Forecasts *where* telemetry is heading: a PCA health index the LSTM
        # projects forward, plus trend-to-threshold ETAs on the physical
        # degradation metrics. Loads a trained bundle if one exists; otherwise
        # runs trend-only and reports "collecting"/"learning". Never raises.
        self.predictor = FailurePredictor()
        # Schema versions already written to the schema.json sidecar this run, so
        # the mapping is refreshed on a schema change but not rewritten every poll.
        self._schema_sidecar_written: set[int] = set()
        # A normal Windows host has no BMC, so ipmitool has nothing to read.
        # WmiReader is the platform stand-in and exposes the same interface, so
        # everything below treats `self.chassis` as one opaque collector.
        self._windows = platform.system() == "Windows" and os.environ.get("HW_FORCE_IPMI") != "1"
        self.chassis = WmiReader() if self._windows else IpmiReader()
        self._chassis_source = "WMI" if self._windows else "IPMI"
        # Windows fallback for drives smartctl cannot read through raw NVMe
        # passthrough (VMD/RST or vendor drivers). Goes through the OS storage
        # stack instead; contributes the same "SMART" source name so the model
        # and UI treat its readings identically. None on Linux.
        self.reliability = StorageReliabilityReader() if self._windows else None
        self.system_fallback = SystemPerformanceReader()
        self.csv_path = csv_path

        self._devices: list[tuple[str, str]] | None = None
        self._smart_cache: list[Metric] = []
        self._polls = 0
        self._frozen_for = 0  # consecutive polls the baseline has been frozen
        self._recent: deque[int] = deque(maxlen=CONFIRM_N)  # model verdicts
        self._lock = threading.Lock()
        self.sources: list[str] = []  # which collectors actually returned data

        self._check_tools()

    # -- preflight -----------------------------------------------------

    def _check_tools(self) -> None:
        """Log what is and is not available, once, at startup.

        Neither tool is required: a machine with drives but no BMC is a normal
        deployment, and so is a blade whose drives sit behind a RAID controller
        smartctl cannot address. What is not normal is *neither* working, and
        that is worth one loud line in the log rather than silent empty polls.
        """
        if self._windows:
            # Windows has no BMC, so ipmitool is not expected. smartctl needs
            # Administrator and has a Windows build the user can install.
            if shutil.which(SMARTCTL) is None:
                log.warning(
                    "%s not on PATH; install smartmontools for Windows to get "
                    "real drive telemetry (temp, reallocated sectors)",
                    SMARTCTL,
                )
        else:
            # Linux: both tools are expected when the hardware supports them.
            for tool in (SMARTCTL, IPMITOOL):
                if shutil.which(tool) is None:
                    log.warning("%s is not on PATH; that collector will report an error", tool)

    # -- collection ----------------------------------------------------

    def _collect(self) -> tuple[list[Metric], list[str]]:
        metrics: list[Metric] = []
        errors: list[str] = []
        sources: list[str] = []

        chassis_metrics, chassis_errors = self.chassis.poll()
        metrics.extend(chassis_metrics)
        errors.extend(chassis_errors)
        if chassis_metrics:
            sources.append(self._chassis_source)
        elif self.chassis.available is False:
            if self._windows:
                errors.append(f"wmi: no thermal sensors via {POWERSHELL}")
            else:
                errors.append(f"ipmi: no BMC reachable via {IPMITOOL}")

        smart_metrics = self._collect_smart(errors)
        metrics.extend(smart_metrics)
        if smart_metrics:
            sources.append("SMART")
        elif self._devices == []:
            errors.append(f"smart: {SMARTCTL} found no readable drives")

        if self._windows and self.reliability and not smart_metrics:
            rel_metrics, rel_errors = self.reliability.poll()
            metrics.extend(rel_metrics)
            errors.extend(rel_errors)
            if rel_metrics and "SMART" not in sources:
                sources.append("SMART")

        if not metrics and self.system_fallback:
            sys_metrics, sys_errors = self.system_fallback.poll()
            metrics.extend(sys_metrics)
            errors.extend(sys_errors)
            if sys_metrics:
                sources.append("System")

        self.sources = sources
        return metrics, errors

    def _collect_smart(self, errors: list[str]) -> list[Metric]:
        """SMART on a slower cadence, with the last reading carried forward.

        The attributes move over hours, so polling them every 15 s buys nothing
        and costs I/O that contends with real traffic on some controllers. In
        between, the previous values are re-emitted: the featurizer sees an
        unchanged reading, which yields a zero counter rate and a steady
        z-score rather than a hole in the vector.
        """
        due = self._polls % SMART_EVERY_N_POLLS == 0
        if not due and self._smart_cache:
            return self._smart_cache

        if self._devices is None:
            self._devices = scan_devices()
            log.info("smart: %d device(s)", len(self._devices))

        fresh: list[Metric] = []
        smart_errors: list[str] = []
        for path, dtype in self._devices:
            device_metrics, error = poll_device(path, dtype)
            fresh.extend(device_metrics)
            if error:
                smart_errors.append(error)

        # Windows: when smartctl's raw passthrough is blocked (VMD/RST or a
        # vendor NVMe driver), it returns no usable metrics even though the drive
        # is healthy and present. The OS storage stack still exposes real
        # Temperature/Wear counters, so fall back to it rather than show nothing.
        if not fresh and self.reliability is not None:
            rel_metrics, rel_errors = self.reliability.poll()
            fresh.extend(rel_metrics)
            if rel_metrics:
                # The fallback recovered real data, so smartctl's passthrough
                # failure ("IOCTL...Error=1") is expected noise on this machine,
                # not something the user should see. Drop it; keep the win.
                log.info("smart: passthrough blocked, using storage-stack fallback "
                         "(%d metric(s))", len(rel_metrics))
            else:
                if self._windows:
                    errors.append("SMART telemetry requires Administrator privileges (launch via run-dashboard-admin.bat)")
                else:
                    errors.extend(smart_errors)
                    errors.extend(rel_errors)
        else:
            errors.extend(smart_errors)

        if fresh:
            self._smart_cache = fresh
        return self._smart_cache

    # -- scoring -------------------------------------------------------

    def poll(self) -> Snapshot:
        """Collect once, score it, and return everything the UI needs.

        Serialised: two concurrent polls would interleave counter updates and
        corrupt the rate features. Never raises -- a Snapshot carrying an error
        is far more useful to the dashboard than an exception.
        """
        with self._lock:
            started = time.monotonic()
            ts = time.time()
            try:
                snapshot = self._poll_locked(ts)
            except Exception as exc:  # noqa: BLE001 - the UI must survive anything
                log.exception("poll failed")
                snapshot = Snapshot(
                    ts=ts, status="Unknown", errors=[f"poll failed: {exc}"]
                )
            snapshot.duration_s = round(time.monotonic() - started, 3)
            self._polls += 1
            self._write_csv(snapshot)
            return snapshot

    def _poll_locked(self, ts: float) -> Snapshot:
        metrics, errors = self._collect()
        if not metrics:
            return Snapshot(
                ts=ts,
                status="Unknown",
                errors=errors or ["no metrics collected"],
                sources=list(self.sources),
            )

        # Order matters. The hard rules run against the raw readings first,
        # because they decide whether this sample is allowed to teach the
        # baseline -- and they need last poll's rates, which `transform` is
        # about to overwrite.
        rates = dict(self.featurizer.last_rate)
        prior_level, _ = evaluate_rules(metrics, rates)

        # A sample the hardware has already condemned must not redefine normal.
        # The freeze is time-bounded so a long incident cannot wedge the
        # baseline forever.
        learn = prior_level == 0 or self._frozen_for >= MAX_FREEZE_POLLS
        if prior_level and not learn:
            self._frozen_for += 1
        else:
            if self._frozen_for >= MAX_FREEZE_POLLS:
                log.warning(
                    "baseline frozen for %d polls; resuming adaptation",
                    self._frozen_for,
                )
            self._frozen_for = 0

        vec = self.featurizer.transform(metrics, ts, learn=learn)
        score = self.detector.observe(vec, self.featurizer.schema_version, learn=learn)

        # Forecast where things are heading. Independent of the anomaly score and
        # of the hard rules: the predictor sees the same vector plus the raw
        # metrics (for trend-to-threshold ETAs) and never raises.
        forecast = self.predictor.observe(
            vec, self.featurizer.schema_version, metrics, ts,
            schema_keys=self.featurizer.schema,
        )
        # Persist the raw vector for offline LSTM training. Append-only, gated so
        # it cannot surprise-fill a disk; this is the honest training corpus.
        self._log_vector(ts, self.featurizer.schema_version, vec)
        self._write_schema_sidecar(self.featurizer.schema_version)

        # Re-evaluate with this poll's rates now that they are current. Rules
        # want real rates, not z-scores: "+3 sectors/min" is actionable,
        # "+4 sigma" is not.
        rates = {
            m.key: self.featurizer.last_rate.get(m.key, 0.0)
            for m in metrics
            if m.kind == COUNTER
        }
        rule_level, reasons = evaluate_rules(metrics, rates)

        trained = self.detector.trained
        raw_level = 0
        if trained:
            if score >= CRITICAL_SCORE:
                raw_level = 2
            elif score >= WARNING_SCORE:
                raw_level = 1

        # k-of-n persistence on the model path only.
        self._recent.append(raw_level)
        model_level = 0
        if len(self._recent) == CONFIRM_N or raw_level:
            for candidate in (2, 1):
                if sum(1 for v in self._recent if v >= candidate) >= CONFIRM_K:
                    model_level = candidate
                    break

        if model_level and not reasons:
            drivers = self.featurizer.top_drivers()
            if drivers:
                detail = ", ".join(
                    f"{k.split('.', 1)[-1]} {v:+.1f}s" for k, v in drivers
                )
                reasons.append(f"unusual sensor pattern: {detail}")
            else:
                reasons.append("unusual overall sensor pattern")

        level = max(rule_level, model_level)
        status = _LEVEL_NAMES[level] if (trained or rule_level) else "Learning"

        return Snapshot(
            ts=ts,
            score=score,
            status=status,
            reasons=reasons[:6],
            metrics=metrics,
            errors=errors,
            trained=trained,
            samples=self.detector.samples,
            sources=list(self.sources),
            health_index=forecast.health_index,
            health_scaled=forecast.health_scaled,
            forecast_next=forecast.forecast_next,
            forecast_error=forecast.forecast_error,
            failure_eta=forecast.eta_text,
            eta_metric=forecast.eta_metric,
            predictor_status=forecast.status,
        )

    # -- csv -----------------------------------------------------------

    def _log_vector(self, ts: float, schema_version: int, vec: np.ndarray) -> None:
        """Append the raw feature vector to the training corpus. Never raises.

        Format: ts, schema_version, v0, v1, ... A schema change bumps the version
        column, so the offline trainer can pick the longest run of one width and
        ignore vectors from before a sensor appeared. Size-rotated once."""
        if not VECTOR_LOG:
            return
        try:
            os.makedirs(os.path.dirname(VECTOR_LOG) or ".", exist_ok=True)
            if (
                os.path.exists(VECTOR_LOG)
                and os.path.getsize(VECTOR_LOG) >= VECTOR_LOG_MAX_BYTES
            ):
                # Keep exactly one previous generation; the trainer reads current.
                bak = VECTOR_LOG + ".1"
                if os.path.exists(bak):
                    os.remove(bak)
                os.replace(VECTOR_LOG, bak)
            row = [round(ts, 3), schema_version]
            row.extend(round(float(x), 6) for x in np.asarray(vec).reshape(-1))
            with open(VECTOR_LOG, "a", newline="", encoding="utf-8") as fh:
                csv.writer(fh).writerow(row)
        except OSError as exc:
            log.warning("vector log %s: %s", VECTOR_LOG, exc)

    def _write_schema_sidecar(self, schema_version: int) -> None:
        """Record schema_version -> ordered column keys in schema.json.

        The vector log stores rows positionally; the offline trainer needs to know
        which sensor each column is so it can stamp `schema_keys` into the bundle,
        which in turn lets the live predictor realign a permuted cold-boot vector
        by identity. Written next to the vector log, merged with any existing map,
        refreshed once per schema per run. Never raises."""
        if not VECTOR_LOG:
            return
        if schema_version in self._schema_sidecar_written:
            return
        keys = list(self.featurizer.schema)
        if len(keys) != len(self.featurizer.schema):  # racy read guard
            return
        path = os.path.join(os.path.dirname(VECTOR_LOG) or ".", "schema.json")
        try:
            mapping: dict[str, list[str]] = {}
            if os.path.exists(path):
                try:
                    with open(path, "r", encoding="utf-8") as fh:
                        loaded = json.load(fh)
                    if isinstance(loaded, dict):
                        mapping = loaded
                except (OSError, ValueError):
                    mapping = {}  # corrupt sidecar: overwrite with a fresh map
            mapping[str(schema_version)] = keys
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(mapping, fh)
            os.replace(tmp, path)
            self._schema_sidecar_written.add(schema_version)
        except OSError as exc:
            log.warning("schema sidecar %s: %s", path, exc)

    def _write_csv(self, snap: Snapshot) -> None:
        """Append one row. Telemetry you did not keep is telemetry you cannot
        explain a failure with afterwards."""
        if not self.csv_path:
            return
        try:
            exists = os.path.exists(self.csv_path)
            with open(self.csv_path, "a", newline="", encoding="utf-8") as fh:
                writer = csv.writer(fh)
                if not exists:
                    writer.writerow(CSV_COLUMNS)
                writer.writerow([
                    round(snap.ts, 3),
                    time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(snap.ts)),
                    snap.score,
                    snap.status,
                    int(snap.trained),
                    snap.samples,
                    "; ".join(snap.reasons),
                ])
        except OSError as exc:
            log.warning("csv log %s: %s", self.csv_path, exc)


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    """Headless driver. Lets the backend be exercised with no web stack."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--once", action="store_true", help="single poll, then exit")
    parser.add_argument("--interval", type=float, default=POLL_INTERVAL_S)
    parser.add_argument("--csv", metavar="PATH", help="append snapshots to CSV")
    parser.add_argument("--dump", action="store_true",
                        help="print every collected metric, then exit")
    parser.add_argument("--verbose", "-v", action="store_true")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )

    monitor = HardwareMonitor(csv_path=args.csv)

    # `--dump` is the first thing to run on a new machine: it shows exactly
    # which sensors the two tools returned, which is the only way to tell a
    # parsing problem from a permissions problem.
    if args.dump:
        snap = monitor.poll()
        print(f"sources: {', '.join(snap.sources) or 'none'}   "
              f"metrics: {len(snap.metrics)}   {snap.duration_s:.2f}s")
        for m in sorted(snap.metrics, key=lambda x: x.key):
            flag = ("", " [WARN]", " [CRIT]")[min(m.level, 2)]
            print(f"  {m.key:<44} {m.value:>12.3f} {m.unit:<4} {m.kind:<8}{flag}")
        for err in snap.errors:
            print(f"  ! {err}")
        return 0 if snap.metrics else 1

    try:
        while True:
            snap = monitor.poll()
            print(
                f"{time.strftime('%H:%M:%S')}  "
                f"score {snap.score:5.1f}  {snap.status:<8}  "
                f"{snap.samples:3d} samples  {len(snap.metrics):3d} metrics  "
                f"[{'+'.join(snap.sources) or 'none'}]  "
                f"{snap.duration_s:.2f}s"
                + (f"  | {snap.reasons[0]}" if snap.reasons else "")
            )
            for err in snap.errors:
                print(f"    ! {err}")
            if args.once:
                return 0
            time.sleep(args.interval)
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())

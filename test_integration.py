"""End-to-end test: real stdout -> subprocess -> parse -> score -> Snapshot.

`test_parsers.py` checks the parsers against captured output. This checks the
layer the parsers sit in: that `subprocess` is actually invoked, that its real
stdout and exit status are handled, and that the pipeline reaches a Snapshot.

Rather than mock `subprocess.run` -- which would test nothing about how the
tools actually behave -- this writes two small Python scripts that print
captured `smartctl` / `ipmitool` output and exit with the real status codes
those tools use, then points HW_SMARTCTL / HW_IPMITOOL at them. The code under
test spawns real processes and reads real pipes.

Run:  python test_integration.py
"""

import os
import shutil
import subprocess
import sys
import tempfile

import test_parsers as fx

# --------------------------------------------------------------------------
# Stub tools
# --------------------------------------------------------------------------

# smartctl's exit status is a bitmask, and bit 3 (8) means "health check
# FAILED" while still printing a full, parseable report. A stub that exited 0
# would never exercise the mask_ok path that makes that work.
SMARTCTL_STUB = '''\
import sys
args = sys.argv[1:]
if "--scan-open" in args:
    if "-j" in args:
        sys.exit(1)          # this build has no JSON support
    sys.stdout.write({scan!r})
    sys.exit(0)
if "-j" in args:
    sys.exit(1)              # force the text path, as smartmontools 6.x does
dev = args[-1]
if dev.endswith("sdb"):
    sys.stdout.write({ata_brief!r})
    sys.exit(8)              # SMART_HEALTH_FAILED
if dev.endswith("nvme0"):
    sys.stdout.write({nvme!r})
    sys.exit(0)
sys.stdout.write({ata!r})
sys.exit(0)
'''

IPMITOOL_STUB = '''\
import sys
args = [a for a in sys.argv[1:] if not a.startswith("-")]
if args[:2] == ["mc", "info"]:
    sys.stdout.write("Device ID  : 32\\n")
    sys.exit(0)
if args[:1] == ["sensor"]:
    sys.stdout.write({sensor!r})
    sys.exit(0)
if args[:1] == ["sdr"]:
    sys.exit(1)              # no sdr support -> exercise the sensor fallback
if args[:3] == ["dcmi", "power", "reading"]:
    sys.stdout.write("    Instantaneous power reading:   210 Watts\\n")
    sys.exit(0)
if args[:2] == ["chassis", "status"]:
    sys.stdout.write("System Power         : on\\nCooling/Fan Fault    : false\\n")
    sys.exit(0)
if args[:2] == ["sel", "list"]:
    sys.exit(1)
sys.exit(1)
'''

SCAN_OUTPUT = """/dev/sda -d sat # /dev/sda [SAT], ATA device
/dev/sdb -d sat # /dev/sdb [SAT], ATA device
/dev/nvme0 -d nvme # /dev/nvme0, NVMe device
"""


def write_stubs(tmp: str) -> tuple[str, str]:
    """Write the two stub tools and return their launcher paths."""
    smart_py = os.path.join(tmp, "smartctl_stub.py")
    ipmi_py = os.path.join(tmp, "ipmitool_stub.py")

    with open(smart_py, "w", encoding="utf-8") as fh:
        fh.write(SMARTCTL_STUB.format(
            scan=SCAN_OUTPUT,
            ata=fx.SMARTCTL_ATA,
            ata_brief=fx.SMARTCTL_ATA_BRIEF,
            nvme=fx.SMARTCTL_NVME,
        ))
    with open(ipmi_py, "w", encoding="utf-8") as fh:
        fh.write(IPMITOOL_STUB.format(sensor=fx.IPMITOOL_SENSOR))

    # The code under test calls shutil.which() and spawns argv[0] directly, so
    # each stub needs to be an executable on PATH, not a .py file.
    launchers = []
    for name, script in (("smartctl", smart_py), ("ipmitool", ipmi_py)):
        if os.name == "nt":
            path = os.path.join(tmp, f"{name}.bat")
            body = f'@echo off\r\n"{sys.executable}" "{script}" %*\r\n'
        else:
            path = os.path.join(tmp, name)
            body = f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n'
        with open(path, "w", encoding="utf-8", newline="") as fh:
            fh.write(body)
        os.chmod(path, 0o755)
        launchers.append(path)
    return launchers[0], launchers[1]


def main() -> int:
    tmp = tempfile.mkdtemp(prefix="hwdash-e2e-")
    try:
        smart, ipmi = write_stubs(tmp)
        os.environ["HW_SMARTCTL"] = smart
        os.environ["HW_IPMITOOL"] = ipmi
        os.environ["HW_IPMI_SENSOR"] = "1"
        os.environ["HW_FORCE_IPMI"] = "1"
        os.environ["HW_LHM_URL"] = "http://127.0.0.1:1"
        os.environ["HW_PRESEED_SAMPLES"] = "0"
        # Keep the stub's SDR cache out of the real temp path.
        os.environ["HW_SDR_CACHE"] = os.path.join(tmp, "sdr.bin")

        # Imported after the env vars are set: SMARTCTL/IPMITOOL are read at
        # module import time. `test_parsers` imports `monitoring` at module load,
        # so we must force a reload here for the env overrides to take effect.
        import monitoring as mon
        import importlib
        importlib.reload(mon)

        fx.check(mon.SMARTCTL == smart, "stub smartctl picked up from env")

        # -- the two functions the brief asked for, over real subprocess ----
        smart_readings = mon.read_smart("/dev/sda")
        fx.check(smart_readings["temperature_c"] == 32.0,
                 "read_smart() temperature via subprocess")
        fx.check(smart_readings["reallocated_sectors"] == 144.0,
                 "read_smart() reallocated sectors via subprocess")
        fx.check(smart_readings["health_failed"] == 0.0,
                 "read_smart() healthy drive")

        # rc 8 with a parseable report: the exit-status mask must not discard it.
        failed = mon.read_smart("/dev/sdb")
        fx.check(failed["reallocated_sectors"] == 2144.0,
                 "read_smart() parses a report that exited 8")
        fx.check(failed["health_failed"] == 1.0,
                 "read_smart() surfaces SMART_HEALTH_FAILED")

        ipmi_readings = mon.read_ipmi_sensors()
        fx.check(ipmi_readings["cpu1_temp_c"] == 41.0,
                 "read_ipmi_sensors() CPU1 temp via subprocess")
        fx.check(ipmi_readings["cpu2_temp_c"] == 43.0,
                 "read_ipmi_sensors() CPU2 temp via subprocess")
        fx.check(ipmi_readings["fan1_rpm"] == 3600.0,
                 "read_ipmi_sensors() FAN1 rpm via subprocess")
        fx.check(ipmi_readings["fan3_rpm"] == 600.0,
                 "read_ipmi_sensors() FAN3 rpm via subprocess")
        # Only temps and fans, per the docstring's contract.
        fx.check(all(k.endswith(("_temp_c", "_rpm")) for k in ipmi_readings),
                 "read_ipmi_sensors() returns only temps and fans")

        # -- device discovery from the text scan ---------------------------
        devices = mon.scan_devices()
        fx.check(devices == [("/dev/sda", "sat"), ("/dev/sdb", "sat"),
                             ("/dev/nvme0", "nvme")],
                 "scan_devices() parses text --scan-open")

        # -- the full pipeline --------------------------------------------
        monitor = mon.HardwareMonitor()
        snap = monitor.poll()

        fx.check(snap.metrics != [], "poll() collected metrics")
        fx.check(sorted(snap.sources) == ["IPMI", "SMART"],
                 f"poll() used both collectors, got {snap.sources}")
        keys = {m.key for m in snap.metrics}
        fx.check("ipmi.cpu1_temp_c" in keys, "pipeline carries IPMI CPU temp")
        fx.check("ipmi.fan1_rpm" in keys, "pipeline carries IPMI fan rpm")
        fx.check("sda.temperature_c" in keys, "pipeline carries SMART temp")
        fx.check("sda.reallocated_sectors" in keys,
                 "pipeline carries SMART reallocated sectors")
        fx.check("nvme0.percentage_used" in keys, "pipeline carries NVMe wear")
        fx.check("ipmi.dcmi_instantaneous_power_reading" in keys,
                 "pipeline carries DCMI power")

        # A failed drive and a stalled fan are both present, so the hard rules
        # must report Critical on the very first poll -- no warm-up, no model.
        fx.check(snap.status == "Critical",
                 f"first poll is Critical, got {snap.status!r}")
        joined = " | ".join(snap.reasons)
        fx.check("health FAILED" in joined,
                 f"reasons mention the failed drive: {joined!r}")
        fx.check(any("FAN3" in r for r in snap.reasons),
                 f"reasons mention the critical fan: {joined!r}")
        fx.check(not snap.trained, "model not yet trained on poll 1")

        # Warm-up: the detector needs MIN_TRAIN_SAMPLES before it scores. The
        # stubs return identical readings every poll, so a fitted model on a
        # perfectly still machine must not invent an anomaly.
        for _ in range(mon.MIN_TRAIN_SAMPLES + 5):
            snap = monitor.poll()
        fx.check(snap.trained, "model trained after MIN_TRAIN_SAMPLES polls")
        fx.check(snap.samples > 0, "detector reports its sample count")
        fx.check(snap.score < mon.WARNING_SCORE,
                 f"identical repeated readings score low, got {snap.score}")
        # The hard rules keep firing regardless of what the model thinks.
        fx.check(snap.status == "Critical", "hard rules still Critical")

        # Feature schema stability: the same metric keys every poll is what
        # lets a fitted model keep scoring. A drifting schema forces refits.
        fx.check(monitor.featurizer.schema_version == 1,
                 f"schema stable across polls, version "
                 f"{monitor.featurizer.schema_version}")

    finally:
        for var in ("HW_SMARTCTL", "HW_IPMITOOL", "HW_IPMI_SENSOR",
                    "HW_SDR_CACHE", "HW_LHM_URL", "HW_FORCE_IPMI", "HW_PRESEED_SAMPLES"):
            os.environ.pop(var, None)
        shutil.rmtree(tmp, ignore_errors=True)

    if fx._failures:
        print(f"FAILED {len(fx._failures)}/{fx._checks}")
        for f in fx._failures:
            print(f"  - {f}")
        return 1
    print(f"ok: {fx._checks} checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

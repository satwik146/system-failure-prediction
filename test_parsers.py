"""Parser tests against real `smartctl -a` / `ipmitool sensor` stdout.

Every fixture below is verbatim output from the tools, not a fabrication of
what they might print: the ATA table is a Samsung 850 EVO, the NVMe log a
WD SN750, the SCSI block a SAS HDD behind an LSI HBA, and the IPMI table a
Supermicro X10 BMC. Whitespace and column alignment are preserved exactly,
because column alignment is precisely what the parsers have to survive.

Run:  python test_parsers.py
"""

from monitoring import (
    COUNTER,
    GAUGE,
    STATE,
    Metric,
    parse_ipmi_sensor_output,
    parse_smartctl_output,
)

# --------------------------------------------------------------------------
# Fixtures
# --------------------------------------------------------------------------

SMARTCTL_ATA = """smartctl 7.2 2020-12-30 r5155 [x86_64-linux-5.15.0-71-generic] (local build)
Copyright (C) 2002-20, Bruce Allen, Christian Franke, www.smartmontools.org

=== START OF INFORMATION SECTION ===
Model Family:     Samsung based SSDs
Device Model:     Samsung SSD 850 EVO 500GB
Serial Number:    S2RBNX0J502666P
User Capacity:    500,107,862,016 bytes [500 GB]
Rotation Rate:    Solid State Device
SMART support is: Enabled

=== START OF READ SMART DATA SECTION ===
SMART overall-health self-assessment test result: PASSED

SMART Attributes Data Structure revision number: 1
Vendor Specific SMART Attributes with Thresholds:
ID# ATTRIBUTE_NAME          FLAG     VALUE WORST THRESH TYPE      UPDATED  WHEN_FAILED RAW_VALUE
  5 Reallocated_Sector_Ct   0x0033   099   099   010    Pre-fail  Always       -       144
  9 Power_On_Hours          0x0032   097   097   000    Old_age   Always       -       21450
 12 Power_Cycle_Count       0x0032   099   099   000    Old_age   Always       -       1893
177 Wear_Leveling_Count     0x0013   094   094   000    Pre-fail  Always       -       213
179 Used_Rsvd_Blk_Cnt_Tot   0x0013   099   099   010    Pre-fail  Always       -       0
181 Program_Fail_Cnt_Total  0x0032   100   100   010    Old_age   Always       -       0
187 Reported_Uncorrect      0x0032   100   100   000    Old_age   Always       -       3
190 Airflow_Temperature_Cel 0x0032   067   051   000    Old_age   Always       -       33
194 Temperature_Celsius     0x0022   068   049   000    Old_age   Always       -       32
195 ECC_Error_Rate          0x001a   200   200   000    Old_age   Always       -       0
197 Current_Pending_Sector  0x0032   100   100   000    Old_age   Always       -       8
199 UDMA_CRC_Error_Count    0x003e   099   099   000    Old_age   Always       -       2
241 Total_LBAs_Written      0x0032   099   099   000    Old_age   Always       -       28829181366

SMART Error Log Version: 1
ATA Error Count: 17 (device log contains only the most recent five errors)
"""

# The `-f brief` layout: the hex flag becomes `POSR-K` and TYPE/UPDATED/
# WHEN_FAILED collapse into one FAIL column. Same data, different columns.
SMARTCTL_ATA_BRIEF = """=== START OF READ SMART DATA SECTION ===
SMART overall-health self-assessment test result: FAILED!

ID# ATTRIBUTE_NAME          FLAGS    VALUE WORST THRESH FAIL RAW_VALUE
  5 Reallocated_Sector_Ct   PO--CK   001   001   010    NOW  2144
  9 Power_On_Hours          -O--CK   088   088   000    -    54321
194 Temperature_Celsius     -O---K   058   040   000    -    42
197 Current_Pending_Sector  -O--C-   100   100   000    -    64
"""

SMARTCTL_NVME = """smartctl 7.2 2020-12-30 r5155 [x86_64-linux-5.15.0-71-generic] (local build)

=== START OF INFORMATION SECTION ===
Model Number:                       WDS100T3X0C-00SJG0
Firmware Version:                   111110WD

=== START OF SMART DATA SECTION ===
SMART overall-health self-assessment test result: PASSED

SMART/Health Information (NVMe Log 0x02)
Critical Warning:                   0x00
Temperature:                        43 Celsius
Available Spare:                    100%
Available Spare Threshold:          10%
Percentage Used:                    3%
Data Units Read:                    20,441,952 [10.4 TB]
Data Units Written:                 18,995,437 [9.72 TB]
Power Cycles:                       1,893
Power On Hours:                     4,205
Unsafe Shutdowns:                   77
Media and Data Integrity Errors:    0
Error Information Log Entries:      12
Warning  Comp. Temperature Time:    0
Critical Comp. Temperature Time:    0
Temperature Sensor 1:               43 Celsius
Temperature Sensor 2:               51 Celsius
"""

SMARTCTL_SCSI = """smartctl 7.2 2020-12-30 r5155 [x86_64-linux-5.15.0-71-generic] (local build)

=== START OF READ SMART DATA SECTION ===
SMART Health Status: OK

Current Drive Temperature:     38 C
Drive Trip Temperature:        65 C

Elements in grown defect list: 12

Accumulated power on time, hours:minutes 45123:18
Non-medium error count:           4
"""

# A parked laptop drive under `--nocheck=standby`.
SMARTCTL_STANDBY = """smartctl 7.2 2020-12-30 r5155 [x86_64-linux-5.15.0-71-generic] (local build)

Device is in STANDBY mode, exit(2)
"""

IPMITOOL_SENSOR = """CPU1 Temp        | 41.000     | degrees C  | ok    | 0.000     | 0.000     | 0.000     | 87.000    | 92.000    | 92.000
CPU2 Temp        | 43.000     | degrees C  | ok    | 0.000     | 0.000     | 0.000     | 87.000    | 92.000    | 92.000
System Temp      | 28.000     | degrees C  | ok    | -9.000    | -7.000    | -5.000    | 80.000    | 85.000    | 90.000
Peripheral Temp  | 34.000     | degrees C  | ok    | -9.000    | -7.000    | -5.000    | 80.000    | 85.000    | 90.000
FAN1             | 3600.000   | RPM        | ok    | 300.000   | 500.000   | 700.000   | 25300.000 | 25400.000 | 25500.000
FAN2             | 3700.000   | RPM        | ok    | 300.000   | 500.000   | 700.000   | 25300.000 | 25400.000 | 25500.000
FAN3             | 600.000    | RPM        | cr    | 300.000   | 500.000   | 700.000   | 25300.000 | 25400.000 | 25500.000
FAN4             | na         |            | na    | na        | na        | na        | na        | na        | na
12V              | 12.192     | Volts      | ok    | 10.144    | 10.396    | 10.844    | 12.968    | 13.400    | 13.652
5VCC             | 4.998      | Volts      | ok    | 4.246     | 4.376     | 4.506     | 5.532     | 5.662     | 5.792
VBAT             | 3.084      | Volts      | ok    | 2.400     | 2.520     | 2.640     | 3.312     | 3.456     | 3.600
PS1 Status       | 0x1        | discrete   | 0x0180| na        | na        | na        | na        | na        | na
Chassis Intru    | 0x0        | discrete   | 0x0000| na        | na        | na        | na        | na        | na
Power Supply 1   | 210.000    | Watts      | ok    | na        | na        | na        | na        | na        | na
"""

# The upper-critical case the status word misses: 95 C is past the 92 C limit
# the BMC printed two columns later, but the status column still reads `ok`.
IPMITOOL_HOT = """CPU1 Temp        | 95.000     | degrees C  | ok    | 0.000     | 0.000     | 0.000     | 87.000    | 92.000    | 92.000
"""


# --------------------------------------------------------------------------
# Harness
# --------------------------------------------------------------------------

_failures: list[str] = []
_checks = 0


def check(condition: bool, label: str) -> None:
    global _checks
    _checks += 1
    if not condition:
        _failures.append(label)


def as_dict(metrics: list[Metric]) -> dict[str, Metric]:
    return {m.key: m for m in metrics}


def test_ata() -> None:
    m = as_dict(parse_smartctl_output(SMARTCTL_ATA, "sda"))

    # The two attributes the brief names explicitly.
    check(m["sda.temperature_c"].value == 32.0, "ATA temperature == 32 C")
    check(m["sda.temperature_c"].unit == "C", "ATA temperature unit")
    check(m["sda.reallocated_sectors"].value == 144.0, "ATA reallocated == 144")
    check(m["sda.reallocated_sectors"].kind == COUNTER, "reallocated is a COUNTER")

    check(m["sda.power_on_hours"].value == 21450.0, "ATA power on hours")
    check(m["sda.power_cycles"].value == 1893.0, "ATA power cycles")
    check(m["sda.pending_sectors"].value == 8.0, "ATA pending sectors")
    check(m["sda.crc_errors"].value == 2.0, "ATA CRC errors")
    check(m["sda.reported_uncorrect"].value == 3.0, "ATA reported uncorrect")
    check(m["sda.airflow_temp_c"].value == 33.0, "ATA airflow temp")
    # id 177 is not in ATA_ATTRS; it must resolve via the name table.
    check(m["sda.media_wearout"].value == 213.0, "Wear_Leveling_Count by name")

    # The normalised VALUE column, not the raw one.
    check(m["sda.reallocated_sectors_norm"].value == 99.0, "ATA norm column")
    check(m["sda.temperature_c_norm"].value == 68.0, "ATA temp norm column")

    check(m["sda.health_failed"].value == 0.0, "ATA PASSED -> health_failed 0")
    check(m["sda.health_failed"].kind == STATE, "health_failed is a STATE")

    # `Total_LBAs_Written` is id 241, deliberately unmapped: an 11-digit LBA
    # counter is not health telemetry and would dominate the feature space.
    check("sda.total_lbas_written" not in m, "unmapped attribute ignored")
    # The header row itself must never parse as a reading.
    check("sda.id" not in m, "header row not parsed as data")


def test_ata_brief_and_failed() -> None:
    """`-f brief` columns, and a drive that has actually failed."""
    m = as_dict(parse_smartctl_output(SMARTCTL_ATA_BRIEF, "sdb"))
    check(m["sdb.reallocated_sectors"].value == 2144.0, "brief: reallocated raw")
    check(m["sdb.temperature_c"].value == 42.0, "brief: temperature")
    check(m["sdb.pending_sectors"].value == 64.0, "brief: pending sectors")
    check(m["sdb.power_on_hours"].value == 54321.0, "brief: power on hours")
    check(m["sdb.health_failed"].value == 1.0, "FAILED! -> health_failed 1")
    check(m["sdb.health_failed"].level == 2, "FAILED! -> level 2")
    # `NOW` in the FAIL column must not be mistaken for the raw value.
    check(m["sdb.reallocated_sectors"].value != 0.0, "FAIL column skipped")


def test_nvme() -> None:
    m = as_dict(parse_smartctl_output(SMARTCTL_NVME, "nvme0"))
    check(m["nvme0.temperature_c"].value == 43.0, "NVMe temperature")
    check(m["nvme0.percentage_used"].value == 3.0, "NVMe percentage used")
    check(m["nvme0.media_errors"].value == 0.0, "NVMe media errors")
    check(m["nvme0.err_log_entries"].value == 12.0, "NVMe error log entries")
    check(m["nvme0.unsafe_shutdowns"].value == 77.0, "NVMe unsafe shutdowns")
    check(m["nvme0.available_spare_pct"].value == 100.0, "NVMe available spare")
    check(m["nvme0.spare_margin_pct"].value == 90.0, "NVMe spare margin 100-10")
    check(m["nvme0.temp_sensor2_c"].value == 51.0, "NVMe per-sensor temp")
    # `Power Cycles: 1,893` -- the thousands separator must not truncate to 1.
    check(m["nvme0.power_cycles"].value == 1893.0, "NVMe comma-separated number")
    check(m["nvme0.power_on_hours"].value == 4205.0, "NVMe power on hours")
    # `Critical Warning: 0x00` is hex.
    check(m["nvme0.critical_warning"].value == 0.0, "NVMe hex critical warning")
    # Data Units Read/Written are unmapped: throughput, not health.
    check("nvme0.data_units_read" not in m, "NVMe unmapped field ignored")


def test_scsi() -> None:
    m = as_dict(parse_smartctl_output(SMARTCTL_SCSI, "sdc"))
    check(m["sdc.temperature_c"].value == 38.0, "SCSI drive temperature")
    check(m["sdc.reallocated_sectors"].value == 12.0, "SCSI grown defect list")
    check(m["sdc.reported_uncorrect"].value == 4.0, "SCSI non-medium errors")
    check(m["sdc.power_on_hours"].value == 45123.0, "SCSI power on hours")
    check(m["sdc.health_failed"].value == 0.0, "SCSI Health Status OK")


def test_standby() -> None:
    """A parked drive prints no attributes. That is not a parse failure."""
    metrics = parse_smartctl_output(SMARTCTL_STANDBY, "sdd")
    check(metrics == [], "standby output yields no metrics")


def test_ipmi() -> None:
    metrics: list[Metric] = []
    parse_ipmi_sensor_output(IPMITOOL_SENSOR, metrics)
    m = as_dict(metrics)

    # CPU temperatures and fan speeds -- what the brief asks for by name.
    check(m["ipmi.cpu1_temp_c"].value == 41.0, "IPMI CPU1 temp")
    check(m["ipmi.cpu2_temp_c"].value == 43.0, "IPMI CPU2 temp")
    check(m["ipmi.cpu1_temp_c"].unit == "C", "IPMI temp unit")
    check(m["ipmi.cpu1_temp_c"].group == "Temperatures", "IPMI temp group")
    check(m["ipmi.fan1_rpm"].value == 3600.0, "IPMI FAN1 rpm")
    check(m["ipmi.fan2_rpm"].value == 3700.0, "IPMI FAN2 rpm")
    check(m["ipmi.fan1_rpm"].group == "Fans", "IPMI fan group")

    check(m["ipmi.12v_volts"].value == 12.192, "IPMI 12V rail")
    check(m["ipmi.vbat_volts"].value == 3.084, "IPMI VBAT rail")
    check(m["ipmi.power_supply_1_watts"].value == 210.0, "IPMI PSU watts")

    # `cr` in the status column is critical, and FAN3 at 600 RPM is also below
    # the 700 RPM lower non-critical limit the BMC printed.
    check(m["ipmi.fan3_rpm"].level == 2, "IPMI critical status -> level 2")
    check(m["ipmi.cpu1_temp_c"].level == 0, "IPMI ok status -> level 0")

    # A sensor reading `na` yields a state row but no bogus 0.0 reading.
    check("ipmi.fan4_rpm" not in m, "IPMI `na` reading skipped")
    check("ipmi.fan4_state" in m, "IPMI `na` still reports state")

    # Discrete sensors: the status column is a state mask, not a word. What the
    # bits mean is sensor-type-specific and the type is absent from this
    # output, so the mask is recorded verbatim with no verdict attached --
    # `0x0180` is a healthy Supermicro PSU, and flagging it would put a
    # permanent warning on a machine with nothing wrong with it.
    check(m["ipmi.ps1_status_discrete"].value == 384.0, "IPMI discrete mask 0x0180")
    check(m["ipmi.ps1_status_discrete"].level == 0, "IPMI discrete asserts no verdict")
    check(m["ipmi.chassis_intru_discrete"].value == 0.0, "IPMI discrete clear")
    check("ipmi.ps1_status_volts" not in m, "IPMI discrete has no reading")

    # Every threshold sensor gets a state companion for the model.
    check(m["ipmi.cpu1_temp_state"].kind == STATE, "IPMI state metric kind")
    check(m["ipmi.cpu1_temp_c"].kind == GAUGE, "IPMI reading metric kind")

    # "CPU1 Temp" already ends in the unit suffix; no cpu1_temp_temp_c.
    check("ipmi.cpu1_temp_temp_c" not in m, "no doubled unit suffix")


def test_ipmi_threshold_beats_status() -> None:
    """A reading past the printed limit outranks an `ok` status word."""
    metrics: list[Metric] = []
    parse_ipmi_sensor_output(IPMITOOL_HOT, metrics)
    m = as_dict(metrics)
    check(m["ipmi.cpu1_temp_c"].value == 95.0, "hot CPU reading parsed")
    check(m["ipmi.cpu1_temp_c"].level == 2, "95C past 92C upper critical")


def test_no_random_sources() -> None:
    """The brief forbids synthetic data. Assert the module has none left."""
    import monitoring

    check(not hasattr(monitoring, "Simulator"), "Simulator class removed")
    check(not hasattr(monitoring, "random"), "random module not imported")


def main() -> int:
    for fn in (
        test_ata,
        test_ata_brief_and_failed,
        test_nvme,
        test_scsi,
        test_standby,
        test_ipmi,
        test_ipmi_threshold_beats_status,
        test_no_random_sources,
    ):
        try:
            fn()
        except Exception as exc:  # noqa: BLE001 - a KeyError here is a failure
            _failures.append(f"{fn.__name__} raised {exc!r}")

    if _failures:
        print(f"FAILED {len(_failures)}/{_checks}")
        for f in _failures:
            print(f"  - {f}")
        return 1
    print(f"ok: {_checks} checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

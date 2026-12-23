# Hardware Predictive Maintenance Dashboard

A Python and Reflex application for monitoring host hardware, highlighting
unusual sensor behaviour, and presenting degradation trends and optional
failure forecasts. It also includes a lightweight network agent for sending
telemetry from other computers to a 20-slot fleet dashboard.

> **Academic report:** [Final Major Project Report (PDF)](report.pdf)

## What the project does

- Collects host telemetry from supported Windows and Linux sensor sources.
- Parses drive health information from `smartctl` (SMART, ATA, NVMe, and SCSI
  output) and chassis readings from WMI or IPMI where available.
- Tracks live metrics, displays status, anomaly score, recent trends, forecast
  information, and unusual sensor drivers.
- Combines an Isolation Forest anomaly detector with deterministic hardware
  checks, such as critical temperatures, stopped fans, and SMART failures.
- Accepts periodic telemetry from remote agent processes and presents those
  systems in a fleet view.
- Includes a demo control that injects a simulated critical reading so the
  alert presentation can be demonstrated without deliberately stressing
  hardware.

The project is intended as a monitoring and academic demonstration system.
Its anomaly score is not a guarantee of future hardware failure, and it should
not replace vendor diagnostics or operational alerting.

## How it works

```text
Local sensors
  ├─ Windows: WMI / Windows storage reliability + smartctl when available
  └─ Linux: smartctl + ipmitool when supported
             │
             ▼
       monitoring.py
       collect → parse → featurize → score → forecast
             │
             ├─ Reflex dashboard and charts
             └─ local feature-vector history for optional offline training

Remote computer
  └─ agent/network_agent.py → HTTP POST to controller:5050/api/telemetry
                                  │
                                  └─ fleet dashboard (systems 2–20)
```

### Local monitoring and anomaly detection

The dashboard's local monitor is `HardwareMonitor` in `monitoring.py`. It polls
on a 15-second interval and returns a snapshot for the Reflex UI. SMART reads
are cached between polls and normally run once per minute.

Raw readings are converted into feature vectors. Metrics are compared with
their own moving baselines, while monotonic counters are treated as rates.
An Isolation Forest scores the resulting multivariate observations; the UI
maps this to a 0–100 anomaly score. A warning begins at 55 and a critical model
score begins at 80. Model-based status uses persistence across recent polls to
avoid raising an alert from a single transient spike. Deterministic hardware
rules can raise a warning or critical result immediately, independently of the
model.

### Forecasting

`hwsentry/forecast.py` combines two kinds of forecast:

1. **Trend estimates:** extrapolate sustained slopes in relevant physical
   readings, such as drive wear or temperature. These do not require TensorFlow
   or a trained model.
2. **Optional PCA/LSTM forecast:** a PCA health index and an LSTM model can
   project the next health-index value. TensorFlow and a compatible trained
   model bundle are required for this part. The dashboard remains usable when
   TensorFlow or the bundle is absent.

The monitor appends feature vectors for offline training outside the checkout
by default. After enough history has been collected, `train_forecaster.py` can
train and save a model bundle. Training is not performed in the live polling
loop.

To enable LSTM training, install TensorFlow and collect at least 90 usable
feature-vector rows (about 23 minutes at the normal polling interval; more
history is recommended):

```bash
python -m pip install tensorflow
python train_forecaster.py
```

The trainer uses the default history and output locations unless you pass
`--history PATH` or `--out DIRECTORY`. It also supports `--epochs N`,
`--schema ID`, and `--verbose`.

### Remote network agent

`agent/network_agent.py` sends periodic summaries to the controller's HTTP
telemetry endpoint. Remote fleet slots are numbered 2–20; slot 1 is the local
host. The agent's score is a lightweight heuristic based on available CPU,
memory, disk, and temperature readings. It is not the local Isolation Forest
score. Some metrics may use operating-system fallbacks when sensor support is
unavailable; treat the agent payload as a summary rather than a full SMART
diagnostic. The agent does not run `smartctl`; its current disk and SMART
health fields are placeholders, not actual per-drive SMART measurements.

## Project layout

| Path | Purpose |
| --- | --- |
| `dashboard/` | Reflex dashboard pages, state, charts, fleet display, and demo controls |
| `monitoring.py` | Local host collectors, parsers, feature generation, anomaly scoring, and monitor CLI |
| `hwsentry/forecast.py` | Trend-based estimates and optional PCA/LSTM inference |
| `hwsentry/collectors/` | Reusable asynchronous SMART and IPMI collector components |
| `hwsentry/config.py`, `features.py`, `models.py`, `exec.py` | Configuration, sample models, feature processing, and command helpers for the HWSentry collector components |
| `agent/` | Remote telemetry agent, launcher, documentation, and PyInstaller build spec |
| `assets/` | Copies of agent distribution files used by the project |
| `train_forecaster.py` | Offline PCA/LSTM model training from collected feature-vector history |
| `test_parsers.py` | SMART/IPMI parser checks using captured command output |
| `test_integration.py` | End-to-end monitor pipeline checks using stub sensor commands |
| `requirements.txt` | Python runtime dependencies |
| `reflex.lock/` | Reflex-generated JavaScript dependency lockfiles |
| `report.pdf` | Final project report |

The Reflex dashboard currently imports its local `HardwareMonitor` from
`monitoring.py`. The `hwsentry/collectors/` modules provide a separate,
modular collector implementation in the repository; they are not the collector
path imported by the current dashboard.

## Requirements

- Python with support for the pinned Reflex version in `requirements.txt`.
- Python packages installed from `requirements.txt`.
- **Windows:** Administrator privileges are recommended for direct SMART and
  storage reliability access. Install smartmontools for `smartctl` drive
  readings. The project uses built-in PowerShell/WMI paths for supported
  Windows thermal and storage metrics.
- **Linux:** Install `smartmontools` for drive SMART and `ipmitool` for IPMI
  chassis data where the machine has a BMC and a working IPMI interface.
- **Optional LSTM forecasting:** install TensorFlow separately and train or
  provide a compatible forecast bundle. The core dashboard does not require
  TensorFlow.

Sensor availability depends on the operating system, hardware, privileges,
drivers, and installed command-line utilities. Missing sources are reported
or omitted; not every computer exposes every sensor.

## Installation and launch

### Windows

From PowerShell in the repository directory:

```powershell
py -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
.\run-dashboard-admin.bat
```

Approve the administrator prompt if prompted. The launcher selects available
frontend and backend ports, prints the URL, and starts Reflex. Open the printed
URL in a browser. `restart-dashboard.bat` stops existing dashboard processes
on its configured ports and launches the dashboard again.

### Linux

Install the system sensor tools you need, then create an environment and start
Reflex:

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
python -m reflex run
```

Use the URL printed by Reflex. IPMI collection requires a compatible BMC and
appropriate system permissions; SMART data requires access to the relevant
block devices. The included Windows `.bat` launchers are not used on Linux.

## Using the remote agent

Start the dashboard first. On each remote computer, use a unique slot from 2
through 20 and replace `<CONTROLLER_HOST>` with the controller machine's
reachable hostname or LAN address:

```bash
python agent/network_agent.py \
  --server http://<CONTROLLER_HOST>:5050 \
  --system 2 \
  --name "Storage Node 2"
```

The options are:

| Option | Description |
| --- | --- |
| `--server` | Controller base URL; the agent appends `/api/telemetry` |
| `--system` | Fleet slot number (2–20) |
| `--name` | Optional display name for the remote system |
| `--interval` | Agent reporting interval in seconds (default: 2.5) |

On Windows, `agent\run_agent.bat` launches the standalone executable if one is
present, otherwise it runs the Python script. The agent optionally uses
`psutil`; install it on the remote computer for its additional CPU and memory
readings:

```bash
python -m pip install psutil
```

### Build the optional Windows agent executable

The generated executable is ignored by Git. Build it from the repository root
on Windows:

```powershell
python -m pip install pyinstaller
Push-Location agent
pyinstaller --noconfirm NetworkAgent.spec
Copy-Item .\dist\NetworkAgent.exe .\NetworkAgent.exe
Pop-Location
```

The dashboard's executable download endpoint can serve the generated file
after it is placed at `agent\NetworkAgent.exe`. The Python agent download does
not require this build.

## Running tests

The repository's test scripts are standalone and use Python's built-in
assertion/check helpers:

```bash
python test_parsers.py
python test_integration.py
```

`test_parsers.py` checks parsing of captured SMART and IPMI output, including
ATA, NVMe, SCSI, SMART status bits, and sensor thresholds. `test_integration.py`
launches stub sensor commands and exercises the subprocess-to-snapshot
monitoring pipeline without requiring real disks or a BMC.

## Monitor command-line mode

The local monitor can also run without the web UI:

```bash
python monitoring.py --once
```

Useful options:

```text
--once             Collect a single snapshot, then exit
--interval SECONDS Override the polling interval
--csv PATH         Append snapshots to a CSV file
--dump             Print detailed collected metrics
--verbose          Enable verbose logging
```

Run `python monitoring.py --help` for the current command-line help.

## Configuration

The local monitor reads a small number of environment overrides:

| Variable | Purpose |
| --- | --- |
| `HW_SMARTCTL` | `smartctl` executable or path |
| `HW_IPMITOOL` | `ipmitool` executable or path |
| `HW_DEVICES` | Optional comma-separated device list; otherwise devices are discovered |
| `HW_FORCE_IPMI` | On Windows, set to `1` to use the IPMI path instead of the normal WMI path |
| `HW_LHM_URL` | LibreHardwareMonitor JSON endpoint, defaulting to `http://localhost:8085/data.json` |
| `HW_LHM_EXE` | Optional LibreHardwareMonitor executable path |
| `HW_MODEL_DIR` | Directory containing the optional forecast bundle and history |
| `HW_VECTOR_LOG` | Feature-vector history path; set empty to disable vector logging |
| `HW_PRESEED_SAMPLES` | Set to `0` to disable initial detector baseline pre-seeding |

The Windows launcher sets `HW_SMARTCTL` to the standard smartmontools install
path. Override it if `smartctl.exe` is installed elsewhere.

## Network and data handling

The remote agent sends JSON telemetry over HTTP to port `5050` on the
controller. The receiver listens on all network interfaces. The project does
not implement authentication or transport encryption for this endpoint. Use it
only on a trusted network, restrict access with host/network firewall rules,
and do not expose it directly to the public internet.

Local feature-vector history and forecast bundles are written outside the
repository by default so continuous monitoring does not add runtime files to
the Git checkout.

## Troubleshooting

- **No drive readings:** install smartmontools, confirm `smartctl` is on PATH,
  and run with the privileges needed to access the disk.
- **No IPMI readings:** IPMI requires a BMC, a working host interface, and
  `ipmitool`; a typical consumer PC may not have a BMC.
- **No LSTM forecast:** trend estimates remain available; install TensorFlow
  and train/load a compatible bundle to enable the LSTM forecast.
- **Remote node stays offline:** start the dashboard first, use its reachable
  LAN address instead of `127.0.0.1`, choose a slot from 2–20, and allow inbound
  TCP port 5050 through the controller's firewall.
- **Port already in use:** use the URL and ports printed by the launcher or
  restart the dashboard with `restart-dashboard.bat` on Windows.

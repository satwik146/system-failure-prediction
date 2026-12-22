# Network Hardware Telemetry Agent Client

This standalone Windows executable and client script enables any computer on your local network (Windows, Linux, or macOS) to collect and stream real-time hardware sensor telemetry and anomaly scores into the central **Hardware Failure Detection Controller Dashboard**.

---

## Standalone Executable (Windows)

The standalone executable can run on remote Windows machines without Python.
It is a generated build artifact and is not included in the repository.

To build it from the repository root, install PyInstaller and run:

```powershell
python -m pip install pyinstaller
Push-Location agent
pyinstaller --noconfirm NetworkAgent.spec
Copy-Item .\dist\NetworkAgent.exe .\NetworkAgent.exe
Pop-Location
```

### 1. Download & Run
* Download **`NetworkAgent.exe`** directly from the dashboard:
  ```
  http://<CONTROLLER_HOST>:5050/NetworkAgent.exe
  ```
  or from the web dashboard `/network` page.
* *(Local project path: `agent\NetworkAgent.exe`)*

### 2. Double-Click or Command Line
* **Double-click `NetworkAgent.exe`**:
  - Prompts for the controller host or URL. Enter the controller's reachable IP or hostname.
  - Prompts for System Slot Number: enter `2` (or 2 to 20 for each different PC).
  - Telemetry starts streaming immediately!
* **Or run with Command Line / Shortcuts**:
  For System 2:
  ```cmd
  NetworkAgent.exe --server http://<CONTROLLER_HOST>:5050 --system 2
  ```
  For System 3:
  ```cmd
  NetworkAgent.exe --server http://<CONTROLLER_HOST>:5050 --system 3
  ```

---

## Python Script Mode (Linux, macOS, or Windows)

If running on Linux or macOS, use the Python version:
```bash
python network_agent.py --server http://<CONTROLLER_HOST>:5050 --system 2
```

---

## Command Line Arguments

| Parameter | Type | Default | Description |
| :--- | :--- | :--- | :--- |
| `--server` | String | `http://127.0.0.1:5050` | Controller HTTP telemetry endpoint; specify the controller's network host for remote agents |
| `--system` | Integer | `2` | System Slot Number (2 to 20) |
| `--name` | String | `System <N>` | Custom human-readable machine name |
| `--interval` | Float | `2.5` | Polling and transmit interval in seconds |

---

## Features
* **Standalone Executable**: Zero dependencies, no Python setup needed on remote Windows PCs.
* **HTTP/1.1 Compliant**: Direct HTTP/1.1 POST stream with automatic connection closing and zero protocol errors.
* **Real Hardware Sensors**: Collects live CPU, RAM, disk, and thermal telemetry from the machine.
* **Real-Time Anomaly Scoring**: Calculates 0-100 anomaly scores and failure condition alerts.
* **Instant Dashboard Sync**: The system on the dashboard flips immediately to **`ONLINE`** showing the live Anomaly Score.

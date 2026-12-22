# Hardware Predictive Maintenance Dashboard

A Reflex dashboard for monitoring hardware health, anomaly scores, and failure
forecasts. The project includes local SMART/IPMI monitoring, a Windows/Linux/
macOS telemetry agent, and an optional offline forecaster.

## Final report

[Final Major Project Report (PDF)](Final_Major_Project_Report_VTU.pdf)

## Requirements

- Python
- Dependencies from `requirements.txt`
- Windows: run elevated for SMART/device access. Install smartmontools for disk
  SMART data. IPMI readings require a machine with a BMC and `ipmitool`.
- TensorFlow is optional. Without it, the dashboard still runs with trend-based
  forecasting.

## Run on Windows

```powershell
py -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
.\run-dashboard-admin.bat
```

Approve the administrator prompt when asked. The launcher prints the dashboard
URL and selected ports. To launch without the Windows helper script, run
`python -m reflex run` after installing the dependencies.

## Remote telemetry agent

Start the dashboard/controller first, then run the agent on a remote computer:

```text
python agent\network_agent.py --server http://<CONTROLLER_HOST>:5050 --system 2
```

Replace `<CONTROLLER_HOST>` with the host name or LAN address of the computer
running the dashboard. On Windows, `agent\run_agent.bat` can launch the agent.
To build the optional standalone Windows executable, install PyInstaller and
run these commands from the repository root:

```powershell
python -m pip install pyinstaller
Push-Location agent
pyinstaller --noconfirm NetworkAgent.spec
Copy-Item .\dist\NetworkAgent.exe .\NetworkAgent.exe
Pop-Location
```

The generated executable is ignored by Git. The dashboard's executable
download endpoint is available after this build; the Python agent download
works without it.

## Tests

```powershell
python test_parsers.py
python test_integration.py
```

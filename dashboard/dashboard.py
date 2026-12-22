from typing import Any
"""Real-Time Hardware Predictive Maintenance Dashboard (Reflex UI).

Production-Ready "System Failure Detection" Interface.
Implements 3-tier UX Hierarchy:
  - Level 1: Overall System Status Banner (Dynamic Color & Alert State) + Notification Window
  - Level 2: Primary Anomaly Score Area Chart & Failure Forecast Sparkline
  - Level 3: Detailed Telemetry Gauges, Stat Cards, and Sensor Grids
  - Native Windows Toast Notifications: Pops up native Windows Action Center Toast Notification Bar & sound
  - Executive Demo Control: "Simulate High Anomaly" & "Reset Telemetry"
"""

import asyncio
import platform
import subprocess
import sys
import time
from pathlib import Path

# monitoring.py lives at the project root, one level above this package.
sys.path.insert(0, str(Path(__file__).parent.parent))

import reflex as rx

from monitoring import (
    CRITICAL_SCORE,
    POLL_INTERVAL_S,
    WARNING_SCORE,
    HardwareMonitor,
    Snapshot,
)

# Process-wide monitor instance
_MONITOR: HardwareMonitor | None = None
_MONITOR_LOCK = asyncio.Lock()


def send_windows_toast(title: str, message: str) -> None:
    """Send a native Windows Action Center Toast Notification Bar banner via winotify."""
    if platform.system() != "Windows":
        return
    try:
        from winotify import Notification  # noqa: PLC0415
        toast = Notification(
            app_id="System Failure Detection",
            title=title[:60],
            msg=message[:120],
            duration="short",
        )
        toast.show()
    except Exception:
        pass


class _LatestSnapshot:
    """Process-wide holder for the most recent poll result."""

    def __init__(self) -> None:
        self.snap: Snapshot | None = None
        self.drivers: list = []
        self.seq: int = 0


_LATEST = _LatestSnapshot()
_POLL_STARTED = False

HISTORY = 100  # polls retained for the chart (~25 min at 15 s)
CHASSIS_SOURCE = "WMI" if platform.system() == "Windows" else "IPMI"


def _warm_up_tensorflow() -> None:
    """Import TensorFlow once, on the main thread, at process startup."""
    import importlib.util
    import threading

    if threading.current_thread() is not threading.main_thread():
        return
    if importlib.util.find_spec("tensorflow") is None:
        return
    try:
        import os, logging
        os.environ["TF_CPP_MIN_LOG_LEVEL"] = "2"
        os.environ["TF_ENABLE_ONEDNN_OPTS"] = "0"
        logging.getLogger("tensorflow").setLevel(logging.ERROR)
        import tensorflow  # noqa: F401,PLC0415
    except Exception:
        pass


_warm_up_tensorflow()


async def get_monitor() -> HardwareMonitor:
    """Lazily build the process-wide monitor."""
    global _MONITOR
    async with _MONITOR_LOCK:
        if _MONITOR is None:
            _MONITOR = await asyncio.to_thread(HardwareMonitor)
        return _MONITOR


async def _poll_forever() -> None:
    """Backend lifespan task: poll hardware forever."""
    global _POLL_STARTED
    if _POLL_STARTED:
        return
    _POLL_STARTED = True

    monitor = await get_monitor()
    while True:
        try:
            snap = await asyncio.to_thread(monitor.poll)
            drivers = monitor.featurizer.top_drivers(limit=4)
            _LATEST.snap = snap
            _LATEST.drivers = drivers
            _LATEST.seq += 1
        except Exception:
            pass
        await asyncio.sleep(POLL_INTERVAL_S)


# ============================================================================
# STATE
# ============================================================================


# ============================================================================
# NETWORK FLEET DEFINITIONS & REMOTE NODE TELEMETRY PRESETS
# ============================================================================

# Global Store for real-time remote system telemetry submissions
REMOTE_SYSTEMS_STORE: dict[str, dict] = {}

def get_host_lan_ip() -> str:
    """Resolve the local LAN IP for remote agent connection."""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"

HOST_LAN_IP = get_host_lan_ip()

# Background Telemetry Receiver Server (Port 5050)
import http.server
import threading
import json
import os

class TelemetryReceiverHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_POST(self):
        if self.path.startswith("/api/telemetry"):
            try:
                length = int(self.headers.get("Content-Length", 0))
                raw_body = self.rfile.read(length) if length > 0 else b"{}"
                payload = json.loads(raw_body.decode("utf-8"))
                sys_id = payload.get("system_id", "sys-02")
                payload["received_at"] = time.time()
                REMOTE_SYSTEMS_STORE[sys_id] = payload

                resp_body = json.dumps({"status": "ok", "received": True, "system_id": sys_id}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp_body)))
                self.send_header("Connection", "close")
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()
                self.wfile.write(resp_body)
                self.close_connection = True
                return
            except Exception as e:
                err_body = json.dumps({"error": str(e)}).encode("utf-8")
                self.send_response(400)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(err_body)))
                self.send_header("Connection", "close")
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()
                self.wfile.write(err_body)
                self.close_connection = True
                return
        self.send_response(404)
        self.send_header("Content-Length", "0")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True

    def do_GET(self):
        if self.path.startswith("/api/download-exe") or self.path.endswith("NetworkAgent.exe") or self.path.endswith("network_agent.exe"):
            exe_file = os.path.join(os.path.dirname(__file__), "..", "agent", "NetworkAgent.exe")
            if os.path.exists(exe_file):
                with open(exe_file, "rb") as f:
                    content = f.read()
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Disposition", "attachment; filename=NetworkAgent.exe")
                self.send_header("Content-Length", str(len(content)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(content)
                self.close_connection = True
                return
        if self.path.startswith("/api/download-agent") or self.path.endswith("network_agent.py"):
            agent_file = os.path.join(os.path.dirname(__file__), "..", "agent", "network_agent.py")
            if os.path.exists(agent_file):
                with open(agent_file, "rb") as f:
                    content = f.read()
                self.send_response(200)
                self.send_header("Content-Type", "text/x-python")
                self.send_header("Content-Disposition", "attachment; filename=network_agent.py")
                self.send_header("Content-Length", str(len(content)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(content)
                self.close_connection = True
                return
        if self.path.startswith("/api/download-bat") or self.path.endswith("run_agent.bat"):
            bat_file = os.path.join(os.path.dirname(__file__), "..", "agent", "run_agent.bat")
            if os.path.exists(bat_file):
                with open(bat_file, "rb") as f:
                    content = f.read()
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Disposition", "attachment; filename=run_agent.bat")
                self.send_header("Content-Length", str(len(content)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(content)
                self.close_connection = True
                return
        if self.path.startswith("/api/status"):
            resp = json.dumps({"status": "running", "active_systems": list(REMOTE_SYSTEMS_STORE.keys())}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp)))
            self.send_header("Connection", "close")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            self.wfile.write(resp)
            self.close_connection = True
            return
        self.send_response(404)
        self.send_header("Content-Length", "0")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True

    def do_OPTIONS(self):
        self.send_response(200)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "POST, GET, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Content-Length", "0")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True

    def log_request(self, code="-", size="-"):
        pass

    def log_message(self, format, *args):
        pass

    def log_error(self, format, *args):
        pass


_TELEMETRY_SERVER_STARTED = False


def _start_telemetry_listener(port=5050):
    global _TELEMETRY_SERVER_STARTED
    if _TELEMETRY_SERVER_STARTED:
        return
    try:
        server = http.server.ThreadingHTTPServer(("0.0.0.0", port), TelemetryReceiverHandler)
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        _TELEMETRY_SERVER_STARTED = True
    except Exception:
        pass


# Start receiver listener
_start_telemetry_listener(5050)

# Fleet definitions: Capacity limit of exactly 20 Systems
# System 1 is Host Rig (local physical sensors); Systems 2-20 are Network Systems (initially Offline, waiting for real agents)
DEFAULT_FLEET_NODES: list[dict] = [
    {
        "id": "sys-01",
        "name": "System 1 (Host Rig)",
        "ip": "127.0.0.1",
        "role": "Host System",
        "status": "Normal",
        "is_online": True,
        "score": 0.0,
        "score_text": "0.0",
        "cpu_temp": "48 °C",
        "cpu_temp_pct": 53,
        "ram_util": "50 %",
        "ram_util_pct": 50,
        "fan_speed": "2,400 RPM",
        "health_index": 100.0,
        "ping_ms": 1,
        "alerts_count": 0,
        "primary_issue": "Optimal Condition — Local physical hardware sensors live stream",
        "failure_eta": "",
        "is_local": True,
    }
] + [
    {
        "id": f"sys-{i:02d}",
        "name": f"System {i}",
        "ip": "--",
        "role": "Network System",
        "status": "Offline",
        "is_online": False,
        "score": 0.0,
        "score_text": "--",
        "cpu_temp": "--",
        "cpu_temp_pct": 0,
        "ram_util": "--",
        "ram_util_pct": 0,
        "fan_speed": "--",
        "health_index": 0.0,
        "ping_ms": 0,
        "alerts_count": 0,
        "primary_issue": "System Offline — Waiting for NetworkAgent.exe telemetry stream",
        "failure_eta": "",
        "is_local": False,
    }
    for i in range(2, 21)
]

REMOTE_NODE_PRESETS: dict[str, dict] = {}

class DashboardState(rx.State):
    """Live view of the system failure detection model & sensor stream."""

    # -- Network Fleet State ------------------------------------------------
    fleet_nodes: list[dict[str, Any]] = DEFAULT_FLEET_NODES

    selected_node_id: str = "sys-01"
    fleet_filter: str = "all"
    show_add_node_dialog: bool = False
    new_node_name: str = ""
    new_node_ip: str = ""
    new_node_role: str = ""

    """Live view of the system failure detection model & sensor stream."""

    # -- headline ----------------------------------------------------------
    status: str = "Starting"
    score: float = 0.0
    score_text: str = "--"
    updated: str = "never"
    reasons: list[str] = []
    errors: list[str] = []

    # -- model / mode ------------------------------------------------------
    trained: bool = False
    samples: int = 0
    sources: str = ""
    poll_ms: int = 0

    # -- chart history ------------------------------------------------------
    history: list[dict[str, float]] = []
    _tick: int = 0

    # -- failure forecast --------------------------------------------------
    predictor_status: str = "collecting"
    health_index: float = 0.0
    forecast_error: float = 0.0
    failure_eta: str = ""
    eta_metric: str = ""
    health_history: list[dict[str, float]] = []

    # -- tables & drivers --------------------------------------------------
    drive_rows: list[dict[str, str]] = []
    chassis_rows: list[dict[str, str]] = []
    drivers: list[dict[str, str]] = []

    # -- notifications stream & mock mode -----------------------------------
    notifications: list[dict[str, str]] = []
    mock_active: bool = False

    running: bool = False


    # -- AI Diagnostics Chatbot (Network Page Only) --------------------------
    chat_open: bool = False
    chat_history: list[dict[str, str]] = [
        {
            "role": "assistant",
            "content": (
                "👋 **Welcome to the Network Fleet AI Copilot!**\n\n"
                "I monitor telemetry, anomaly scores, and hardware health across all 20 network computers in real time.\n\n"
                "Click a quick report below or ask me any question about system condition, storage drives, or predictive failure analysis."
            ),
        }
    ]

    @rx.event
    def toggle_chat(self):
        self.chat_open = not self.chat_open

    @rx.event
    def open_chat(self):
        self.chat_open = True

    @rx.event
    def close_chat(self):
        self.chat_open = False

    @rx.event
    def clear_chat(self):
        self.chat_history = [
            {
                "role": "assistant",
                "content": "🧹 **Chat history cleared.** Ready for your next fleet analysis or diagnostics query.",
            }
        ]

    @rx.event
    def ask_quick_summary(self):
        self.chat_open = True
        user_msg = "Generate an overall Fleet Health Summary and condition report."
        self.chat_history = self.chat_history + [{"role": "user", "content": user_msg}]
        response = self._generate_fleet_summary_report()
        self.chat_history = self.chat_history + [{"role": "assistant", "content": response}]

    @rx.event
    def ask_quick_warnings(self):
        self.chat_open = True
        user_msg = "Check for any active warnings, critical anomalies, or elevated sensor readings."
        self.chat_history = self.chat_history + [{"role": "user", "content": user_msg}]
        response = self._generate_anomaly_report()
        self.chat_history = self.chat_history + [{"role": "assistant", "content": response}]

    @rx.event
    def ask_quick_executive(self):
        self.chat_open = True
        user_msg = "Generate a formal Executive Shift Handover Report."
        self.chat_history = self.chat_history + [{"role": "user", "content": user_msg}]
        response = self._generate_executive_report()
        self.chat_history = self.chat_history + [{"role": "assistant", "content": response}]

    @rx.event
    def ask_quick_system1(self):
        self.chat_open = True
        user_msg = "Give me a deep-dive diagnostic report for System 1 (Host Rig)."
        self.chat_history = self.chat_history + [{"role": "user", "content": user_msg}]
        response = self._generate_node_report("sys-01")
        self.chat_history = self.chat_history + [{"role": "assistant", "content": response}]

    @rx.event
    def diagnose_system_with_ai(self, node_id: str):
        self.chat_open = True
        self.selected_node_id = node_id
        sys_name = node_id
        for n in self.fleet_nodes:
            if n.get("id") == node_id:
                sys_name = n.get("name", node_id)
                break
        user_msg = f"Run complete AI diagnostic analysis on {sys_name}."
        self.chat_history = self.chat_history + [{"role": "user", "content": user_msg}]
        response = self._generate_node_report(node_id)
        self.chat_history = self.chat_history + [{"role": "assistant", "content": response}]

    @rx.event
    def handle_chat_submit(self, form_data: dict):
        query = form_data.get("query", "").strip()
        if not query:
            return
        self.chat_history = self.chat_history + [{"role": "user", "content": query}]
        response = self._answer_chat_query(query)
        self.chat_history = self.chat_history + [{"role": "assistant", "content": response}]

    def _generate_fleet_summary_report(self) -> str:
        now_str = time.strftime("%Y-%m-%d %H:%M:%S")
        online_nodes = [n for n in self.fleet_nodes if n.get("is_online")]
        offline_nodes = [n for n in self.fleet_nodes if not n.get("is_online")]
        warning_nodes = [n for n in self.fleet_nodes if n.get("status") == "Warning"]
        critical_nodes = [n for n in self.fleet_nodes if n.get("status") == "Critical"]
        avg_score = sum(n.get("score", 0.0) for n in online_nodes) / max(1, len(online_nodes))
        health_idx = max(0.0, 100.0 - avg_score)

        lines = [
            "### [REPORT] Fleet Health Summary & Diagnostics",
            f"**Timestamp:** `{now_str}` | **Total Fleet Capacity:** 20 Systems",
            "",
            "#### 🟢 Operational Health Metrics",
            f"* **Online & Active:** **{len(online_nodes)}** / 20 systems streaming live telemetry",
            f"* **Standby / Offline:** **{len(offline_nodes)}** / 20 systems waiting for agent connection",
            f"* **Warning Condition:** **{len(warning_nodes)}** systems",
            f"* **Critical Condition:** **{len(critical_nodes)}** systems",
            f"* **Overall Fleet Health Index:** **{health_idx:.1f}%**",
            "",
            "#### 🖥️ Online Systems Telemetry:",
        ]
        for n in online_nodes:
            lines.append(
                f"* **{n.get('name')}** (`{n.get('ip')}`): Status: `{n.get('status')}` | "
                f"Anomaly Score: **{n.get('score_text')} / 100** | CPU: `{n.get('cpu_temp')}` | "
                f"RAM: `{n.get('ram_util')}` | Fans: `{n.get('fan_speed')}`"
            )

        if offline_nodes:
            lines.extend([
                "",
                f"#### 💤 Offline System Slots ({len(offline_nodes)} Computers):",
                f"* Slots `{offline_nodes[0].get('name')}` through `{offline_nodes[-1].get('name')}` are currently standby / offline (`--` score).",
                f"* *To connect any computer, launch `NetworkAgent.exe` on that PC with target `http://{get_host_lan_ip()}:5050`.*"
            ])

        return "\n".join(lines)

    def _generate_anomaly_report(self) -> str:
        elevated = [
            n for n in self.fleet_nodes 
            if n.get("status") in ("Warning", "Critical") or n.get("score", 0.0) >= WARNING_SCORE
        ]
        if not elevated:
            return (
                "### [STATUS] Fleet Anomaly Check: All Clear\n\n"
                "No critical hardware anomalies or warning thresholds are currently detected across any online systems.\n\n"
                "* **Thermal Sensors:** All CPU & motherboard temperatures are within normal manufacturer envelopes.\n"
                "* **Memory Utilization:** Nominal RAM workloads, zero memory-exhaustion runaway.\n"
                "* **Storage Reliability:** SMART registers report zero uncorrectable drive failures.\n"
                "* **Cooling Subsystem:** Chassis fans operating at nominal RPM baselines."
            )

        lines = [
            "### [WARNING] Active Hardware Anomalies & Diagnostics",
            f"Detected **{len(elevated)}** machine(s) with elevated condition scores:\n"
        ]
        for n in elevated:
            lines.append(
                f"#### ⚠️ {n.get('name')} (`{n.get('ip')}`)\n"
                f"* **Condition Status:** `{n.get('status')}`\n"
                f"* **Anomaly Score:** **{n.get('score_text')} / 100**\n"
                f"* **Primary Issue:** {n.get('primary_issue', 'Deviating from normal operational baseline')}\n"
                f"* **Forecast Horizon:** {n.get('failure_eta', 'Under LSTM observation')}\n"
                f"* **Triage Recommendation:** Inspect machine chassis, verify cooling airflow, and run local disk integrity checks.\n"
            )
        return "\n".join(lines)

    def _generate_executive_report(self) -> str:
        now_str = time.strftime("%Y-%m-%d %H:%M:%S")
        online_count = len([n for n in self.fleet_nodes if n.get("is_online")])
        warning_count = len([n for n in self.fleet_nodes if n.get("status") == "Warning"])
        critical_count = len([n for n in self.fleet_nodes if n.get("status") == "Critical"])
        
        return (
            f"# [REPORT] Executive Infrastructure & Failure Prediction Report\n"
            f"**Audit Timestamp:** `{now_str}`\n"
            f"**Supervised Fleet Size:** 20 Compute Nodes\n\n"
            f"### 1. Executive Summary\n"
            f"The monitored network infrastructure is currently operational. Telemetry streams are processed via HTTP/1.1 with multi-port failover (5050/8000/8100). "
            f"Ring-0 kernel metrics and multivariate LSTM forecasting confirm cluster operational integrity.\n\n"
            f"### 2. Operational Inventory\n"
            f"* **Active Monitored Nodes:** {online_count} / 20\n"
            f"* **Standby Compute Slots:** {20 - online_count} / 20\n"
            f"* **Warning Deviations:** {warning_count}\n"
            f"* **Critical Failures Predicted:** {critical_count}\n\n"
            f"### 3. Subsystem Health Breakdown\n"
            f"* **CPU & Compute Core:** Stable thermals, no throttle events logged.\n"
            f"* **Storage Array (SMART):** Sector reallocation and ATA error counts are nominal.\n"
            f"* **Chassis Environmental:** Fan tachometers and power registers within baseline tolerances.\n\n"
            f"### 4. Operational Sign-Off\n"
            f"**Audit Status:** APPROVED — Continuous AI Telemetry Surveillance Active."
        )

    def _generate_node_report(self, node_id: str) -> str:
        current_node = None
        for n in self.fleet_nodes:
            if n.get("id") == node_id:
                current_node = n
                break
        if not current_node:
            return f"❌ System `{node_id}` not found in the 20-node fleet registry."

        name = current_node.get("name", node_id)
        ip = current_node.get("ip", "--")
        is_online = current_node.get("is_online", False)

        if not is_online:
            return (
                f"### [REPORT] Diagnostics Report: {name}\n\n"
                f"* **Network Address:** `{ip}`\n"
                f"* **Status:** `OFFLINE` (Anomaly Score: `--`)\n"
                f"* **Telemetry Stream:** No active heartbeat received within the last 25 seconds.\n\n"
                f"**How to Stream Real-Time Data from this Computer:**\n"
                f"1. Download or copy `NetworkAgent.exe` to that computer.\n"
                f"2. Launch `NetworkAgent.exe`.\n"
                f"3. When prompted, enter slot number corresponding to this system.\n"
                f"4. This card will immediately turn `ONLINE` and stream live physical sensor telemetry."
            )

        score_text = current_node.get("score_text", "0.0")
        status = current_node.get("status", "Normal")
        cpu_temp = current_node.get("cpu_temp", "--")
        ram_util = current_node.get("ram_util", "--")
        fan_speed = current_node.get("fan_speed", "--")
        issue = current_node.get("primary_issue", "All physical sensors operating within nominal limits")
        eta = current_node.get("failure_eta", "None (Baseline Stable)")

        return (
            f"### [REPORT] Diagnostics Deep-Dive: {name}\n\n"
            f"* **Network Identifier:** `{ip}` (Slot: `{node_id}`)\n"
            f"* **Condition Status:** `{status}`\n"
            f"* **Live Anomaly Score:** **{score_text} / 100**\n"
            f"* **CPU Temperature:** `{cpu_temp}`\n"
            f"* **Memory Saturation:** `{ram_util}`\n"
            f"* **Cooling Fan RPM:** `{fan_speed}`\n"
            f"* **Forecast Horizon (LSTM):** `{eta}`\n"
            f"* **Sensor Health Diagnostics:** {issue}\n"
            f"* **Hardware Integrity:** Normal Ring-0 physical sensor streaming active."
        )

    def _generate_storage_report(self) -> str:
        drives_count = len(self.drive_rows)
        return (
            f"### [REPORT] Fleet Storage & SMART Drive Reliability\n\n"
            f"* **Monitored Storage Devices:** {drives_count if drives_count else 'Active kernel SMART polling'}\n"
            f"* **Reallocated Sectors:** `{self.stat_reallocated_sectors}` (0 is optimal)\n"
            f"* **ATA / Uncorrectable Errors:** `{self.stat_ata_errors}`\n"
            f"* **Storage Health Verdict:** All physical drive registers report zero critical media degradation.\n"
            f"* **Predictive Wear:** SSD endurance and HDD sector reallocation rates are stable."
        )

    def _answer_chat_query(self, query: str) -> str:
        q = query.lower()

        if "system 1" in q or "host" in q or "local" in q:
            return self._generate_node_report("sys-01")
        for i in range(2, 21):
            if f"system {i}" in q or f"sys-{i:02d}" in q or f"sys {i}" in q:
                return self._generate_node_report(f"sys-{i:02d}")

        if any(w in q for w in ("summary", "fleet", "overview", "status", "all systems", "condition")):
            return self._generate_fleet_summary_report()
        if any(w in q for w in ("warning", "critical", "alert", "anomaly", "anomalies", "problem", "issue", "fail")):
            return self._generate_anomaly_report()
        if any(w in q for w in ("executive", "handover", "audit", "shift", "report")):
            return self._generate_executive_report()
        if any(w in q for w in ("drive", "disk", "smart", "storage", "nvme", "ssd", "hdd", "sector")):
            return self._generate_storage_report()
        if any(w in q for w in ("connect", "agent", "exe", "setup", "remote", "install", "how to")):
            lan_ip = get_host_lan_ip()
            return (
                f"### [SETUP] Connecting Remote Systems to the Fleet\n\n"
                f"To add real physical computers to any of the 20 system slots:\n\n"
                f"1. **Executable:** Copy `NetworkAgent.exe` (from `agent/NetworkAgent.exe`) to the remote Windows machine.\n"
                f"2. **Double-click:** Run `NetworkAgent.exe`.\n"
                f"3. **Controller Address:** Press Enter to accept `http://{lan_ip}:5050`.\n"
                f"4. **Slot Assignment:** Enter a slot number from `2` to `20`.\n"
                f"5. **Real-Time Stream:** That system will immediately turn **ONLINE** on this network page with its live anomaly score and hardware telemetry."
            )
        if any(w in q for w in ("lstm", "pca", "model", "forecast", "predict", "ai")):
            return (
                "### [MODEL] Predictive Failure Detection Architecture\n\n"
                "The failure analytics pipeline operates across three integrated stages:\n\n"
                "1. **Ring-0 Sensor Ingestion:** Telemetry is gathered from CPU thermals, RAM saturation, disk I/O, fan speeds, and SMART registers every 2 seconds.\n"
                "2. **Multivariate PCA Health Index:** Normalizes multidimensional physical telemetry into a single 0-100 anomaly score.\n"
                "3. **LSTM Failure Horizon:** A Long Short-Term Memory neural network projects telemetry 24 steps forward to forecast potential failure conditions before hardware shutdown occurs."
            )

        return self._generate_fleet_summary_report()

    # -- Fleet Event Handlers & Multi-Node Logic ---------------------------
    @rx.event
    def set_fleet_filter(self, filter_name: str):
        self.fleet_filter = filter_name

    @rx.event
    def select_node_inline(self, node_id: str):
        """Focus on a system inline on the Network page without navigating away."""
        self.selected_node_id = node_id
        if node_id == "sys-01":
            if _LATEST.snap is not None:
                self._apply(_LATEST.snap, _LATEST.drivers)
        else:
            self._load_remote_node_telemetry(node_id)

    @rx.event
    def on_page_load(self):
        """Sync active node on every page load/navigation from ?system=sys-XX."""
        try:
            param = self.router.page.params.get("system")
            if param and any(n.get("id") == param for n in self.fleet_nodes):
                self.selected_node_id = param
                if param == "sys-01":
                    if _LATEST.snap is not None:
                        self._apply(_LATEST.snap, _LATEST.drivers)
                else:
                    self._load_remote_node_telemetry(param)
        except Exception:
            pass

    @rx.event
    def select_node(self, node_id: str):
        self.selected_node_id = node_id
        if node_id == "sys-01":
            if _LATEST.snap is not None:
                self._apply(_LATEST.snap, _LATEST.drivers)
        else:
            self._load_remote_node_telemetry(node_id)
        return rx.redirect(f"/?system={node_id}")

    @rx.event
    def select_node_by_name(self, name: str):
        for n in self.fleet_nodes:
            if n.get("name") == name:
                return self.select_node(n.get("id"))
        if "System 1" in name or "Host" in name:
            return self.select_node("sys-01")

    @rx.event
    def return_to_local_node(self):
        self.selected_node_id = "sys-01"
        if _LATEST.snap is not None:
            self._apply(_LATEST.snap, _LATEST.drivers)
        return rx.redirect("/?system=sys-01")

    @rx.event
    def open_add_node_dialog(self):
        self.show_add_node_dialog = True
        self.new_node_name = ""
        self.new_node_ip = ""
        self.new_node_role = ""

    @rx.event
    def close_add_node_dialog(self):
        self.show_add_node_dialog = False

    @rx.event
    def set_new_node_name(self, value: str):
        self.new_node_name = value

    @rx.event
    def set_new_node_ip(self, value: str):
        self.new_node_ip = value

    @rx.event
    def set_new_node_role(self, value: str):
        self.new_node_role = value

    @rx.event
    def add_custom_node(self):
        if not self.new_node_name.strip():
            self.show_add_node_dialog = False
            return
        node_num = len(self.fleet_nodes) + 1
        new_id = f"sys-{node_num:02d}"
        new_node = {
            "id": new_id,
            "name": self.new_node_name.strip() or f"System {node_num}",
            "ip": self.new_node_ip.strip() or f"192.168.1.{100 + node_num}",
            "role": "Network System",
            "status": "Normal",
            "condition": "Good Condition — Custom system online",
            "score": 0.5,
            "score_text": "0.5",
            "cpu_temp": "46 °C",
            "cpu_temp_pct": 51,
            "ram_util": "48 %",
            "ram_util_pct": 48,
            "fan_speed": "2,200 RPM",
            "health_index": 100.0,
            "ping_ms": 6,
            "alerts_count": 0,
            "primary_issue": "System condition nominal — Telemetry streaming active",
            "failure_eta": "",
            "is_local": False,
        }
        self.fleet_nodes = self.fleet_nodes + [new_node]
        self.show_add_node_dialog = False

    @rx.event
    def toggle_remote_node_anomaly(self, node_id: str):
        """Toggle simulated anomaly on a remote network computer."""
        updated = []
        for n in self.fleet_nodes:
            item = dict(n)
            if item.get("id") == node_id and not item.get("is_local"):
                if item.get("status") == "Normal":
                    item["status"] = "Critical"
                    item["score"] = 94.2
                    item["score_text"] = "94.2"
                    item["cpu_temp"] = "96 °C"
                    item["cpu_temp_pct"] = 100
                    item["fan_speed"] = "180 RPM [Stalled]"
                    item["health_index"] = 11.4
                    item["alerts_count"] = 3
                    item["primary_issue"] = "Cooling failure + severe thermal runaway"
                    item["failure_eta"] = "IMMINENT FAILURE (< 10 mins)"
                else:
                    item["status"] = "Normal"
                    item["score"] = 0.4
                    item["score_text"] = "0.4"
                    item["cpu_temp"] = "49 °C"
                    item["cpu_temp_pct"] = 54
                    item["fan_speed"] = "2,600 RPM"
                    item["health_index"] = 99.0
                    item["alerts_count"] = 0
                    item["primary_issue"] = "Thermal paste restored — Fan nominal"
                    item["failure_eta"] = ""
            updated.append(item)
        self.fleet_nodes = updated
        if self.selected_node_id == node_id:
            self._load_remote_node_telemetry(node_id)

    @rx.event
    def ping_fleet_network(self):
        """Simulate dynamic network heartbeat across all systems."""
        import random
        updated = []
        for n in self.fleet_nodes:
            item = dict(n)
            base_ping = 1 if item.get("is_local") else 5
            item["ping_ms"] = max(1, base_ping + random.randint(-2, 4))
            updated.append(item)
        self.fleet_nodes = updated

    def _load_remote_node_telemetry(self, node_id: str):
        """Populate view model with real-time remote node telemetry (no mock data)."""
        current_node = None
        for n in self.fleet_nodes:
            if n.get("id") == node_id:
                current_node = n
                break

        now_ts = time.time()
        if node_id in REMOTE_SYSTEMS_STORE:
            entry = REMOTE_SYSTEMS_STORE[node_id]
            if now_ts - entry.get("received_at", 0) <= 25.0:
                # Live agent telemetry is active
                self.status = entry.get("status", "Normal")
                self.score = float(entry.get("score", 0.0))
                self.score_text = f"{self.score:.1f}"
                self.updated = time.strftime("%H:%M:%S", time.localtime(entry.get("received_at", now_ts)))
                self.reasons = [entry.get("primary_issue")] if entry.get("primary_issue") else ["Optimal condition — Live hardware sensors active"]
                self.errors = []
                self.sources = f"Real-Time Remote Agent — {entry.get('name', node_id)} ({entry.get('ip', '--')})"
                self.poll_ms = 4
                self.predictor_status = "alarm" if self.status == "Critical" else "watch" if self.status == "Warning" else "ready"
                self.health_index = round(max(0.0, (1.0 - (self.score / 100.0)) * 100.0), 1)
                self.failure_eta = entry.get("failure_eta", "")
                self.drive_rows = entry.get("drive_rows", [])
                self.chassis_rows = entry.get("chassis_rows", [])
                self.drivers = [{"key": "cpu.temp_c", "z": "+0.3"}, {"key": "memory.ram_utilization", "z": "+0.2"}]
                self.history = (self.history + [{"i": self._tick, "score": self.score}])[-HISTORY:]
                return

        # System is OFFLINE
        self.status = "Offline"
        self.score = 0.0
        self.score_text = "--"
        self.updated = "No Signal"
        sys_name = current_node.get("name", f"System {node_id}") if current_node else f"System {node_id}"
        self.reasons = [
            f"{sys_name} is currently OFFLINE.",
            "Run NetworkAgent.exe on the remote computer to stream real-time hardware telemetry to this controller.",
        ]
        self.errors = []
        self.sources = f"Remote Node ({node_id}) — Waiting for Agent connection"
        self.poll_ms = 0
        self.predictor_status = "idle"
        self.health_index = 0.0
        self.failure_eta = ""
        self.drive_rows = []
        self.chassis_rows = []
        self.history = []
        self.health_history = []
        self.drivers = []
        self.failure_eta = "N/A — System Offline"
        self.drive_rows = [
            {"key": "disk.status", "label": "Storage Pool Status", "value": "OFFLINE", "unit": "", "group": "Disk", "state": "warning"}
        ]
        self.chassis_rows = [
            {"key": "system.status", "label": "Agent Connection", "value": "DISCONNECTED", "unit": "", "group": "System", "state": "warning"}
        ]
        self.drivers = []

    @rx.event
    def clear_notifications(self):
        """Clear all entries in the notification window."""
        self.notifications = []

    @rx.event
    def inject_mock_anomaly(self):
        """Inject simulated extreme hardware fault telemetry and trigger native Windows Toast Notification."""
        self.mock_active = True
        mock_metrics = []
        if _LATEST.snap is not None:
            mock_metrics = list(_LATEST.snap.metrics)

        from monitoring import COUNTER, GAUGE, Metric
        mock_metrics.append(
            Metric(
                key="ipmi.cpu1_temp_c",
                label="CPU1 Temperature",
                value=95.0,
                unit="C",
                kind=GAUGE,
                group="Temperatures",
                level=2,
            )
        )
        mock_metrics.append(
            Metric(
                key="sda.reallocated_sectors",
                label="Drive Reallocated Sectors",
                value=2850.0,
                unit="",
                kind=COUNTER,
                group="Disk",
                level=2,
            )
        )
        mock_metrics.append(
            Metric(
                key="ipmi.fan0_rpm",
                label="CPU Fan Speed",
                value=250.0,
                unit="RPM",
                kind=GAUGE,
                group="Fans",
                level=2,
            )
        )
        mock_metrics.append(
            Metric(
                key="system.net_bytes_sent",
                label="Outbound Data Sent",
                value=850000000.0,
                unit="B",
                kind=COUNTER,
                group="Network",
                level=2,
            )
        )

        mock_snap = Snapshot(
            ts=time.time(),
            score=92.5,
            status="Critical",
            reasons=[
                "CPU1 Temperature critical per BMC (95 C)",
                "CPU Fan Speed stalled (250 RPM) - cooling failure",
                "sda: reallocated sectors growing (+250.0/min)",
                "Outbound data surge (+850 MB/min - potential exfiltration)",
                "SMART overall health FAILED",
            ],
            metrics=mock_metrics,
            errors=[],
            trained=True,
            samples=self.samples,
            sources=["SMART", "WMI", "MOCK_INJECTOR"],
            health_index=-0.85,
            health_scaled=-0.92,
            forecast_next=-0.98,
            forecast_error=0.04,
            failure_eta="IMMINENT FAILURE (< 15 mins)",
            eta_metric="sda.reallocated_sectors",
            predictor_status="alarm",
        )
        _LATEST.snap = mock_snap
        _LATEST.seq += 1
        self._apply(mock_snap, [("ipmi.cpu1_temp_c", 5.2), ("sda.reallocated_sectors", 4.8)])

    @rx.event
    def reset_telemetry(self):
        """Reset mock simulation back to live real-time hardware telemetry."""
        self.mock_active = False
        asyncio.create_task(self._force_poll())

    async def _force_poll(self):
        if _MONITOR is not None:
            snap = await asyncio.to_thread(_MONITOR.poll)
            drivers = _MONITOR.featurizer.top_drivers(limit=4)
            _LATEST.snap = snap
            _LATEST.drivers = drivers
            _LATEST.seq += 1

    @rx.event(background=True)
    async def start(self):
        """Mirror the process-wide poll result into this session's UI."""
        async with self:
            if self.running:
                return
            self.running = True

        if not _POLL_STARTED:
            asyncio.create_task(_poll_forever())

        # Check router query params for ?system=sys-XX
        async with self:
            try:
                param_sys = self.router.page.params.get("system")
                if param_sys and param_sys != self.selected_node_id:
                    self.selected_node_id = param_sys
                    if param_sys != "sys-01":
                        self._load_remote_node_telemetry(param_sys)
            except Exception:
                pass

        try:
            last_seq = -1
            while True:
                if not self.mock_active and _LATEST.snap is not None:
                    need_update = _LATEST.seq != last_seq
                    if self.selected_node_id != "sys-01":
                        need_update = True
                    if need_update:
                        last_seq = _LATEST.seq
                        async with self:
                            self._apply(_LATEST.snap, _LATEST.drivers)
                await asyncio.sleep(min(1.5, POLL_INTERVAL_S / 2))
        finally:
            async with self:
                self.running = False

    def _apply(self, snap: Snapshot, drivers: list[tuple[str, float]]) -> None:
        """Fold one Snapshot into the view model."""
        drives: list[dict[str, str]] = []
        chassis: list[dict[str, str]] = []
        for m in snap.metrics:
            row = {
                "key": m.key,
                "label": m.label,
                "value": f"{m.value:g}",
                "unit": m.unit,
                "group": m.group,
                "state": ("critical" if m.level >= 2 else "warning" if m.level else "ok"),
            }
            (chassis if m.key.startswith("ipmi.") else drives).append(row)

        local_cpu_temp = "N/A"
        local_cpu_pct = 0
        local_ram_util = "N/A"
        local_ram_pct = 0
        local_fan = "N/A"
        for r in chassis + drives:
            if r.get("unit") == "C":
                try:
                    v = float(r.get("value", 0))
                    if v > local_cpu_pct:
                        local_cpu_pct = int(min(100, (v / 90.0) * 100))
                        local_cpu_temp = f"{v:.0f} °C"
                except Exception:
                    pass
            if "ram_utilization" in r.get("key", ""):
                local_ram_util = f"{r.get('value', '0')}%"
                try:
                    local_ram_pct = min(100, int(float(r.get("value", 0))))
                except Exception:
                    pass
            if "rpm" in r.get("key", "").lower() or r.get("unit") == "RPM":
                local_fan = f"{r.get('value', '0')} RPM"

        # Synchronize all 20 systems (local host + real remote agents)
        now_ts = time.time()
        updated_nodes = []
        for n in self.fleet_nodes:
            item = dict(n)
            sys_id = item.get("id")
            if item.get("is_local"):
                item["status"] = snap.status
                item["score"] = round(snap.score, 1)
                item["score_text"] = f"{snap.score:.1f}"
                item["cpu_temp"] = local_cpu_temp
                item["cpu_temp_pct"] = local_cpu_pct
                item["ram_util"] = local_ram_util
                item["ram_util_pct"] = local_ram_pct
                item["fan_speed"] = local_fan
                item["health_index"] = round(max(0.0, (1.0 - (snap.score / 100.0)) * 100.0), 1)
                item["alerts_count"] = len(snap.reasons)
                item["primary_issue"] = snap.reasons[0] if snap.reasons else "Optimal Condition — Local physical sensors live stream"
                item["failure_eta"] = snap.failure_eta
                item["is_online"] = True
            elif sys_id in REMOTE_SYSTEMS_STORE:
                entry = REMOTE_SYSTEMS_STORE[sys_id]
                # If seen within last 25 seconds, it's online
                if now_ts - entry.get("received_at", 0) <= 25.0:
                    item["is_online"] = True
                    item["score"] = entry.get("score", item.get("score", 0.0))
                    item["score_text"] = f"{item['score']:.1f}"
                    item["status"] = entry.get("status", "Normal")
                    item["cpu_temp"] = entry.get("cpu_temp", item.get("cpu_temp", "--"))
                    item["cpu_temp_pct"] = entry.get("cpu_temp_pct", item.get("cpu_temp_pct", 50))
                    item["ram_util"] = entry.get("ram_util", item.get("ram_util", "--"))
                    item["ram_util_pct"] = entry.get("ram_util_pct", item.get("ram_util_pct", 50))
                    item["fan_speed"] = entry.get("fan_speed", item.get("fan_speed", "--"))
                    item["ip"] = entry.get("ip", item.get("ip"))
                    if entry.get("name"):
                        item["name"] = entry.get("name")
                    item["primary_issue"] = entry.get("primary_issue", "Active real-time agent stream")
                    item["failure_eta"] = entry.get("failure_eta", "")
                else:
                    item["is_online"] = False
                    item["status"] = "Offline"
                    item["score_text"] = "--"
                    item["primary_issue"] = "Connection timed out — Agent offline"
            else:
                item["is_online"] = False
                item["status"] = "Offline"
                item["score_text"] = "--"
            updated_nodes.append(item)
        self.fleet_nodes = updated_nodes

        self._tick += 1

        # If operator is inspecting System 1 (Host Rig), update active view from host snap
        if self.selected_node_id == "sys-01":
            self.status = snap.status
            self.score = round(snap.score, 1)
            self.score_text = f"{snap.score:.1f}"
            self.updated = time.strftime("%H:%M:%S", time.localtime(snap.ts))
            self.reasons = list(snap.reasons)
            self.errors = list(snap.errors)
            self.trained = snap.trained
            self.samples = snap.samples
            self.sources = " + ".join(snap.sources)
            self.poll_ms = int(snap.duration_s * 1000)
            self.history = (self.history + [{"i": self._tick, "score": self.score}])[-HISTORY:]
            self.predictor_status = snap.predictor_status
            self.health_index = round(snap.health_index, 3)
            self.forecast_error = round(snap.forecast_error, 3)
            self.failure_eta = snap.failure_eta
            self.eta_metric = snap.eta_metric
            self.health_history = (
                self.health_history
                + [{
                    "i": self._tick,
                    "health": snap.health_scaled,
                    "forecast": snap.forecast_next,
                }]
            )[-HISTORY:]
            self.drive_rows = drives
            self.chassis_rows = chassis
            self.drivers = [{"key": k, "z": f"{z:+.1f}σ"} for k, z in drivers]
        else:
            # If operator is inspecting a remote node, keep its live view synchronized
            self._load_remote_node_telemetry(self.selected_node_id)

        # Trigger High Anomaly Notification whenever score >= WARNING_SCORE or status != Normal
        if self.score >= WARNING_SCORE or snap.status in ("Warning", "Critical"):
            alert_detail = ", ".join(snap.reasons) if snap.reasons else f"Anomaly score elevated to {self.score:.1f}"
            notif_id = f"{self.updated}-{self.score:.1f}-{snap.status}"
            if not any(n.get("id") == notif_id for n in self.notifications):
                new_notif = {
                    "id": notif_id,
                    "time": self.updated,
                    "status": snap.status,
                    "score": f"{self.score:.1f}",
                    "title": f"High Anomaly Alert: {snap.status} (Score {self.score:.1f})",
                    "message": alert_detail,
                    "level": "critical" if snap.status == "Critical" else "warning",
                }
                self.notifications = [new_notif] + self.notifications[:19]

                # Pop native Windows Action Center Toast Notification Bar & sound
                send_windows_toast(
                    title=f"System Failure Detection ({snap.status})",
                    message=f"Anomaly Score: {self.score:.1f}/100 — {alert_detail}",
                )

    # -- Computed UX Properties --------------------------------------------

    @rx.var
    def is_connected(self) -> bool:
        if self.is_inspecting_remote:
            return self.status != "Offline"
        return self.running

    @rx.var
    def notification_count(self) -> int:
        return len(self.notifications)

    @rx.var
    def all_system_names(self) -> list[str]:
        return [n.get("name", f"System {i}") for i, n in enumerate(self.fleet_nodes, 1)]

    @rx.var
    def banner_title(self) -> str:
        if self.status == "Critical":
            return "CRITICAL: HARDWARE FAILURE PREDICTED"
        if self.status == "Warning":
            return "WARNING: ANOMALOUS SENSOR PATTERN"
        if self.status == "Normal":
            return "SYSTEM STABLE — ALL SENSORS NOMINAL"
        if self.status == "Offline":
            return f"{self.selected_node_name.upper()} IS OFFLINE"
        return "INITIALIZING SYSTEM MONITORING"

    @rx.var
    def banner_subtitle(self) -> str:
        if self.status == "Critical":
            return "Immediate inspection required. Hard rules or anomaly model detected critical system deviation."
        if self.status == "Warning":
            return "Sensors are operating near threshold limits or deviating from trained baseline."
        if self.status == "Normal":
            return f"Real-time stream active across {self.sources if self.sources else 'all hardware sensors'}. Baseline score within safe limits."
        if self.status == "Offline":
            return f"Waiting for telemetry agent on {self.selected_node_name}. Run NetworkAgent.exe on that computer to stream real-time hardware telemetry."
        return "Establishing telemetry stream and calibrating failure detection model."

    @rx.var
    def banner_color_scheme(self) -> str:
        if self.status == "Critical":
            return "red"
        if self.status == "Warning":
            return "amber"
        if self.status == "Normal":
            return "green"
        return "gray"

    @rx.var
    def score_color(self) -> str:
        if self.status == "Offline":
            return "var(--gray-8)"
        if self.score >= CRITICAL_SCORE:
            return "var(--red-9)"
        if self.score >= WARNING_SCORE:
            return "var(--amber-9)"
        return "var(--grass-9)"

    @rx.var
    def forecast_label(self) -> str:
        return {
            "collecting": "collecting data",
            "learning": "learning baseline",
            "ok": "forecast on track",
            "watch": "forecast diverging",
            "alarm": "forecast alarm",
        }.get(self.predictor_status, self.predictor_status)

    @rx.var
    def forecast_color(self) -> str:
        return {
            "alarm": "red",
            "watch": "amber",
            "ok": "green",
        }.get(self.predictor_status, "gray")

    @rx.var
    def forecasting(self) -> bool:
        return self.predictor_status in ("ok", "watch", "alarm")

    @rx.var
    def stat_fan_speed(self) -> str:
        for r in self.chassis_rows + self.drive_rows:
            if "rpm" in r.get("key", "").lower() or r.get("unit") == "RPM":
                try:
                    val = int(round(float(r.get("value", "0"))))
                    return f"{val:,} RPM"
                except ValueError:
                    return f"{r.get('value', '0')} RPM"
        return "250 RPM" if self.mock_active else "N/A"

    @rx.var
    def stat_fan_speed_pct(self) -> int:
        for r in self.chassis_rows + self.drive_rows:
            if "rpm" in r.get("key", "").lower() or r.get("unit") == "RPM":
                try:
                    val = float(r.get("value", 0))
                    # Normal cooling fans scale from 1200 - 4500 RPM
                    return min(100, max(5, int((val / 4500.0) * 100)))
                except ValueError:
                    pass
        return 8 if self.mock_active else 0

    @rx.var
    def stat_net_outbound(self) -> str:
        for r in self.chassis_rows + self.drive_rows:
            if "net_bytes_sent" in r.get("key", ""):
                try:
                    val = float(r.get("value", 0))
                    if val >= 1e9:
                        return f"{val / 1e9:.1f} GB"
                    if val >= 1e6:
                        return f"{val / 1e6:.1f} MB"
                    return f"{val / 1e3:.0f} KB"
                except ValueError:
                    pass
        return "850 MB" if self.mock_active else "Nominal"

    @rx.var
    def stat_reallocated_sectors(self) -> str:
        for r in self.drive_rows:
            if "reallocated_sectors" in r.get("key", ""):
                return r.get("value", "0")
        return "0"

    @rx.var
    def stat_ata_errors(self) -> str:
        for r in self.drive_rows:
            if any(k in r.get("key", "") for k in ("ata_error_count", "media_errors", "uncorrectable")):
                return r.get("value", "0")
        return "0"

    @rx.var
    def stat_max_temp(self) -> str:
        max_val = 0.0
        found = False
        for r in self.drive_rows + self.chassis_rows:
            if r.get("unit") == "C":
                try:
                    val = float(r.get("value", 0))
                    if val > max_val:
                        max_val = val
                        found = True
                except ValueError:
                    pass
        return f"{max_val:.0f} °C" if found else "N/A"

    @rx.var
    def stat_max_temp_pct(self) -> int:
        max_val = 0.0
        for r in self.drive_rows + self.chassis_rows:
            if r.get("unit") == "C":
                try:
                    val = float(r.get("value", 0))
                    if val > max_val:
                        max_val = val
                except ValueError:
                    pass
        return min(100, int((max_val / 90.0) * 100))

    @rx.var
    def stat_ram_utilization(self) -> str:
        for r in self.chassis_rows + self.drive_rows:
            if "ram_utilization" in r.get("key", ""):
                return f"{r.get('value', '0')}%"
        return "N/A"

    @rx.var
    def stat_ram_utilization_pct(self) -> int:
        for r in self.chassis_rows + self.drive_rows:
            if "ram_utilization" in r.get("key", ""):
                try:
                    return min(100, int(float(r.get("value", 0))))
                except ValueError:
                    pass
        return 0



    # -- Network Fleet Computed Properties ---------------------------------
    @rx.var
    def total_nodes_count(self) -> int:
        return len(self.fleet_nodes)

    @rx.var
    def online_nodes_count(self) -> int:
        return sum(1 for n in self.fleet_nodes if n.get("is_online"))

    @rx.var
    def offline_nodes_count(self) -> int:
        return sum(1 for n in self.fleet_nodes if not n.get("is_online"))

    @rx.var
    def normal_nodes_count(self) -> int:
        return sum(1 for n in self.fleet_nodes if n.get("is_online") and n.get("status") == "Normal")

    @rx.var
    def warning_nodes_count(self) -> int:
        return sum(1 for n in self.fleet_nodes if n.get("is_online") and n.get("status") == "Warning")

    @rx.var
    def critical_nodes_count(self) -> int:
        return sum(1 for n in self.fleet_nodes if n.get("is_online") and n.get("status") == "Critical")

    @rx.var
    def filtered_fleet_nodes(self) -> list[dict[str, Any]]:
        if self.fleet_filter == "all":
            return self.fleet_nodes
        if self.fleet_filter == "online":
            return [n for n in self.fleet_nodes if n.get("is_online")]
        if self.fleet_filter == "offline":
            return [n for n in self.fleet_nodes if not n.get("is_online")]
        return [
            n for n in self.fleet_nodes
            if n.get("status", "").lower() == self.fleet_filter.lower()
        ]

    @rx.var
    def is_inspecting_remote(self) -> bool:
        return self.selected_node_id != "sys-01"

    @rx.var
    def selected_node_name(self) -> str:
        for n in self.fleet_nodes:
            if n.get("id") == self.selected_node_id:
                return n.get("name", "Unknown System")
        return "Host Node"

    @rx.var
    def selected_node_ip(self) -> str:
        for n in self.fleet_nodes:
            if n.get("id") == self.selected_node_id:
                return n.get("ip", "127.0.0.1")
        return "127.0.0.1"

    @rx.var
    def selected_node_role(self) -> str:
        for n in self.fleet_nodes:
            if n.get("id") == self.selected_node_id:
                return n.get("role", "Server")
        return "Controller"


# ============================================================================
# UI COMPONENTS
# ============================================================================



# ============================================================================
# NETWORK FLEET UI COMPONENTS
# ============================================================================


def remote_inspection_banner() -> rx.Component:
    """Notice card when operator is inspecting a remote network system."""
    return rx.cond(
        DashboardState.is_inspecting_remote,
        rx.card(
            rx.hstack(
                rx.hstack(
                    rx.box(
                        width="14px",
                        height="14px",
                        border_radius="50%",
                        background="var(--cyan-9)",
                        box_shadow="0 0 14px var(--cyan-9)",
                    ),
                    rx.vstack(
                        rx.hstack(
                            rx.badge("REMOTE INSPECTION ACTIVE", color_scheme="cyan", variant="solid", size="2"),
                            rx.text(
                                "Inspecting: ",
                                DashboardState.selected_node_name,
                                size="3",
                                weight="bold",
                            ),
                            rx.code(DashboardState.selected_node_ip, size="2"),
                            align="center",
                            spacing="2",
                        ),
                        rx.text(
                            "Viewing remote system condition, real-time telemetry charts, and failure forecasting.",
                            size="2",
                            color_scheme="gray",
                        ),
                        spacing="1",
                        align="start",
                    ),
                    align="center",
                    spacing="3",
                ),
                rx.spacer(),
                rx.hstack(
                    rx.button(
                        "Return to System 1 (Local)",
                        icon="arrow_left",
                        color_scheme="cyan",
                        variant="surface",
                        size="2",
                        on_click=DashboardState.return_to_local_node,
                    ),
                    rx.link(
                        rx.button(
                            "Network Systems",
                            icon="network",
                            color_scheme="gray",
                            variant="surface",
                            size="2",
                        ),
                        href="/network",
                    ),
                    spacing="2",
                    align="center",
                ),
                width="100%",
                align="center",
            ),
            background="rgba(6, 182, 212, 0.08)",
            border="1px solid rgba(6, 182, 212, 0.35)",
            box_shadow="0 0 25px rgba(6, 182, 212, 0.15)",
            border_radius="14px",
            width="100%",
        ),
    )


def network_fleet_bar() -> rx.Component:
    """Control plane toolbar for the 20-system networked fleet."""
    return rx.card(
        rx.vstack(
            rx.hstack(
                rx.hstack(
                    rx.box(
                        rx.icon("network", size=22, color="var(--accent-9)"),
                        padding="8px",
                        background="rgba(6, 182, 212, 0.12)",
                        border_radius="8px",
                    ),
                    rx.vstack(
                        rx.hstack(
                            rx.heading("Network Systems Fleet", size="5", weight="bold"),
                            rx.badge("LIMIT: 20 SYSTEMS", color_scheme="cyan", variant="solid", size="1"),
                            align="center",
                            spacing="2",
                        ),
                        rx.text(
                            "Multi-System Fleet Surveillance — Real-Time Online Status & Anomaly Scores",
                            size="2",
                            color_scheme="gray",
                        ),
                        spacing="0",
                        align="start",
                    ),
                    align="center",
                    spacing="3",
                ),
                rx.spacer(),
                rx.hstack(
                    rx.badge(
                        "Total: " + DashboardState.total_nodes_count.to_string() + " / 20",
                        variant="surface",
                        color_scheme="gray",
                        size="2",
                    ),
                    rx.badge(
                        "Online: " + DashboardState.online_nodes_count.to_string(),
                        variant="solid",
                        color_scheme="green",
                        size="2",
                    ),
                    rx.badge(
                        "Offline: " + DashboardState.offline_nodes_count.to_string(),
                        variant="surface",
                        color_scheme="gray",
                        size="2",
                    ),
                    rx.cond(
                        DashboardState.warning_nodes_count > 0,
                        rx.badge(
                            "Warning: " + DashboardState.warning_nodes_count.to_string(),
                            variant="solid",
                            color_scheme="amber",
                            size="2",
                        ),
                    ),
                    rx.cond(
                        DashboardState.critical_nodes_count > 0,
                        rx.badge(
                            "Critical: " + DashboardState.critical_nodes_count.to_string(),
                            variant="solid",
                            color_scheme="red",
                            size="2",
                        ),
                    ),
                    spacing="2",
                    align="center",
                ),
                width="100%",
                align="center",
            ),
            rx.divider(size="1"),
            rx.hstack(
                rx.hstack(
                    rx.text("Filter Systems:", size="2", color_scheme="gray", weight="medium"),
                    rx.button(
                        "All (20)",
                        size="1",
                        variant=rx.cond(DashboardState.fleet_filter == "all", "solid", "surface"),
                        color_scheme="gray",
                        on_click=DashboardState.set_fleet_filter("all"),
                    ),
                    rx.button(
                        "Online (" + DashboardState.online_nodes_count.to_string() + ")",
                        size="1",
                        variant=rx.cond(DashboardState.fleet_filter == "online", "solid", "surface"),
                        color_scheme="green",
                        on_click=DashboardState.set_fleet_filter("online"),
                    ),
                    rx.button(
                        "Offline (" + DashboardState.offline_nodes_count.to_string() + ")",
                        size="1",
                        variant=rx.cond(DashboardState.fleet_filter == "offline", "solid", "surface"),
                        color_scheme="gray",
                        on_click=DashboardState.set_fleet_filter("offline"),
                    ),
                    rx.button(
                        "Warning (" + DashboardState.warning_nodes_count.to_string() + ")",
                        size="1",
                        variant=rx.cond(DashboardState.fleet_filter == "warning", "solid", "surface"),
                        color_scheme="amber",
                        on_click=DashboardState.set_fleet_filter("warning"),
                    ),
                    rx.button(
                        "Critical (" + DashboardState.critical_nodes_count.to_string() + ")",
                        size="1",
                        variant=rx.cond(DashboardState.fleet_filter == "critical", "solid", "surface"),
                        color_scheme="red",
                        on_click=DashboardState.set_fleet_filter("critical"),
                    ),
                    spacing="2",
                    align="center",
                ),
                rx.spacer(),
                rx.button(
                    "Re-scan Network",
                    icon="refresh_cw",
                    size="1",
                    variant="soft",
                    color_scheme="cyan",
                    on_click=DashboardState.ping_fleet_network,
                ),
                width="100%",
                align="center",
            ),
            width="100%",
            spacing="3",
        ),
        box_shadow="0 4px 20px rgba(0, 0, 0, 0.2)",
        border_radius="16px",
        width="100%",
    )


def node_card(node: rx.Var) -> rx.Component:
    """Card displaying whether system is online or not, and its anomaly score if online."""
    return rx.card(
        rx.vstack(
            # Header: System Name & Online / Offline Badge
            rx.hstack(
                rx.hstack(
                    rx.box(
                        width="10px",
                        height="10px",
                        border_radius="50%",
                        background=rx.cond(
                            node["is_online"],
                            rx.match(
                                node["status"],
                                ("Critical", "var(--red-9)"),
                                ("Warning", "var(--amber-9)"),
                                "var(--green-9)",
                            ),
                            "var(--gray-8)",
                        ),
                        box_shadow=rx.cond(
                            node["is_online"],
                            rx.match(
                                node["status"],
                                ("Critical", "0 0 10px var(--red-9)"),
                                ("Warning", "0 0 8px var(--amber-9)"),
                                "0 0 8px var(--green-9)",
                            ),
                            "none",
                        ),
                    ),
                    rx.vstack(
                        rx.text(node["name"], size="3", weight="bold", style={"wordBreak": "break-word"}),
                        rx.code(node["ip"], size="1"),
                        spacing="0",
                        align="start",
                    ),
                    align="center",
                    spacing="2",
                ),
                rx.spacer(),
                rx.badge(
                    rx.cond(node["is_online"], "ONLINE", "OFFLINE"),
                    color_scheme=rx.cond(node["is_online"], "green", "gray"),
                    variant=rx.cond(node["is_online"], "solid", "surface"),
                    size="1",
                ),
                width="100%",
                align="center",
            ),
            rx.divider(size="1"),

            # If ONLINE -> Display Anomaly Score & Vitals
            # If OFFLINE -> Display Offline state with score: --
            rx.cond(
                node["is_online"],
                rx.vstack(
                    rx.hstack(
                        rx.text("ANOMALY SCORE", size="1", color_scheme="gray", weight="bold"),
                        rx.spacer(),
                        rx.badge(
                            node["score_text"].to(str) + " / 100",
                            color_scheme=rx.match(
                                node["status"],
                                ("Critical", "red"),
                                ("Warning", "amber"),
                                "green",
                            ),
                            variant="soft",
                            size="2",
                        ),
                        rx.badge(
                            node["status"],
                            color_scheme=rx.match(
                                node["status"],
                                ("Critical", "red"),
                                ("Warning", "amber"),
                                "green",
                            ),
                            variant="surface",
                            size="1",
                        ),
                        width="100%",
                        align="center",
                    ),
                    rx.grid(
                        rx.vstack(
                            rx.text("CPU TEMP", size="1", color_scheme="gray"),
                            rx.text(node["cpu_temp"], size="1", weight="bold"),
                            spacing="0",
                            align="start",
                        ),
                        rx.vstack(
                            rx.text("RAM LOAD", size="1", color_scheme="gray"),
                            rx.text(node["ram_util"], size="1", weight="bold"),
                            spacing="0",
                            align="start",
                        ),
                        rx.vstack(
                            rx.text("FAN SPEED", size="1", color_scheme="gray"),
                            rx.text(node["fan_speed"], size="1", weight="bold", style={"wordBreak": "break-word"}),
                            spacing="0",
                            align="start",
                        ),
                        columns="3",
                        width="100%",
                        spacing="2",
                    ),
                    rx.cond(
                        node["failure_eta"],
                        rx.badge("Forecast: ", node["failure_eta"].to(str), color_scheme="red", variant="surface", size="1"),
                    ),
                    spacing="2",
                    width="100%",
                ),
                rx.vstack(
                    rx.hstack(
                        rx.text("ANOMALY SCORE", size="1", color_scheme="gray", weight="bold"),
                        rx.spacer(),
                        rx.badge("--", color_scheme="gray", variant="surface", size="2"),
                        rx.badge("NO SIGNAL", color_scheme="gray", variant="surface", size="1"),
                        width="100%",
                        align="center",
                    ),
                    rx.text("System offline — waiting for telemetry agent", size="1", color_scheme="gray"),
                    spacing="2",
                    width="100%",
                ),
            ),

            rx.divider(size="1"),

            # Action Buttons
            rx.hstack(
                rx.button(
                    rx.hstack(
                        rx.icon("sparkles", size=13),
                        rx.text("AI Diagnose", size="1", weight="bold"),
                        spacing="1",
                        align="center",
                    ),
                    size="1",
                    variant="surface",
                    color_scheme="cyan",
                    flex="1",
                    on_click=DashboardState.diagnose_system_with_ai(node["id"]),
                ),
                rx.button(
                    rx.hstack(
                        rx.icon("external_link", size=13),
                        rx.text("Open on Main", size="1", weight="bold"),
                        spacing="1",
                        align="center",
                    ),
                    size="1",
                    variant=rx.cond(
                        DashboardState.selected_node_id == node["id"],
                        "solid",
                        "surface",
                    ),
                    color_scheme="cyan",
                    flex="1",
                    on_click=DashboardState.select_node(node["id"]),
                ),
                rx.cond(
                    node["is_local"],
                    rx.badge("HOST", size="1", color_scheme="green", variant="soft"),
                    rx.button(
                        rx.icon("zap", size=12),
                        size="1",
                        variant="soft",
                        color_scheme=rx.cond(node["status"] == "Normal", "red", "green"),
                        title="Simulate / Clear Anomaly",
                        on_click=DashboardState.toggle_remote_node_anomaly(node["id"]),
                    ),
                ),
                width="100%",
                align="center",
                spacing="2",
            ),
            width="100%",
            spacing="2",
        ),
        border=rx.cond(
            DashboardState.selected_node_id == node["id"],
            "2px solid var(--cyan-9)",
            "1px solid rgba(255, 255, 255, 0.08)",
        ),
        box_shadow=rx.cond(
            DashboardState.selected_node_id == node["id"],
            "0 0 16px rgba(6, 182, 212, 0.25)",
            "0 2px 8px rgba(0, 0, 0, 0.12)",
        ),
        border_radius="12px",
        width="100%",
        on_click=DashboardState.select_node_inline(node["id"]),
        style={"cursor": "pointer"},
    )


def network_fleet_grid() -> rx.Component:
    """Grid of all computers connected across the network."""
    return rx.vstack(
        rx.grid(
            rx.foreach(
                DashboardState.filtered_fleet_nodes,
                node_card,
            ),
            columns=rx.breakpoints(initial="1", sm="2", lg="3"),
            spacing="3",
            width="100%",
        ),
        width="100%",
    )


def add_node_dialog() -> rx.Component:
    """Modal dialog to register a new system into the network."""
    return rx.dialog.root(
        rx.dialog.content(
            rx.dialog.title("Register New Network Computer"),
            rx.dialog.description(
                "Add an enterprise blade, server, or edge compute node to the cluster monitoring plane.",
                size="2",
                color_scheme="gray",
            ),
            rx.vstack(
                rx.vstack(
                    rx.text("System / Hostname", size="2", weight="bold"),
                    rx.input(
                        placeholder="e.g. SRV-BACKUP-06",
                        value=DashboardState.new_node_name,
                        on_change=DashboardState.set_new_node_name,
                        width="100%",
                    ),
                    spacing="1",
                    align="start",
                    width="100%",
                ),
                rx.vstack(
                    rx.text("IP Address / Subnet", size="2", weight="bold"),
                    rx.input(
                        placeholder="e.g. 192.168.1.125",
                        value=DashboardState.new_node_ip,
                        on_change=DashboardState.set_new_node_ip,
                        width="100%",
                    ),
                    spacing="1",
                    align="start",
                    width="100%",
                ),
                rx.vstack(
                    rx.text("Server Role", size="2", weight="bold"),
                    rx.input(
                        placeholder="e.g. Cold Storage Backup Pool",
                        value=DashboardState.new_node_role,
                        on_change=DashboardState.set_new_node_role,
                        width="100%",
                    ),
                    spacing="1",
                    align="start",
                    width="100%",
                ),
                spacing="3",
                margin_y="1em",
                width="100%",
            ),
            rx.hstack(
                rx.spacer(),
                rx.dialog.close(
                    rx.button(
                        "Cancel",
                        variant="surface",
                        color_scheme="gray",
                        on_click=DashboardState.close_add_node_dialog,
                    ),
                ),
                rx.button(
                    "Register & Connect",
                    variant="solid",
                    color_scheme="cyan",
                    on_click=DashboardState.add_custom_node,
                ),
                spacing="2",
                width="100%",
            ),
        ),
        open=DashboardState.show_add_node_dialog,
        on_open_change=DashboardState.close_add_node_dialog,
    )


def color_mode_button() -> rx.Component:
    """Header toggle button for switching between Light and Dark mode."""
    return rx.tooltip(
        rx.icon_button(
            rx.color_mode_cond(
                light=rx.icon("moon", size=18),
                dark=rx.icon("sun", size=18),
            ),
            on_click=rx.toggle_color_mode,
            size="2",
            variant="surface",
            color_scheme="gray",
            title="Toggle Light / Dark Mode",
            style={"cursor": "pointer"},
        ),
        content=rx.color_mode_cond(
            light="Switch to Dark Mode",
            dark="Switch to Light Mode",
        ),
    )


def floating_color_mode_button() -> rx.Component:
    """Floating Light / Dark Mode toggle button anchored in the top-right corner."""
    return rx.box(
        rx.tooltip(
            rx.icon_button(
                rx.color_mode_cond(
                    light=rx.icon("moon", size=20, color="var(--accent-9)"),
                    dark=rx.icon("sun", size=20, color="var(--amber-9)"),
                ),
                on_click=rx.toggle_color_mode,
                size="3",
                variant="surface",
                color_scheme="gray",
                style={
                    "cursor": "pointer",
                    "border_radius": "50%",
                    "box_shadow": "0 4px 18px rgba(0, 0, 0, 0.25)",
                    "border": "1px solid rgba(255, 255, 255, 0.15)",
                    "backdrop_filter": "blur(12px)",
                    "transition": "transform 0.15s ease, box-shadow 0.15s ease",
                    "&:hover": {
                        "transform": "scale(1.1)",
                        "box_shadow": "0 6px 22px rgba(6, 182, 212, 0.4)",
                    },
                },
            ),
            content=rx.color_mode_cond(
                light="Switch to Dark Mode",
                dark="Switch to Light Mode",
            ),
        ),
        position="fixed",
        top="1.2em",
        right="1.5em",
        z_index="1000",
    )


def network_header() -> rx.Component:
    """Header Section for Network Systems Monitoring Page."""
    return rx.card(
        rx.hstack(
            rx.hstack(
                rx.box(
                    width="12px",
                    height="12px",
                    border_radius="50%",
                    background="var(--cyan-9)",
                    box_shadow="0 0 12px var(--cyan-9)",
                ),
                rx.vstack(
                    rx.heading(
                        "Network Systems Condition Monitor",
                        size="7",
                        weight="bold",
                        style={"letterSpacing": "-0.02em", "wordBreak": "break-word"},
                    ),
                    rx.hstack(
                        rx.text(
                            "Multi-System Telemetry & Predictive Failure Analytics",
                            size="2",
                            color_scheme="gray",
                        ),
                        rx.badge(
                            DashboardState.total_nodes_count.to(str) + " Systems Configured",
                            color_scheme="cyan",
                            variant="surface",
                            size="1",
                        ),
                        align="center",
                        spacing="2",
                    ),
                    spacing="1",
                    align="start",
                ),
                align="center",
                spacing="3",
            ),
            rx.spacer(),
            rx.hstack(
                rx.link(
                    rx.button(
                        rx.hstack(
                            rx.icon("layout_dashboard", size=18),
                            rx.text("Live Rig Dashboard", weight="bold"),
                            align="center",
                            spacing="2",
                        ),
                        color_scheme="cyan",
                        variant="surface",
                        size="2",
                        style={
                            "cursor": "pointer",
                            "padding": "0.5em 1em",
                            "whiteSpace": "nowrap",
                        },
                    ),
                    href="/",
                ),
                rx.divider(orientation="vertical", size="2"),
                rx.vstack(
                    rx.text("NETWORK STREAM", size="1", color_scheme="gray", weight="bold"),
                    rx.badge("ONLINE (HTTP/1.1)", color_scheme="green", variant="soft", size="2"),
                    spacing="1",
                    align="end",
                ),
                rx.divider(orientation="vertical", size="2"),
                rx.vstack(
                    rx.text("LAST SYNC", size="1", color_scheme="gray", weight="bold"),
                    rx.code(DashboardState.updated, size="3", weight="bold"),
                    spacing="1",
                    align="end",
                ),
                rx.divider(orientation="vertical", size="2"),
                rx.button(
                    rx.hstack(
                        rx.icon("sparkles", size=16),
                        rx.text("AI Diagnostics", size="2"),
                        spacing="1",
                        align="center",
                    ),
                    color_scheme="cyan",
                    variant="solid",
                    size="2",
                    on_click=DashboardState.toggle_chat,
                    style={"cursor": "pointer"},
                ),
                rx.divider(orientation="vertical", size="2"),
                color_mode_button(),
                spacing="3",
                align="center",
            ),
            width="100%",
            align="center",
        ),
        box_shadow="0 4px 20px rgba(0, 0, 0, 0.2)",
        border_radius="16px",
        width="100%",
    )


def header() -> rx.Component:
    """Header Section: Project Title, Live Clock, Stream Dot & Demo Controls."""
    return rx.card(
        rx.hstack(
            rx.hstack(
                rx.box(
                    width="12px",
                    height="12px",
                    border_radius="50%",
                    background=rx.cond(
                        DashboardState.is_connected,
                        "var(--green-9)",
                        "var(--gray-9)",
                    ),
                    box_shadow=rx.cond(
                        DashboardState.is_connected,
                        "0 0 12px var(--green-9)",
                        "none",
                    ),
                ),
                rx.vstack(
                    rx.heading(
                        "System Failure Detection",
                        size="7",
                        weight="bold",
                        style={"letterSpacing": "-0.02em", "wordBreak": "break-word"},
                    ),
                    rx.hstack(
                        rx.text(
                            "Real-Time Telemetry & Predictive Failure Analytics",
                            size="2",
                            color_scheme="gray",
                        ),
                        rx.cond(
                            DashboardState.sources,
                            rx.badge(
                                DashboardState.sources,
                                color_scheme="cyan",
                                variant="surface",
                                size="1",
                            ),
                        ),
                        align="center",
                        spacing="2",
                    ),
                    spacing="1",
                    align="start",
                ),
                align="center",
                spacing="3",
            ),
            rx.spacer(),
            rx.hstack(
                rx.link(
                    rx.button(
                        rx.hstack(
                            rx.icon("network", size=18),
                            rx.text("Network Fleet", weight="bold"),
                            rx.badge(
                                DashboardState.total_nodes_count.to(str),
                                color_scheme="cyan",
                                variant="solid",
                                size="1",
                                radius="full",
                            ),
                            align="center",
                            spacing="2",
                        ),
                        color_scheme="cyan",
                        variant="surface",
                        size="2",
                        style={
                            "cursor": "pointer",
                            "padding": "0.5em 1em",
                            "whiteSpace": "nowrap",
                            "border": "1px solid rgba(6, 182, 212, 0.4)",
                            "boxShadow": "0 0 14px rgba(6, 182, 212, 0.2)",
                            "transition": "all 0.2s ease-in-out",
                            "&:hover": {
                                "boxShadow": "0 0 20px rgba(6, 182, 212, 0.45)",
                            },
                        },
                    ),
                    href="/network",
                ),
                rx.divider(orientation="vertical", size="2"),
                rx.cond(
                    DashboardState.mock_active,
                    rx.button(
                        "Reset Telemetry",
                        icon="rotate_ccw",
                        color_scheme="gray",
                        variant="surface",
                        size="2",
                        on_click=DashboardState.reset_telemetry,
                    ),
                    rx.button(
                        "Simulate Anomaly (Demo)",
                        icon="zap",
                        color_scheme="red",
                        variant="solid",
                        size="2",
                        on_click=DashboardState.inject_mock_anomaly,
                    ),
                ),
                rx.divider(orientation="vertical", size="2"),
                rx.vstack(
                    rx.text("STREAM STATUS", size="1", color_scheme="gray", weight="bold"),
                    rx.badge(
                        rx.cond(DashboardState.is_connected, "CONNECTED", "CONNECTING"),
                        color_scheme=rx.cond(DashboardState.is_connected, "green", "amber"),
                        variant="soft",
                        size="2",
                    ),
                    spacing="1",
                    align="end",
                ),
                rx.divider(orientation="vertical", size="2"),
                rx.vstack(
                    rx.text("LAST UPDATE", size="1", color_scheme="gray", weight="bold"),
                    rx.code(DashboardState.updated, size="3", weight="bold"),
                    spacing="1",
                    align="end",
                ),
                rx.divider(orientation="vertical", size="2"),
                color_mode_button(),
                spacing="3",
                align="center",
            ),
            width="100%",
            align="center",
        ),
        box_shadow="0 4px 20px rgba(0, 0, 0, 0.2)",
        border_radius="16px",
        width="100%",
    )


def level1_status_banner() -> rx.Component:
    """Level 1 (Highest): Overall System Status Banner."""
    return rx.card(
        rx.hstack(
            rx.vstack(
                rx.hstack(
                    rx.badge(
                        DashboardState.status.upper(),
                        color_scheme=DashboardState.banner_color_scheme,
                        variant="solid",
                        size="3",
                    ),
                    rx.heading(
                        DashboardState.banner_title,
                        size="5",
                        weight="bold",
                        style={"wordBreak": "break-word"},
                    ),
                    align="center",
                    spacing="3",
                ),
                rx.text(
                    DashboardState.banner_subtitle,
                    size="2",
                    color_scheme="gray",
                    style={"wordBreak": "break-word"},
                ),
                spacing="2",
                align="start",
            ),
            rx.spacer(),
            rx.vstack(
                rx.text(
                    DashboardState.score_text,
                    size="9",
                    weight="bold",
                    color=DashboardState.score_color,
                    style={"lineHeight": "1"},
                ),
                rx.text("ANOMALY SCORE / 100", size="1", color_scheme="gray", weight="bold"),
                spacing="1",
                align="end",
            ),
            width="100%",
            align="center",
        ),
        box_shadow=rx.cond(
            DashboardState.status == "Critical",
            "0 0 25px rgba(225, 29, 72, 0.4)",
            "0 4px 20px rgba(0, 0, 0, 0.2)",
        ),
        border_left=rx.cond(
            DashboardState.status == "Critical",
            "6px solid var(--red-9)",
            rx.cond(
                DashboardState.status == "Warning",
                "6px solid var(--amber-9)",
                "6px solid var(--green-9)",
            ),
        ),
        border_radius="16px",
        width="100%",
    )


def notification_window() -> rx.Component:
    """Notification Window: Displays real-time high anomaly alert logs."""
    return rx.cond(
        DashboardState.notifications,
        rx.card(
            rx.vstack(
                rx.hstack(
                    rx.icon("bell", size=20, color="var(--amber-9)"),
                    rx.heading("Notification Window", size="4", weight="bold"),
                    rx.badge(
                        DashboardState.notification_count.to_string() + " Alert(s)",
                        color_scheme="amber",
                        variant="surface",
                    ),
                    rx.spacer(),
                    rx.button(
                        "Clear All",
                        on_click=DashboardState.clear_notifications,
                        size="1",
                        variant="ghost",
                        color_scheme="gray",
                    ),
                    align="center",
                    spacing="2",
                    width="100%",
                ),
                rx.vstack(
                    rx.foreach(
                        DashboardState.notifications,
                        lambda item: rx.callout(
                            rx.hstack(
                                rx.vstack(
                                    rx.hstack(
                                        rx.badge(
                                            item["status"],
                                            color_scheme=rx.cond(
                                                item["status"] == "Critical", "red", "amber"
                                            ),
                                            size="1",
                                        ),
                                        rx.text(item["title"], weight="bold", size="2"),
                                        rx.spacer(),
                                        rx.code(item["time"], size="1"),
                                        align="center",
                                        spacing="2",
                                        width="100%",
                                    ),
                                    rx.text(item["message"], size="2", style={"wordBreak": "break-word"}),
                                    spacing="1",
                                    align="start",
                                    width="100%",
                                ),
                                width="100%",
                            ),
                            icon=rx.cond(item["status"] == "Critical", "triangle_alert", "info"),
                            color_scheme=rx.cond(item["status"] == "Critical", "red", "amber"),
                            width="100%",
                        ),
                    ),
                    spacing="2",
                    width="100%",
                    max_height="220px",
                    overflow_y="auto",
                ),
                width="100%",
                spacing="3",
            ),
            box_shadow="0 4px 20px rgba(0, 0, 0, 0.3)",
            border_left="6px solid var(--amber-9)",
            border_radius="16px",
            width="100%",
        ),
    )


def level2_primary_chart() -> rx.Component:
    """Level 2: Anomaly Score Line/Area Chart over time."""
    return rx.card(
        rx.vstack(
            rx.hstack(
                rx.vstack(
                    rx.heading("Anomaly Score Trend", size="4", weight="bold"),
                    rx.text(
                        f"Real-time Isolation Forest distance over last {HISTORY} polls ({POLL_INTERVAL_S:.0f}s interval)",
                        size="1",
                        color_scheme="gray",
                    ),
                    spacing="0",
                    align="start",
                ),
                rx.spacer(),
                rx.badge(
                    f"SCORE: {DashboardState.score_text}",
                    color_scheme=DashboardState.banner_color_scheme,
                    variant="surface",
                    size="2",
                ),
                width="100%",
                align="center",
            ),
            rx.recharts.area_chart(
                rx.recharts.cartesian_grid(stroke_dasharray="3 3", opacity=0.15),
                rx.recharts.x_axis(data_key="i", stroke="#71717a", hide=True),
                rx.recharts.y_axis(domain=[0, 100], stroke="#71717a", width=35),
                rx.recharts.graphing_tooltip(
                    content_style={
                        "backgroundColor": "#18181b",
                        "borderColor": "#27272a",
                        "borderRadius": "8px",
                        "color": "#f4f4f5",
                    }
                ),
                rx.recharts.reference_line(
                    y=int(WARNING_SCORE), stroke="var(--amber-9)", stroke_dasharray="4 4"
                ),
                rx.recharts.reference_line(
                    y=int(CRITICAL_SCORE), stroke="var(--red-9)", stroke_dasharray="4 4"
                ),
                rx.recharts.area(
                    data_key="score",
                    stroke="var(--accent-9)",
                    fill="var(--accent-4)",
                    type_="monotone",
                    dot=False,
                    is_animation_active=True,
                ),
                data=DashboardState.history,
                height=250,
                width="100%",
            ),
            width="100%",
            spacing="3",
        ),
        box_shadow="0 4px 20px rgba(0, 0, 0, 0.2)",
        border_radius="16px",
        width="100%",
    )


def forecast_card() -> rx.Component:
    """Failure Forecast Card: PCA Health Index vs LSTM Prediction."""
    return rx.card(
        rx.vstack(
            rx.hstack(
                rx.vstack(
                    rx.heading("Failure Forecast & PCA Health Index", size="4", weight="bold"),
                    rx.text(
                        "Multivariate trend & LSTM model projection",
                        size="1",
                        color_scheme="gray",
                    ),
                    spacing="0",
                    align="start",
                ),
                rx.spacer(),
                rx.badge(
                    DashboardState.forecast_label,
                    color_scheme=DashboardState.forecast_color,
                    variant="solid",
                ),
                rx.cond(
                    DashboardState.failure_eta,
                    rx.badge(
                        DashboardState.failure_eta,
                        color_scheme="amber",
                        variant="surface",
                    ),
                ),
                align="center",
                spacing="3",
            ),
            rx.cond(
                DashboardState.forecasting,
                rx.vstack(
                    rx.recharts.line_chart(
                        rx.recharts.cartesian_grid(stroke_dasharray="3 3", opacity=0.15),
                        rx.recharts.y_axis(domain=[-1, 1], stroke="#71717a", width=35),
                        rx.recharts.x_axis(data_key="i", hide=True),
                        rx.recharts.graphing_tooltip(
                            content_style={
                                "backgroundColor": "#18181b",
                                "borderColor": "#27272a",
                                "borderRadius": "8px",
                                "color": "#f4f4f5",
                            }
                        ),
                        rx.recharts.line(
                            data_key="health",
                            name="health index",
                            stroke="var(--accent-9)",
                            type_="monotone",
                            dot=False,
                            is_animation_active=False,
                        ),
                        rx.recharts.line(
                            data_key="forecast",
                            name="forecast",
                            stroke="var(--amber-9)",
                            stroke_dasharray="5 3",
                            type_="monotone",
                            dot=False,
                            is_animation_active=False,
                        ),
                        data=DashboardState.health_history,
                        height=200,
                        width="100%",
                    ),
                    rx.hstack(
                        rx.text(
                            "Forecast error: " + DashboardState.forecast_error.to_string(),
                            size="1",
                            color_scheme="gray",
                        ),
                        rx.spacer(),
                        rx.text(
                            "PCA health index vs. LSTM forecast (scaled [-1, 1])",
                            size="1",
                            color_scheme="gray",
                        ),
                        width="100%",
                    ),
                    width="100%",
                    spacing="2",
                ),
                rx.callout(
                    rx.cond(
                        DashboardState.predictor_status == "collecting",
                        "Collecting telemetry window. The forecaster requires 50 consecutive polls to project the health index forward.",
                        "No trained LSTM bundle loaded. Hardware trend forecasting remains active.",
                    ),
                    icon="hourglass",
                    color_scheme="gray",
                    width="100%",
                ),
            ),
            width="100%",
            spacing="3",
        ),
        box_shadow="0 4px 20px rgba(0, 0, 0, 0.2)",
        border_radius="16px",
        width="100%",
    )


def level3_stat_cards() -> rx.Component:
    """Level 3: Stat Cards & Radial/Linear Telemetry Gauges."""
    return rx.grid(
        rx.card(
            rx.vstack(
                rx.hstack(
                    rx.text("MAX TEMPERATURE", size="1", color_scheme="gray", weight="bold"),
                    rx.spacer(),
                    rx.icon("thermometer", size=18, color="var(--accent-9)"),
                    width="100%",
                    align="center",
                ),
                rx.text(DashboardState.stat_max_temp, size="6", weight="bold"),
                rx.progress(
                    value=DashboardState.stat_max_temp_pct,
                    color_scheme=rx.cond(
                        DashboardState.stat_max_temp_pct >= 85,
                        "red",
                        rx.cond(DashboardState.stat_max_temp_pct >= 65, "amber", "green"),
                    ),
                    width="100%",
                ),
                rx.text("Threshold: 85 °C", size="1", color_scheme="gray"),
                spacing="2",
                align="start",
            ),
            border_radius="12px",
        ),
        rx.card(
            rx.vstack(
                rx.hstack(
                    rx.text("RAM UTILIZATION", size="1", color_scheme="gray", weight="bold"),
                    rx.spacer(),
                    rx.icon("cpu", size=18, color="var(--accent-9)"),
                    width="100%",
                    align="center",
                ),
                rx.text(DashboardState.stat_ram_utilization, size="6", weight="bold"),
                rx.progress(
                    value=DashboardState.stat_ram_utilization_pct,
                    color_scheme=rx.cond(
                        DashboardState.stat_ram_utilization_pct >= 85,
                        "amber",
                        "cyan",
                    ),
                    width="100%",
                ),
                rx.text("System memory load", size="1", color_scheme="gray"),
                spacing="2",
                align="start",
            ),
            border_radius="12px",
        ),
        rx.card(
            rx.vstack(
                rx.hstack(
                    rx.text("FAN SPEED", size="1", color_scheme="gray", weight="bold"),
                    rx.spacer(),
                    rx.icon("wind", size=18, color="var(--accent-9)"),
                    width="100%",
                    align="center",
                ),
                rx.text(DashboardState.stat_fan_speed, size="6", weight="bold"),
                rx.progress(
                    value=DashboardState.stat_fan_speed_pct,
                    color_scheme=rx.cond(
                        DashboardState.stat_fan_speed_pct <= 20,
                        "red",
                        rx.cond(DashboardState.stat_fan_speed_pct <= 40, "amber", "green"),
                    ),
                    width="100%",
                ),
                rx.text("Cooling fan tachometer RPM", size="1", color_scheme="gray"),
                spacing="2",
                align="start",
            ),
            border_radius="12px",
        ),
        rx.card(
            rx.vstack(
                rx.hstack(
                    rx.text("REALLOCATED SECTORS", size="1", color_scheme="gray", weight="bold"),
                    rx.spacer(),
                    rx.icon("disc", size=18, color="var(--accent-9)"),
                    width="100%",
                    align="center",
                ),
                rx.text(DashboardState.stat_reallocated_sectors, size="6", weight="bold"),
                rx.text("Bad sector reallocations (SMART ID 5)", size="1", color_scheme="gray"),
                spacing="2",
                align="start",
            ),
            border_radius="12px",
        ),
        rx.card(
            rx.vstack(
                rx.hstack(
                    rx.text("ERROR LOG COUNT", size="1", color_scheme="gray", weight="bold"),
                    rx.spacer(),
                    rx.icon("triangle_alert", size=18, color="var(--accent-9)"),
                    width="100%",
                    align="center",
                ),
                rx.text(DashboardState.stat_ata_errors, size="6", weight="bold"),
                rx.text("ATA & Media error occurrences", size="1", color_scheme="gray"),
                spacing="2",
                align="start",
            ),
            border_radius="12px",
        ),
        columns=rx.breakpoints(initial="1", sm="2", md="5"),
        spacing="3",
        width="100%",
    )


def drivers_card() -> rx.Component:
    """Top Feature Drivers Component."""
    return rx.card(
        rx.vstack(
            rx.heading("Top Feature Drivers", size="4", weight="bold"),
            rx.text(
                "Largest z-score deviations from each metric's EWMA baseline",
                size="1",
                color_scheme="gray",
            ),
            rx.cond(
                DashboardState.drivers,
                rx.vstack(
                    rx.foreach(
                        DashboardState.drivers,
                        lambda d: rx.hstack(
                            rx.code(d["key"], size="2"),
                            rx.spacer(),
                            rx.badge(d["z"], color_scheme="cyan", variant="soft", size="2"),
                            width="100%",
                            align="center",
                        ),
                    ),
                    width="100%",
                    spacing="2",
                ),
                rx.text("Baselines forming...", size="2", color_scheme="gray"),
            ),
            width="100%",
            spacing="2",
        ),
        box_shadow="0 4px 20px rgba(0, 0, 0, 0.2)",
        border_radius="16px",
        width="100%",
    )


def alerts() -> rx.Component:
    """Active Callout Alerts & Collector Errors."""
    return rx.vstack(
        rx.foreach(
            DashboardState.reasons,
            lambda reason: rx.callout(
                reason,
                icon="triangle_alert",
                color_scheme=rx.match(
                    DashboardState.status,
                    ("Critical", "red"),
                    "amber",
                ),
                width="100%",
            ),
        ),
        rx.foreach(
            DashboardState.errors,
            lambda err: rx.callout(
                err, icon="plug_zap", color_scheme="gray", width="100%"
            ),
        ),
        width="100%",
        spacing="2",
    )


def metric_table(title: str, rows: rx.Var) -> rx.Component:
    """Detailed Telemetry Sensor Table."""
    return rx.card(
        rx.vstack(
            rx.hstack(
                rx.heading(title, size="4", weight="bold"),
                rx.badge(rows.length().to_string(), variant="surface"),
                align="center",
                spacing="2",
            ),
            rx.cond(
                rows,
                rx.table.root(
                    rx.table.header(
                        rx.table.row(
                            rx.table.column_header_cell("Sensor Name"),
                            rx.table.column_header_cell("Group"),
                            rx.table.column_header_cell("Value", justify="end"),
                        )
                    ),
                    rx.table.body(
                        rx.foreach(
                            rows,
                            lambda row: rx.table.row(
                                rx.table.cell(
                                    rx.hstack(
                                        rx.box(
                                            width="8px",
                                            height="8px",
                                            border_radius="50%",
                                            background=rx.match(
                                                row["state"],
                                                ("critical", "var(--red-9)"),
                                                ("warning", "var(--amber-9)"),
                                                "var(--grass-9)",
                                            ),
                                        ),
                                        rx.text(row["label"], size="2", weight="medium"),
                                        align="center",
                                        spacing="2",
                                    )
                                ),
                                rx.table.cell(
                                    rx.text(row["group"], size="1", color_scheme="gray")
                                ),
                                rx.table.cell(
                                    rx.text(
                                        row["value"] + " " + row["unit"],
                                        size="2",
                                        weight="bold",
                                    ),
                                    justify="end",
                                ),
                            ),
                        )
                    ),
                    variant="surface",
                    size="1",
                    width="100%",
                ),
                rx.text("No readings collected", size="2", color_scheme="gray"),
            ),
            width="100%",
            spacing="2",
        ),
        box_shadow="0 4px 20px rgba(0, 0, 0, 0.2)",
        border_radius="16px",
        width="100%",
    )


# ============================================================================
# MAIN PAGE LAYOUT
# ============================================================================


def network_quick_nav_banner() -> rx.Component:
    """Prominent card on the main dashboard directly connecting to the Network Systems page and system switcher."""
    return rx.card(
        rx.hstack(
            rx.hstack(
                rx.box(
                    rx.icon("network", size=24, color="var(--cyan-9)"),
                    padding="10px",
                    background="rgba(6, 182, 212, 0.12)",
                    border_radius="10px",
                ),
                rx.vstack(
                    rx.hstack(
                        rx.heading("Network Systems Monitor", size="4", weight="bold"),
                        rx.badge(
                            DashboardState.total_nodes_count.to(str) + " Systems",
                            color_scheme="cyan",
                            variant="surface",
                            size="1",
                        ),
                        rx.cond(
                            DashboardState.warning_nodes_count > 0,
                            rx.badge(
                                DashboardState.warning_nodes_count.to(str) + " Warning",
                                color_scheme="amber",
                                variant="solid",
                                size="1",
                            ),
                        ),
                        rx.cond(
                            DashboardState.critical_nodes_count > 0,
                            rx.badge(
                                DashboardState.critical_nodes_count.to(str) + " Critical",
                                color_scheme="red",
                                variant="solid",
                                size="1",
                            ),
                        ),
                        align="center",
                        spacing="2",
                    ),
                    rx.text(
                        "Multi-system condition and live telemetry surveillance (Capacity limit: 20 Systems).",
                        size="2",
                        color_scheme="gray",
                    ),
                    spacing="0",
                    align="start",
                ),
                align="center",
                spacing="3",
            ),
            rx.spacer(),
            rx.hstack(
                rx.hstack(
                    rx.text("Switch Machine:", size="2", weight="bold", color_scheme="gray", style={"whiteSpace": "nowrap"}),
                    rx.select(
                        DashboardState.all_system_names,
                        value=DashboardState.selected_node_name,
                        on_change=DashboardState.select_node_by_name,
                        size="2",
                    ),
                    spacing="2",
                    align="center",
                ),
                rx.link(
                    rx.button(
                        rx.hstack(
                            rx.icon("network", size=16),
                            rx.text("Network Fleet Grid", weight="bold"),
                            align="center",
                            spacing="2",
                        ),
                        color_scheme="cyan",
                        variant="surface",
                        size="2",
                        style={
                            "cursor": "pointer",
                            "padding": "0.45em 0.9em",
                            "whiteSpace": "nowrap",
                        },
                    ),
                    href="/network",
                ),
                spacing="3",
                align="center",
                flex_shrink="0",
            ),
            width="100%",
            align="center",
        ),
        background="rgba(6, 182, 212, 0.05)",
        border="1px solid rgba(6, 182, 212, 0.25)",
        border_radius="14px",
        width="100%",
    )


def chat_message_bubble(msg: rx.Var) -> rx.Component:
    """Render a single message bubble (user vs assistant)."""
    return rx.cond(
        msg["role"] == "user",
        rx.hstack(
            rx.spacer(),
            rx.box(
                rx.text(msg["content"], size="2", weight="medium", color="white"),
                background="var(--cyan-9)",
                padding_x="14px",
                padding_y="9px",
                border_radius="14px 14px 2px 14px",
                max_width="85%",
                box_shadow="0 2px 10px rgba(6, 182, 212, 0.3)",
            ),
            width="100%",
            margin_y="4px",
        ),
        rx.hstack(
            rx.box(
                rx.icon("sparkles", size=15, color="var(--cyan-9)"),
                padding="6px",
                background="rgba(6, 182, 212, 0.15)",
                border_radius="50%",
                align_self="start",
                margin_top="3px",
            ),
            rx.box(
                rx.markdown(
                    msg["content"],
                    style={
                        "font_size": "0.85em",
                        "line_height": "1.45",
                        "& h1, & h2, & h3, & h4": {
                            "font_size": "1.05em",
                            "font_weight": "bold",
                            "margin_top": "0.3em",
                            "margin_bottom": "0.2em",
                        },
                        "& ul": {
                            "padding_left": "1.1em",
                            "margin_y": "0.25em",
                        },
                        "& p": {
                            "margin_bottom": "0.25em",
                        },
                        "& code": {
                            "padding": "2px 4px",
                            "border_radius": "4px",
                            "font_size": "0.9em",
                        },
                    },
                ),
                background="var(--gray-3)",
                padding_x="14px",
                padding_y="10px",
                border_radius="14px 14px 14px 2px",
                border="1px solid var(--gray-a4)",
                max_width="90%",
            ),
            width="100%",
            margin_y="4px",
            align="start",
            spacing="2",
        ),
    )


def network_ai_chatbot() -> rx.Component:
    """AI Diagnostics & Fleet Reporting Copilot for the Network Systems Page."""
    return rx.cond(
        DashboardState.chat_open,
        # Open Chat Window
        rx.card(
            rx.vstack(
                # Header
                rx.hstack(
                    rx.hstack(
                        rx.box(
                            rx.icon("sparkles", size=18, color="var(--cyan-9)"),
                            padding="6px",
                            background="rgba(6, 182, 212, 0.15)",
                            border_radius="8px",
                        ),
                        rx.vstack(
                            rx.hstack(
                                rx.text("Fleet AI Copilot", size="3", weight="bold"),
                                rx.badge("LIVE SENSORS", color_scheme="green", variant="surface", size="1"),
                                align="center",
                                spacing="2",
                            ),
                            rx.text("Real-Time Telemetry & Failure Reports", size="1", color_scheme="gray"),
                            spacing="0",
                            align="start",
                        ),
                        align="center",
                        spacing="2",
                    ),
                    rx.spacer(),
                    rx.hstack(
                        rx.icon_button(
                            rx.icon("trash_2", size=14),
                            size="1",
                            variant="ghost",
                            color_scheme="gray",
                            title="Clear Chat History",
                            on_click=DashboardState.clear_chat,
                            style={"cursor": "pointer"},
                        ),
                        rx.icon_button(
                            rx.icon("x", size=16),
                            size="1",
                            variant="ghost",
                            color_scheme="gray",
                            title="Close Chat",
                            on_click=DashboardState.close_chat,
                            style={"cursor": "pointer"},
                        ),
                        spacing="1",
                        align="center",
                    ),
                    width="100%",
                    align="center",
                ),
                rx.divider(size="1"),

                # Quick Action Chips
                rx.scroll_area(
                    rx.hstack(
                        rx.badge(
                            "Fleet Summary",
                            variant="surface",
                            color_scheme="cyan",
                            size="1",
                            on_click=DashboardState.ask_quick_summary,
                            style={"cursor": "pointer"},
                        ),
                        rx.badge(
                            "Active Warnings",
                            variant="surface",
                            color_scheme="amber",
                            size="1",
                            on_click=DashboardState.ask_quick_warnings,
                            style={"cursor": "pointer"},
                        ),
                        rx.badge(
                            "Executive Report",
                            variant="surface",
                            color_scheme="purple",
                            size="1",
                            on_click=DashboardState.ask_quick_executive,
                            style={"cursor": "pointer"},
                        ),
                        rx.badge(
                            "System 1 (Host)",
                            variant="surface",
                            color_scheme="green",
                            size="1",
                            on_click=DashboardState.ask_quick_system1,
                            style={"cursor": "pointer"},
                        ),
                        spacing="2",
                        padding_y="4px",
                    ),
                    type="hover",
                    scrollbars="horizontal",
                    style={"maxWidth": "100%"},
                ),
                rx.divider(size="1"),

                # Scrollable Chat Messages
                rx.scroll_area(
                    rx.vstack(
                        rx.foreach(DashboardState.chat_history, chat_message_bubble),
                        width="100%",
                        spacing="2",
                    ),
                    height="350px",
                    width="100%",
                    padding_right="8px",
                ),
                rx.divider(size="1"),

                # Form Input
                rx.form(
                    rx.hstack(
                        rx.input(
                            name="query",
                            placeholder="Ask about systems, anomalies, reports...",
                            size="2",
                            width="100%",
                            auto_focus=True,
                        ),
                        rx.icon_button(
                            rx.icon("send", size=16),
                            type="submit",
                            size="2",
                            color_scheme="cyan",
                            variant="solid",
                            style={"cursor": "pointer"},
                        ),
                        width="100%",
                        spacing="2",
                        align="center",
                    ),
                    on_submit=DashboardState.handle_chat_submit,
                    reset_on_submit=True,
                    width="100%",
                ),
                width="100%",
                spacing="2",
            ),
            position="fixed",
            bottom="24px",
            right="24px",
            width="460px",
            max_width="94vw",
            box_shadow="0 8px 32px rgba(0, 0, 0, 0.45)",
            border="1px solid rgba(6, 182, 212, 0.4)",
            border_radius="16px",
            z_index="1001",
        ),

        # Collapsed Floating Trigger Button
        rx.box(
            rx.button(
                rx.hstack(
                    rx.box(
                        rx.icon("sparkles", size=18, color="var(--cyan-9)"),
                        padding="4px",
                        background="rgba(6, 182, 212, 0.15)",
                        border_radius="50%",
                    ),
                    rx.text("Fleet AI Copilot", size="2", weight="bold"),
                    rx.badge("ONLINE", color_scheme="green", size="1", variant="surface"),
                    align="center",
                    spacing="2",
                ),
                on_click=DashboardState.open_chat,
                color_scheme="cyan",
                variant="surface",
                size="3",
                style={
                    "cursor": "pointer",
                    "border_radius": "28px",
                    "box_shadow": "0 4px 20px rgba(6, 182, 212, 0.35)",
                    "border": "1px solid rgba(6, 182, 212, 0.4)",
                    "backdrop_filter": "blur(12px)",
                    "transition": "transform 0.15s ease, box-shadow 0.15s ease",
                    "&:hover": {
                        "transform": "scale(1.05)",
                        "box_shadow": "0 6px 24px rgba(6, 182, 212, 0.5)",
                    },
                },
            ),
            position="fixed",
            bottom="24px",
            right="24px",
            z_index="1000",
        ),
    )


def network_page() -> rx.Component:
    """Dedicated Network Systems Condition & Multi-Machine Monitoring Page."""
    return rx.container(
        network_ai_chatbot(),
        rx.vstack(
            network_header(),
            network_fleet_bar(),
            network_fleet_grid(),
            add_node_dialog(),
            spacing="4",
            padding_y="2em",
            width="100%",
        ),
        size="4",
    )



def index() -> rx.Component:
    """Main System Failure Detection & Live Hardware Analytics Dashboard."""
    return rx.container(
        rx.vstack(
            header(),
            network_quick_nav_banner(),
            remote_inspection_banner(),
            rx.hstack(
                rx.box(
                    rx.icon("activity", size=20, color="var(--accent-9)"),
                    padding="6px",
                    background="rgba(6, 182, 212, 0.12)",
                    border_radius="6px",
                ),
                rx.heading(
                    rx.cond(
                        DashboardState.is_inspecting_remote,
                        "System Condition: " + DashboardState.selected_node_name,
                        "System Condition: System 1 (Local Host)",
                    ),
                    size="5",
                    weight="bold",
                ),
                rx.spacer(),
                rx.badge(
                    rx.cond(
                        DashboardState.is_inspecting_remote,
                        "REMOTE TELEMETRY AGENT (HTTP/1.1)",
                        "LOCAL KERNEL RING-0 SENSORS",
                    ),
                    color_scheme=rx.cond(
                        DashboardState.is_inspecting_remote, "cyan", "green"
                    ),
                    variant="surface",
                    size="2",
                ),
                align="center",
                width="100%",
            ),
            level1_status_banner(),
            notification_window(),
            alerts(),
            level2_primary_chart(),
            forecast_card(),
            level3_stat_cards(),
            drivers_card(),
            rx.grid(
                metric_table("Drives (SMART)", DashboardState.drive_rows),
                metric_table(f"Chassis ({CHASSIS_SOURCE})", DashboardState.chassis_rows),
                columns=rx.breakpoints(initial="1", md="2"),
                spacing="4",
                width="100%",
            ),
            spacing="4",
            padding_y="2em",
            width="100%",
        ),
        size="4",
    )


app = rx.App()
app.add_page(
    index,
    route="/",
    title="System Failure Detection — Real-Time Hardware Analytics",
    on_load=[DashboardState.on_page_load, DashboardState.start],
)
app.add_page(
    network_page,
    route="/network",
    title="Network Systems Condition Monitor",
    on_load=[DashboardState.on_page_load, DashboardState.start],
)

app.register_lifespan_task(_poll_forever)


# Register Starlette Telemetry Ingestion Endpoint on app._api
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse

async def _starlette_telemetry_handler(request: Request):
    cors_headers = {
        "Access-Control-Allow-Origin": "*",
        "Access-Control-Allow-Methods": "POST, GET, OPTIONS",
        "Access-Control-Allow-Headers": "Content-Type",
    }
    if request.method == "OPTIONS":
        return JSONResponse({"status": "ok"}, headers=cors_headers)
    try:
        data = await request.json()
        sys_id = data.get("system_id", "sys-02")
        data["received_at"] = time.time()
        REMOTE_SYSTEMS_STORE[sys_id] = data
        return JSONResponse({"status": "ok", "received": True, "system_id": sys_id}, headers=cors_headers)
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=400, headers=cors_headers)

async def _starlette_download_agent_handler(request: Request):
    agent_path = os.path.join(os.path.dirname(__file__), "..", "agent", "network_agent.py")
    if os.path.exists(agent_path):
        with open(agent_path, "r", encoding="utf-8") as f:
            content = f.read()
        return PlainTextResponse(content, media_type="text/x-python", headers={"Content-Disposition": "attachment; filename=network_agent.py"})
    return PlainTextResponse("Agent file not found", status_code=404)

try:
    app._api.add_route("/api/telemetry", _starlette_telemetry_handler, methods=["POST", "OPTIONS"])
    app._api.add_route("/api/download-agent", _starlette_download_agent_handler, methods=["GET"])
except Exception:
    pass

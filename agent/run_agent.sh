#!/usr/bin/env bash
# ===========================================================================
#  Network Hardware Telemetry Agent Client Launcher (Linux/macOS)
# ===========================================================================

cd "$(dirname "$0")" || exit 1

echo "==========================================================================="
echo "  AI DIGITAL TWIN - REMOTE HARDWARE TELEMETRY AGENT"
echo "  Deploy and stream real-time metrics to Central Controller Dashboard"
echo "==========================================================================="
echo ""

PYEXE="python3"
if ! command -v python3 &> /dev/null; then
    if command -v python &> /dev/null; then
        PYEXE="python"
    else
        echo "[ERROR] Python 3 was not found! Please install python3."
        exit 1
    fi
fi

$PYEXE network_agent.py "$@"

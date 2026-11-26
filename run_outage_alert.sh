#!/usr/bin/env bash
# Execute 4-hour CRM Pending Outage Report & WhatsApp Dispatch Immediately
cd "$(dirname "$0")"

if [ -d ".venv" ]; then
    PYTHON_BIN="./.venv/bin/python"
elif [ -d ".vene" ]; then
    PYTHON_BIN="./.vene/bin/python"
else
    PYTHON_BIN="python3"
fi

echo "========================================================================="
echo " Executing CRM Outage Report Cycle Now..."
echo "========================================================================="

$PYTHON_BIN main.py --run-outage-now

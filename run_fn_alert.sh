#!/usr/bin/env bash
# Execute 45-minute Fiber Node Outage Check & WhatsApp Dispatch Immediately
cd "$(dirname "$0")"

if [ -d ".venv" ]; then
    PYTHON_BIN="./.venv/bin/python"
elif [ -d ".vene" ]; then
    PYTHON_BIN="./.vene/bin/python"
else
    PYTHON_BIN="python3"
fi

echo "========================================================================="
echo " Executing Fiber Node Outage Alert Cycle Now..."
echo "========================================================================="

$PYTHON_BIN main.py --run-fn-now

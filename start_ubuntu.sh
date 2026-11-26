#!/usr/bin/env bash
# Start FastAPI Web Operations Portal on Port 8301
cd "$(dirname "$0")"

if [ -d ".venv" ]; then
    PYTHON_BIN="./.venv/bin/python"
elif [ -d ".vene" ]; then
    PYTHON_BIN="./.vene/bin/python"
else
    PYTHON_BIN="python3"
fi

echo "========================================================================="
echo " Starting Asianet Outage Alert Operations Portal"
echo " Web Portal : http://localhost:8301"
echo " WhatsApp Bot: http://localhost:8300"
echo " Python Bin : $PYTHON_BIN"
echo "========================================================================="

$PYTHON_BIN main.py --server

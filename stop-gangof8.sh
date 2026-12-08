#!/bin/bash
# Stop the Gang of 8 dashboard on port 8790 (Linux).

cd "$(dirname "${BASH_SOURCE[0]}")"

port_pids() {
    if command -v lsof >/dev/null 2>&1; then
        lsof -ti tcp:8790 -sTCP:LISTEN 2>/dev/null
    elif command -v fuser >/dev/null 2>&1; then
        fuser 8790/tcp 2>/dev/null
    fi
}

PIDS="$(port_pids)"

STOPPED=""
for PID in $PIDS; do
    # Another program may be using this port; stop only Gang of 8, and the model
    # programs it started, which would otherwise keep working (and spending).
    if ps -o command= -p "$PID" | grep -Eq "(cli\.py|gangof8) serve|gangof8\.main:app"; then
        pkill -P "$PID" 2>/dev/null
        kill -9 "$PID" 2>/dev/null
        STOPPED=1
    fi
done

if [ -n "$STOPPED" ]; then
    echo "Gang of 8 stopped."
elif [ -n "$PIDS" ]; then
    echo "Port 8790 is used by another program, which was left alone."
else
    echo "Nothing was running on port 8790."
fi

rm -f .gangof8-server.pid

if [ "$1" != "--no-wait" ]; then
    sleep 2
fi

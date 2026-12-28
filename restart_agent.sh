#!/data/data/com.termux/files/usr/bin/sh
PREV_HEAD="$1"
AGENT_DIR="$HOME/agent"
OLD_PID="$(ps -o pid,args -C python 2>/dev/null | awk '/agent\/main\.py/ {print $1}')"

sleep 2
if [ -n "$OLD_PID" ]; then
    kill $OLD_PID 2>/dev/null || true
    sleep 1
fi

termux-wake-lock 2>/dev/null || true
cd "$AGENT_DIR" || exit 1
nohup python "$AGENT_DIR/main.py" >/dev/null 2>&1 < /dev/null &
NEW_PID=$!
sleep 6

if ! kill -0 "$NEW_PID" 2>/dev/null; then
    if [ -n "$PREV_HEAD" ]; then
        git -C "$AGENT_DIR" reset --hard "$PREV_HEAD" >/dev/null 2>&1 || true
    fi
    nohup python "$AGENT_DIR/main.py" >/dev/null 2>&1 < /dev/null &
fi

#!/usr/bin/env bash
# Launch a dedicated Chrome session for the HeyGen agent.
#
# Defaults match config.py:
#   HEYGEN_CDP_PORT=9222
#   HEYGEN_CDP_URL=http://127.0.0.1:9222
#
# Usage:
#   scripts/launch-heygen-chrome.sh
#   scripts/launch-heygen-chrome.sh --port 9333
#   scripts/launch-heygen-chrome.sh --profile "$HOME/heygen-chrome-profile"
#   scripts/launch-heygen-chrome.sh --no-restart
#   scripts/launch-heygen-chrome.sh -- https://app.heygen.com/avatar/ppt-to-video
set -euo pipefail

HOST="127.0.0.1"
PORT="${HEYGEN_CDP_PORT:-9222}"
PROFILE="${HEYGEN_CHROME_PROFILE_DIR:-$HOME/heygen-agent-chrome-profile}"
RESTART=1
FORCE=0
CHROME_ARGS=()

while [ $# -gt 0 ]; do
  case "$1" in
    -f|--force)      FORCE=1; shift ;;
    --no-restart)    RESTART=0; shift ;;
    --port)          PORT="$2"; shift 2 ;;
    --profile)       PROFILE="$2"; shift 2 ;;
    -h|--help)       sed -n '2,13p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    --)              shift; CHROME_ARGS=("$@"); break ;;
    *)               CHROME_ARGS+=("$1"); shift ;;
  esac
done

CDP_URL="${HEYGEN_CDP_URL:-http://$HOST:$PORT}"

case "$(uname -s)" in
  Darwin)
    CHROME="${CHROME_BIN:-/Applications/Google Chrome.app/Contents/MacOS/Google Chrome}"
    CHROME_PROC="Google Chrome"
    ;;
  Linux)
    CHROME="${CHROME_BIN:-$(command -v google-chrome || command -v chromium || command -v chromium-browser || true)}"
    CHROME_PROC="chrome"
    ;;
  *)
    echo "Unsupported OS. Start Chrome manually with --remote-debugging-port=$PORT." >&2
    exit 1
    ;;
esac

if [ -z "$CHROME" ] || { [ ! -x "$CHROME" ] && ! command -v "$CHROME" >/dev/null 2>&1; }; then
  echo "Chrome not found at: ${CHROME:-<empty>}" >&2
  echo "Set CHROME_BIN to the correct Chrome path and retry." >&2
  exit 1
fi

cdp_up() {
  curl -sf --max-time 1 "$CDP_URL/json/version" 2>/dev/null \
    | grep -q '"Protocol-Version"'
}

port_pids() {
  lsof -ti "tcp:$PORT" -sTCP:LISTEN 2>/dev/null || true
}

proc_name() {
  basename "$(ps -p "$1" -o comm= 2>/dev/null || true)" 2>/dev/null || true
}

confirm() {
  [ "$FORCE" -eq 1 ] && return 0
  if [ ! -t 0 ]; then
    echo "Refusing to close a browser non-interactively. Re-run with --force." >&2
    return 1
  fi
  printf "%s [y/N] " "$1"
  read -r reply
  [[ "$reply" =~ ^[Yy]$ ]]
}

stop_pids() {
  local pids=("$@") alive p
  echo "Stopping PID(s): ${pids[*]}"
  kill "${pids[@]}" 2>/dev/null || true
  for _ in $(seq 1 20); do
    sleep 0.25
    alive=0
    for p in "${pids[@]}"; do
      kill -0 "$p" 2>/dev/null && alive=1
    done
    [ "$alive" -eq 0 ] && return 0
  done
  echo "Still alive after SIGTERM; sending SIGKILL."
  kill -9 "${pids[@]}" 2>/dev/null || true
  sleep 1
}

wait_for_port_free() {
  for _ in $(seq 1 20); do
    [ -z "$(port_pids)" ] && ! cdp_up && return 0
    sleep 0.25
  done
  return 1
}

PIDS="$(port_pids)"

if [ -n "$PIDS" ] || cdp_up; then
  if [ "$RESTART" -eq 0 ]; then
    if cdp_up; then
      echo "A debuggable Chrome is already listening at $CDP_URL. Nothing to do."
      exit 0
    fi
    echo "Port $PORT is in use but is not speaking CDP. Re-run without --no-restart." >&2
    exit 1
  fi

  if [ -n "$PIDS" ]; then
    OWNER=""
    for p in $PIDS; do OWNER="$(proc_name "$p")"; break; done
    if [ -n "$OWNER" ] && ! printf '%s' "$OWNER" | grep -qiE 'chrome|chromium|headless_shell|brave|edge'; then
      echo "Port $PORT is held by '$OWNER' (PID: $(echo "$PIDS" | tr '\n' ' ')), not a browser." >&2
      echo "Refusing to kill it. Free the port yourself, or use --port <other>." >&2
      exit 1
    fi
    echo "Port $PORT is already in use by ${OWNER:-unknown} (PID: $(echo "$PIDS" | tr '\n' ' '))."
  else
    echo "$CDP_URL answers CDP but no listening PID was found."
  fi

  echo
  echo "Restarting will close that browser and its tabs."
  confirm "Stop it and start a fresh HeyGen debug Chrome?" || { echo "Aborted."; exit 1; }

  [ -n "$PIDS" ] && stop_pids $PIDS

  if cdp_up || [ -n "$(port_pids)" ]; then
    echo "Port still busy; stopping remaining '$CHROME_PROC' processes."
    pkill -x "$CHROME_PROC" 2>/dev/null || true
    sleep 1
  fi

  if ! wait_for_port_free; then
    echo "Port $PORT never freed up. Check what is holding it:" >&2
    echo "  lsof -i tcp:$PORT" >&2
    exit 1
  fi
  echo "Port $PORT is free."
  echo
fi

if pgrep -x "$CHROME_PROC" >/dev/null 2>&1; then
  echo "Chrome is already running."
  echo "This launcher uses a dedicated profile, so the debug flag should still open a separate HeyGen window."
  echo
fi

mkdir -p "$PROFILE"

echo "Chrome:  $CHROME"
echo "Profile: $PROFILE"
echo "CDP URL: $CDP_URL"
echo

"$CHROME" \
  --remote-debugging-address="$HOST" \
  --remote-debugging-port="$PORT" \
  --user-data-dir="$PROFILE" \
  --disable-background-timer-throttling \
  --disable-backgrounding-occluded-windows \
  --disable-renderer-backgrounding \
  --no-first-run \
  --no-default-browser-check \
  "${CHROME_ARGS[@]}" >/dev/null 2>&1 &

for _ in $(seq 1 24); do
  sleep 0.5
  if cdp_up; then
    echo "Ready. HeyGen agent CDP is listening at $CDP_URL"
    echo
    echo "Run the app with the same endpoint:"
    echo "  HEYGEN_CDP_PORT=$PORT streamlit run app.py"
    echo
    echo "Or, if you use a custom full URL:"
    echo "  HEYGEN_CDP_URL=$CDP_URL streamlit run app.py"
    exit 0
  fi
done

echo "Chrome started but the debug port never opened at $CDP_URL." >&2
echo "Check whether another process is holding the port:" >&2
echo "  lsof -i tcp:$PORT" >&2
exit 1

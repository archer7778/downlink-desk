#!/usr/bin/env bash
# Downlink Desk self-update. Run by downlink-desk-update.timer (a few minutes after boot, then
# nightly), or by hand:   sudo ./deploy/update.sh
#
# Pulls new commits from GitHub only when that's a clean fast-forward, installs any new Python
# packages, restarts the console, and checks it answers. If anything fails it rolls back to the
# version that was running.
#
# The timer runs it as the console's own user, not root: a script in a folder that user can edit
# must never run with administrator rights. It restarts the console by leaving data/restart-requested,
# which the console watches for (systemd then starts it again on the new code). An update that
# changes the systemd units needs an administrator, so it waits until you run it with sudo.
# It never touches config.toml, secrets/ or data/. Set auto_update = false under [updates] in
# config.toml to stop it (checks still run with --check).
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
USER_NAME="$(stat -c %U "$ROOT")"
STATUS="$ROOT/data/update.json"
cd "$ROOT" || exit 1

as_user() { if [ "$(id -u)" -eq 0 ]; then runuser -u "$USER_NAME" -- "$@"; else "$@"; fi; }
cfgval() { awk -F= -v k="$1" '$1 ~ "^"k"[ ]*$" {sub(/#.*/,"",$2); gsub(/[ "]/,"",$2); print $2; exit}' config.toml 2>/dev/null; }
status() {   # status <result> <message> [from] [to]
  mkdir -p "$ROOT/data"
  printf '{"t_ms":%s,"result":"%s","message":"%s","from":"%s","to":"%s","branch":"%s"}\n' \
    "$(date +%s%3N)" "$1" "$(printf '%s' "$2" | tr '"\\' "''" | tr -d '\000-\037')" "${3:-}" "${4:-}" "$BRANCH" > "$STATUS"
  chown "$USER_NAME" "$STATUS" 2>/dev/null || true
  echo "$2"
}

BRANCH="$(as_user git rev-parse --abbrev-ref HEAD 2>/dev/null || echo main)"
AUTO="$(cfgval auto_update)"; AUTO="${AUTO:-true}"

if ! as_user git fetch -q origin "$BRANCH" 2>/dev/null; then
  status offline "Couldn't reach GitHub to check for updates; will try again later."
  exit 0
fi
LOCAL="$(as_user git rev-parse --short HEAD)"
REMOTE="$(as_user git rev-parse --short "origin/$BRANCH")"
if [ "$LOCAL" = "$REMOTE" ]; then
  status current "Up to date (version $(as_user git log -1 --format=%cs) $LOCAL)." "$LOCAL" "$LOCAL"
  exit 0
fi
if ! as_user git merge-base --is-ancestor HEAD "origin/$BRANCH"; then
  status held "Not updating: this Pi has its own commits. Merge by hand." "$LOCAL" "$REMOTE"
  exit 0
fi
if ! as_user git diff --quiet || ! as_user git diff --cached --quiet; then
  status held "Not updating: files in the repository were edited on this Pi ($(as_user git diff --name-only | tr '\n' ' ')). Commit or undo them, then it updates." "$LOCAL" "$REMOTE"
  exit 0
fi
if [ "$AUTO" = "false" ] || [ "${1:-}" = "--check" ]; then
  status available "Update available: $LOCAL → $REMOTE ($(as_user git rev-list --count HEAD..origin/$BRANCH) commits)." "$LOCAL" "$REMOTE"
  exit 0
fi

CHANGED="$(as_user git diff --name-only HEAD "origin/$BRANCH")"
if [ "$(id -u)" -ne 0 ] && grep -qE '^deploy/.*\.(service|timer)$' <<<"$CHANGED"; then
  status held "This update changes the background services, which needs administrator rights. Run:  sudo $ROOT/deploy/update.sh" "$LOCAL" "$REMOTE"
  exit 0
fi

# Don't swap the code under a fetch that's running: take the same lock the fetch job uses
# (made by the app's user first, so the fetch can still open it afterwards).
mkdir -p "$ROOT/data" && chown "$USER_NAME" "$ROOT/data" 2>/dev/null
as_user touch "$ROOT/data/fetch.lock"
exec 9>>"$ROOT/data/fetch.lock"
if ! flock -w 900 9; then
  status held "Not updating right now: a fetch has been running for 15 minutes. Will try again later." "$LOCAL" "$REMOTE"
  exit 0
fi

install_units() {
  for f in deploy/*.service deploy/*.timer; do
    sed -e "s#@ROOT@#${ROOT}#g" -e "s#@USER@#${USER_NAME}#g" "$f" > "/etc/systemd/system/$(basename "$f")"
  done
  POLL="$(cfgval poll_minutes)"; POLL="${POLL%%.*}"
  [[ "$POLL" =~ ^[0-9]+$ ]] || POLL=30
  [ "$POLL" -lt 20 ] && POLL=20
  sed -i "s#^OnUnitActiveSec=.*#OnUnitActiveSec=${POLL}min#" /etc/systemd/system/downlink-desk-fetch.timer
  systemctl daemon-reload
}

health_started() {   # when the console now answering was started (ms), or nothing if it isn't answering
  PORT="$(cfgval port)"; PORT="${PORT:-8080}"
  as_user .venv/bin/python -c "import json,urllib.request; print(json.load(urllib.request.urlopen('http://127.0.0.1:${PORT}/api/health', timeout=5)).get('server_started_ms') or 0)" 2>/dev/null
}

restart_web() {   # as root: systemctl. Otherwise ask the console to restart itself.
  if [ "$(id -u)" -eq 0 ]; then
    systemctl restart downlink-desk-web 2>/dev/null
  else
    as_user touch "$ROOT/data/restart-requested"
  fi
}

rollback() {
  as_user git reset -q --hard "$LOCAL"
  if grep -q '^requirements.txt$' <<<"$CHANGED"; then   # best effort: back to the old packages
    as_user .venv/bin/pip install -q -r requirements.txt >/dev/null 2>&1
  fi
  if [ "$(id -u)" -eq 0 ]; then
    grep -qE '^deploy/.*\.(service|timer)$' <<<"$CHANGED" && install_units
  fi
  restart_web
  status failed "Update to $REMOTE failed ($1); rolled back to $LOCAL." "$LOCAL" "$REMOTE"
  exit 1
}

as_user git merge -q --ff-only "origin/$BRANCH" || rollback "git merge"
if grep -q '^requirements.txt$' <<<"$CHANGED"; then
  as_user .venv/bin/pip install -q -r requirements.txt || rollback "installing Python packages"
fi
as_user .venv/bin/python -c "import downlink_desk.server, downlink_desk.fetch" || rollback "the new code doesn't load"

if [ "$(id -u)" -eq 0 ] && grep -qE '^deploy/.*\.(service|timer)$' <<<"$CHANGED"; then
  install_units
  systemctl enable downlink-desk-web.service >/dev/null 2>&1
  # timers start now, not at the next reboot (a new nightly check would otherwise sit idle)
  systemctl enable --now downlink-desk-fetch.timer downlink-desk-update.timer >/dev/null 2>&1
fi
if [ "$(id -u)" -eq 0 ] || [ -n "$(health_started)" ]; then   # only if a console is running to restart
  ASKED_MS="$(date +%s%3N)"
  restart_web
  ok=""
  for _ in $(seq 1 20); do
    sleep 3
    started="$(health_started)"
    if [ -n "$started" ] && [ "$started" -ge "$ASKED_MS" ]; then ok=1; break; fi   # the new one, not the old
  done
  [ -n "$ok" ] || rollback "the console didn't come back after restarting"
fi
status updated "Updated $LOCAL → $REMOTE: $(as_user git log --format=%s -1)." "$LOCAL" "$REMOTE"

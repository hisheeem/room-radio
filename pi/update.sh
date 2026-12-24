#!/usr/bin/env bash
# Runs as root when the hub asks for an update (room-hub-update.path). It takes nothing from the request:
# it only ever installs the pi-hub branch of hisheeem/room-radio. If the new version doesn't answer, the old one goes back.
set -uo pipefail
REPO=${HUB_UPDATE_REPO:-https://github.com/hisheeem/room-radio}
API=${HUB_UPDATE_API:-https://api.github.com/repos/hisheeem/room-radio/commits/pi-hub}

status() { printf '{"ok": %s, "at": %s}\n' "$1" "$(date +%s)" > /opt/room-hub/update-status.json.new && mv /opt/room-hub/update-status.json.new /opt/room-hub/update-status.json; }
answers() { for _ in $(seq 25); do curl -fsS -o /dev/null --max-time 3 http://127.0.0.1:8790/api/health 2>/dev/null && systemctl is-active -q caddy && return 0; sleep 1; done; return 1; }

main() {
  rm -f /var/lib/room-hub/update-request
  work=$(mktemp -d) || exit 1
  trap 'rm -rf "$work"' EXIT
  sha=$(curl -fsS --max-time 20 -H 'Accept: application/vnd.github.sha' "$API") || { echo "GitHub didn't answer"; status false; exit 1; }
  [[ "$sha" =~ ^[0-9a-f]{40}$ ]] || { echo "Unexpected version: $sha"; status false; exit 1; }
  mkdir "$work/new" "$work/old"
  curl -fsSL --max-time 120 "$REPO/archive/$sha.tar.gz" | tar xz -C "$work/new" --strip-components=1 || { echo "Download failed"; status false; exit 1; }
  python3 -m py_compile "$work/new/pi/hub.py" && bash -n "$work/new/pi/install.sh" || { echo "The new version has a mistake in it"; status false; exit 1; }

  cp -a /opt/room-hub "$work/old/hub"; cp -a /etc/caddy/Caddyfile "$work/old/"; cp -a /etc/systemd/system/room-hub.service "$work/old/"
  if HUB_AUTO=1 HUB_VERSION="$sha" bash "$work/new/pi/install.sh" && answers; then
    echo "Updated to $sha"; status true; exit 0
  fi
  echo "The new version didn't answer. Putting the old one back."
  cp -a "$work/old/hub/." /opt/room-hub/; cp -a "$work/old/Caddyfile" /etc/caddy/Caddyfile; cp -a "$work/old/room-hub.service" /etc/systemd/system/
  systemctl daemon-reload; status false; systemctl restart room-hub caddy
  exit 1
}
main

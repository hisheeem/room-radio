#!/usr/bin/env bash
# Puts the room hub on the Pi. Safe to run again: it updates the files and keeps your settings.
set -euo pipefail
[ "$(id -u)" = 0 ] || { echo "Run it with sudo: sudo bash pi/install.sh"; exit 1; }
cd "$(dirname "$(readlink -f "$0")")/.."
HOST=$(hostname -s)
# The hub answers on the Pi's address too, because phones and iPads sometimes can't look up .local names.
ADDRESS=$(ip -4 route get 1.1.1.1 2>/dev/null | sed -n 's/.* src \([0-9.]*\).*/\1/p' | head -1 || true)

if ! dpkg -s caddy python3-paho-mqtt openssl curl >/dev/null 2>&1; then
  echo "Installing packages..."
  apt-get update -qq
  apt-get install -y -qq caddy python3-paho-mqtt openssl curl >/dev/null
fi
id room-hub >/dev/null 2>&1 || useradd --system --no-create-home --shell /usr/sbin/nologin room-hub
install -d -m 755 /etc/room-hub /opt/room-hub /opt/room-hub/www /opt/room-hub/public

if [ ! -f /etc/room-hub/config.json ]; then
  read -rp "MQTT username [hisheem]: " MU </dev/tty
  read -rsp "MQTT password (nothing shows as you type): " MP </dev/tty; echo
  MU="${MU:-hisheem}" MP="$MP" python3 - <<'PY'
import json, os, secrets
code = '-'.join(''.join(secrets.choice('abcdefghjkmnpqrstuvwxyz23456789') for _ in range(4)) for _ in range(3))
fd = os.open('/etc/room-hub/config.json', os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
with os.fdopen(fd, 'w') as f:
    json.dump({'mqtt_user': os.environ['MU'], 'mqtt_password': os.environ['MP'], 'code': code}, f)
PY
fi
if [ -z "${HUB_AUTO:-}" ] && ! grep -q '"feed_token": "[^"]' /etc/room-hub/config.json; then
  echo
  echo "GitHub token for the morning recap and to-dos (room-feed only, Contents: Read and write)."
  read -rsp "Paste it, or press Enter to skip (nothing shows): " FT </dev/tty; echo
  FT="$FT" python3 - <<'PY'
import json, os
p = '/etc/room-hub/config.json'
c = json.load(open(p))
c['feed_token'] = os.environ['FT'].strip()
with open(p, 'w') as f:
    json.dump(c, f)
PY
fi
chown room-hub:room-hub /etc/room-hub/config.json

# The certificate the iPad trusts. The name constraint means it can only ever vouch for this Pi, not for other sites.
if [ ! -f /etc/room-hub/ca.key ]; then
  (umask 077; openssl ecparam -name prime256v1 -genkey -noout -out /etc/room-hub/ca.key)
  openssl req -x509 -new -key /etc/room-hub/ca.key -sha256 -days 3650 -out /etc/room-hub/ca.crt -config <(cat <<CNF
[req]
distinguished_name = dn
x509_extensions = ext
prompt = no
[dn]
CN = Room hub ($HOST)
[ext]
basicConstraints = critical, CA:TRUE
keyUsage = critical, keyCertSign, cRLSign
subjectKeyIdentifier = hash
nameConstraints = critical, permitted;DNS:$HOST.local
CNF
)
fi
# Caddy makes its own in-between certificate and replaces it every few days, but it signs the replacement with a root of
# its own that no iPad trusts. This one is signed by our root and lasts as long, so Caddy never needs to replace it.
if [ ! -f /etc/room-hub/intermediate.crt ]; then
  (umask 077; openssl ecparam -name prime256v1 -genkey -noout -out /etc/room-hub/intermediate.key)
  openssl req -new -key /etc/room-hub/intermediate.key -subj "/CN=Room hub intermediate ($HOST)" |
    openssl x509 -req -CA /etc/room-hub/ca.crt -CAkey /etc/room-hub/ca.key -set_serial "0x$(openssl rand -hex 15)" -sha256 -days 3600 -out /etc/room-hub/intermediate.crt.new -extfile <(printf 'basicConstraints = critical, CA:TRUE, pathlen:0\nkeyUsage = critical, keyCertSign, cRLSign\nsubjectKeyIdentifier = hash\nauthorityKeyIdentifier = keyid\n')
  mv /etc/room-hub/intermediate.crt.new /etc/room-hub/intermediate.crt
fi
chown root:caddy /etc/room-hub/intermediate.key; chmod 640 /etc/room-hub/intermediate.key; chmod 644 /etc/room-hub/intermediate.crt
chown root:caddy /etc/room-hub/ca.key; chmod 640 /etc/room-hub/ca.key; chmod 644 /etc/room-hub/ca.crt

install -m 644 index.html sw.js icon.png inter.woff2 inter-LICENSE.txt /opt/room-hub/www/
install -m 644 /etc/room-hub/ca.crt /opt/room-hub/public/ca.crt
install -m 644 pi/hub.py pi/jarvis.py pi/jarvis-setup.sh pi/devices.json pi/scenes.json pi/update.sh /opt/room-hub/
install -m 644 pi/room-hub.service pi/room-hub-update.service pi/room-hub-update.path /etc/systemd/system/
# Which version this is, so the hub can tell when there is a newer one.
VERSION=${HUB_VERSION:-$(curl -fsS --max-time 15 -H 'Accept: application/vnd.github.sha' https://api.github.com/repos/hisheeem/room-radio/commits/pi-hub || true)}
printf '%s' "$VERSION" > /opt/room-hub/VERSION
if [ -f /etc/caddy/Caddyfile ] && ! grep -q '^# room-hub' /etc/caddy/Caddyfile; then cp /etc/caddy/Caddyfile /etc/caddy/Caddyfile.before-room-hub; fi
if [ -n "$ADDRESS" ]; then ADD="s/ADDRESS/$ADDRESS/g"; else ADD='s#, https\{0,1\}://ADDRESS##'; fi
sed -e "s/HOSTNAME/$HOST/g" -e "$ADD" pi/Caddyfile > /etc/caddy/Caddyfile

systemctl daemon-reload
systemctl enable -q room-hub caddy room-hub-update.path
systemctl start room-hub-update.path
rm -rf /var/lib/caddy/.local/share/caddy/certificates/local   # saved page certificates; Caddy makes new ones as it starts
systemctl restart room-hub caddy
[ -z "${HUB_AUTO:-}" ] || exit 0
sleep 5
echo
systemctl is-active -q room-hub && echo "Lights API: running" || echo "Lights API: NOT running. See: journalctl -u room-hub -n 30"
systemctl is-active -q caddy && echo "Web server: running" || echo "Web server: NOT running. See: journalctl -u caddy -n 30"
journalctl -u room-hub --since "-15s" -o cat | grep MQTT | tail -1 || echo "MQTT: no answer yet. See: journalctl -u room-hub -n 30"
journalctl -u room-hub --since "-15s" -o cat | grep "Morning feed" | tail -1 || echo "Morning feed: not connected"
echo
echo "Certificate for the iPad:  http://$HOST.local/ca.crt"
echo "The hub:                   https://$HOST.local/"
[ -z "$ADDRESS" ] || echo "The hub, without the name: https://$ADDRESS/"
echo "Hub code:                  $(python3 -c "import json; print(json.load(open('/etc/room-hub/config.json'))['code'])")"

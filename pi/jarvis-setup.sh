#!/usr/bin/env bash
# Gives the hub the keys Jarvis needs. They stay in /etc/room-hub/config.json on this Pi. Run it again to change one.
set -euo pipefail
[ "$(id -u)" = 0 ] || { echo "Run it with sudo: sudo bash /opt/room-hub/jarvis-setup.sh"; exit 1; }
echo "Nothing shows as you paste. Press Enter on its own to keep what is already there."
read -rsp "1. Anthropic API key (starts with sk-ant-): " CK </dev/tty; echo
read -rsp "2. OpenAI API key (starts with sk-): " SK </dev/tty; echo
read -rsp "3. GitHub token for journal-vault (Contents: Read-only): " VT </dev/tty; echo
CK="$CK" SK="$SK" VT="$VT" python3 - <<'PY'
import json, os
p = '/etc/room-hub/config.json'
c = json.load(open(p))
for k, v in (('claude_key', 'CK'), ('speech_key', 'SK'), ('vault_token', 'VT')):
    if os.environ[v].strip():
        c[k] = os.environ[v].strip()
with open(p + '.new', 'w', opener=lambda f, how: os.open(f, how, 0o600)) as f:
    json.dump(c, f)
os.replace(p + '.new', p)
print('Still missing: ' + ', '.join(n for k, n in (('claude_key', 'Anthropic key'), ('speech_key', 'OpenAI key'), ('vault_token', 'GitHub token')) if not c.get(k)) if not all(c.get(k) for k in ('claude_key', 'speech_key', 'vault_token')) else 'All three keys are saved.')
PY
chown room-hub:room-hub /etc/room-hub/config.json
SINCE=$(date '+%F %T')
systemctl restart room-hub
echo "Getting your notes. The first time takes a few minutes."
for _ in $(seq 60); do
  line=$(journalctl -u room-hub --since "$SINCE" -o cat | grep '^Jarvis:' | tail -1 || true)
  [ -z "$line" ] || { echo "$line"; exit 0; }
  sleep 5
done
echo "Still going. Check with: journalctl -u room-hub -n 20"

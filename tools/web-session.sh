#!/bin/bash
# Creates a 2-hour web login for screenshots and prints the cookie token (also saved in /tmp/meshterm-dev/web-token).
# Needs sudo -n. Restarts the meshterm service (~15 s) because the web app only reads sessions at start-up.
tok=$(python3 -c "import secrets;print(secrets.token_urlsafe(32))")
sudo -n systemctl stop meshterm
sudo -n python3 - "$tok" <<'P'
import sys, json, time, hashlib
p = "/var/lib/meshterm/web-sessions.json"
try: d = json.load(open(p))
except Exception: d = {}
now = time.time(); d = {k: v for k, v in d.items() if v > now}
d[hashlib.sha256(sys.argv[1].encode()).hexdigest()] = now + 7200
json.dump(d, open(p, "w"))
P
sudo -n systemctl start meshterm
for i in $(seq 1 40); do curl -s -m3 -o /dev/null localhost:8080/ && break; sleep 1; done
mkdir -p /tmp/meshterm-dev; umask 077; echo -n "$tok" > /tmp/meshterm-dev/web-token; echo "session ready (2 h)"

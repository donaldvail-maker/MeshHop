#!/bin/bash
# Usage: tools/zero-shot.sh OUTDIR OP [OP...]   - same ops as pi-shot.sh, but on the Pi Zero 2 W test unit (ssh USER@ZERO-IP).
# Screen is 1280x720, so pointer coordinates are the same as in the JPG. Needs the Zero to run Classic (meshlite.py, F12 = screenshot).
Z=${ZERO:-USER@ZERO-IP}
out="$1"; shift; mkdir -p "$out"
ssh -o BatchMode=yes $Z 'mkdir -p ~/tools' >/dev/null
scp -q "$(dirname "$0")/pi-input.py" "$(dirname "$0")/pi-inputd.py" $Z:tools/ 2>/dev/null
trap 'ssh -o BatchMode=yes $Z "rm -f /dev/shm/meshterm-testing"' EXIT
for op in "$@"; do
  case "$op" in
    shot:*) n="${op#shot:}"
            ssh $Z 'rm -f /dev/shm/meshterm-testing; sleep 1.2; python3 ~/tools/pi-input.py f12 w2 >/dev/null; l=$(sudo -n ls -t /var/lib/meshterm/screenshots | head -1); sudo -n cp /var/lib/meshterm/screenshots/$l /tmp/zshot.png; sudo -n chown $USER /tmp/zshot.png; sudo -n rm -f /var/lib/meshterm/screenshots/$l'
            scp -q $Z:/tmp/zshot.png "$out/$n.png"; ssh $Z 'rm -f /tmp/zshot.png'
            python3 -c "from PIL import Image;import sys;Image.open(sys.argv[1]).convert('RGB').save(sys.argv[2],quality=85)" "$out/$n.png" "$out/$n.jpg"; rm -f "$out/$n.png"; echo "$out/$n.jpg" ;;
    *) ssh $Z "touch /dev/shm/meshterm-testing; python3 ~/tools/pi-input.py $op" >/dev/null ;;
  esac
done

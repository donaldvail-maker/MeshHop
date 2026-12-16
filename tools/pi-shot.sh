#!/bin/bash
# Usage: tools/pi-shot.sh OUTDIR OP [OP...]
# Drives the Pi's screen through a persistent virtual keyboard+mouse (tools/pi-inputd.py, started automatically;
# needs sudo -n) and saves screenshots as downsized JPGs (1280x720) in OUTDIR.
# OPs: f1..f8 (tabs: Home Chat Nodes Map Radio System Outpost Flasher), esc, enter, g:X,Y (move pointer),
#      c (left click), s:N (scroll, + is up), wS (wait S seconds), shot:NAME (screenshot -> OUTDIR/NAME.jpg).
# X,Y are in the REAL 1920x1080 screen; a point seen at (x,y) in a 1280x720 JPG is (x*1.5, y*1.5).
# Example: tools/pi-shot.sh /tmp/meshterm-dev/s esc f6 w3 g:296,936 c w3 shot:settings
# The Pi's own copy of each screenshot is deleted right after it is copied; run tools/clean-shots.sh when a round of checks is done.
# Notes: a fresh install shows an "Update complete" dialog: send esc first. While a sheet/dialog is open only esc and
# clicks inside it work (F12 screenshots still work). Tap the sheet's Cancel/x or send esc before changing screens.
FLAG=/dev/shm/meshterm-testing
out="$1"; shift; mkdir -p "$out"; here="$(cd "$(dirname "$0")" && pwd)"
trap 'rm -f "$FLAG"' EXIT
for op in "$@"; do
  touch "$FLAG"                                  # red "testing in progress" frame on the Pi screen (expires after 20 s)
  case "$op" in
    shot:*) n="${op#shot:}"; rm -f "$FLAG"; sleep 1.2; python3 "$here/pi-input.py" f12 w3 >/dev/null; touch "$FLAG"
            l=$(sudo -n ls -t /var/lib/meshterm/screenshots | head -1)
            sudo -n cp "/var/lib/meshterm/screenshots/$l" "$out/$n.png" && sudo -n chown "$USER" "$out/$n.png" && sudo -n rm -f "/var/lib/meshterm/screenshots/$l"
            python3 -c "from PIL import Image;import sys;Image.open(sys.argv[1]).convert('RGB').resize((1280,720)).save(sys.argv[2],quality=80)" "$out/$n.png" "$out/$n.jpg"
            rm -f "$out/$n.png"; echo "$out/$n.jpg" ;;
    *) python3 "$here/pi-input.py" "$op" >/dev/null ;;
  esac
done

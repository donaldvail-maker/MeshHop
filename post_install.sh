#!/bin/sh
# Runs as root after an update is installed. Must be safe to run more than once.
set -e
# First update after the rename: move the old meshterm names to meshhop (does nothing on Pis that are already moved)
HERE=$(dirname "$0")
[ -f "$HERE/migrate-names.sh" ] && /bin/sh "$HERE/migrate-names.sh" || true
# The service user is "meshhop" on new installs; Pis installed before the rename keep "meshterm"
SVC=meshterm; id meshhop >/dev/null 2>&1 && SVC=meshhop
# Problem reports read the system journal
usermod -aG systemd-journal,adm $SVC 2>/dev/null || true
U=$(readlink -f /etc/systemd/system/meshhop.service)       # an alias to meshterm.service on Pis installed before the rename
if [ -f "$U" ] && ! grep -q '^SupplementaryGroups=.*systemd-journal' "$U"; then
    sed -i 's/^SupplementaryGroups=\(.*\)$/SupplementaryGroups=\1 systemd-journal adm/' "$U"
    systemctl daemon-reload || true
fi
# Message sounds play through the monitor's HDMI speakers
usermod -aG audio $SVC 2>/dev/null || true
if [ -f "$U" ] && grep -q '^SupplementaryGroups=' "$U" && ! grep -q '^SupplementaryGroups=.*audio' "$U"; then
    sed -i 's/^SupplementaryGroups=\(.*\)$/SupplementaryGroups=\1 audio/' "$U"
    systemctl daemon-reload || true
fi
# Keep a small log on the SD card (it was RAM-only) so a report can show what happened
# before a freeze or power loss
J=/etc/systemd/journald.conf.d/meshhop.conf
if ! grep -q 'Storage=persistent' "$J" 2>/dev/null; then
    mkdir -p /etc/systemd/journald.conf.d /var/log/journal
    printf '[Journal]\nStorage=persistent\nSystemMaxUse=24M\nSyncIntervalSec=30s\n' > "$J"
    systemd-tmpfiles --create --prefix /var/log/journal 2>/dev/null || true
    systemctl restart systemd-journald || true
fi
# Raspberry Pi 3 USB fix: with an ESP32-S3 radio (Heltec V4) plugged in at power-on, the Pi 3's
# USB controller (dwc_otg "FIQ FSM") can lock up the whole Pi ~30 s after boot. Turning that
# feature off is the standard fix; it costs a little CPU and nothing else. Harmless on a Pi 4/5.
CMD=/boot/firmware/cmdline.txt
[ -f "$CMD" ] || CMD=/boot/cmdline.txt
if [ -f "$CMD" ] && ! grep -q 'dwc_otg.fiq_fsm_enable=0' "$CMD"; then
    cp "$CMD" "$CMD.before-meshterm-usb-fix"
    sed -i '1 s/[[:space:]]*$/ dwc_otg.fiq_fsm_enable=0/' "$CMD"
    touch /var/lib/meshhop/reboot-needed
    chown $SVC:$SVC /var/lib/meshhop/reboot-needed 2>/dev/null || true
fi
# Name more kinds of MeshCore radio /dev/meshradio (RAK4631/WisMesh and other nRF52, Seeed boards)
R=/etc/udev/rules.d/99-meshradio.rules
if [ -f "$R" ] && ! grep -q '239a' "$R"; then
    cat > "$R" <<'EOF'
# MeshCore radios -> /dev/meshradio: ESP32 native USB (Heltec V3/V4...), nRF52 (RAK4631/WisMesh,
# T-Echo: 239a; Nordic 1915), Seeed (2886) and common USB-serial bridges
SUBSYSTEM=="tty", ATTRS{idVendor}=="303a", SYMLINK+="meshradio", GROUP="dialout", MODE="0660"
SUBSYSTEM=="tty", ATTRS{idVendor}=="239a", SYMLINK+="meshradio", GROUP="dialout", MODE="0660"
SUBSYSTEM=="tty", ATTRS{idVendor}=="2886", SYMLINK+="meshradio", GROUP="dialout", MODE="0660"
SUBSYSTEM=="tty", ATTRS{idVendor}=="1915", SYMLINK+="meshradio", GROUP="dialout", MODE="0660"
SUBSYSTEM=="tty", ATTRS{idVendor}=="10c4", ATTRS{idProduct}=="ea60", SYMLINK+="meshradio", GROUP="dialout", MODE="0660"
SUBSYSTEM=="tty", ATTRS{idVendor}=="1a86", SYMLINK+="meshradio", GROUP="dialout", MODE="0660"
EOF
    udevadm control --reload-rules 2>/dev/null || true
    udevadm trigger --subsystem-match=tty 2>/dev/null || true
fi
# "Away from home" (Tailscale) is set up from the app through the updater
SD=/etc/sudoers.d/meshhop
if [ -f "$SD" ] && ! grep -q 'meshhop-update away' "$SD"; then
    cp "$SD" /tmp/meshhop-sudoers.new
    echo "$SVC ALL=(root) NOPASSWD: /opt/meshhop/meshhop-update away *" >> /tmp/meshhop-sudoers.new
    if visudo -cf /tmp/meshhop-sudoers.new >/dev/null 2>&1; then
        install -m 440 /tmp/meshhop-sudoers.new "$SD"
    fi
    rm -f /tmp/meshhop-sudoers.new
fi
# Screen resolution (Settings > Screen) is changed through the updater too
if [ -f "$SD" ] && ! grep -q 'meshhop-update screen' "$SD"; then
    cp "$SD" /tmp/meshhop-sudoers.new
    echo "$SVC ALL=(root) NOPASSWD: /opt/meshhop/meshhop-update screen *" >> /tmp/meshhop-sudoers.new
    if visudo -cf /tmp/meshhop-sudoers.new >/dev/null 2>&1; then
        install -m 440 /tmp/meshhop-sudoers.new "$SD"
    fi
    rm -f /tmp/meshhop-sudoers.new
fi
# Wi-Fi (System screen / "NO NETWORK" pill) is set up through the updater too
if [ -f "$SD" ] && ! grep -q 'meshhop-update wifi' "$SD"; then
    cp "$SD" /tmp/meshhop-sudoers.new
    echo "$SVC ALL=(root) NOPASSWD: /opt/meshhop/meshhop-update wifi *" >> /tmp/meshhop-sudoers.new
    if visudo -cf /tmp/meshhop-sudoers.new >/dev/null 2>&1; then
        install -m 440 /tmp/meshhop-sudoers.new "$SD"
    fi
    rm -f /tmp/meshhop-sudoers.new
fi
# Flashing a radio's firmware from the app (Settings > Radio firmware) goes through the updater too
SD=/etc/sudoers.d/meshhop
if [ -f "$SD" ] && ! grep -q 'meshhop-update flash' "$SD"; then
    cp "$SD" /tmp/meshhop-sudoers.new
    echo "$SVC ALL=(root) NOPASSWD: /opt/meshhop/meshhop-update flash *" >> /tmp/meshhop-sudoers.new
    if visudo -cf /tmp/meshhop-sudoers.new >/dev/null 2>&1; then
        install -m 440 /tmp/meshhop-sudoers.new "$SD"
    fi
    rm -f /tmp/meshhop-sudoers.new
fi
# Updates now come from GitHub releases: an old Google Drive update address saved in the settings file would keep a Pi
# on Drive, so drop it (the updater also ignores one and keeps Drive only as a fallback)
for C in /etc/meshhop.conf /etc/meshterm.conf; do
    [ -f "$C" ] && sed -i '/^update_url[[:space:]]*=.*\(drive\.google\|drive\.usercontent\.google\|docs\.google\)/d' "$C"
done
# One time: put the nightly auto-updaters on the Launcher and BandWagon apps if this Pi has them but not their updaters
[ -f "$HERE/bootstrap-updaters.py" ] && timeout 1200 /usr/bin/python3 "$HERE/bootstrap-updaters.py" || true
exit 0


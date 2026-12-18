#!/bin/sh
# Runs as root after an update is installed. Must be safe to run more than once.
set -e
# Problem reports read the system journal
usermod -aG systemd-journal,adm meshterm 2>/dev/null || true
U=/etc/systemd/system/meshterm.service
if [ -f "$U" ] && ! grep -q '^SupplementaryGroups=.*systemd-journal' "$U"; then
    sed -i 's/^SupplementaryGroups=\(.*\)$/SupplementaryGroups=\1 systemd-journal adm/' "$U"
    systemctl daemon-reload || true
fi
# New MeshHop names alongside the old ones (the real files keep their old names for now, so updates keep working).
# meshhop-update, /opt/meshhop, /var/lib/meshhop, /etc/meshhop.conf and "systemctl ... meshhop" all reach the same things.
ML=/var/lib/meshterm/alias.log
alias_link() { # target link
    if [ -e "$1" ] && [ ! -e "$2" ] && [ ! -L "$2" ]; then
        ln -s "$1" "$2" && echo "$(date '+%F %T') linked $2 -> $1" >> "$ML" || true
    fi
}
alias_link /opt/meshterm /opt/meshhop
alias_link /var/lib/meshterm /var/lib/meshhop
alias_link /etc/meshterm.conf /etc/meshhop.conf
alias_link /opt/meshterm/meshterm-update /usr/local/bin/meshhop-update
alias_link /opt/meshterm/meshterm-launch /usr/local/bin/meshhop-launch
if [ -f /etc/systemd/system/meshterm.service ] && [ ! -e /etc/systemd/system/meshhop.service ]; then
    ln -s /etc/systemd/system/meshterm.service /etc/systemd/system/meshhop.service && systemctl daemon-reload || true
    echo "$(date '+%F %T') linked meshhop.service" >> "$ML" 2>/dev/null || true
fi
chown meshterm:meshterm "$ML" 2>/dev/null || true
# Message sounds play through the monitor's HDMI speakers
usermod -aG audio meshterm 2>/dev/null || true
if [ -f "$U" ] && grep -q '^SupplementaryGroups=' "$U" && ! grep -q '^SupplementaryGroups=.*audio' "$U"; then
    sed -i 's/^SupplementaryGroups=\(.*\)$/SupplementaryGroups=\1 audio/' "$U"
    systemctl daemon-reload || true
fi
# Keep a small log on the SD card (it was RAM-only) so a report can show what happened
# before a freeze or power loss
J=/etc/systemd/journald.conf.d/meshterm.conf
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
    touch /var/lib/meshterm/reboot-needed
    chown meshterm:meshterm /var/lib/meshterm/reboot-needed 2>/dev/null || true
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
SD=/etc/sudoers.d/meshterm
if [ -f "$SD" ] && ! grep -q 'meshterm-update away' "$SD"; then
    cp "$SD" /tmp/meshterm-sudoers.new
    echo 'meshterm ALL=(root) NOPASSWD: /opt/meshterm/meshterm-update away *' >> /tmp/meshterm-sudoers.new
    if visudo -cf /tmp/meshterm-sudoers.new >/dev/null 2>&1; then
        install -m 440 /tmp/meshterm-sudoers.new "$SD"
    fi
    rm -f /tmp/meshterm-sudoers.new
fi
# Screen resolution (Settings > Screen) is changed through the updater too
if [ -f "$SD" ] && ! grep -q 'meshterm-update screen' "$SD"; then
    cp "$SD" /tmp/meshterm-sudoers.new
    echo 'meshterm ALL=(root) NOPASSWD: /opt/meshterm/meshterm-update screen *' >> /tmp/meshterm-sudoers.new
    if visudo -cf /tmp/meshterm-sudoers.new >/dev/null 2>&1; then
        install -m 440 /tmp/meshterm-sudoers.new "$SD"
    fi
    rm -f /tmp/meshterm-sudoers.new
fi
# Wi-Fi (System screen / "NO NETWORK" pill) is set up through the updater too
if [ -f "$SD" ] && ! grep -q 'meshterm-update wifi' "$SD"; then
    cp "$SD" /tmp/meshterm-sudoers.new
    echo 'meshterm ALL=(root) NOPASSWD: /opt/meshterm/meshterm-update wifi *' >> /tmp/meshterm-sudoers.new
    if visudo -cf /tmp/meshterm-sudoers.new >/dev/null 2>&1; then
        install -m 440 /tmp/meshterm-sudoers.new "$SD"
    fi
    rm -f /tmp/meshterm-sudoers.new
fi
# Flashing a radio's firmware from the app (Settings > Radio firmware) goes through the updater too
SD=/etc/sudoers.d/meshterm
if [ -f "$SD" ] && ! grep -q 'meshterm-update flash' "$SD"; then
    cp "$SD" /tmp/meshterm-sudoers.new
    echo 'meshterm ALL=(root) NOPASSWD: /opt/meshterm/meshterm-update flash *' >> /tmp/meshterm-sudoers.new
    if visudo -cf /tmp/meshterm-sudoers.new >/dev/null 2>&1; then
        install -m 440 /tmp/meshterm-sudoers.new "$SD"
    fi
    rm -f /tmp/meshterm-sudoers.new
fi
exit 0


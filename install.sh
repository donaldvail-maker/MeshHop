#!/bin/bash
# MeshHop installer - turns a fresh Raspberry Pi OS Lite install into a
# boot-straight-to-MeshCore messaging terminal.
#
#   sudo ./install.sh                  normal install (keeps Wi-Fi/Ethernet + SSH for maintenance)
#   sudo ./install.sh --offline        also disables Wi-Fi + networking (fastest, fully standalone)
#   sudo ./install.sh --keep-bt        keep Bluetooth (needed for a Bluetooth keyboard)
#   sudo ./install.sh --font 8x16      console font size (default 12x24 = 160x45 text grid on a 1080p monitor;
#                                      8x16 fits more, 16x32 is bigger: 8x16 10x20 12x24 14x28 16x32)
#   sudo ./install.sh --ui classic     start in the text interface instead of the graphical dashboard
#                                      (switch any time with /ui classic or /ui dashboard)
#   sudo ./install.sh --readonly       read-only root (power can be pulled safely; history is lost on reboot)
#   sudo ./install.sh --uninstall      undo: back to a normal login console
set -euo pipefail

APP_DIR=/opt/meshhop
DATA_DIR=/var/lib/meshhop
SVC_USER=meshhop
SRC_DIR="$(cd "$(dirname "$0")" && pwd)"
OFFLINE=0; KEEP_BT=0; FONT="12x24"; READONLY=0; UNINSTALL=0; UI="dashboard"

while [ $# -gt 0 ]; do
  case "$1" in
    --offline) OFFLINE=1 ;;
    --keep-bt) KEEP_BT=1 ;;
    --font) FONT="$2"; shift ;;
    --readonly) READONLY=1 ;;
    --ui) UI="$2"; shift ;;
    --uninstall) UNINSTALL=1 ;;
    *) echo "Unknown option $1"; exit 1 ;;
  esac
  shift
done

[ "$(id -u)" = 0 ] || { echo "Run with sudo"; exit 1; }
# A Pi installed before the rename (MeshTerm): move it to the new names first; the service user and unit keep their old names there
[ $UNINSTALL = 0 ] && [ -f "$SRC_DIR/migrate-names.sh" ] && /bin/sh "$SRC_DIR/migrate-names.sh"
if id meshterm >/dev/null 2>&1 && ! id meshhop >/dev/null 2>&1; then SVC_USER=meshterm; fi
UNIT=/etc/systemd/system/meshhop.service; [ -L "$UNIT" ] && UNIT=$(readlink -f "$UNIT")
case "$UI" in classic|dashboard) ;; *) echo "--ui must be classic or dashboard"; exit 1 ;; esac

BOOT=/boot/firmware; [ -f $BOOT/config.txt ] || BOOT=/boot
CONFIG=$BOOT/config.txt
CMDLINE=$BOOT/cmdline.txt

say() { echo -e "\n\033[1;36m==> $*\033[0m"; }

# ------------------------------------------------------------- uninstall ---
if [ $UNINSTALL = 1 ]; then
  say "Removing MeshHop boot setup"
  systemctl disable --now meshhop.service 2>/dev/null || systemctl disable --now meshterm.service 2>/dev/null || true
  rm -f /etc/systemd/system/meshhop.service /etc/systemd/system/meshterm.service /etc/sudoers.d/meshhop /etc/sudoers.d/meshterm /etc/udev/rules.d/99-meshradio.rules
  systemctl unmask getty@tty1.service || true
  systemctl enable getty@tty1.service
  [ -f $CMDLINE.meshterm-bak ] && cp $CMDLINE.meshterm-bak $CMDLINE
  sed -i '/# --- meshterm begin ---/,/# --- meshterm end ---/d' $CONFIG
  systemctl daemon-reload
  echo "Done. App files left in $APP_DIR and history in $DATA_DIR. Reboot to get a normal console."
  exit 0
fi

# --------------------------------------------------------------- packages ---
say "Installing Python runtime"
apt-get update
apt-get install -y --no-install-recommends python3 python3-venv python3-pip ncurses-term
say "Installing graphics libraries for the dashboard"
# pygame + SDL drawing straight to the screen (KMS/DRM, no desktop), GLES drivers, fonts incl. emoji
apt-get install -y --no-install-recommends python3-pygame libegl1 libegl-mesa0 libgles2 \
  libgl1-mesa-dri fonts-dejavu-core fonts-noto-core fonts-noto-color-emoji python3-qrcode openssl

say "Creating service user and folders"
id $SVC_USER >/dev/null 2>&1 || useradd --system --home-dir $DATA_DIR --shell /usr/sbin/nologin $SVC_USER
getent group render >/dev/null || groupadd --system render
usermod -aG dialout,tty,video,input,render,systemd-journal,adm,audio $SVC_USER
mkdir -p $APP_DIR $DATA_DIR
chown -R $SVC_USER:$SVC_USER $DATA_DIR

say "Installing MeshHop + meshcore library"
install -m 755 "$SRC_DIR/meshhop.py" $APP_DIR/meshhop.py
install -m 644 "$SRC_DIR/meshdash.py" $APP_DIR/meshdash.py
install -m 644 "$SRC_DIR/meshlite.py" $APP_DIR/meshlite.py
install -m 644 "$SRC_DIR/mapdl.py" $APP_DIR/mapdl.py
install -m 755 "$SRC_DIR/meshhop-launch" $APP_DIR/meshhop-launch
install -m 755 "$SRC_DIR/meshhop-update" $APP_DIR/meshhop-update
[ -f "$SRC_DIR/mapdata.py" ] && install -m 644 "$SRC_DIR/mapdata.py" $APP_DIR/mapdata.py
[ -f "$SRC_DIR/webui.py" ] && install -m 644 "$SRC_DIR/webui.py" $APP_DIR/webui.py
for f in apple-touch-icon.png icon-192.png icon-512.png favicon.png; do [ -f "$SRC_DIR/$f" ] && install -m 644 "$SRC_DIR/$f" $APP_DIR/$f; done
[ -f "$SRC_DIR/CHANGELOG.json" ] && install -m 644 "$SRC_DIR/CHANGELOG.json" $APP_DIR/CHANGELOG.json
[ -f "$SRC_DIR/bugreport.py" ] && install -m 644 "$SRC_DIR/bugreport.py" $APP_DIR/bugreport.py
[ -f "$SRC_DIR/report-url" ] && install -m 644 "$SRC_DIR/report-url" $APP_DIR/report-url
install -m 644 "$SRC_DIR/update-key.pub" $APP_DIR/update-key.pub
echo "https://github.com/donaldvail-maker/MeshHop/releases/latest/download/latest.json" > $APP_DIR/update-url   # updates come from GitHub releases
chmod 644 $APP_DIR/update-url
sed -n 's/^VERSION = "\(.*\)"/\1/p' "$SRC_DIR/meshhop.py" > $APP_DIR/VERSION
[ -d $APP_DIR/venv ] || python3 -m venv $APP_DIR/venv
$APP_DIR/venv/bin/pip install --upgrade pip
$APP_DIR/venv/bin/pip install --upgrade meshcore
# let the venv use Debian's pygame (built against the Pi's SDL/GLES)
SITE=$($APP_DIR/venv/bin/python3 -c 'import site; print(site.getsitepackages()[0])')
echo /usr/lib/python3/dist-packages > "$SITE/system-dist.pth"
[ -f /etc/meshhop.conf ] || install -m 644 "$SRC_DIR/meshhop.conf" /etc/meshhop.conf
grep -q '^[[:space:]]*ui[[:space:]]*=' /etc/meshhop.conf || printf '\n# Interface at boot: dashboard (graphical) or classic (text). /ui in either one switches.\nui = dashboard\n' >> /etc/meshhop.conf
sed -i "s/^[[:space:]]*ui[[:space:]]*=.*/ui = $UI/" /etc/meshhop.conf
rm -f $DATA_DIR/ui   # the installer's choice wins over an earlier /ui switch

# ------------------------------------------------------------- udev name ---
say "Adding /dev/meshradio name for the radio"
cat > /etc/udev/rules.d/99-meshradio.rules <<'EOF'
# MeshCore radios -> /dev/meshradio: ESP32 native USB (Heltec V3/V4...), nRF52 (RAK4631/WisMesh,
# T-Echo: 239a; Nordic 1915), Seeed (2886) and common USB-serial bridges
SUBSYSTEM=="tty", ATTRS{idVendor}=="303a", SYMLINK+="meshradio", GROUP="dialout", MODE="0660"
SUBSYSTEM=="tty", ATTRS{idVendor}=="239a", SYMLINK+="meshradio", GROUP="dialout", MODE="0660"
SUBSYSTEM=="tty", ATTRS{idVendor}=="2886", SYMLINK+="meshradio", GROUP="dialout", MODE="0660"
SUBSYSTEM=="tty", ATTRS{idVendor}=="1915", SYMLINK+="meshradio", GROUP="dialout", MODE="0660"
SUBSYSTEM=="tty", ATTRS{idVendor}=="10c4", ATTRS{idProduct}=="ea60", SYMLINK+="meshradio", GROUP="dialout", MODE="0660"
SUBSYSTEM=="tty", ATTRS{idVendor}=="1a86", SYMLINK+="meshradio", GROUP="dialout", MODE="0660"
EOF
udevadm control --reload-rules && udevadm trigger --subsystem-match=tty || true

# ------------------------------------------------------ service on tty1 ---
say "Making MeshHop the only thing on screen at boot (tty1)"
cat > "$UNIT" <<EOF
[Unit]
Description=MeshHop MeshCore messaging terminal
After=systemd-user-sessions.service systemd-udev-settle.service
Conflicts=getty@tty1.service
Before=getty.target

[Service]
User=$SVC_USER
Group=$SVC_USER
SupplementaryGroups=dialout tty video input render systemd-journal adm audio
PAMName=login
WorkingDirectory=$DATA_DIR
Environment=TERM=linux LANG=C.UTF-8 LC_ALL=C.UTF-8 PYTHONUNBUFFERED=1 ESCDELAY=25
Environment=SDL_VIDEODRIVER=kmsdrm SDL_RENDER_DRIVER=opengles2 PYGAME_HIDE_SUPPORT_PROMPT=1
ExecStart=$APP_DIR/meshhop-launch
StandardInput=tty-force
StandardOutput=tty
StandardError=journal
TTYPath=/dev/tty1
TTYReset=yes
TTYVHangup=yes
TTYVTDisallocate=yes
Restart=always
RestartSec=2
Nice=-5

[Install]
WantedBy=multi-user.target
EOF

cat > /etc/sudoers.d/meshhop <<EOF
$SVC_USER ALL=(root) NOPASSWD: /usr/bin/systemctl poweroff, /usr/bin/systemctl reboot, /usr/bin/systemctl start getty@tty1.service
$SVC_USER ALL=(root) NOPASSWD: $APP_DIR/meshhop-update install, $APP_DIR/meshhop-update usb, $APP_DIR/meshhop-update rollback
$SVC_USER ALL=(root) NOPASSWD: $APP_DIR/meshhop-update away *
$SVC_USER ALL=(root) NOPASSWD: $APP_DIR/meshhop-update screen *
$SVC_USER ALL=(root) NOPASSWD: $APP_DIR/meshhop-update wifi *
$SVC_USER ALL=(root) NOPASSWD: $APP_DIR/meshhop-update flash *
EOF
chmod 440 /etc/sudoers.d/meshhop
visudo -cf /etc/sudoers.d/meshhop

systemctl daemon-reload
systemctl disable getty@tty1.service 2>/dev/null || true
systemctl enable "$(basename "$UNIT")"
systemctl set-default multi-user.target

# --------------------------------------------------------- slim the boot ---
say "Turning off services a messaging terminal doesn't need"
SERVICES="avahi-daemon.service avahi-daemon.socket triggerhappy.service triggerhappy.socket
ModemManager.service cups.service cups-browsed.service cups.socket
apt-daily.timer apt-daily-upgrade.timer man-db.timer e2scrub_reap.service e2scrub_all.timer
dphys-swapfile.service rpi-eeprom-update.service udisks2.service packagekit.service colord.service
lightdm.service NetworkManager-wait-online.service systemd-networkd-wait-online.service
glamor-test.service rp1-test.service sshswitch.service"
[ $KEEP_BT = 0 ] && SERVICES="$SERVICES bluetooth.service hciuart.service"
if [ $OFFLINE = 1 ]; then
  SERVICES="$SERVICES NetworkManager.service wpa_supplicant.service dhcpcd.service ssh.service rpi-connect-signin.service"
fi
for s in $SERVICES; do
  if systemctl list-unit-files "$s" >/dev/null 2>&1 && systemctl list-unit-files "$s" | grep -q "$s"; then
    systemctl disable "$s" >/dev/null 2>&1 || true
    systemctl stop "$s" >/dev/null 2>&1 || true   # (no-op when building an SD image)
    echo "  off: $s"
  fi
done

# keep a small log on the SD card so a problem report can show what happened before a freeze or power loss
mkdir -p /etc/systemd/journald.conf.d /var/log/journal
printf '[Journal]\nStorage=persistent\nSystemMaxUse=24M\nSyncIntervalSec=30s\n' > /etc/systemd/journald.conf.d/meshhop.conf

# ----------------------------------------------------------- boot files ---
say "Quiet, fast boot ($BOOT)"
sed -i '/# --- meshterm begin ---/,/# --- meshterm end ---/d' $CONFIG
{
  echo "# --- meshterm begin ---"
  echo "disable_splash=1"
  echo "boot_delay=0"
  echo "avoid_warnings=1"
  echo "camera_auto_detect=0"
  [ $KEEP_BT = 0 ] && echo "dtoverlay=disable-bt"
  [ $OFFLINE = 1 ] && echo "dtoverlay=disable-wifi"
  echo "# --- meshterm end ---"
} >> $CONFIG

[ -f $CMDLINE.meshterm-bak ] || cp $CMDLINE $CMDLINE.meshterm-bak
LINE="$(head -n1 $CMDLINE)"
LINE="$(echo "$LINE" | sed -E 's/console=tty1/console=tty3/')"
for opt in quiet loglevel=3 logo.nologo vt.global_cursor_default=0 consoleblank=0 systemd.show_status=false rd.udev.log_level=3 dwc_otg.fiq_fsm_enable=0; do
  key="${opt%%=*}"
  echo "$LINE" | grep -qE "(^| )$key(=| |$)" || LINE="$LINE $opt"
done
echo "$LINE" > $CMDLINE

# ---------------------------------------------------------------- font ---
if [ -n "$FONT" ] && [ "$FONT" != "default" ]; then
  say "Console font Terminus $FONT"
  sed -i -E "s/^CODESET=.*/CODESET=\"guess\"/; s/^FONTFACE=.*/FONTFACE=\"Terminus\"/; s/^FONTSIZE=.*/FONTSIZE=\"$FONT\"/" /etc/default/console-setup
  setupcon --save-only 2>/dev/null || true
fi

# ------------------------------------------------------------ read-only ---
if [ $READONLY = 1 ]; then
  say "Enabling read-only overlay root"
  raspi-config nonint do_overlayfs 0 || echo "  (overlay setup failed - enable it in raspi-config > Performance)"
fi

say "Done!"
cat <<EOF
Plug the Heltec V4 (MeshCore *Companion Radio USB* firmware) into the Pi and reboot:
    sudo reboot
The Pi will boot straight into MeshHop on the screen.
  - Settings:  /etc/meshhop.conf
  - Log:       $DATA_DIR/meshhop.log
  - Interface: $UI  (type /ui classic or /ui dashboard to switch; it remembers)
  - Dashboard: F1-F6 screens, mouse works everywhere, F12 saves a screenshot
  - Classic: F10 > X exits to a normal login; 'sudo systemctl start meshhop' brings it back.
EOF

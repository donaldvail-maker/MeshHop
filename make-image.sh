#!/bin/bash
# Builds a ready-to-flash MeshTerm SD card image from the official Raspberry Pi OS Lite (64-bit).
# Run this ON a 64-bit Raspberry Pi (Pi 3/4/5) with ~8 GB free, from inside the meshterm folder:
#
#   sudo ./make-image.sh                    -> meshterm-YYYY-MM-DD.img.xz (dashboard at boot)
#   sudo ./make-image.sh --ui classic       -> boots the text interface instead
#   sudo ./make-image.sh --base file.img.xz -> use an already-downloaded Pi OS Lite image
#
# The image boots straight into MeshTerm with no setup screens. Flash it with Raspberry Pi Imager
# ("Use custom"); Imager's OS customisation (Wi-Fi, user + password, SSH) still works if you want
# network access for maintenance - it's optional, MeshTerm itself needs no user account.
set -euo pipefail

SRC_DIR="$(cd "$(dirname "$0")" && pwd)"
OUT_DIR="$(pwd)"
UI=dashboard; BASE=""; TZONE="America/Los_Angeles"; KBD="us"; GROW_MB=1536
while [ $# -gt 0 ]; do
  case "$1" in
    --ui) UI="$2"; shift ;;
    --base) BASE="$2"; shift ;;
    --timezone) TZONE="$2"; shift ;;
    --keyboard) KBD="$2"; shift ;;
    *) echo "Unknown option $1"; exit 1 ;;
  esac
  shift
done
[ "$(id -u)" = 0 ] || { echo "Run with sudo"; exit 1; }
[ "$(uname -m)" = aarch64 ] || { echo "Run this on a 64-bit Raspberry Pi OS (aarch64)"; exit 1; }

say() { echo -e "\n\033[1;35m### $*\033[0m"; }
WORK=$(mktemp -d /var/tmp/meshimg.XXXX)
MNT=$WORK/root
LOOP=""
cleanup() {
  set +e
  for m in boot/firmware dev/pts dev proc sys run; do mountpoint -q "$MNT/$m" && umount -l "$MNT/$m"; done
  mountpoint -q "$MNT" && umount -l "$MNT"
  [ -n "$LOOP" ] && losetup -d "$LOOP"
}
trap cleanup EXIT

# ------------------------------------------------------------- base image ---
if [ -z "$BASE" ]; then
  say "Downloading the latest Raspberry Pi OS Lite (64-bit)"
  URL=$(curl -sI https://downloads.raspberrypi.com/raspios_lite_arm64_latest | sed -n 's/^location: //Ip' | tr -d '\r')
  BASE=$WORK/base.img.xz
  curl -fSL -o "$BASE" "$URL"
  want=$(curl -fsSL "$URL.sha256" | cut -d' ' -f1)
  echo "$want  $BASE" | sha256sum -c -
fi
say "Unpacking $(basename "$BASE")"
IMG=$WORK/meshterm.img
xz -dc -T0 "$BASE" > "$IMG"
truncate -s +${GROW_MB}M "$IMG"
parted -s "$IMG" resizepart 2 100%
LOOP=$(losetup -fP --show "$IMG")
e2fsck -pf ${LOOP}p2 >/dev/null || true
resize2fs ${LOOP}p2 >/dev/null
mkdir -p "$MNT"
mount ${LOOP}p2 "$MNT"
mount ${LOOP}p1 "$MNT/boot/firmware"
for m in proc sys dev dev/pts run; do mount --bind /$m "$MNT/$m"; done

# chroot housekeeping: DNS, and don't start services inside the image
cp -L /etc/resolv.conf "$MNT/tmp/resolv.conf.host"
mv "$MNT/etc/resolv.conf" "$MNT/etc/resolv.conf.meshimg" 2>/dev/null || true
cp "$MNT/tmp/resolv.conf.host" "$MNT/etc/resolv.conf"
printf '#!/bin/sh\nexit 101\n' > "$MNT/usr/sbin/policy-rc.d"; chmod 755 "$MNT/usr/sbin/policy-rc.d"

# ---------------------------------------------------------------- install ---
say "Running the MeshTerm installer inside the image"
mkdir -p "$MNT/tmp/meshterm"
for f in install.sh meshterm.py meshdash.py meshlite.py mapdl.py vncsrv.py mapdata.py webui.py bugreport.py report-url meshterm-launch meshterm-update update-key.pub update-url \
         meshterm.conf README.md CHANGELOG.json apple-touch-icon.png icon-192.png icon-512.png favicon.png; do
  [ -f "$SRC_DIR/$f" ] && cp "$SRC_DIR/$f" "$MNT/tmp/meshterm/"
done
chroot "$MNT" /bin/bash /tmp/meshterm/install.sh --ui "$UI"

# ----------------------------------------------------- image-only tweaks ---
say "Image tweaks: no first-boot user prompt, keyboard $KBD, time zone $TZONE"
# Pi OS asks for a username on first boot unless Imager set one. MeshTerm doesn't need a login,
# so skip that dialog (Imager customisation via cloud-init still creates a user if you ask it to).
chroot "$MNT" systemctl disable userconfig.service >/dev/null 2>&1 || true
chroot "$MNT" systemctl mask userconfig.service >/dev/null 2>&1 || true
sed -i "s/^XKBLAYOUT=.*/XKBLAYOUT=\"$KBD\"/" "$MNT/etc/default/keyboard"
chroot "$MNT" setupcon --save-only >/dev/null 2>&1 || true
ln -sf "/usr/share/zoneinfo/$TZONE" "$MNT/etc/localtime"
echo "$TZONE" > "$MNT/etc/timezone"
mkdir -p "$MNT/var/lib/meshterm/tiles"
chroot "$MNT" chown -R meshterm:meshterm /var/lib/meshterm
cp "$SRC_DIR/README.md" "$MNT/boot/firmware/MESHTERM-README.md"

# ---------------------------------------------------------------- tidy up ---
say "Cleaning up"
chroot "$MNT" apt-get clean
rm -rf "$MNT/tmp/meshterm" "$MNT/tmp/resolv.conf.host" "$MNT/usr/sbin/policy-rc.d" \
       "$MNT"/var/lib/apt/lists/* "$MNT"/root/.cache "$MNT"/var/log/*.log
rm -f "$MNT/etc/resolv.conf"
[ -e "$MNT/etc/resolv.conf.meshimg" ] || [ -L "$MNT/etc/resolv.conf.meshimg" ] && mv "$MNT/etc/resolv.conf.meshimg" "$MNT/etc/resolv.conf"
rm -f "$MNT/etc/machine-id"; touch "$MNT/etc/machine-id"   # each card gets its own id on first boot
# zero free space so the image compresses well
dd if=/dev/zero of="$MNT/zero.fill" bs=4M status=none 2>/dev/null || true; rm -f "$MNT/zero.fill"
sync
cleanup; LOOP=""
trap - EXIT

say "Compressing (this takes a few minutes)"
OUT="$OUT_DIR/meshterm-$(date +%F).img.xz"
xz -T0 -6 -c "$IMG" > "$OUT"
sha256sum "$OUT" | sed "s|$OUT_DIR/||" > "$OUT.sha256"
rm -rf "$WORK"
echo
echo "Done: $OUT ($(du -h "$OUT" | cut -f1))"
echo "Flash it with Raspberry Pi Imager > Choose OS > Use custom, or balenaEtcher."

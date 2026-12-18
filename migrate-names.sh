#!/bin/sh
# One-time move of an installed "meshterm" MeshHop to the new names. Run by post_install.sh (updates) and install.sh.
# Safe to run again; does nothing on a fresh Pi or one that was already moved.
#
# It runs while the app is running (an update is started from inside the app), so it NEVER stops anything:
#   - /opt/meshterm, /var/lib/meshterm and /etc/meshterm.conf are moved to the meshhop names, with a symlink left at
#     the old path (so processes that are still running, and anything using the old paths, keep working);
#   - the systemd unit keeps its name meshterm.service (renaming it would orphan the running copy); meshhop.service is
#     an alias to it, so `systemctl restart meshhop.service` works;
#   - the service user/group stay "meshterm" (a user can't be renamed while its processes run). Fresh installs use "meshhop".
# The previous-version backup is dropped, because it can't be rolled back to under the new names.
set -u
log() { echo "migrate-names: $*"; }

[ -d /opt/meshterm ] && [ ! -L /opt/meshterm ] || exit 0
for d in /opt/meshterm /var/lib/meshterm; do
    if mountpoint -q "$d" 2>/dev/null; then log "$d is a mount point; leaving the old names in place"; exit 0; fi
done
# A Pi that took the alias-only 1.8.186/1.8.187 has /opt/meshhop, /var/lib/meshhop and /etc/meshhop.conf as symlinks to the old
# paths: drop those aliases so the real move below can happen.
for pair in /opt/meshhop:/opt/meshterm /var/lib/meshhop:/var/lib/meshterm /etc/meshhop.conf:/etc/meshterm.conf; do
    n=${pair%%:*}; o=${pair##*:}
    if [ -L "$n" ] && [ -e "$o" ] && [ ! -L "$o" ] && [ "$(readlink -f "$n")" = "$(readlink -f "$o")" ]; then rm -f "$n"; fi
done
[ ! -e /opt/meshhop ] || exit 0

mv_link() {   # mv_link OLD NEW: move OLD to NEW and leave OLD as a symlink to it
    [ -e "$1" ] && [ ! -L "$1" ] && [ ! -e "$2" ] || return 0
    mv "$1" "$2" && ln -s "$2" "$1" && log "moved $1 -> $2"
}

mv_link /opt/meshterm /opt/meshhop
mv_link /var/lib/meshterm /var/lib/meshhop
mv_link /etc/meshterm.conf /etc/meshhop.conf
[ -f /etc/systemd/journald.conf.d/meshterm.conf ] && [ ! -e /etc/systemd/journald.conf.d/meshhop.conf ] &&
    mv /etc/systemd/journald.conf.d/meshterm.conf /etc/systemd/journald.conf.d/meshhop.conf
for f in meshterm.log meshterm.log.1; do
    [ -f "/var/lib/meshhop/$f" ] && [ ! -e "/var/lib/meshhop/meshhop${f#meshterm}" ] && mv "/var/lib/meshhop/$f" "/var/lib/meshhop/meshhop${f#meshterm}"
done

# the old file names: the updater drops the new ones in next to them. Old entry points become tiny wrappers (a still-running
# old app and the old sudo rules call them); the old program file and the rollback copy go.
A=/opt/meshhop
rm -f "$A/meshterm.py" "$A/meshterm.pyc" && rm -rf "$A/prev"
printf '#!/bin/sh\nexec /opt/meshhop/meshhop-launch "$@"\n' > "$A/meshterm-launch"
printf '#!/bin/sh\nexec /opt/meshhop/meshhop-update "$@"\n' > "$A/meshterm-update"
chmod 755 "$A/meshterm-launch" "$A/meshterm-update"

# /usr/local/bin/meshhop-update and -launch (added by 1.8.186/1.8.187 as links to the old names) now point at the real files
for t in update launch; do l=/usr/local/bin/meshhop-$t; [ -L "$l" ] && ln -sfn /opt/meshhop/meshhop-$t "$l"; done

# systemd: edit the existing unit in place (a running service is not touched), and make meshhop.service an alias
U=/etc/systemd/system/meshterm.service
if [ -f "$U" ] && [ ! -L "$U" ]; then
    sed -i 's#/opt/meshterm/meshterm-launch#/opt/meshhop/meshhop-launch#; s#/var/lib/meshterm#/var/lib/meshhop#; s#/opt/meshterm#/opt/meshhop#g' "$U"
    [ -e /etc/systemd/system/meshhop.service ] || ln -s meshterm.service /etc/systemd/system/meshhop.service
    systemctl daemon-reload 2>/dev/null || true
fi

# sudo rules: new file with both the new and the old command paths (a still-running old app uses the old ones)
SVC=meshterm; id meshhop >/dev/null 2>&1 && SVC=meshhop
NEW=/tmp/meshhop-sudoers.new
{
    echo "$SVC ALL=(root) NOPASSWD: /usr/bin/systemctl poweroff, /usr/bin/systemctl reboot, /usr/bin/systemctl start getty@tty1.service"
    for dir in /opt/meshhop/meshhop-update /opt/meshterm/meshterm-update; do
        echo "$SVC ALL=(root) NOPASSWD: $dir install, $dir usb, $dir rollback"
        for sub in away screen wifi flash; do echo "$SVC ALL=(root) NOPASSWD: $dir $sub *"; done
    done
} > "$NEW"
if visudo -cf "$NEW" >/dev/null 2>&1; then
    install -m 440 "$NEW" /etc/sudoers.d/meshhop && rm -f /etc/sudoers.d/meshterm && log "sudo rules rewritten"
else
    log "sudo rules check failed; keeping the old file"
fi
rm -f "$NEW"

# the launcher's app entry (if this Pi uses the BandWagon launcher): point it at the new start script
for m in /opt/apps/*/app.json; do
    [ -f "$m" ] && grep -q '/opt/meshterm/' "$m" && sed -i 's#/opt/meshterm/meshterm-launch#/opt/meshhop/meshhop-launch#g; s#/opt/meshterm/#/opt/meshhop/#g' "$m" && log "updated $m"
done
touch /var/lib/meshhop/migrated-from-meshterm
exit 0

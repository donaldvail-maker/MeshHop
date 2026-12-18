#!/usr/bin/python3
"""Publish a MeshHop update (run on the build Pi, in the meshhop folder).

    ./publish-update.py                      (release notes come from CHANGELOG.json)
    ./publish-update.py --notes "Summary" --detail "Change 1" --detail "Change 2"

Packs the app files, signs the update with ~/.meshhop-signing/update-key.pem, uploads it to
Google Drive (gdrive:MeshHop/updates, via rclone) and writes meshhop-update-<version>.mtu for
installing from a USB stick. The version comes from VERSION = "..." in meshhop.py - bump it first.
"""
import argparse
import base64
import datetime
import hashlib
import io
import json
import os
import re
import subprocess
import shutil
import sys
import tarfile
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
KEY = os.path.expanduser("~/.meshhop-signing/update-key.pem")
def _drive_folder(sub):
    """gdrive:MeshHop/<sub>, or the old gdrive:MeshTerm/<sub> until the Drive folder has been renamed."""
    import subprocess
    try:
        out = subprocess.run(["rclone", "lsf", "--dirs-only", "gdrive:"], capture_output=True, text=True, timeout=60).stdout.split()
    except (OSError, subprocess.SubprocessError):
        out = []
    return "gdrive:%s/%s" % ("MeshTerm" if "MeshTerm/" in out and "MeshHop/" not in out else "MeshHop", sub)


REMOTE = _drive_folder("updates")
FILES = {"meshhop.py": "755", "meshdash.py": "644", "meshlite.py": "644", "mapdl.py": "644", "meshhop-launch": "755", "meshhop-update": "755",
         "mapdata.py": "644", "webui.py": "644", "remoteapi.py": "644", "bugreport.py": "644", "update-url": "644",
         "report-url": "644", "custom-fw-url": "644", "migrate-names.sh": "755", "CHANGELOG.json": "644",
         "apple-touch-icon.png": "644", "icon-192.png": "644", "icon-512.png": "644", "favicon.png": "644"}
APT = ["python3-pygame", "libegl1", "libegl-mesa0", "libgles2", "libgl1-mesa-dri", "fonts-dejavu-core",
       "fonts-noto-core", "fonts-noto-color-emoji", "python3-qrcode", "openssl"]


def rclone(*args, capture=False):
    return subprocess.run(["timeout", "300", "rclone", *args], check=True, capture_output=capture, text=True)


def drive_id(name):
    r = rclone("lsjson", REMOTE, capture=True)
    for d in json.loads(r.stdout):
        if d["Name"] == name:
            return d["ID"]
    sys.exit(f"{name} not found on Drive after upload")


def sign(data: bytes) -> bytes:
    with tempfile.TemporaryDirectory() as td:
        m, s = os.path.join(td, "m"), os.path.join(td, "s")
        open(m, "wb").write(data)
        subprocess.run(["openssl", "pkeyutl", "-sign", "-rawin", "-inkey", KEY, "-in", m, "-out", s], check=True)
        return open(s, "rb").read()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--notes", default="", help="one-line summary (default: from CHANGELOG.json)")
    ap.add_argument("--detail", action="append", default=[], help="a detailed change (repeat for each)")
    ap.add_argument("--no-upload", action="store_true", help="only build the USB file")
    a = ap.parse_args()
    src = open(os.path.join(HERE, "meshhop.py")).read()
    version = re.search(r'^VERSION = "([^"]+)"', src, re.M).group(1)
    # release notes: every version's notes and detailed changes, newest first. Write them in
    # CHANGELOG.json before publishing (or use --notes / --detail); they ship with the update.
    cpath = os.path.join(HERE, "CHANGELOG.json")
    try:
        changes = json.load(open(cpath))
    except (OSError, ValueError):
        changes = []
    entry = next((c for c in changes if c["version"] == version), None) or {"version": version}
    entry["date"] = entry.get("date") or datetime.date.today().isoformat()
    if a.notes:
        entry["notes"] = a.notes
    if a.detail:
        entry["details"] = a.detail
    if not entry.get("notes"):
        sys.exit(f"No release notes for {version}: add it to CHANGELOG.json or use --notes")
    changes = [c for c in changes if c["version"] != version] + [entry]
    changes.sort(key=lambda c: tuple(int(x) for x in re.findall(r"\d+", c["version"])), reverse=True)
    with open(cpath, "w") as f:
        json.dump(changes, f, indent=1, ensure_ascii=False)
    # older MeshHops only show this one text: a summary of the latest few versions
    def _txt(n):
        return " ".join(str(x) for x in n) if isinstance(n, list) else str(n)
    notes = "   ".join(f"{c['version']}: {_txt(c['notes'])}" for c in changes[:6])
    files, buf = {}, io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, mode in FILES.items():
            p = os.path.join(HERE, name)
            if not os.path.exists(p):
                continue
            data = open(p, "rb").read()
            files[name] = {"sha256": hashlib.sha256(data).hexdigest(), "mode": mode}
            tf.add(p, arcname=name)
        hook = os.path.join(HERE, "post_install.sh")
        if os.path.exists(hook):
            tf.add(hook, arcname="post_install.sh")
        fl = json.dumps(files, indent=1).encode()
        ti = tarfile.TarInfo("files.json")
        ti.size = len(fl)
        tf.addfile(ti, io.BytesIO(fl))
    bundle = buf.getvalue()
    dist = os.path.join(HERE, "dist")
    os.makedirs(dist, exist_ok=True)
    bpath = os.path.join(dist, "meshhop-update.tar.gz")
    open(bpath, "wb").write(bundle)
    bundle_url = ""
    if not a.no_upload:
        print(f"Uploading version {version} ({len(bundle) // 1024} KB)...")
        rclone("copyto", bpath, f"{REMOTE}/meshhop-update.tar.gz")
        bundle_url = ("https://drive.usercontent.google.com/download?id=" + drive_id("meshhop-update.tar.gz") +
                      "&export=download&confirm=t")
    manifest = json.dumps({"version": version, "date": datetime.date.today().isoformat(), "notes": notes,
                           "changes": changes[:30],
                           "bundle_url": bundle_url, "bundle_sha256": hashlib.sha256(bundle).hexdigest(),
                           "bundle_size": len(bundle), "apt": APT})
    index = json.dumps({"manifest": manifest, "sig": base64.b64encode(sign(manifest.encode())).decode()}).encode()
    ipath = os.path.join(dist, "latest.json")
    open(ipath, "wb").write(index)
    usb = os.path.join(dist, f"meshhop-update-{version}.mtu")
    with tarfile.open(usb, "w") as tf:
        tf.add(ipath, arcname="latest.json")
        tf.add(bpath, arcname="bundle.tar.gz")
    shutil.copyfile(usb, os.path.join(dist, f"meshterm-update-{version}.mtu"))      # old name: Pis not updated yet look for it on USB
    if not a.no_upload:
        rclone("copyto", ipath, f"{REMOTE}/latest.json")
        rclone("copyto", usb, f"{REMOTE}/meshhop-update-{version}.mtu")
        rclone("copyto", usb, f"{REMOTE}/meshterm-update-{version}.mtu")      # same file under the old name, for Pis not updated yet
        print(f"Published {version}. Pis will see it at their next check (or System > Check now).")
    print(f"USB update file: {usb}")


if __name__ == "__main__":
    main()

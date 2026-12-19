#!/usr/bin/python3
"""One-time install of the Launcher and BandWagon auto-updaters on a Pi that has those apps but not their updaters yet.

Run as root by post_install.sh after every MeshHop update (it does nothing once the updaters are there, or on a Pi
without the launcher, so MeshHop-only Pis are left alone). It downloads the newest public release of the app, checks its
.sha256, and runs the release's own install.sh, which installs the nightly updater and its timer. Never fails the caller.

    bootstrap-updaters.py [--dry-run]     --dry-run: say what it would do, change nothing
"""
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import tarfile
import tempfile
import urllib.request

UA = "MeshHop-bootstrap/1"
# (name, repo, release asset prefix, folder inside the release, updater it installs, does this Pi have the app?)
APPS = [
    ("Launcher", "donaldvail-maker/Launcher", "launcher", "launcher", "/usr/local/sbin/bandwagon-launcher-update",
     lambda: os.path.isfile("/opt/bandwagon-launcher/launcher.py")),
    ("BandWagon", "donaldvail-maker/BandWagon", "bandwagon", "sdr", "/usr/local/sbin/bandwagon-update",
     lambda: os.path.isfile("/opt/apps/sdr/sdr_main.py")),
]


def log(*a):
    print("[bootstrap-updaters]", *a, flush=True)


def get(url, timeout=60):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def user_exists(name):
    return subprocess.run(["id", name], capture_output=True).returncode == 0


def release_files(repo, prefix):
    rel = json.loads(get("https://api.github.com/repos/%s/releases/latest" % repo))
    ver = rel.get("tag_name", "").lstrip("v")
    if not re.match(r"^\d+\.\d+\.\d+$", ver):
        raise OSError("odd release tag %r" % rel.get("tag_name"))
    urls = {a["name"]: a["browser_download_url"] for a in rel.get("assets", [])}
    tgz, sha = "%s-%s.tar.gz" % (prefix, ver), "%s-%s.tar.gz.sha256" % (prefix, ver)
    if tgz not in urls or sha not in urls:
        raise OSError("release %s has no %s and .sha256" % (ver, tgz))
    return ver, urls[tgz], urls[sha]


def install(name, repo, prefix, sub, dry):
    ver, tgz_url, sha_url = release_files(repo, prefix)
    log("%s: installing release %s" % (name, ver))
    if dry:
        return True
    data = get(tgz_url, timeout=300)
    want = get(sha_url).decode().split()[0].lower()
    if hashlib.sha256(data).hexdigest() != want:
        raise OSError("checksum mismatch")
    with tempfile.TemporaryDirectory() as td:
        root = os.path.realpath(td)
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tf:
            for m in tf.getmembers():
                t = os.path.realpath(os.path.join(td, m.name))
                if not (t == root or t.startswith(root + os.sep)) or m.issym() or m.islnk() or m.isdev():
                    raise OSError("unsafe entry %s" % m.name)
            tf.extractall(td, filter="data")
        sh = os.path.join(td, sub, "install.sh")
        if not os.path.isfile(sh):
            raise OSError("release has no %s/install.sh" % sub)
        r = subprocess.run(["/bin/sh", sh], capture_output=True, text=True, timeout=900)
        for ln in (r.stdout + r.stderr).strip().splitlines()[-4:]:
            log("  install:", ln)
        return r.returncode == 0


def main(argv):
    dry = "--dry-run" in argv
    if os.geteuid() != 0 and not dry:
        log("needs root")
        return 0
    if not user_exists("bandwagon"):
        log("no launcher migrated to the bandwagon names here: nothing to do")
        return 0
    for name, repo, prefix, sub, updater, present in APPS:
        try:
            if present() and not os.path.exists(updater):
                ok = install(name, repo, prefix, sub, dry)
                log("%s: %s" % (name, "done" if ok else "install failed (will try again at the next MeshHop update)"))
            else:
                log("%s: %s" % (name, "updater already installed" if present() else "not on this Pi"))
        except Exception as e:      # never let this break a MeshHop update
            log("%s: skipped (%s)" % (name, e))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

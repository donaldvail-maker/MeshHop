#!/usr/bin/env python3
"""Runs on testpi: listens for MeshHop problem reports on the ntfy topic, saves each one to
~/meshhop-reports and copies it to Google Drive (gdrive:MeshHop/reports).

ntfy.sh keeps messages 12 h and attachments 3 h, so this catches up after short outages.
"""
import json
import os
import subprocess
import sys
import time
import urllib.request

HOME = os.path.expanduser("~")
# this Pi's old folder names (before the rename) are still used until they've been moved
DEV = os.path.join(HOME, "meshhop") if os.path.isdir(os.path.join(HOME, "meshhop")) else os.path.join(HOME, "meshterm")
URL = open(os.path.join(DEV, "report-url")).read().strip()
OUT = os.path.join(HOME, "meshhop-reports")
if not os.path.exists(OUT) and os.path.isdir(os.path.join(HOME, "meshterm-reports")):
    os.rename(os.path.join(HOME, "meshterm-reports"), OUT)      # keeps .last-id
STATE = os.path.join(OUT, ".last-id")
ALERT_FILE = os.path.join(DEV, "alert-url")   # ntfy topic the developer's phone subscribes to
os.makedirs(OUT, exist_ok=True)


def _drive_root():
    """gdrive:MeshHop, or the old gdrive:MeshTerm until the Drive folder has been renamed."""
    try:
        out = subprocess.run(["rclone", "lsf", "--dirs-only", "gdrive:"], capture_output=True, text=True, timeout=60).stdout.split()
    except (OSError, subprocess.SubprocessError):
        out = []
    return "gdrive:MeshTerm" if "MeshTerm/" in out and "MeshHop/" not in out else "gdrive:MeshHop"


def log(m):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), m, flush=True)


def alert(title, body, request):
    """Push a short notification to the developer's phone (ntfy app) for each new request or report."""
    try:
        url = open(ALERT_FILE).read().strip()
    except OSError:
        return
    req = urllib.request.Request(url, data=body[:1500].encode(), method="POST", headers={
        "Title": title.encode("ascii", "replace").decode(),
        "Tags": "bulb" if request else "warning",
        "Priority": "high"})
    try:
        urllib.request.urlopen(req, timeout=30).read()
    except Exception as e:
        log(f"alert failed: {e!r}")


def handle(ev):
    att = ev.get("attachment") or {}
    name = os.path.basename(att.get("name") or f"report-{ev['id']}.txt")
    path = os.path.join(OUT, name)
    if att.get("url") and not os.path.exists(path):
        try:
            with urllib.request.urlopen(att["url"], timeout=60) as r, open(path + ".tmp", "wb") as f:
                f.write(r.read())
            os.replace(path + ".tmp", path)
        except Exception as e:
            log(f"download failed {name}: {e}")
            return
    elif not att.get("url"):
        with open(path, "w") as f:
            f.write(ev.get("message", ""))
    if name.lower().endswith((".jpg", ".png")):          # a screenshot sent with a report: copy it, no extra alert
        r = subprocess.run(["rclone", "copy", path, _drive_root() + "/reports", "--retries", "5", "--timeout", "60s", "--contimeout", "20s"],
                           capture_output=True, text=True, timeout=600)
        log(f"saved screenshot {name}" + ("" if r.returncode == 0 else f" (Drive copy failed: {r.stderr.strip()[-200:]})"))
        return
    note = os.path.join(OUT, name + ".info.txt")
    with open(note, "w") as f:
        f.write(f"{ev.get('title', '')}\n{ev.get('message', '')}\nreceived {time.ctime(ev.get('time', 0))}\n")
    folder = "requests" if "feature request" in (ev.get("title") or "").lower() else "reports"
    request = folder == "requests"                       # phone alert first, before the slower Drive copy
    who = (ev.get("title") or "").split(" from ", 1)[-1] if " from " in (ev.get("title") or "") else "a MeshHop"
    text = ev.get("message", "") if request else (ev.get("message", "") or "") + "\n(full report saved on testpi)"
    alert(("New feature request from " if request else "Problem report from ") + who, text, request)
    r = subprocess.run(["rclone", "copy", path, f"{_drive_root()}/{folder}", "--retries", "5", "--timeout", "60s", "--contimeout", "20s"],
                       capture_output=True, text=True, timeout=600)
    log(f"saved {name} -> {folder}" + ("" if r.returncode == 0 else f" (Drive copy failed: {r.stderr.strip()[-200:]})"))
    # also a trimmed, scrubbed copy in the private developer repo (best effort; never blocks or fails the report)
    tool = os.path.join(HOME, "bandwagon", "tools", "report-to-git.py")
    if not os.path.exists(tool):
        tool = os.path.join(HOME, "sdrterm", "tools", "report-to-git.py")      # clone folder before the rename
    if os.path.exists(tool):
        try:
            g = subprocess.run([sys.executable, tool, "--kind", folder, path], capture_output=True, text=True, timeout=300)
            log("repo copy: " + ((g.stdout + g.stderr).strip()[-200:] or "done"))
        except Exception as e:
            log(f"repo copy failed: {e}")


def main():
    while True:
        try:
            since = open(STATE).read().strip()
        except OSError:
            since = "12h"
        try:
            with urllib.request.urlopen(f"{URL}/json?since={since}", timeout=330) as r:
                for line in r:
                    ev = json.loads(line)
                    if ev.get("event") != "message":
                        continue
                    handle(ev)
                    with open(STATE, "w") as f:
                        f.write(ev["id"])
        except Exception as e:
            log(f"stream: {e!r}")
            time.sleep(15)


if __name__ == "__main__":
    sys.exit(main())

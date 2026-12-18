#!/usr/bin/env python3
"""Publish your own radio firmware builds so every MeshHop Pi can flash them (Flasher tab > My custom firmware).

  ./publish-firmware.py --name "ACK reliability" --version v9 --notes "flood only" \\
        "RAK 3401 1W BLE=/path/firmware.zip" "RAK 4631=/path/other.zip"

Each "Label=file.zip" is the nRF52 update .zip (the one the MeshCore build makes next to the .uf2). The list is signed
with the same key as app updates, so a Pi only ever flashes firmware that you published.
Use --no-upload to only write dist/custom-fw.json (for testing)."""
import argparse
import base64
import datetime
import hashlib
import json
import os
import re
import subprocess
import sys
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
DL = "https://drive.usercontent.google.com/download?id={}&export=download&confirm=t"


def rclone(*args, capture=False):
    return subprocess.run(["timeout", "300", "rclone", *args], check=True, capture_output=capture, text=True)


def drive_id(name):
    for d in json.loads(rclone("lsjson", REMOTE, capture=True).stdout):
        if d["Name"] == name:
            return d["ID"]
    sys.exit(f"{name} not found on Drive after upload")


def sign(data: bytes) -> bytes:
    with tempfile.TemporaryDirectory() as td:
        m, s = os.path.join(td, "m"), os.path.join(td, "s")
        open(m, "wb").write(data)
        subprocess.run(["openssl", "pkeyutl", "-sign", "-rawin", "-inkey", KEY, "-in", m, "-out", s], check=True)
        return open(s, "rb").read()


def notes_for(text, n):
    """The release notes for build vN out of a README.txt: its 'vN ...' line plus indented lines under it.
    v1 is the base build, described in the README's 'What it adds' paragraph."""
    lines = text.splitlines()
    if n == 1:
        for i, ln in enumerate(lines):
            if ln.startswith("What it adds"):
                out = []
                for l2 in lines[i:]:
                    if not l2.strip() or l2.startswith("Not tested"):
                        break
                    out.append(l2.strip())
                return " ".join(out)
        return ""
    for i, ln in enumerate(lines):
        if re.match(rf"v{n}\b", ln):
            out = [re.sub(rf"^v{n}\s*(\([^)]*\))?:?\s*", "", ln).strip()]
            for l2 in lines[i + 1:]:
                if l2[:1] in (" ", "\t") and l2.strip():
                    out.append(l2.strip())
                else:
                    break
            return "\n".join(x for x in out if x)
    return ""


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("boards", nargs="*", help='"Label=path/to/firmware.zip"')
    ap.add_argument("--name", required=True)
    ap.add_argument("--version", required=True)
    ap.add_argument("--notes", default="")
    ap.add_argument("--no-upload", action="store_true")
    ap.add_argument("--notes-file", help="README.txt (local, or gdrive:folder/README.txt) with a 'vN: ...' section per build")
    ap.add_argument("--notes-only", action="store_true", help="keep the boards in dist/custom-fw.json, just redo their notes")
    a = ap.parse_args()
    boards = []
    for spec in a.boards:
        label, _, path = spec.partition("=")
        label, path = label.strip(), path.strip()
        if label and path.startswith("gdrive:"):
            # a file already on Drive: use it where it is (it must be shared as anyone-with-the-link)
            folder, _, fname = path.rpartition("/")
            ids = {d["Name"]: d["ID"] for d in json.loads(rclone("lsjson", folder, capture=True).stdout)}
            if fname not in ids:
                sys.exit(f"{path} not found on Drive")
            tmp = os.path.join(tempfile.gettempdir(), "fwdl-" + fname)
            rclone("copyto", path, tmp)
            data = open(tmp, "rb").read()
            os.remove(tmp)
            boards.append({"label": label, "name": fname, "url": DL.format(ids[fname]), "size": len(data),
                           "sha256": hashlib.sha256(data).hexdigest()})
            continue
        path = os.path.expanduser(path)
        if not label or not os.path.isfile(path) or not path.lower().endswith(".zip"):
            sys.exit(f"bad board spec {spec!r}: use Label=path/to/firmware.zip (or Label=gdrive:folder/file.zip)")
        data = open(path, "rb").read()
        fname = "fw-" + re.sub(r"[^A-Za-z0-9]+", "-", f"{label}-{a.version}").strip("-") + ".zip"
        url = ""
        if not a.no_upload:
            tmp = os.path.join(tempfile.gettempdir(), fname)
            open(tmp, "wb").write(data)
            print(f"Uploading {fname} ({len(data) // 1024} KB)...")
            rclone("copyto", tmp, f"{REMOTE}/{fname}")
            url = DL.format(drive_id(fname))
        boards.append({"label": label, "name": fname, "url": url, "size": len(data),
                       "sha256": hashlib.sha256(data).hexdigest()})
    if a.notes_only:
        old = json.load(open(os.path.join(HERE, "dist", "custom-fw.json")))
        boards = json.loads(old["manifest"])["boards"]
    if a.notes_file:
        text = (rclone("cat", a.notes_file, capture=True).stdout if a.notes_file.startswith("gdrive:")
                else open(os.path.expanduser(a.notes_file)).read())
        for b in boards:
            m = re.search(r"\bv(\d+)\s*$", b["label"])
            if m:
                b["notes"] = notes_for(text, int(m.group(1)))
    man = json.dumps({"name": a.name, "version": a.version, "date": datetime.date.today().isoformat(),
                      "notes": a.notes, "boards": boards})
    idx = json.dumps({"manifest": man, "sig": base64.b64encode(sign(man.encode())).decode()}).encode()
    os.makedirs(os.path.join(HERE, "dist"), exist_ok=True)
    path = os.path.join(HERE, "dist", "custom-fw.json")
    open(path, "wb").write(idx)
    if a.no_upload:
        print("Wrote", path)
        return
    rclone("copyto", path, f"{REMOTE}/custom-fw.json")
    url = DL.format(drive_id("custom-fw.json"))
    open(os.path.join(HERE, "custom-fw-url"), "w").write(url + "\n")     # shipped with the app by publish-update.py
    print("Published. Custom firmware list URL:", url)
    print("Run ./publish-update.py once so every Pi learns where the list is (only needed the first time).")


if __name__ == "__main__":
    main()

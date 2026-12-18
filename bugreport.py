"""MeshHop problem reports: gather logs and system details and send them to the developer.

Reports go to a private ntfy.sh topic (push notification with the report attached).
Nothing private is included: no message history, no passwords, no keys.

  python3 bugreport.py send "what went wrong"   - send a report now
  python3 bugreport.py save                     - just write the report file and print its path
"""
import base64
import datetime
import glob
import json
import os
import platform
import re
import socket
import subprocess
import sys
import time
import urllib.request

APP_DIR = os.path.dirname(os.path.abspath(__file__))
URL_FILE = os.path.join(APP_DIR, "report-url")
SECRET = re.compile(r"^(\s*(web_pass|password|key|secret|token)\s*=).*$", re.I | re.M)


def _read(path, limit=None):
    try:
        with open(path, errors="replace") as f:
            data = f.read()
        return data[-limit:] if limit else data
    except OSError as e:
        return f"({e.strerror})"


def _run(cmd, timeout=10):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        out = (r.stdout + (r.stderr if r.returncode else "")).strip()
        return out or "(no output)"
    except FileNotFoundError:
        return "(not installed)"
    except Exception as e:
        return f"({e!r})"


def _tail(path, lines):
    try:
        with open(path, errors="replace") as f:
            return "".join(f.readlines()[-lines:])
    except OSError as e:
        return f"({e.strerror})"


def report_url(cfg=None):
    if cfg is not None and cfg.get("report_url", ""):
        return cfg.get("report_url")
    try:
        with open(URL_FILE) as f:
            return f.read().strip()
    except OSError:
        return ""


def collect(data_dir, note="", reason="manual", conf_path="/etc/meshterm.conf"):
    try:
        import meshterm
        meshterm.log_flush()           # buffered diagnostic lines go into the report too
    except Exception:
        pass
    """The report as one text document."""
    now = datetime.datetime.now().astimezone()
    sections = []

    def add(title, body):
        sections.append(f"\n===== {title} =====\n{str(body).rstrip()}\n")

    host = socket.gethostname()
    version = _read(os.path.join(APP_DIR, "VERSION")).strip()
    head = [f"MeshHop problem report - {reason}",
            f"Time:      {now:%Y-%m-%d %H:%M:%S %Z}",
            f"Host:      {host}",
            f"Version:   {version}",
            f"Model:     {_read('/proc/device-tree/model').strip(chr(0)).strip()}",
            f"OS:        {_run(['sh', '-c', '. /etc/os-release; echo $PRETTY_NAME'])}",
            f"Kernel:    {platform.release()}",
            f"Uptime:    {_read('/proc/uptime').split()[0] if os.path.exists('/proc/uptime') else '?'} s",
            f"Power:     {_run(['vcgencmd', 'get_throttled'])}  (0x0 = OK; 0x50005 etc = under-voltage)",
            f"Note:      {note or '(none)'}"]
    add("Summary", "\n".join(head))
    add("MeshHop log (last 1200 lines)", _tail(os.path.join(data_dir, "meshterm.log"), 1200))
    add("Service log, this boot", _run(["journalctl", "-b", "0", "-u", "meshterm", "-n", "250", "--no-pager"]))
    add("Previous boot, last 200 lines (what happened before the last restart)",
        _run(["journalctl", "-b", "-1", "-n", "200", "--no-pager"]))
    add("Kernel messages, this boot (USB, power, errors)",
        _run(["sh", "-c", "journalctl -k -b 0 --no-pager | grep -iE 'usb|voltage|throttl|error|fail|cdc|tty|oom|panic|hung' | tail -120"]))
    add("Kernel messages, previous boot",
        _run(["sh", "-c", "journalctl -k -b -1 --no-pager | grep -iE 'usb|voltage|throttl|error|fail|cdc|tty|oom|panic|hung' | tail -80"]))
    add("Boots", _run(["journalctl", "--list-boots", "--no-pager"]))
    add("Radio ports", _run(["sh", "-c", "ls -l /dev/serial/by-id/ /dev/meshradio /dev/ttyACM* /dev/ttyUSB* 2>&1"]))
    add("USB devices", _run(["lsusb"]))
    add("Memory / disk", _run(["sh", "-c", "free -m; echo; df -h / /boot/firmware 2>/dev/null"]))
    add("Drive and what is using it (6 s sample)", _run(["sh", "-c",
        "echo '--- where / lives'; findmnt -no SOURCE,FSTYPE,OPTIONS /; lsblk -o NAME,TRAN,SIZE,TYPE,MOUNTPOINT 2>/dev/null; echo; "
        "echo '--- swap'; cat /proc/swaps; echo; echo '--- memory pressure'; cat /proc/pressure/memory 2>/dev/null; "
        "grep -E 'pgmajfault|pswpin|pswpout' /proc/vmstat; echo; "
        "p=$(pgrep -f 'meshdash.py|meshterm.py' | head -1); "
        "dev=$(findmnt -no SOURCE / | sed 's#/dev/##; s#p\\?[0-9]*$##'); "
        "r1=$(awk -v d=$dev '$3==d{print $4\" \"$8}' /proc/diskstats); "
        "a1=$(grep -E '^(read_bytes|write_bytes)' /proc/$p/io 2>/dev/null | tr '\\n' ' '); "
        "m1=$(grep pgmajfault /proc/vmstat); sleep 6; "
        "r2=$(awk -v d=$dev '$3==d{print $4\" \"$8}' /proc/diskstats); "
        "a2=$(grep -E '^(read_bytes|write_bytes)' /proc/$p/io 2>/dev/null | tr '\\n' ' '); "
        "m2=$(grep pgmajfault /proc/vmstat); "
        "echo \"drive $dev reads+writes before: $r1  after: $r2\"; "
        "echo \"MeshHop io before: $a1\"; echo \"MeshHop io after:  $a2\"; echo \"$m1 -> $m2\"; echo; "
        "echo '--- files changed in the last 3 minutes'; find /var/lib/meshterm /tmp /var/log -xdev -type f -mmin -3 2>/dev/null | head -20"],
        timeout=20))
    add("Temperature / clocks", _run(["sh", "-c", "vcgencmd measure_temp; vcgencmd measure_volts; "
                                      "timedatectl show -p NTPSynchronized"]))
    add("Network", _run(["sh", "-c", "ip -brief addr; echo; ip route | head -5"]))
    add("Settings (/etc/meshterm.conf, passwords removed)", SECRET.sub(r"\1 (removed)", _read(conf_path)))
    add("Settings changed on screen (passwords removed)",
        SECRET.sub(r"\1 (removed)", _read(os.path.join(data_dir, "settings.conf"))))
    add("Updates", _run(["sh", "-c", f"ls -la {APP_DIR}; cat {APP_DIR}/prev/VERSION 2>/dev/null"]))
    add("Map renderer log", _tail(os.path.join(data_dir, "maprender.log"), 60))
    add("MeshHop memory detail", _run(["sh", "-c",
        "p=$(pgrep -f 'meshdash.py|meshterm.py' | head -1); [ -n \"$p\" ] || exit 0; "
        "grep -E '^(Rss|Pss_Anon|Pss_File)' /proc/$p/smaps_rollup; echo; "
        "awk '/^[0-9a-f]+-/{m=$0} /^Rss:/{if($2>8000) print $2\" kB  \"m}' /proc/$p/smaps | sort -rn | head -10; "
        "echo; grep -a 'memory:' /var/lib/meshterm/meshterm.log | tail -12; "
        "echo; cat /sys/class/drm/card*-HDMI-A-*/modes 2>/dev/null | head -3"]))
    add("Direct-message delivery (last 40)", _run(["sh", "-c",
        "grep -a 'delivery:' /var/lib/meshterm/meshterm.log | tail -25; echo; "
        "tail -40 /var/lib/meshterm/deliveries.jsonl 2>/dev/null; echo; "
        "cat /var/lib/meshterm/waiting.json 2>/dev/null | head -c 2000"]))
    add("Processes", _run(["sh", "-c", "ps -eo pid,etimes,%cpu,%mem,cmd --sort=-%cpu | head -15"]))
    return "".join(sections)


def _hdr(text):
    """HTTP headers must be plain ASCII; encode anything else the way ntfy understands (RFC 2047)."""
    text = " ".join(str(text).split())[:250]
    try:
        text.encode("ascii")
        return text
    except UnicodeEncodeError:
        return "=?UTF-8?B?" + base64.b64encode(text.encode()).decode() + "?="


def save(data_dir, text):
    folder = os.path.join(data_dir, "reports")
    os.makedirs(folder, exist_ok=True)
    name = f"meshhop-report-{socket.gethostname()}-{datetime.datetime.now():%Y%m%d-%H%M%S}.txt"
    path = os.path.join(folder, name)
    with open(path, "w") as f:
        f.write(text)
    old = sorted(glob.glob(os.path.join(folder, "meshterm-report-*.txt")) + glob.glob(os.path.join(folder, "meshhop-report-*.txt")), key=os.path.getmtime)
    for p in old[:-20]:   # keep the last 20
        try:
            os.remove(p)
        except OSError:
            pass
    return path


def send(data_dir, note="", reason="manual", node="", url=None, conf_path="/etc/meshterm.conf", shot=None):
    """Collect, save a copy, and send. Returns (ok, message, saved_path)."""
    text = collect(data_dir, note, reason, conf_path)
    path = save(data_dir, text)
    url = url or report_url()
    if not url:
        return False, "No report address is set up - the report was saved on the Pi", path
    who = node or socket.gethostname()
    title = f"MeshHop {'crash' if reason != 'manual' else 'report'} from {who}"
    msg = note or {"manual": "Problem report", "crash": "MeshHop restarted after a crash or freeze"}.get(reason, reason)
    req = urllib.request.Request(url, data=text.encode(), method="PUT", headers={
        "Filename": os.path.basename(path), "Title": _hdr(title), "Message": _hdr(msg),
        "Tags": "warning" if reason != "manual" else "memo", "Priority": "default",
        "User-Agent": "MeshHop"})
    try:
        with urllib.request.urlopen(req, timeout=40) as r:
            json.loads(r.read() or b"{}")
        shot_ok = True
        if shot and os.path.exists(shot):
            try:                                   # the screenshot goes as a second file named after the report
                with open(shot, "rb") as f:
                    img = f.read()
                sreq = urllib.request.Request(url, data=img, method="PUT", headers={
                    "Filename": os.path.basename(path)[:-4] + ".jpg", "Title": _hdr(f"MeshHop screenshot from {who}"),
                    "Message": "Screenshot", "User-Agent": "MeshHop"})
                with urllib.request.urlopen(sreq, timeout=60) as r2:
                    r2.read()
            except Exception:
                shot_ok = False
        return True, "Report sent - thank you!" + ("" if shot_ok else " (the screenshot could not be sent)"), path
    except Exception as e:
        return False, f"Could not send ({getattr(e, 'reason', e)}) - the report was saved on the Pi", path


def send_request(text, node="", url=None):
    """A feature request: the idea plus version and node name, no logs. Returns (ok, message)."""
    url = url or report_url()
    if not url:
        return False, "No address is set up for requests"
    version = _read(os.path.join(APP_DIR, "VERSION")).strip()
    who = node or socket.gethostname()
    body = (f"MeshHop feature request\nFrom:    {who} ({socket.gethostname()})\nVersion: {version}\n"
            f"Time:    {datetime.datetime.now().astimezone():%Y-%m-%d %H:%M %Z}\n\n{text}\n")
    name = f"meshhop-request-{socket.gethostname()}-{datetime.datetime.now():%Y%m%d-%H%M%S}.txt"
    req = urllib.request.Request(url, data=body.encode(), method="PUT", headers={
        "Filename": name, "Title": _hdr(f"MeshHop feature request from {who}"), "Message": _hdr(text),
        "Tags": "bulb", "User-Agent": "MeshHop"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            r.read()
        return True, "Feature request sent - thank you!"
    except Exception as e:
        return False, f"Could not send ({getattr(e, 'reason', e)}) - check the internet connection"


def main():
    sys.path.insert(0, APP_DIR)
    data = os.environ.get("MESHTERM_DATA", "/var/lib/meshterm")
    cmd = sys.argv[1] if len(sys.argv) > 1 else "save"
    note = " ".join(sys.argv[2:])
    if cmd == "send":
        ok, msg, path = send(data, note)
        print(msg)
        print(path)
        sys.exit(0 if ok else 1)
    print(save(data, collect(data, note)))


if __name__ == "__main__":
    main()

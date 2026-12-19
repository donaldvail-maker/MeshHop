#!/usr/bin/env python3
"""
MeshHop - a single-purpose, full-screen MeshCore messaging terminal.

Hardware: Raspberry Pi + a MeshCore radio flashed with "Companion Radio (USB)" firmware -
Heltec V3/V4 and other ESP32 boards, RAK4631 / WisMesh and other nRF52 boards, Seeed, LilyGO...
firmware, a standard desktop LCD monitor (HDMI) and a USB keyboard. Runs straight on the Linux text console
(no desktop, no X/Wayland) and is started by systemd on tty1 at boot.

Keys
  Enter         send            Tab / Down    next conversation
  Shift-Tab/Up  previous conv   PgUp / PgDn   scroll history
  Esc           clear input     F1            help
  F2            send advert     F5            reload contacts/channels
  F10           power menu (shutdown / reboot / exit to shell)

Commands (type in the message box)
  /join #name       join a hashtag channel (key comes from the name)
  /join name KEY    join a private channel with a 32-hex-digit key
  /leave [#name]    leave the open channel (or the one named)
  /channels         list the radio's channel slots
  /name New Name    rename this node
  /add meshcore://… add a contact from its contact card
  /autoadd on|off   on: the radio adds every node it hears as a contact
  /location lat,lon set this node's location (for distances and the radar)
  /update           check for a MeshHop update (/update install, /update usb, /update undo)
  /remote           remote access from a phone or computer browser (/remote on, /remote off, /remote password NEW)
  /report [what]    send a problem report with the logs to the MeshHop maintainer
  /request idea     send a feature request to the MeshHop maintainer
  /nick Name        give the open direct-message contact a nickname (/nick alone removes it)
  /blaster on|off   RF blaster mode: floods every message, retries faster (more airtime)
  /nodebackup       save every node (keys), favorites and nicknames;  /noderestore NAME brings one back
  /backup           save your MeshHop settings to a file;  /restore NAME brings one back (/restore lists them)
  /useroute         in a direct chat: use the path their last message arrived on as your route to them
  /regions          in a repeater chat: ask the repeater which regions it knows
  /find words       search every chat (user:name channel:name limit it)
  /autoadvert T     send a flood advert on a schedule: off, 6h, 12h or 24h
  /outpost on|off   outpost mode: listen only, never transmits (watch who is out there)
  /offline on|off   offline mode: MeshHop stops using the internet (updates, reports, online maps)
  /theme T          dashboard colours: normal, dark, or night (dim red for low light)
  /fav              star or unstar the open direct-message contact (favorites are listed first)
  /radio            swap radios but keep your identity: /radio retire on the old radio (back up, then give it
                    a new identity), plug in the new one, /radio restore. /radio backup = back up only
  /help             help
"""

import asyncio
import calendar
import configparser
import curses
import glob
import json
import math
import os
import shutil
import random
import re
import socket
import subprocess
import sys
import textwrap
import time
import traceback
from collections import deque

VERSION = "1.8.192"
UPDATER = "/opt/meshhop/meshhop-update"


def installed_version():
    try:
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "VERSION")) as f:
            return f.read().strip() or VERSION
    except OSError:
        return VERSION


try:
    from meshcore import MeshCore, EventType
    from meshcore.events import Event
except ImportError:  # pragma: no cover
    print("The 'meshcore' Python package is missing. Run install.sh again.")
    sys.exit(1)

# ----------------------------------------------------------------- config ---

CONF_PATH = os.environ.get("MESHHOP_CONF", "/etc/meshhop.conf")
DEFAULTS = {
    "port": "auto",            # auto, or e.g. /dev/ttyACM0
    "baud": "115200",
    "bridge": "off",           # Lite: Companion bridge (the radio's USB port shared over Wi-Fi/TCP for other MeshCore apps)
    "bridge_port": "5000",
    "remote_api": "off",       # the phone app's WebSocket endpoint (no web pages); see remoteapi.py
    "remote_port": "8765",
    "data_dir": "/var/lib/meshhop",
    "sync_time": "auto",       # auto = set radio clock only if Pi clock is NTP-synced; yes; no
    "show_rooms": "no",        # list room servers as DM targets
    "max_len": "140",          # max characters per message
    "allow_power": "yes",      # F10 power menu
    "path_hash_bytes": "2",    # 1, 2 or 3 (MeshCore path hash size); "leave" = don't touch
    "multi_acks": "yes",       # yes = send double ACKs; no; "leave" = don't touch
    "flood_scope": "",         # MeshCore region scope for flood messages (firmware 1.15+), e.g. "#washington"; blank = none
    "auto_rc": "",             # the one DM chat that gets an automatic "RC'd" reply (set from the chat screen)
    "my_location": "",         # "lat,lon" for distance/bearing if the radio has no location set
    "radio_preset": "usa",     # usa, or custom "freq,bw,sf,cr" (e.g. 910.525,62.5,7,5), or "leave"
}

LAUNCHER = bool(os.environ.get("BANDWAGON_LAUNCHER") or os.environ.get("SDRTERM_LAUNCHER"))   # started by the launcher (old launchers still set SDRTERM_LAUNCHER), not by systemd

RADIO_PRESETS = {               # MeshCore regional presets: (MHz, kHz, SF, CR)
    "usa": (910.525, 62.5, 7, 5),   # USA/Canada (Recommended)
}


def load_config():
    cp = configparser.ConfigParser()
    cp.read_dict({"meshterm": DEFAULTS})
    cp.read(CONF_PATH)
    # settings changed from the dashboard live in the data folder (the service user can't
    # write /etc) and take priority over /etc/meshhop.conf
    data = os.environ.get("MESHHOP_DATA", cp["meshterm"].get("data_dir"))
    cp.read(os.path.join(data, "settings.conf"))
    return cp["meshterm"]


CFG = load_config()
DATA_DIR = os.environ.get("MESHHOP_DATA", CFG.get("data_dir"))
os.makedirs(DATA_DIR, exist_ok=True)
OVERRIDE_PATH = os.path.join(DATA_DIR, "settings.conf")
BANDWIDTHS = [7.8, 10.4, 15.6, 20.8, 31.25, 41.7, 62.5, 125.0, 250.0, 500.0]


# USB IDs of boards that run MeshCore companion firmware, best guesses first
RADIO_USB = [("303a", "ESP32 (Heltec, LilyGO...)"), ("239a", "nRF52 (RAK4631, WisMesh, T-Echo...)"),
             ("2886", "Seeed (XIAO, T1000-E...)"), ("1915", "nRF52"), ("10c4", "CP210x USB-serial"),
             ("1a86", "CH34x USB-serial"), ("0403", "FTDI USB-serial")]


def by_id_of(path):
    """The /dev/serial/by-id name of the radio behind a port path (it follows the physical radio, unlike /dev/meshradio)."""
    try:
        real = os.path.realpath(path)
        for p in glob.glob("/dev/serial/by-id/*"):
            if os.path.realpath(p) == real:
                return os.path.basename(p)
    except OSError:
        pass
    return ""


def radio_ports():
    """[(device path, description)] of USB serial ports that look like a MeshCore radio, best first."""
    found = []
    for dev in sorted(glob.glob("/dev/ttyACM*")) + sorted(glob.glob("/dev/ttyUSB*")):
        name = os.path.basename(dev)
        vid = prod = ""
        d = os.path.realpath(f"/sys/class/tty/{name}/device")
        for _ in range(5):                       # walk up to the USB device that has the IDs
            d = os.path.dirname(d)
            try:
                vid = open(os.path.join(d, "idVendor")).read().strip().lower()
                try:
                    prod = open(os.path.join(d, "product")).read().strip()
                except OSError:
                    prod = ""
                break
            except OSError:
                continue
        rank = next((i for i, (v, _) in enumerate(RADIO_USB) if v == vid), len(RADIO_USB))
        desc = prod or dict(RADIO_USB).get(vid, "USB serial")
        found.append((rank, dev, desc))
    found.sort()
    return [(dev, desc) for _, dev, desc in found]


def clock_12h():
    return (CFG.get("clock", "12") or "12").strip().lower() not in ("24", "24h")


_UTC_CLOCK = re.compile(r"(\d{1,2}):(\d{2})(?::(\d{2}))?\s*-\s*(\d{1,2})/(\d{1,2})/(\d{4})\s*UTC", re.I)


def local_clock_text(txt):
    """A repeater reports its clock as 'HH:MM - D/M/YYYY UTC': show it in this Pi's local time instead."""
    def conv(m):
        try:
            hh, mm, ss, dd, mo, yy = (int(x or 0) for x in m.groups())
            t = time.localtime(calendar.timegm((yy, mo, dd, hh, mm, ss)))
        except (ValueError, OverflowError):
            return m.group(0)
        if clock_12h():
            return time.strftime("%I:%M %p", t).lstrip("0") + time.strftime(" - %b ", t) + str(t.tm_mday) + time.strftime(", %Y", t)
        return time.strftime("%H:%M - ", t) + str(t.tm_mday) + time.strftime(" %b %Y", t)
    return _UTC_CLOCK.sub(conv, txt) if isinstance(txt, str) else txt


def hm(t=None, short=False):
    """A time of day as 9:45 PM (or 21:45 when clock = 24 in meshhop.conf).
    t: a timestamp, a datetime or None (now). short: 9:45p - for narrow columns."""
    import datetime as _dt
    if t is None:
        t = _dt.datetime.now()
    elif not isinstance(t, _dt.datetime):
        t = _dt.datetime.fromtimestamp(t)
    if not clock_12h():
        return t.strftime("%H:%M")
    h = t.hour % 12 or 12
    ap = "AM" if t.hour < 12 else "PM"
    return f"{h}:{t.minute:02d}{ap[0].lower()}" if short else f"{h}:{t.minute:02d} {ap}"


def parse_contact_url(text):
    """The MeshCore app's QR format: meshcore://contact/add?name=...&public_key=<64 hex>&type=1"""
    from urllib.parse import urlsplit, parse_qs
    t = "".join(text.split())
    if "contact/add?" not in t.lower():
        return None
    q = parse_qs(urlsplit(t.replace("meshcore://", "meshcore://x/", 1)).query)
    pk = (q.get("public_key") or [""])[0].lower()
    if len(pk) != 64 or any(ch not in "0123456789abcdef" for ch in pk):
        return None
    try:
        ctype = int((q.get("type") or ["1"])[0])
    except ValueError:
        ctype = 1
    name = (q.get("name") or [pk[:8]])[0][:31]
    return {"public_key": pk, "type": ctype, "flags": 0, "out_path_len": -1, "out_path": "",
            "out_path_hash_mode": 0, "adv_name": name, "last_advert": 0, "adv_lat": 0.0, "adv_lon": 0.0}


def my_contact_url(info):
    from urllib.parse import quote_plus
    return (f"meshcore://contact/add?name={quote_plus(info.get('name') or '')}"
            f"&public_key={info.get('public_key', '')}&type={info.get('adv_type') or 1}")


# ---------------------------------------------------------------- message sounds ---
# Each sound is a list of notes: (start Hz, end Hz, seconds, wave). Start 0 = a rest.
# Waves: sine, tri, square (softened), bell (struck, rings out). Shared by the Pi screen and the phone app.
SOUNDS = [
    ("chirp", "Chirp", [(880, 880, .09, "sine"), (1320, 1320, .16, "sine")]),
    ("blip", "Blip", [(740, 740, .14, "sine")]),
    ("ding", "Ding", [(1568, 1568, .6, "bell")]),
    ("dingdong", "Ding-dong", [(1319, 1319, .32, "bell"), (1047, 1047, .6, "bell")]),
    ("doorbell", "Doorbell", [(659, 659, .34, "bell"), (523, 523, .7, "bell")]),
    ("chime", "Wind chime", [(2093, 2093, .14, "bell"), (2637, 2637, .14, "bell"), (3136, 3136, .5, "bell")]),
    ("harp", "Harp", [(523, 523, .07, "bell"), (659, 659, .07, "bell"), (784, 784, .07, "bell"),
                      (1047, 1047, .07, "bell"), (1319, 1319, .5, "bell")]),
    ("marimba", "Marimba", [(523, 523, .12, "tri"), (659, 659, .12, "tri"), (784, 784, .26, "tri")]),
    ("tada", "Ta-da", [(784, 784, .1, "tri"), (0, 0, .03, "sine"), (1047, 1047, .4, "tri")]),
    ("triple", "Triple ping", [(1760, 1760, .07, "sine"), (0, 0, .05, "sine"), (1760, 1760, .07, "sine"),
                               (0, 0, .05, "sine"), (1760, 1760, .1, "sine")]),
    ("rise", "Rising sweep", [(500, 1500, .25, "sine")]),
    ("fall", "Falling sweep", [(1500, 500, .25, "sine")]),
    ("whistle", "Whistle", [(900, 2000, .16, "sine"), (0, 0, .07, "sine"), (1100, 2100, .12, "sine"),
                            (2100, 800, .26, "sine")]),
    ("droplet", "Droplet", [(1800, 600, .09, "sine")]),
    ("bubble", "Bubbles", [(300, 900, .06, "sine"), (0, 0, .04, "sine"), (400, 1100, .06, "sine"),
                           (0, 0, .04, "sine"), (500, 1300, .07, "sine")]),
    ("pop", "Pop", [(700, 180, .06, "sine")]),
    ("boop", "Boop", [(330, 330, .16, "sine")]),
    ("coin", "Coin", [(988, 988, .07, "square"), (1319, 1319, .3, "square")]),
    ("powerup", "Power-up", [(523, 523, .06, "square"), (659, 659, .06, "square"), (784, 784, .06, "square"),
                             (1047, 1047, .2, "square")]),
    ("laser", "Laser", [(2000, 300, .22, "square")]),
    ("alert", "Alert", [(880, 880, .1, "square"), (0, 0, .05, "sine"), (880, 880, .1, "square"),
                        (0, 0, .05, "sine"), (880, 880, .14, "square")]),
    ("sonar", "Sonar ping", [(1000, 1000, 1.0, "bell")]),
    ("radar", "Radar blip", [(1200, 1200, .05, "sine"), (0, 0, .12, "sine"), (1200, 1200, .05, "sine")]),
    ("morse", "Morse", [(700, 700, .18, "sine"), (0, 0, .06, "sine"), (700, 700, .06, "sine"),
                        (0, 0, .06, "sine"), (700, 700, .18, "sine")]),
    ("phone", "Old phone", [(f, f, .035, "sine") for _ in range(6) for f in (1300, 1650)]),
    ("cricket", "Cricket", [(4200, 4200, .03, "sine") if i % 2 == 0 else (0, 0, .03, "sine") for i in range(9)]),
    ("bike", "Bicycle bell", [(2400, 2400, .1, "bell"), (0, 0, .04, "sine"), (2400, 2400, .5, "bell")]),
    ("owl", "Owl hoot", [(420, 380, .22, "sine"), (0, 0, .12, "sine"), (420, 360, .4, "sine")]),
    ("fanfare", "Fanfare", [(523, 523, .09, "square"), (0, 0, .02, "sine"), (523, 523, .09, "square"),
                            (0, 0, .02, "sine"), (523, 523, .09, "square"), (698, 698, .35, "square")]),
    ("lowbell", "Low gong", [(196, 196, 1.1, "bell")]),
]
SOUND_NAMES = {k: n for k, n, _ in SOUNDS}
DEFAULT_SOUNDS = {"dm": "chirp", "ch": "blip"}


_HEXRUN = re.compile(r"(?<![0-9A-Za-z])[0-9A-Fa-f]{6,}(?![0-9A-Za-z])")


def split_path_ids(text):
    """Bots print a hop path as one long hex run ('B0B041B17A7A7777 ... 2-byte'). When the message says 1-byte or
    2-byte (or 3-byte) node ids, show them separated: B0B0,41B1,7A7A,7777. Unchanged otherwise."""
    try:
        m = re.search(r"(\d)-byte", text)
        if not m or not 1 <= int(m.group(1)) <= 3:
            return text
        n = int(m.group(1)) * 2
        def fix(h):
            g = h.group(0)
            return ",".join(g[i:i + n] for i in range(0, len(g), n)) if len(g) % n == 0 and len(g) > n else g
        return _HEXRUN.sub(fix, text)
    except Exception:
        return text


def contact_url(ct):
    """Any contact as a MeshCore QR/contact link (the phone app's 'Add Contact > Scan QR Code' format)."""
    from urllib.parse import quote_plus
    return (f"meshcore://contact/add?name={quote_plus(ct.get('adv_name') or '')}"
            f"&public_key={ct.get('public_key', '')}&type={ct.get('type') or 1}")


def offline_mode():
    """True when the user has cut MeshHop off from the internet (System > Offline mode)."""
    return CFG.get("offline", "no").strip().lower() in ("yes", "on", "true", "1")


def save_override(values):
    """Remember settings changed in the UI so they're re-applied on every reconnect."""
    cp = configparser.ConfigParser()
    cp.read(OVERRIDE_PATH)
    if not cp.has_section("meshterm"):
        cp.add_section("meshterm")
    for k, v in values.items():
        cp.set("meshterm", k, str(v))
        CFG[k] = str(v)
        dlog("setting: %s=%s" % (k, "(hidden)" if any(x in k.lower() for x in _SECRET_KEYS) else str(v)[:80]))
    tmp = OVERRIDE_PATH + ".tmp"
    with open(tmp, "w") as f:
        f.write("# Written by MeshHop when you change settings on screen. Delete to go back to /etc/meshhop.conf\n")
        cp.write(f)
    os.replace(tmp, OVERRIDE_PATH)


def parse_card(text):
    """A MeshCore contact card: 'meshcore://<hex>' (from the phone app or 'My card'), or bare hex."""
    t = "".join(text.split())
    if t.lower().startswith("meshcore://"):
        t = t[len("meshcore://"):]
    if t.lower().startswith("contact/add?"):
        return None  # QR-style card (name + key) - see parse_contact_url
    try:
        b = bytes.fromhex(t)
    except ValueError:
        return None
    return b if len(b) >= 32 else None
HIST_PATH = os.path.join(DATA_DIR, "history.jsonl")
PKT_PATH = os.path.join(DATA_DIR, "packets.jsonl")     # packet monitor history (survives restarts)
PKT_KEEP = 2000
COV_PATH = os.path.join(DATA_DIR, "coverage.jsonl")          # one line per coverage ping: where, who answered
DELIV_PATH = os.path.join(DATA_DIR, "deliveries.jsonl")     # one line per direct message: tries, route, ACK
WAITING_PATH = os.path.join(DATA_DIR, "waiting.json")       # DMs not confirmed yet - resent when the node is heard
LOGINS_PATH = os.path.join(DATA_DIR, "logins.json")         # remembered repeater/room passwords (chmod 600)
LATE_ACK_SECS = 300            # keep listening this long for an ACK after the last try
WAIT_MAX_SECS = 24 * 3600      # give up on a waiting message after a day
WAIT_MAX_RESENDS = 6
LOG_PATH = os.path.join(DATA_DIR, "meshhop.log")
MAX_LEN = CFG.getint("max_len")
MAX_PARTS = 4                      # longer messages are split into up to this many messages


_REACT = re.compile(r"^@\[([^\]]+)\]\s*(\S{1,8})\s+[0-9a-z]{8}$")
_REPLY = re.compile(r"^@\[([^\]]+)\]\s*>(.*?)\.\.\s*(.*)$", re.S)


def special_text(text):
    """MeshCore phone-app reactions and replies, recognised so they can be shown the way those apps show them.
    Reaction: "@[Name]👍 tgdh1dpg" (emoji + the app's id for the message). Reply: "@[Name] >quoted.. answer"."""
    t = text or ""
    r = _REACT.match(t)
    if r and not any(ch.isalnum() for ch in r.group(2)):
        return {"kind": "react", "to": r.group(1), "emoji": r.group(2)}
    r = _REPLY.match(t)
    if r:
        return {"kind": "reply", "to": r.group(1), "quote": r.group(2).strip(), "text": r.group(3).strip()}
    return None


def reply_prefix(who, text):
    """What goes in the input box when you reply to someone: "@[Name] >start of their message.. " - the format the
    MeshCore phone apps use, so they show it as a reply and the person gets a mention."""
    sp = special_text(text)
    if sp and sp["kind"] == "react":
        return f"@[{who}] "
    t = sp["text"] if sp else (text or "")
    t = " ".join(re.sub(r"@\[([^\]]+)\]", r"@\1", t).split())
    q = t[:20].rstrip()
    return f"@[{who}] >{q}.. " if q else f"@[{who}] "


def display_text(text):
    """One-line readable form (Pi screen, previews): hides reaction ids and tidies replies."""
    sp = special_text(text)
    if not sp:
        return re.sub(r"@\[([^\]]+)\]", r"@\1", text or "")
    if sp["kind"] == "react":
        return f"{sp['emoji']} reacted to {sp['to']}"
    return f"↩ {sp['to']}: “{sp['quote']}…”  {sp['text']}"


def split_text(text, maxb=None):
    """Split a message that's too long into parts that fit, at spaces, numbered "(1/2)" so they read in order."""
    maxb = maxb or MAX_LEN
    text = " ".join(text.split())
    if len(text.encode()) <= maxb:
        return [text]
    for n in range(2, MAX_PARTS + 1):
        budget = maxb - len(f" ({n}/{n})".encode())
        parts, rest = [], text
        while rest and len(parts) < n:
            if len(rest.encode()) <= budget:
                parts.append(rest)
                rest = ""
                break
            cut = rest.encode()[:budget].decode("utf-8", "ignore")
            sp = cut.rfind(" ")
            if sp > budget // 2:
                cut = cut[:sp]
            parts.append(cut.strip())
            rest = rest[len(cut):].strip()
        if not rest:
            return [f"{p} ({i + 1}/{len(parts)})" for i, p in enumerate(parts)]
    return [text.encode()[:maxb].decode("utf-8", "ignore")]       # far too long: keep what fits
ADVERT_COOLDOWN = 60  # seconds between flood adverts (keeps the mesh from being spammed)


# Logging. log() writes at once (events worth seeing right away: errors, connects, user-visible results).
# dlog() is for diagnostic detail (UI actions, settings, timings, health): it is kept in memory and written in one go
# every 30 s or 60 lines, so it costs almost no disk activity. Turn it off with log_verbose = off in settings.
# HOUSE RULE: when a new feature is added, give it dlog() lines for its key steps and failures, so it can be
# diagnosed from a problem report without another round trip.
_LOG_BUF = []
_LOG_FLUSHED = 0.0
LOG_MAX = 2 * 1024 * 1024          # the log is rotated to meshhop.log.1 above this size (about 4 MB in total)
_SECRET_KEYS = ("pass", "pwd", "secret", "token", "key", "psk")


def log_flush():
    global _LOG_FLUSHED
    _LOG_FLUSHED = time.time()
    if not _LOG_BUF:
        return
    lines, _LOG_BUF[:] = list(_LOG_BUF), []
    try:
        try:
            if os.path.getsize(LOG_PATH) > LOG_MAX:
                os.replace(LOG_PATH, LOG_PATH + ".1")
        except OSError:
            pass
        with open(LOG_PATH, "a") as f:
            f.write("".join(lines))
    except OSError:
        pass


def log(msg):
    _LOG_BUF.append(time.strftime("%Y-%m-%d %H:%M:%S ") + msg + "\n")
    log_flush()


def dlog(msg):
    """Diagnostic line, written in batches (see above)."""
    if str(CFG.get("log_verbose", "on")).strip().lower() == "off":
        return
    _LOG_BUF.append(time.strftime("%Y-%m-%d %H:%M:%S ") + msg + "\n")
    if len(_LOG_BUF) >= 60 or time.time() - _LOG_FLUSHED >= 30:
        log_flush()


import atexit  # noqa: E402
atexit.register(log_flush)


# ------------------------------------------------------------------ model ---
# ------------------------------------------------------------------ radio identity (swap radios, keep identity)
IDENT_FILE = os.path.join(DATA_DIR, "identity-backup.json")
_P = 2 ** 255 - 19
_D = -121665 * pow(121666, _P - 2, _P) % _P


def _ed_add(p, q):
    x1, y1, z1, t1 = p
    x2, y2, z2, t2 = q
    a = (y1 - x1) * (y2 - x2) % _P
    b = (y1 + x1) * (y2 + x2) % _P
    c = t1 * 2 * _D * t2 % _P
    d = z1 * 2 * z2 % _P
    e, f, g, h = b - a, d - c, d + c, b + a
    return (e * f % _P, g * h % _P, f * g % _P, e * h % _P)


def _ed_base():
    y = 4 * pow(5, _P - 2, _P) % _P
    xx = (y * y - 1) * pow(_D * y * y + 1, _P - 2, _P) % _P
    x = pow(xx, (_P + 3) // 8, _P)
    if (x * x - xx) % _P:
        x = x * pow(2, (_P - 1) // 4, _P) % _P
    if x % 2:
        x = _P - x
    return (x, y, 1, x * y % _P)


def ed25519_pub(prv):
    """Public key (hex) for a MeshCore 64-byte private key (clamped scalar + hash prefix)."""
    s = int.from_bytes(bytes(prv[:32]), "little")
    q, pt = (0, 1, 1, 0), _ed_base()
    while s:
        if s & 1:
            q = _ed_add(q, pt)
        pt = _ed_add(pt, pt)
        s >>= 1
    zi = pow(q[2], _P - 2, _P)
    x, y = q[0] * zi % _P, q[1] * zi % _P
    return (y | ((x & 1) << 255)).to_bytes(32, "little").hex()


def ed25519_new_key():
    """A fresh random identity in MeshCore's 64-byte private key format."""
    import hashlib
    h = bytearray(hashlib.sha512(os.urandom(32)).digest())
    h[0] &= 248
    h[31] &= 63
    h[31] |= 64
    return bytes(h)


def ident_load():
    try:
        with open(IDENT_FILE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def ident_save(b):
    tmp = IDENT_FILE + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(b, f, indent=1)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, IDENT_FILE)


class Conv:
    def __init__(self, key, name, kind, chan_idx=None, contact=None):
        self.key = key            # "ch:0" or "dm:<12 hex prefix>"
        self.name = name
        self.kind = kind          # "ch" or "dm"
        self.chan_idx = chan_idx
        self.contact = contact    # meshcore contact dict for DMs
        self.msgs = deque(maxlen=400)
        self.unread = 0

    @property
    def label(self):
        if self.kind == "ch":
            return self.name if self.name.startswith("#") else "#" + self.name
        return "@" + self.name


_CLEAN = {}


def clean(text):
    """Printable-only text. Remembered per string: the node lists ask for the same few hundred names every frame."""
    r = _CLEAN.get(text)
    if r is None:
        t = str(text)
        r = t if t.isprintable() else "".join(c if (c.isprintable() or c == " ") else " " for c in t)
        if len(_CLEAN) > 4000:
            _CLEAN.clear()
        if isinstance(text, str):
            _CLEAN[text] = r
    return r


# ------------------------------------------------------------------- app ---

class App:
    ACTION_KEYS = (curses.KEY_F1, curses.KEY_F2, curses.KEY_F5, curses.KEY_F10,
                   "\n", "\r", curses.KEY_ENTER)

    def __init__(self, scr):
        self.scr = scr
        self.mc = None
        self.port = None
        self.connected = False
        self.node_name = "-"
        self.batt = ""
        self.away, self.away_busy, self.away_msg, self.away_t = {}, None, "", 0   # away from home (Tailscale)
        self.batt_hist = deque(maxlen=12)   # recent radio battery readings (mV)
        self.status = "Starting..."
        self.con_log = deque(maxlen=300)       # command console: (time, "in"|"out"|"err", text)
        self.sh_log = deque(maxlen=400)        # Pi terminal in Settings
        self.sh_hist = []
        self.sh_cwd = os.path.expanduser("~") if os.path.isdir(os.path.expanduser("~")) else "/"
        self.con_until = 0.0                   # status messages are copied into the console while it is in use
        self.convs = {}
        self.order = []
        self.sel = 0
        self.buf = ""
        self.cur = 0
        self.scroll = 0
        self.modal = None
        self.dirty = True
        self.last_status_t = 0
        self.note = None        # (text, kind, until) pop-up result
        self.chan_slots = {}
        self.max_chan = 0
        self._last_key, self._last_key_t = None, 0.0
        self.last_advert = -1e9
        self.dev_info, self.stats, self.radio_temp, self.storage = {}, {}, None, None
        self.self_loc = None
        self.pending = {}          # adverts from nodes not in contacts yet: pubkey -> contact dict
        self.contacts_stale = 0.0  # when set, contacts are reloaded soon (a new node was heard)
        self.my_card = None
        self.update = {"state": "idle", "latest": None, "notes": "", "msg": "", "checked": 0.0}
        self._update_task = None
        self.web, self._web_task = None, None
        self.ident_offer, self.ident_msg, self.ident_busy, self.ident_done = None, "", False, False
        self.report = {"state": "idle", "msg": ""}
        self.nicks = self.load_nicks()
        self.favs = self.load_favs()
        self.nodedb = self.load_nodedb()      # every node ever heard, kept on the Pi (no size limit)
        self._db_dirty, self._db_saved = False, 0.0
        self._ac_cache, self._ac_t = [], 0.0
        self.want_on_radio = {}               # pubkey -> until: keep this contact loaded on the radio
        self._syncing = False
        self._nick_names, self._nick_names_t = {}, 0.0
        self._crash_checked = False
        self.pi, self.pi_t = {}, 0.0
        self.oc_base = self.usb_overcurrent()
        self._by_id = {}                      # sent DMs by id (delivery updates, resend)
        self.load_history()

    # ---------------- conversations
    def conv(self, key, name, kind, **kw):
        c = self.convs.get(key)
        if key.startswith("dm:"):
            nk = getattr(self, "nicks", {}).get(key[3:15])
            if nk:
                name = nk                  # a nickname always wins over the advertised / saved name
        if c is None:
            c = Conv(key, name, kind, **kw)
            self.convs[key] = c
            self.reorder()
        else:
            if name:
                c.name = name
            for k, v in kw.items():
                if v is not None:
                    setattr(c, k, v)
        return c

    def reorder(self):
        cur = self.order[self.sel].key if self.order else None
        chans = sorted((c for c in self.convs.values() if c.kind == "ch"), key=lambda c: c.chan_idx or 0)

        def last_ts(c):
            return c.msgs[-1]["ts"] if c.msgs else 0
        dms = sorted((c for c in self.convs.values() if c.kind == "dm"),
                     key=lambda c: (-last_ts(c), c.name.lower()))
        self.order = chans + dms
        if cur:
            for i, c in enumerate(self.order):
                if c.key == cur:
                    self.sel = i
                    break
        self.sel = max(0, min(self.sel, len(self.order) - 1))
        self.dirty = True

    @property
    def current(self):
        return self.order[self.sel] if self.order else None

    def add_msg(self, conv, who, text, direction, ts=None, persist=True, snr=None, hops=None, msg_id=None):
        text = split_path_ids(text) if direction == "in" else text
        m = {"ts": ts or time.time(), "who": who, "text": clean(text), "dir": direction, "st": "",
             "snr": snr, "hops": hops}
        if msg_id:
            m["id"] = msg_id
            getattr(self, "_by_id", {})[msg_id] = m
        conv.msgs.append(m)
        rcq = conv.kind == "dm" and not self.rc_opt(conv.key, "show") and self.is_rc(m["text"])   # an RC'd receipt: kept out of sight
        if conv is not self.current and direction == "in" and not rcq and not self.is_nocount(conv.key):
            conv.unread += 1
        if conv is self.current and self.scroll:
            self.scroll += 1  # keep view stable while scrolled back
        if persist:
            self.save(conv, m)
            if direction == "in" and not rcq:
                self.notify_msg(conv, who, m["text"])
        if direction == "in" and conv.kind == "dm" and not rcq:
            self.reorder()
        self.dirty = True
        if direction == "in" and not rcq:
            self.beep()
        return m

    def beep(self):
        try:
            curses.beep()
        except curses.error:
            pass

    # ---------------- history
    def save(self, conv, m):
        rec = {"k": conv.key, "n": conv.name, "ts": m["ts"], "w": m["who"], "t": m["text"], "d": m["dir"]}
        if m.get("id"):
            rec["i"] = m["id"]
        if m.get("snr") is not None:
            rec["s"] = m["snr"]
        if m.get("hops") is not None:
            rec["h"] = m["hops"]
        try:
            with open(HIST_PATH, "a") as f:
                f.write(json.dumps(rec) + "\n")
        except OSError as e:
            log(f"history write failed: {e}")

    def save_status(self, conv, m):
        """Record a sent message's final delivery state (history is append-only, so this is an update line)."""
        if not m.get("id"):
            return
        try:
            with open(HIST_PATH, "a") as f:
                f.write(json.dumps({"k": conv.key, "u": m["id"], "st": m.get("st", ""),
                                    **({"rc": 1} if m.get("rc") else {})}) + "\n")
        except OSError as e:
            log(f"history write failed: {e}")

    def load_history(self):
        if not os.path.exists(HIST_PATH):
            return
        self._by_id = getattr(self, "_by_id", {})
        try:
            with open(HIST_PATH) as f:
                lines = deque(f, maxlen=3000)
            for ln in lines:
                try:
                    r = json.loads(ln)
                except ValueError:
                    continue
                k = r["k"]
                if "u" in r:                           # delivery update for an earlier sent message
                    mm = self._by_id.get(r["u"])
                    if mm is not None:
                        mm["st"] = r.get("st", "")
                        if r.get("rc"):
                            mm["rc"] = True
                    continue
                kind = k.split(":", 1)[0]
                kw = {"chan_idx": int(k.split(":", 1)[1])} if kind == "ch" else {}
                c = self.convs.get(k) or self.conv(k, r.get("n", k), kind, **kw)
                mm = {"ts": r["ts"], "who": r.get("w"), "text": r["t"], "dir": r["d"], "st": "",
                      "snr": r.get("s"), "hops": r.get("h")}
                if r.get("i"):
                    mm["id"] = r["i"]
                    mm["st"] = "sent"
                    self._by_id[r["i"]] = mm
                c.msgs.append(mm)
            self.reorder()
            _ = self.waiting                      # marks messages still waiting to be resent
            # trim file if it is getting big
            if os.path.getsize(HIST_PATH) > 2_000_000:
                with open(HIST_PATH, "w") as f:
                    f.writelines(lines)
        except Exception as e:
            log(f"history load failed: {e}")

    # ---------------- radio
    RADIO_ID_PATH = os.path.join(DATA_DIR, "radio-id")

    def find_port(self):
        p = CFG.get("port")
        if p and p != "auto":
            return p if os.path.exists(p) else None
        # keep using the radio MeshHop used before: a radio plugged in later (say one to be flashed) must not take over
        rid = getattr(self, "port_id", "")
        if not rid:
            try:
                with open(self.RADIO_ID_PATH) as f:
                    rid = f.read().strip()
            except OSError:
                rid = ""
        if rid and os.path.exists("/dev/serial/by-id/" + rid):
            return "/dev/serial/by-id/" + rid
        if os.path.exists("/dev/meshradio"):
            return "/dev/meshradio"
        ports = radio_ports()
        return ports[0][0] if ports else None

    def con_add(self, kind, text):
        for ln in str(text).splitlines() or [""]:
            self.con_log.append((time.time(), kind, ln))
        self.dirty = True

    def set_status(self, s):
        self.status = s
        if time.time() < self.con_until:
            self.con_add("out", s)
        self.last_status_t = time.time()
        self.dirty = True
        log(s)

    async def net_check(self):
        """Is the internet really reachable? TCP to a public address (no data is sent) plus a DNS lookup."""
        res = {"ok": False, "ms": None, "dns": False, "t": time.time(), "why": ""}
        for host, port in (("1.1.1.1", 443), ("8.8.8.8", 53)):
            t0 = time.time()
            try:
                _, w = await asyncio.wait_for(asyncio.open_connection(host, port), 4)
                w.close()
                res["ok"], res["ms"] = True, int((time.time() - t0) * 1000)
                break
            except (OSError, asyncio.TimeoutError) as e:
                res["why"] = "timed out" if isinstance(e, asyncio.TimeoutError) else (e.strerror or "unreachable")
        if res["ok"]:
            try:
                await asyncio.wait_for(asyncio.get_running_loop().getaddrinfo("example.com", 443), 4)
                res["dns"] = True
            except (OSError, asyncio.TimeoutError):
                pass
        old = getattr(self, "net", None) or {}
        if bool(old.get("ok")) != bool(res.get("ok")) or bool(old.get("dns")) != bool(res.get("dns")):
            dlog("network: internet=%s dns=%s why=%s" % (res.get("ok"), res.get("dns"), res.get("why")))
        self.net = res
        self.dirty = True
        return res

    async def net_loop(self):
        await asyncio.sleep(20)
        while True:
            try:
                os.utime(self.RUN_MARK)                       # proof of life, for crash_watch
            except OSError:
                pass
            try:
                await self.auto_advert_tick()
            except Exception as e:
                log(f"auto advert: {e}")
            if not offline_mode() and (self.pi or {}).get("ip"):
                try:
                    await self.net_check()
                except Exception as e:
                    log(f"net check: {e}")
            await asyncio.sleep(60)

    async def single_link_loop(self):
        """One connection at a time: Ethernet up -> Wi-Fi off; Ethernet gone -> Wi-Fi back (setting one_link, default on).
        It only looks with a plain nmcli call every 15 s; the root helper runs just when something has to change."""
        await asyncio.sleep(25)
        held = None                               # None = not looked at yet, True = we turned Wi-Fi off
        while True:
            try:
                if str(CFG.get("one_link", "on")).strip().lower() not in ("off", "no", "0", "false") and not offline_mode() \
                        and os.path.exists(UPDATER) and shutil.which("nmcli"):
                    p = await asyncio.create_subprocess_exec("nmcli", "-t", "-f", "DEVICE,TYPE,STATE", "dev",
                                                             stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
                    out = (await p.communicate())[0].decode(errors="replace")
                    eth = wifi = False
                    for ln in out.splitlines():
                        d = ln.split(":")
                        if len(d) >= 3 and d[1] == "ethernet" and d[2] == "connected":
                            eth = True
                        elif len(d) >= 3 and d[1] == "wifi" and d[2] == "connected":
                            wifi = True
                    if (eth and (wifi or held is not True)) or (not eth and (held is None or held is True)):
                        r = await self.wifi_cmd("single")
                        held = bool(r.get("ethernet"))
                        if r.get("acted"):
                            dlog(f"single link: {r.get('acted')} (ethernet={r.get('ethernet')} wifi={r.get('connected')})")
                            self.set_status("Cable connected - Wi-Fi turned off" if r["acted"] == "wifi-off"
                                            else "Cable unplugged - Wi-Fi back on")
                    elif not eth and held is False:
                        pass
            except Exception as e:
                dlog(f"single link: {e}")
            await asyncio.sleep(15)

    async def radio_loop(self):
        if getattr(self, "_sl_task", None) is None:
            self._sl_task = asyncio.create_task(self.single_link_loop())
        if self._update_task is None:
            self._update_task = asyncio.create_task(self.update_loop())
        if getattr(self, "_net_task", None) is None:
            self._net_task = asyncio.create_task(self.net_loop())
        if getattr(self, "_fw_task", None) is None:
            self._fw_task = asyncio.create_task(self.fw_loop())
        if not self._crash_checked:
            self._crash_checked = True
            self.crash_watch()
        if self._web_task is None and os.environ.get("MESHHOP_NO_WEB"):
            self._web_task = False
        if self._web_task is None:
            try:
                import webui
                self.web = webui.WebUI(self, sys.modules[__name__])
                self._web_task = asyncio.create_task(self.web.loop())
            except Exception:
                log("remote access unavailable:\n" + traceback.format_exc())
                self._web_task = False
        if getattr(self, "_remote_task", None) is None:
            try:
                import remoteapi
                self.remote = remoteapi.RemoteAPI(self, sys.modules[__name__])
                self._remote_task = asyncio.create_task(self.remote.loop())
            except Exception:
                log("remote app API unavailable:\n" + traceback.format_exc())
                self._remote_task = False
        while True:
            while getattr(self, "flash_hold", False):          # a firmware flash owns the serial port
                self.connected = False
                await asyncio.sleep(1)
            if self.bridge_on():
                await self.run_bridge()
                continue
            port = self.find_port()
            if not port:
                self.connected = False
                self.set_status("No radio found - plug in your MeshCore radio (Heltec, RAK...) with Companion USB firmware")
                await asyncio.sleep(3)
                continue
            self.set_status(f"Connecting to {port}...")
            mc = None
            try:
                mc = await asyncio.wait_for(
                    MeshCore.create_serial(port, CFG.getint("baud")), timeout=15)
            except Exception as e:
                log(f"connect error: {e!r}")
                mc = None
            if mc is None:
                self.set_status("Radio did not answer - is it flashed with Companion USB firmware? Retrying")
                await asyncio.sleep(4)
                continue
            self.mc, self.port = mc, port
            self.port_real, self.port_id = os.path.realpath(port), by_id_of(port)
            if self.port_id:
                try:
                    with open(self.RADIO_ID_PATH, "w") as f:
                        f.write(self.port_id + "\n")
                except OSError:
                    pass
            dlog(f"radio: using {port} = {self.port_real} ({self.port_id or 'no by-id name'})")
            lost = asyncio.Event()

            async def on_disc(ev):
                lost.set()
            subs = []
            try:
                self.wrap_tx(mc)
                subs = [
                    mc.subscribe(EventType.CONTACT_MSG_RECV, self.on_dm),
                    mc.subscribe(EventType.CHANNEL_MSG_RECV, self.on_chan),
                    mc.subscribe(EventType.DISCONNECTED, on_disc),
                    mc.subscribe(EventType.NEW_CONTACT, self.on_new_contact),
                    mc.subscribe(EventType.ADVERTISEMENT, self.on_advert),
                    mc.subscribe(EventType.PATH_UPDATE, self.on_path_update),
                    mc.subscribe(EventType.RX_LOG_DATA, self.on_rx_log),
                ]
                self.contacts_ok = False           # the radio's contact list isn't known until it loads
                await self.after_connect()
                await mc.start_auto_message_fetching()
                self.connected = True
                self.set_status("Connected")
                asyncio.create_task(self.fw_on_connect())
                await self.watchdog(lost)
            except Exception as e:
                log("radio session error:\n" + traceback.format_exc())
                self.set_status(f"The radio connection hit a problem ({e}). Reconnecting")
            self.connected = False
            self.mc = None
            for s in subs:
                try:
                    mc.unsubscribe(s)
                except Exception:
                    pass
            try:
                await asyncio.wait_for(mc.disconnect(), timeout=3)
            except Exception:
                pass
            self.set_status("Radio disconnected - reconnecting")
            await asyncio.sleep(2)

    def bridge_on(self):
        return str(CFG.get("bridge", "off")).strip().lower() in ("on", "yes", "true", "1")

    async def run_bridge(self):
        """Companion bridge: MeshHop lets go of the radio and shares its USB port as a TCP companion, so any MeshCore app
        with an IP/TCP connection can use it. Companion frames are identical over USB and TCP, so bytes pass straight through.
        One app at a time (a new connection replaces the old one)."""
        import serial_asyncio_fast as sa
        self.connected = False
        self.mc = None
        port = self.find_port()
        if not port:
            self.set_status("Companion bridge: no radio found - plug it in")
            await asyncio.sleep(3)
            return
        tcp = CFG.getint("bridge_port", 5000)
        clients = []
        server = None
        try:
            sr, sw = await asyncio.wait_for(sa.open_serial_connection(url=port, baudrate=CFG.getint("baud")), timeout=15)
        except Exception as e:
            dlog(f"bridge: cannot open {port}: {e!r}")
            self.set_status("Companion bridge: cannot open the radio port. Retrying")
            await asyncio.sleep(4)
            return
        radio_up = True

        async def from_radio():
            nonlocal radio_up
            try:
                while True:
                    d = await sr.read(1024)
                    if not d:
                        break
                    for w in list(clients):
                        try:
                            w.write(d)
                        except Exception:
                            pass
            except Exception as e:
                dlog(f"bridge: radio read ended: {e!r}")
            radio_up = False

        async def on_client(r, w):
            for old in list(clients):               # one app at a time: the newest replaces the old one
                try:
                    old.close()
                except Exception:
                    pass
            clients[:] = [w]
            peer = w.get_extra_info("peername")
            dlog(f"bridge: app connected from {peer}")
            self.bridge_peer = str(peer[0]) if peer else "?"
            self.dirty = True
            try:
                while True:
                    d = await r.read(1024)
                    if not d:
                        break
                    sw.write(d)
            except Exception as e:
                dlog(f"bridge: app link ended: {e!r}")
            finally:
                if w in clients:
                    clients.remove(w)
                    self.bridge_peer = ""
                try:
                    w.close()
                except Exception:
                    pass
                dlog(f"bridge: app disconnected {peer}")
                self.dirty = True

        self.bridge_peer = ""
        pump = asyncio.create_task(from_radio())
        try:
            server = await asyncio.start_server(on_client, "0.0.0.0", tcp)
            ip = (getattr(self, "pi", None) or {}).get("ip") or "this Pi's address"
            self.set_status(f"Companion bridge on: connect an app to {ip} port {tcp}")
            dlog(f"bridge: serving {port} on TCP {tcp}")
            while self.bridge_on() and radio_up and os.path.exists(port):
                await asyncio.sleep(1)
        except Exception as e:
            dlog(f"bridge: error {e!r}")
            self.set_status(f"Companion bridge problem: {e}")
            await asyncio.sleep(3)
        finally:
            pump.cancel()
            for w in list(clients):
                try:
                    w.close()
                except Exception:
                    pass
            if server:
                server.close()
            try:
                sw.close()
            except Exception:
                pass
            await asyncio.sleep(1)
        dlog("bridge: stopped")
        self.bridge_peer = ""
        if not self.bridge_on():
            self.set_status("Companion bridge off - reconnecting to the radio")

    async def watchdog(self, lost):
        """Return when the radio is gone (unplugged, crashed or silent)."""
        misses = 0
        n = 0
        while not lost.is_set():
            if self.bridge_on():
                return
            try:
                await asyncio.wait_for(lost.wait(), timeout=5)
                return
            except asyncio.TimeoutError:
                pass
            if self.port and not os.path.exists(self.port):
                return
            n += 1
            if n % 2 == 0:  # every ~10 s
                await self.refresh_stats()
            if n % 12 == 0:  # every ~60 s
                await self.refresh_telemetry()
            if n % 6 == 0:  # every ~30 s
                ok = await self.refresh_battery()
                misses = 0 if ok else misses + 1
                if misses >= 3:
                    return
            if n % 60 == 0 or (self.contacts_stale and time.time() - self.contacts_stale > 8):
                self.contacts_stale = 0.0  # every ~5 min, or soon after a new node is heard
                await self.load_contacts()
            if n % 12 == 6:                # every ~60 s: keep the radio's contact list tidy
                await self.sync_radio()
            elif n % 3 == 0 and getattr(self, "contacts_ok", False) and len(self.radio_contacts()) >= self.radio_capacity() - 6:
                dlog(f"radio contacts nearly full ({len(self.radio_contacts())}/{self.radio_capacity()}): tidying now so the radio never has to overwrite a favourite")
                await self.sync_radio()    # the radio overwrites the oldest when full; this frees slots first (least useful leave)
            self.save_nodedb()
            if not hasattr(self, "_nb_auto"):
                fl = self.list_node_backups()
                self._nb_auto = fl[0][1] if fl else 0       # the newest backup's time: restarts don't make extra ones
            if time.time() - self._nb_auto > 86400 and len(self.nodedb) > 20:
                self._nb_auto = time.time()               # one automatic node backup a day
                self.backup_nodes(auto=True)
            self.flush_packets()

    async def after_connect(self):
        mc = self.mc
        info = getattr(mc, "self_info", None) or {}
        self.node_name = clean(info.get("name") or info.get("adv_name") or "?")
        if self.should_sync_time():
            try:
                await mc.commands.set_time(int(time.time()))
            except Exception as e:
                log(f"set_time failed: {e!r}")
        await self.apply_radio_defaults()
        await self.load_device_info()
        await self.load_channels()
        await self.load_contacts()
        await self.refresh_battery()
        await self.refresh_stats()
        await self.refresh_telemetry()
        try:
            i = getattr(mc, "self_info", None) or {}
            d = getattr(self, "dev_info", None) or {}
            log("radio: name=%r freq=%s bw=%s sf=%s cr=%s tx_power=%s/%s lat=%s lon=%s fw=%s model=%s" % (
                self.node_name, i.get("radio_freq"), i.get("radio_bw"), i.get("radio_sf"), i.get("radio_cr"),
                i.get("tx_power"), i.get("max_tx_power"), i.get("adv_lat"), i.get("adv_lon"),
                d.get("ver") or d.get("fw ver") or d.get("firmware_version"), d.get("model") or d.get("manufacturer")))
        except Exception:
            pass
        try:
            await self.identity_check()
        except Exception:
            log("identity check failed:\n" + traceback.format_exc())

    async def apply_radio_defaults(self):
        """Make sure the radio uses the path-hash size and multi-ACK setting from the config."""
        mc = self.mc
        self.radio_cfg = {}
        preset = CFG.get("radio_preset", "usa").strip().lower()
        if preset != "leave":
            try:
                if preset in RADIO_PRESETS:
                    want = RADIO_PRESETS[preset]
                else:
                    f, b, sf, cr = [x.strip() for x in preset.split(",")]
                    want = (float(f), float(b), int(sf), int(cr))
                info = getattr(mc, "self_info", None) or {}
                cur = (info.get("radio_freq"), info.get("radio_bw"), info.get("radio_sf"), info.get("radio_cr"))
                same = all(c is not None and abs(float(c) - float(w)) < 0.001 for c, w in zip(cur, want))
                if not same:
                    r = await asyncio.wait_for(mc.commands.set_radio(*want), timeout=6)
                    if r is not None and r.type != EventType.ERROR:
                        log(f"radio preset set to {preset} {want} (was {cur})")
                        info.update(radio_freq=want[0], radio_bw=want[1], radio_sf=want[2], radio_cr=want[3])
                    else:
                        log("radio refused preset change")
                self.radio_cfg["freq"] = info.get("radio_freq")
            except Exception as e:
                log(f"radio preset failed: {e!r}")
        info = getattr(mc, "self_info", None) or {}
        if "node_autoadd" not in CFG:                 # first run with the Pi node list: keep the user's choice
            save_override({"node_autoadd": "no" if info.get("manual_add_contacts") else "yes"})
        if not info.get("manual_add_contacts"):       # MeshHop decides what goes on the radio, not the radio
            try:
                r = await asyncio.wait_for(mc.commands.set_manual_add_contacts(True), timeout=6)
                if r is not None and r.type != EventType.ERROR:
                    info["manual_add_contacts"] = 1
                    log("radio set to manual contact adding (MeshHop manages the radio's contact list)")
            except Exception as e:
                log(f"set manual add failed: {e!r}")
        if CFG.get("radio_autoadd", "contacts").strip().lower() != "leave":   # radio adds chat contacts only, replacing the oldest when full
            try:
                want_flag = 0x03                      # 0x01 overwrite oldest + 0x02 chat contacts (repeaters/rooms/sensors stay off)
                r = await asyncio.wait_for(mc.commands.get_autoadd_config(), timeout=6)
                cur_flag = (r.payload or {}).get("config") if r is not None and r.type != EventType.ERROR else None
                if cur_flag != want_flag:
                    r = await asyncio.wait_for(mc.commands.set_autoadd_config(want_flag), timeout=6)
                    ok = r is not None and r.type != EventType.ERROR
                    log(f"radio auto-add set to chat contacts only + overwrite oldest (was {cur_flag})" if ok else f"radio refused auto-add change (was {cur_flag})")
                else:
                    dlog("radio auto-add already chat contacts only + overwrite oldest")
            except Exception as e:
                log(f"auto-add config failed: {e!r}")
        want_ma = CFG.get("multi_acks", "yes").lower()
        if want_ma != "leave":
            want = 1 if want_ma in ("yes", "true", "1", "on") else 0
            cur = (getattr(mc, "self_info", None) or {}).get("multi_acks")
            try:
                if cur != want:
                    r = await asyncio.wait_for(mc.commands.set_multi_acks(want), timeout=6)
                    if r is not None and r.type != EventType.ERROR:
                        log(f"multi_acks set to {want} (was {cur})")
                        cur = want
                    else:
                        log("radio refused multi_acks change")
                self.radio_cfg["multi_acks"] = cur
            except Exception as e:
                log(f"multi_acks failed: {e!r}")
        want_ph = CFG.get("path_hash_bytes", "2").lower()
        if want_ph != "leave":
            try:
                mode = max(0, min(int(want_ph) - 1, 2))
                cur = await asyncio.wait_for(mc.commands.get_path_hash_mode(), timeout=6)
                if cur != mode:
                    r = await asyncio.wait_for(mc.commands.set_path_hash_mode(mode), timeout=6)
                    if r is not None and r.type != EventType.ERROR:
                        log(f"path hash size set to {mode + 1} bytes (was {cur + 1})")
                        cur = mode
                    else:
                        log("radio refused path hash change (firmware too old?)")
                self.radio_cfg["path_hash"] = cur + 1
            except Exception as e:
                log(f"path hash setting failed: {e!r}")
        await self.apply_scope()

    async def apply_scope(self, scope=None):
        """Flood scope (region) for messages we send - firmware 1.15+. Re-applied on every connect."""
        scope = (CFG.get("flood_scope", "") if scope is None else scope).strip()
        if not scope or not self.mc or not hasattr(self.mc.commands, "set_flood_scope"):
            return True
        try:
            r = await asyncio.wait_for(self.mc.commands.set_flood_scope(scope), timeout=6)
            if r is not None and getattr(r, "type", None) == EventType.ERROR:
                log(f"radio refused flood scope {scope} (firmware older than 1.15?)")
                return False
            log(f"flood scope set to {scope}")
            return True
        except Exception as e:
            log(f"flood scope failed: {e!r}")
            return False

    def should_sync_time(self):
        mode = CFG.get("sync_time", "auto").lower()
        if mode in ("yes", "true", "1"):
            return True
        if mode in ("no", "false", "0"):
            return False
        try:
            out = subprocess.run(["timedatectl", "show", "-p", "NTPSynchronized", "--value"],
                                 capture_output=True, text=True, timeout=3).stdout.strip()
            return out == "yes"
        except Exception:
            return False

    async def load_channels(self):
        """Read every channel slot on the radio (firmware has 8-40 slots)."""
        slots, probed = {}, 0
        for i in range(40):
            try:
                r = await asyncio.wait_for(self.mc.commands.get_channel(i), timeout=5)
            except Exception:
                break
            if r is None or r.type == EventType.ERROR:
                break
            probed = i + 1
            p = r.payload or {}
            name = clean(p.get("channel_name") or "").strip("\x00 ")
            if not name and i == 0:
                name = "Public"
            if name:
                slots[i] = name
                self.conv(f"ch:{i}", name, "ch", chan_idx=i)
        if probed:
            self.chan_slots, self.max_chan = slots, probed
            # drop channels that are no longer on the radio
            for key in [k for k, c in self.convs.items() if c.kind == "ch" and c.chan_idx not in slots]:
                del self.convs[key]
        if "ch:0" not in self.convs:
            self.conv("ch:0", "Public", "ch", chan_idx=0)
        self.reorder()

    # ---------------- radio swap: keep the identity when changing radios
    def my_pubkey(self):
        return ((getattr(self.mc, "self_info", None) or {}).get("public_key") or "").lower() if self.mc else ""

    def ident_note(self, msg, busy=False, done=False):
        self.ident_msg, self.ident_busy = msg, busy
        if done:
            self.ident_done = True
        self.set_status(msg)

    async def _rcmd(self, coro, timeout=10):
        try:
            return await asyncio.wait_for(coro, timeout=timeout)
        except Exception as e:
            log(f"radio command failed: {e!r}")
            return None

    async def identity_backup(self, retire=False):
        """Step 1 (old radio): save key, contacts, channels and settings to the Pi; optionally retire it."""
        if not self.mc or not self.connected:
            return self.ident_note("Connect the radio you're replacing first")
        self.ident_done = False
        self.ident_note("Reading the identity key from the radio...", busy=True)
        mc = self.mc
        r = await self._rcmd(mc.commands.export_private_key())
        if r is None or r.type != EventType.PRIVATE_KEY:
            why = ("its firmware doesn't allow exporting the key" if r is not None and r.type == EventType.DISABLED
                   else "it didn't answer")
            return self.ident_note(f"Can't back up: {why}. Nothing was changed. To move this identity, "
                                   "flash a MeshCore Companion build that allows key export.")
        prv = bytes(r.payload["private_key"])
        pub = self.my_pubkey()
        if not pub or ed25519_pub(prv) != pub:
            log("identity backup: exported key doesn't match the radio's public key")
            return self.ident_note("Can't back up: the key the radio sent doesn't check out. Nothing was changed.")
        self.ident_note("Saving contacts and channels...", busy=True)
        contacts = []
        r = await self._rcmd(mc.commands.get_contacts(), timeout=25)
        if r is not None and r.type != EventType.ERROR:
            contacts = [{k: v for k, v in c.items() if not k.startswith("_")} for c in (r.payload or {}).values()]
        channels = []
        for i in range(40):
            r = await self._rcmd(mc.commands.get_channel(i), timeout=5)
            if r is None or r.type == EventType.ERROR:
                break
            p = r.payload or {}
            name = (p.get("channel_name") or "").strip("\x00 ")
            sec = p.get("channel_secret")
            if name and sec:
                channels.append({"idx": i, "name": name, "secret": bytes(sec).hex()})
        info = {k: v for k, v in (getattr(mc, "self_info", None) or {}).items()
                if isinstance(v, (int, float, str)) and k != "public_key"}
        old = ident_load() or {}
        b = {"saved": int(time.time()), "public_key": pub, "private_key": prv.hex(),
             "name": self.node_name, "board": (self.dev_info or {}).get("model", ""),
             "self_info": info, "contacts": contacts, "channels": channels,
             "stage": "backed_up", "retired": old.get("retired", [])[-10:]}
        try:
            ident_save(b)
        except OSError as e:
            return self.ident_note(f"Can't save the backup on the Pi: {e}. Nothing was changed.")
        log(f"identity backup saved: {pub[:12]}, {len(contacts)} contacts, {len(channels)} channels")
        summary = f"Backed up {self.node_name}: key, {len(contacts)} contacts, {len(channels)} channels."
        if not retire:
            return self.ident_note(summary + " Unplug this radio and keep it switched off, then plug in "
                                   "the new one.", done=True)
        await self.identity_retire(b, summary)

    async def identity_retire(self, b, summary=""):
        """Step 2 (old radio, optional): give it a new random identity so it can't clash later."""
        mc = self.mc
        self.ident_note(summary + " Giving this radio a new identity...", busy=True)
        b["stage"] = "retiring"
        ident_save(b)
        r = await self._rcmd(mc.commands.import_private_key(ed25519_new_key()))
        if r is None or r.type != EventType.OK:
            b["stage"] = "backed_up"
            ident_save(b)
            return self.ident_note(summary + " This radio refused a new key (its firmware blocks key import), "
                                   "so it still has your identity. Unplug it and keep it switched off.", done=True)
        r = await self._rcmd(mc.commands.send_appstart())
        newpub = ((r.payload or {}).get("public_key") or "").lower() if r is not None else ""
        if newpub and newpub != b["public_key"]:
            return await self.identity_retired(b, newpub)
        self.ident_note(summary + " Restarting the radio to load its new identity...", busy=True)
        await self._rcmd(mc.commands.reboot(), timeout=4)   # finishes in identity_check after reconnect

    async def identity_retired(self, b, newpub):
        b["stage"] = "pending"
        b["retired"] = (b.get("retired", []) + [newpub])[-10:]
        ident_save(b)
        spare = f"Spare {newpub[:4].upper()}"
        await self._rcmd(self.mc.commands.set_name(spare))
        self.node_name = spare
        log(f"old radio retired: new identity {newpub[:12]}")
        self.ident_note(f"Done. This radio is now '{spare}' with a new identity and can't clash with you. "
                        "Unplug it now and plug in the new radio - MeshHop will offer to move your identity onto it.",
                        done=True)

    async def identity_check(self):
        """After connecting: finish a swap that was in progress, or offer to move the identity here."""
        self.ident_offer = None
        b = ident_load()
        if not b or b.get("stage") == "done":
            return
        cur = self.my_pubkey()
        if not cur:
            return
        st = b.get("stage")
        if st == "retiring":
            if cur != b["public_key"]:
                await self.identity_retired(b, cur)
            return
        if cur in b.get("retired", []):
            self.set_status("This is the radio you retired - it has a new identity. Plug in the new radio to "
                            "move your identity onto it")
            return
        if cur == b["public_key"]:
            if st == "restoring":                 # key went in and the radio restarted; copy the rest
                asyncio.create_task(self.identity_restore_rest(b))
            return
        self.ident_offer = {"name": b.get("name", "?"), "board": b.get("board", ""),
                            "contacts": len(b.get("contacts", [])), "channels": len(b.get("channels", [])),
                            "saved": b.get("saved", 0), "retired": bool(b.get("retired")),
                            "here": (self.dev_info or {}).get("model", "") or "this radio"}
        self.ident_done = False
        self.ident_msg = ""
        self.set_status(f"New radio connected - you can move {b.get('name', 'your')} identity onto it (Radio screen)")
        self.dirty = True

    async def identity_restore(self):
        """Step 3 (new radio): put the saved key on it, then contacts, channels and settings."""
        b = ident_load()
        if not b or not self.mc or not self.connected:
            return self.ident_note("Nothing to restore, or no radio connected")
        self.ident_done = False
        self.ident_note("Loading your identity key onto this radio...", busy=True)
        b["stage"] = "restoring"
        ident_save(b)
        r = await self._rcmd(self.mc.commands.import_private_key(bytes.fromhex(b["private_key"])))
        if r is None or r.type != EventType.OK:
            b["stage"] = "pending"
            ident_save(b)
            return self.ident_note("This radio refused the key - its firmware may block key import. Nothing "
                                   "was changed. Flash a MeshCore Companion build that allows key import and try "
                                   "again (your backup stays on the Pi).", done=True)
        r = await self._rcmd(self.mc.commands.send_appstart())
        pub = ((r.payload or {}).get("public_key") or "").lower() if r is not None else ""
        if pub == b["public_key"]:
            return await self.identity_restore_rest(b)
        self.ident_note("Restarting the radio to load your identity - this takes a few seconds...", busy=True)
        await self._rcmd(self.mc.commands.reboot(), timeout=4)   # identity_check carries on after reconnect

    async def identity_restore_rest(self, b):
        mc = self.mc
        self.ident_offer = None
        self.ident_note("Identity loaded. Copying settings...", busy=True)
        info = b.get("self_info", {})
        await self._rcmd(mc.commands.set_name(b.get("name") or "MeshHop"))
        if info.get("adv_lat") or info.get("adv_lon"):
            await self._rcmd(mc.commands.set_coords(info.get("adv_lat", 0), info.get("adv_lon", 0)))
        try:
            await self._rcmd(mc.commands.set_other_params_from_infos(info))
        except KeyError:
            pass
        if CFG.get("radio_preset", "usa").strip().lower() == "leave" and info.get("radio_freq"):
            await self._rcmd(mc.commands.set_radio(info["radio_freq"], info["radio_bw"],
                                                   info["radio_sf"], info["radio_cr"]))
        if info.get("tx_power"):
            await self._rcmd(mc.commands.set_tx_power(min(int(info["tx_power"]),
                                                          int(info.get("max_tx_power") or 99))))
        bad = 0
        chans = b.get("channels", [])
        for i, c in enumerate(chans):
            self.ident_note(f"Copying channels ({i + 1}/{len(chans)})...", busy=True)
            r = await self._rcmd(mc.commands.set_channel(c["idx"], c["name"], bytes.fromhex(c["secret"])))
            bad += r is None or r.type == EventType.ERROR
        cts = b.get("contacts", [])
        for i, c in enumerate(cts):
            if i % 10 == 0:
                self.ident_note(f"Copying contacts ({i + 1}/{len(cts)})...", busy=True)
            c = dict(c)
            for k, v in (("flags", 0), ("out_path_len", -1), ("out_path", ""), ("out_path_hash_mode", 0)):
                c.setdefault(k, v)
            r = await self._rcmd(mc.commands.add_contact(c))
            bad += r is None or r.type == EventType.ERROR
        b["stage"] = "done"
        b["restored"] = int(time.time())
        ident_save(b)
        r = await self._rcmd(mc.commands.send_appstart())
        self.node_name = clean(b.get("name") or self.node_name)
        await self.apply_radio_defaults()
        await self.load_device_info()
        await self.load_channels()
        await self.load_contacts()
        log(f"identity restored onto {(self.dev_info or {}).get('model', 'radio')}, {bad} item(s) refused")
        extra = f" {bad} item(s) didn't fit on this radio." if bad else ""
        self.ident_note(f"Done - this radio is now {self.node_name}, with your contacts and channels.{extra} "
                        "Send an advert so nearby nodes hear from you.", done=True)

    def identity_keep_new(self):
        b = ident_load()
        if b:
            b["stage"] = "done"
            ident_save(b)
        self.ident_offer = None
        self.set_status("Keeping this radio's own identity. Your backup stays on the Pi (Radio > Change radio)")

    # ---------------- slash commands
    CON_HELP = [
        "Type a command, with or without the leading /.  Up/Down recalls earlier ones.",
        "/join #name | /leave | /channels      channels",
        "/autofav on|off      add people you message to favorites",
        "/name New Name | /location lat,lon    this node",
        "/find words [user:x] [channel:n]      search every chat",
        "/blaster on|off  /outpost on|off      RF Blaster, listen-only mode",
        "/autoadvert off|1h|6h|12h|24h         scheduled adverts",
        "/coverage                             coverage ping (Outpost)",
        "/backup | /restore                    settings backup",
        "/nodebackup | /noderestore            node list backup (keys, favorites)",
        "/useroute  /regions  /autoadd         routes, regions, auto-add",
        "/update | /report [what] | /request   updates and feedback",
        "/firmware                             check the radio's firmware",
        "/radio retire|restore                 swap radios, keep identity",
        "/ui lite                              MeshHop Lite, the light screen (mouse + keyboard, for slow Pis)",
        "/quit                                 go back to the launcher menu (only when started by the launcher)",
        "/ui text                              plain text screen",
        "clear                                 empty this console",
    ]

    def sh_add(self, kind, text):
        for ln in str(text).splitlines() or [""]:
            self.sh_log.append((time.time(), kind, ln[:300]))
        self.dirty = True

    async def shell_run(self, line):
        """Settings > Pi terminal: run one shell command on this Pi (local keyboard only, 20 s limit)."""
        line = (line or "").strip()
        if not line:
            return
        self.sh_add("in", line)
        dlog("shell: " + line[:100])
        if line == "clear":
            self.sh_log.clear()
            return
        if line == "cd" or line.startswith("cd "):
            tgt = os.path.expanduser(line[2:].strip() or "~")
            tgt = os.path.normpath(os.path.join(self.sh_cwd, tgt))
            if os.path.isdir(tgt):
                self.sh_cwd = tgt
                self.sh_add("out", tgt)
            else:
                self.sh_add("err", f"cd: {tgt}: no such folder")
            return
        try:
            proc = await asyncio.create_subprocess_shell(
                line, cwd=self.sh_cwd, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT, env={**os.environ, "TERM": "dumb", "PAGER": "cat", "SYSTEMD_PAGER": ""})
            try:
                out, _ = await asyncio.wait_for(proc.communicate(), timeout=20)
            except asyncio.TimeoutError:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                self.sh_add("err", "Stopped after 20 seconds. Run long jobs in the background (add & at the end).")
                return
        except Exception as ex:
            return self.sh_add("err", f"Couldn't run that: {ex}")
        text = out.decode("utf-8", "replace").replace("\r", "")
        lines = text.splitlines()
        for ln in lines[-150:]:
            self.sh_add("out", ln.expandtabs(4))
        if len(lines) > 150:
            self.sh_add("out", f"... {len(lines) - 150} earlier lines not shown")
        if proc.returncode:
            self.sh_add("err", f"exit code {proc.returncode}")
        elif not lines:
            self.sh_add("out", "Done.")

    async def console_run(self, line):
        """Run a typed command for the Settings > Command console and log what it says back."""
        line = (line or "").strip()
        if not line:
            return
        self.con_until = time.time() + 600
        self.con_add("in", line)
        dlog("console: " + line[:80])
        low = line.lower().lstrip("/")
        if low in ("clear", "cls"):
            self.con_log.clear()
            return
        if low in ("help", "?", "commands"):
            for h in self.CON_HELP:
                self.con_add("out", h)
            return
        if line.startswith("//"):
            return self.con_add("err", "Messages are sent from the Chat screen. Start a command with one /.")
        if not line.startswith("/"):
            line = "/" + line
        before = self.status
        try:
            await self.command(line)
        except Exception as ex:
            dlog(f"console error: {ex!r}")
            return self.con_add("err", f"That didn't work: {ex}")
        if self.modal == "help":
            self.modal = None
            for h in self.CON_HELP:
                self.con_add("out", h)
        await asyncio.sleep(0.4)
        if self.status == before and not any(k == "out" for _, k, _ in list(self.con_log)[-3:]):
            self.con_add("out", "Done.")

    async def command(self, text):
        parts = text.split()
        cmd, args = parts[0].lower(), parts[1:]
        if cmd in ("/help", "/?"):
            self.modal = "help"
        elif cmd == "/autofav":
            a = args[0].lower() if args else ""
            if a in ("on", "off"):
                save_override({"auto_fav": "yes" if a == "on" else "no"})
            on = str(CFG.get("auto_fav", "yes")).lower() not in ("no", "off", "0", "false")
            self.set_status("Auto-favorite on message: " + ("ON" if on else "OFF") + "  (/autofav on|off)")
        elif cmd == "/join":
            await self.cmd_join(args)
        elif cmd in ("/leave", "/part"):
            await self.cmd_leave(args)
        elif cmd == "/ui":
            want = (args[0].lower() if args else "")
            if want == "lite":
                want = "classic"                       # Lite is now the Classic interface
            if want not in ("dashboard", "classic", "text"):
                return self.set_status("Usage: /ui dashboard   /ui lite   or   /ui text")
            try:
                with open(os.path.join(DATA_DIR, "ui"), "w") as f:
                    f.write(want + "\n")
            except OSError as e:
                return self.set_status(f"Couldn't switch interface: {e}")
            self.set_status(f"Switching to the {want} interface...")
            self.quit_code = 75 if LAUNCHER else 0       # 75 = the launcher starts MeshHop again (systemd does that otherwise)
            self.quit_requested = True
        elif cmd == "/quit":
            if not LAUNCHER:
                return self.set_status("Not started from the launcher - nothing to go back to")
            dlog("quit to launcher")
            self.set_status("Back to the launcher...")
            self.quit_code = 0
            self.quit_requested = True
        elif cmd == "/name":
            new = " ".join(args).strip()
            if not new:
                return self.set_status("Usage: /name New Node Name")
            if len(new.encode()) > 31:
                return self.set_status("Name too long (31 characters max)")
            s = self.settings_now()
            s["name"] = new
            await self.apply_settings(s)
        elif cmd == "/add":
            if not args:
                n = len(self.pending)
                return self.set_status(f"Usage: /add meshcore://...   ({n} heard node(s) waiting - see Nodes screen)")
            await self.import_card(" ".join(args))
        elif cmd == "/backup":
            self.set_status(self.backup_settings())
        elif cmd == "/restore":
            self.set_status(self.restore_settings(args[0] if args else ""))
        elif cmd == "/nodebackup":
            self.set_status(self.backup_nodes())
        elif cmd == "/noderestore":
            if not args:
                fl = self.list_node_backups()
                self.set_status(("Node backups: " + ", ".join(f[0][6:-5] for f in fl[:5]) + "  - /noderestore NAME") if fl
                                else "No node backups yet. Use /nodebackup first.")
            else:
                self.set_status(self.restore_nodes(args[0]))
        elif cmd == "/useroute":
            asyncio.ensure_future(self.use_route())
        elif cmd == "/regions":
            asyncio.ensure_future(self.list_regions())
        elif cmd in ("/firmware", "/fw"):
            await self.fw_check(manual=True)
        elif cmd == "/flash":
            if not getattr(self, "fw", None) or not self.fw.get("new"):
                self.set_status("No newer radio firmware known - try /firmware first")
            elif not self.fw_flash_asset():
                self.set_status("This radio can't be flashed from here. Use https://meshcore.io/flasher")
            else:
                asyncio.create_task(self.fw_flash())
        elif cmd == "/find":
            q = " ".join(args).strip()
            if not q:
                self.set_status("/find words   (add user:name or channel:name to narrow it down)")
            else:
                res = self.search_msgs(q)
                self.pending_find = (q, res)
                self.set_status(f"{len(res)} match{'es' if len(res) != 1 else ''} for \u201c{q}\u201d")
        elif cmd in ("/autoadvert", "/autoadv"):
            t = (args[0].lower() if args else "")
            if t not in self.AUTO_ADV:
                self.set_status(f"/autoadvert off | 6h | 12h | 24h   (now {self.auto_advert_label()})")
            else:
                self.set_status(self.set_auto_advert(t))
        elif cmd == "/outpost":
            t = (args[0].lower() if args else "")
            if t not in ("on", "off"):
                self.set_status(f"/outpost on | off   (now {'ON' if self.outpost() else 'off'})")
            else:
                self.set_status(self.set_outpost(t == "on"))
        elif cmd in ("/blaster", "/rfblaster"):
            t = (args[0].lower() if args else "")
            if t not in ("on", "off"):
                self.set_status(f"/blaster on | off   (now {'ON' if self.blaster() else 'off'})")
            else:
                self.set_status(self.set_blaster(t == "on"))
        elif cmd == "/offline":
            t = (args[0].lower() if args else "")
            if t not in ("on", "off"):
                self.set_status(f"/offline on | off   (now {'ON' if offline_mode() else 'off'})")
            else:
                self.set_status(self.set_offline(t == "on"))
        elif cmd == "/theme":
            t = (args[0].lower() if args else "")
            names = ("normal", "dark", "night", "tokyo", "nord", "gruvbox", "rose", "green", "amber", "light")
            if t not in names:
                self.set_status("/theme " + " | ".join(names) + "  (dashboard only)")
            else:
                save_override({"theme": t})
                self.set_status(f"Theme: {t}")
        elif cmd == "/fav":
            conv = self.current
            if not conv or conv.kind != "dm":
                self.set_status("Open a direct-message contact first, then /fav to star or unstar it")
            else:
                self.set_status(self.toggle_fav(self.fresh_contact(conv).get("public_key") or conv.key[3:],
                                                conv.name))
        elif cmd == "/radio":
            sub = (args[0].lower() if args else "")
            if sub == "backup":
                await self.identity_backup(retire=False)
            elif sub == "retire":
                await self.identity_backup(retire=True)
            elif sub == "restore":
                await self.identity_restore()
            elif sub == "keep":
                self.identity_keep_new()
            else:
                b = ident_load()
                self.set_status("Swap radios: /radio retire (old radio: back up, then new identity), /radio backup "
                                "(back up only), /radio restore (new radio: load your identity), /radio keep. "
                                + (f"Backup on file: {b.get('name')} ({b.get('stage')})" if b else "No backup yet"))
        elif cmd == "/location":
            try:
                a, b = [float(v) for v in " ".join(args).replace(",", " ").split()]
                if not (-90 <= a <= 90 and -180 <= b <= 180):
                    raise ValueError
            except ValueError:
                return self.set_status("Usage: /location 37.7749,-122.4194   (latitude, longitude in decimal)")
            await self.set_location(a, b)
        elif cmd == "/update":
            sub = (args[0].lower() if args else "check")
            if sub == "check":
                await self.check_update()
            elif sub in ("install", "usb"):
                await self.install_update(sub)
            elif sub in ("undo", "rollback"):
                await self.install_update("rollback")
            else:
                self.set_status("Usage: /update  |  /update install  |  /update usb  |  /update undo")
            self.set_status(self.status)
        elif cmd == "/autoadd":
            want = (args[0].lower() if args else "")
            if want not in ("on", "off"):
                return self.set_status("Usage: /autoadd on   (radio adds every node it hears)   or   /autoadd off")
            s = self.settings_now()
            s["manual_add"] = want == "off"
            await self.apply_settings(s)
        elif cmd in ("/remote", "/web"):
            sub = (args[0].lower() if args else "")
            if sub in ("on", "off"):
                ok, msg = self.web_configure(enabled=sub == "on")
            elif sub in ("password", "pass") and len(args) >= 2:
                ok, msg = self.web_configure(password=" ".join(args[1:]))
                if ok:
                    msg = "Remote access password changed (browsers must log in again). " + msg
            elif sub == "port" and len(args) == 2:
                ok, msg = self.web_configure(port=args[1])
            elif not sub:
                st = self.web_status()
                msg = ("Remote access is on: " + "  or  ".join(st["urls"][:2]) if st["on"] else
                       "Remote access is off - /remote password NEW then /remote on" if not st["enabled"] else
                       "Remote access is starting... " + (st.get("error") or ""))
            else:
                msg = "Usage: /remote  |  /remote on  |  /remote off  |  /remote password NEW  |  /remote port 8080"
            self.set_status(msg)
        elif cmd in ("/request", "/feature", "/idea"):
            await self.send_request(" ".join(args))
        elif cmd in ("/nick", "/nickname"):
            cv = self.current
            if not cv or cv.kind != "dm":
                return self.set_status("Open a direct-message contact first, then /nick New Name")
            self.set_status(self.set_nick(cv.key[3:], " ".join(args)))
        elif cmd in ("/report", "/bugreport", "/bug"):
            await self.send_report(" ".join(args))
        elif cmd == "/channels":
            used = ", ".join(f"{i}:{n}" for i, n in sorted(self.chan_slots.items()))
            self.set_status(f"Channel slots {len(self.chan_slots)}/{self.max_chan or '?'} used - {used}")
        else:
            self.set_status(f"Unknown command {cmd} - try /help")
        self.dirty = True

    def find_channel(self, name):
        for c in self.convs.values():
            if c.kind == "ch" and c.name.lower() == name.lower():
                return c
        return None

    async def cmd_join(self, args):
        if not args:
            return self.set_status("Usage: /join #name   or   /join name <32-hex-digit key>")
        if not self.mc or not self.connected:
            return self.set_status("Not connected to the radio")
        name, key = args[0], None
        if name.startswith("#"):
            name = name.lower()          # hashtag key comes from the exact name; MeshCore uses lowercase
            if len(name) < 2:
                return self.set_status("Give the channel a name, e.g. /join #test")
        else:
            if len(args) < 2:
                return self.set_status("Private channel needs its key: /join name <32-hex key>  (or use #name)")
            try:
                key = bytes.fromhex(args[1])
            except ValueError:
                key = b""
            if len(key) != 16:
                return self.set_status("Key must be 32 hex digits (16 bytes)")
        if len(name.encode()) > 31:
            return self.set_status("Channel name too long (31 characters max)")
        existing = self.find_channel(name)
        if existing:
            self.select(existing)
            return self.set_status(f"Already in {existing.label}")
        free = [i for i in range(1, self.max_chan or 8) if i not in self.chan_slots]
        if not free:
            return self.set_status("No free channel slots on the radio - /leave one first")
        idx = free[0]
        try:
            r = await asyncio.wait_for(self.mc.commands.set_channel(idx, name, key), timeout=8)
        except Exception as e:
            log("set_channel failed:\n" + traceback.format_exc())
            return self.set_status(f"Couldn't join the channel ({e}). Try again")
        if r is None or r.type == EventType.ERROR:
            return self.set_status("The radio refused the channel. Its channel list may be full")
        await self.load_channels()
        c = self.convs.get(f"ch:{idx}")
        if c:
            self.select(c)
        self.set_status(f"Joined {name} (slot {idx})")

    async def cmd_leave(self, args):
        if not self.mc or not self.connected:
            return self.set_status("Not connected to the radio")
        c = self.find_channel(args[0].lower() if args and args[0].startswith("#") else args[0]) if args else self.current
        if not c or c.kind != "ch":
            return self.set_status("Pick a channel to leave: /leave #name (or open it and type /leave)")
        if c.chan_idx == 0:
            return self.set_status("The Public channel can't be removed")
        try:
            r = await asyncio.wait_for(self.mc.commands.set_channel(c.chan_idx, "", bytes(16)), timeout=8)
        except Exception as e:
            return self.set_status(f"Couldn't leave the channel ({e}). Try again")
        if r is None or r.type == EventType.ERROR:
            return self.set_status("The radio refused the change. Try again")
        await self.load_channels()
        self.sel = 0
        self.set_status(f"Left {c.label}")

    def select(self, conv):
        for i, c in enumerate(self.order):
            if c is conv:
                self.sel = i
                conv.unread = 0
                self.scroll = 0
        self.dirty = True

    async def load_contacts(self):
        if not self.mc:
            return
        try:
            r = await asyncio.wait_for(self.mc.commands.get_contacts(), timeout=60)   # 300+ contacts take a while
        except Exception as e:
            log(f"get_contacts failed: {e!r}")
            self.contacts_stale = time.time()      # try again shortly
            return
        if r is None or r.type == EventType.ERROR:
            self.contacts_stale = time.time()
            return
        self.contacts_ok = True
        for pk, c in (r.payload or {}).items():
            self.db_merge(c)
        self._ac_t = 0
        rooms = CFG.get("show_rooms", "no").lower() in ("yes", "true", "1")
        for c in self.all_contacts():
            ctype = c.get("type", 1)
            if ctype == 1 or (rooms and ctype == 3):
                pk = c.get("public_key", "")
                if pk:
                    self.conv("dm:" + pk[:12], self.cname(c), "dm", contact=c)
        self.reorder()

    async def load_device_info(self):
        try:
            r = await asyncio.wait_for(self.mc.commands.send_device_query(), timeout=6)
            if r is not None and r.type != EventType.ERROR:
                self.dev_info = r.payload or {}
        except Exception as e:
            log(f"device query failed: {e!r}")
        info = getattr(self.mc, "self_info", None) or {}
        lat, lon = info.get("adv_lat") or 0, info.get("adv_lon") or 0
        self.self_loc = (lat, lon) if (lat or lon) else None
        if not self.self_loc and CFG.get("my_location", "").strip():
            try:
                a, b = [float(x) for x in CFG.get("my_location").split(",")]
                self.self_loc = (a, b)
            except ValueError:
                pass

    # ---------------- software updates
    async def run_updater(self, *args, sudo=False):
        cmd = (["sudo", "-n", UPDATER] if sudo else [UPDATER]) + list(args)
        try:
            proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE,
                                                        stderr=asyncio.subprocess.DEVNULL)
        except Exception as e:
            return {"ok": False, "error": str(e)}
        last = {"ok": False, "error": "no answer from the updater"}
        async for line in proc.stdout:
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if "progress" in d:
                self.update["msg"] = d["progress"]
                self.set_status("Update: " + d["progress"])
            else:
                last = d
        await proc.wait()
        return last

    async def check_update(self, quiet=False):
        if offline_mode():
            self.update.update(state="offline", msg="Offline mode - update checks are off")
            self.dirty = True
            return
        if not os.path.exists(UPDATER):
            self.update.update(state="error", msg="Updater not installed")
            return
        self.update.update(state="checking", msg="Checking for updates...")
        self.dirty = True
        r = await self.run_updater("check")
        self.update["checked"] = time.time()
        if r.get("ok"):
            avail = bool(r.get("available"))
            self.update.update(state="available" if avail else "current", latest=r.get("latest"),
                               notes=r.get("notes") or "", changes=r.get("changes") or [],
                               msg=(f"Version {r.get('latest')} is available" if avail else
                                    f"Up to date (latest is {r.get('latest')})"))
            if avail or not quiet:
                self.set_status(self.update["msg"] + (" - System screen > Install update" if avail else ""))
        else:
            self.update.update(state="error", msg="Couldn't check: " + str(r.get("error", "?")))
            if not quiet:
                self.set_status(self.update["msg"])
        self.dirty = True

    def release_notes(self):
        """Every version's release notes, newest first: the ones installed with this version
        (CHANGELOG.json) plus any newer ones from an available update (marked "new": True)."""
        try:
            with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "CHANGELOG.json")) as f:
                local = [c for c in json.load(f) if isinstance(c, dict) and c.get("version")]
        except (OSError, ValueError):
            local = []
        have = {c["version"] for c in local}
        cur = installed_version()

        def norm(c):   # "notes" may be a text or a list of texts (older entries): always give text
            n = c.get("notes")
            return dict(c, notes=" ".join(str(x) for x in n) if isinstance(n, list) else (n or ""))
        local = [norm(c) for c in local]

        def vt(v):
            try:
                return tuple(int(x) for x in str(v).split("."))
            except ValueError:
                return (0,)
        newer = [dict(norm(c), new=True) for c in (self.update.get("changes") or [])
                 if isinstance(c, dict) and c.get("version") not in have and vt(c.get("version")) > vt(cur)]
        out = newer + [dict(c, new=vt(c["version"]) > vt(cur)) for c in local]
        out.sort(key=lambda c: vt(c.get("version")), reverse=True)
        return out

    async def install_update(self, source="install"):
        if self.update["state"] == "installing":
            return
        if source == "install" and offline_mode():
            self.set_status("Offline mode is on - turn it off on the System screen to download updates "
                            "(updates from a USB stick still work)")
            return
        self.update.update(state="installing",
                           msg={"usb": "Looking for an update on the USB stick...",
                                "rollback": "Restoring the previous version..."}.get(source, "Installing update..."))
        self.set_status(self.update["msg"])
        if getattr(self, "pre_update", None):
            try:
                await asyncio.get_running_loop().run_in_executor(None, self.pre_update)
            except Exception as ex:
                dlog(f"pre-update hook: {ex}")
        r = await self.run_updater(source, sudo=True)
        if r.get("ok") and r.get("installed"):
            self.update.update(state="restarting", msg=f"Installed {r['installed']} - restarting MeshHop...")
        elif r.get("ok"):
            self.update.update(state="current", msg=r.get("msg", "Done"))
        else:
            self.update.update(state="error", msg="Update failed: " + str(r.get("error", "?")))
        self.set_status(self.update["msg"])
        self.dirty = True

    # ---------------- radio firmware: is a newer MeshCore companion build out for this radio?
    FW_API = "https://api.github.com/repos/meshcore-dev/MeshCore/releases?per_page=40"
    FW_FLASHER = "https://meshcore.io/flasher"
    FW_PATH = os.path.join(DATA_DIR, "fw-check.json")
    FW_EVERY = 11.5 * 3600                 # about twice a day

    def fw_on(self):
        return str(CFG.get("fw_check", "on")).strip().lower() != "off"

    @staticmethod
    def fw_tuple(v):
        return tuple(int(x) for x in re.findall(r"\d+", str(v or "").split("-")[0])[:3])

    def fw_state_load(self):
        try:
            with open(self.FW_PATH) as f:
                return json.load(f)
        except (OSError, ValueError):
            return {}

    def fw_state_save(self, **kv):
        d = self.fw_state_load()
        d.update(kv)
        try:
            with open(self.FW_PATH, "w") as f:
                json.dump(d, f)
        except OSError as ex:
            dlog(f"firmware: couldn't save state: {ex!r}")

    @staticmethod
    def _http_json(url):
        import urllib.request
        req = urllib.request.Request(url, headers={"User-Agent": "MeshHop", "Accept": "application/vnd.github+json"})
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.loads(r.read().decode())

    async def fw_check(self, manual=False):
        """Compare the radio's firmware with the newest stable MeshCore companion release (kept in self.fw)."""
        if offline_mode():
            if not getattr(self, "fw", None):
                try:                                    # offline: show the last release we saw (its files may be saved)
                    with open(os.path.join(DATA_DIR, "firmware", "index.json")) as f:
                        self.fw = json.load(f)
                except (OSError, ValueError):
                    pass
            return self.set_status("Offline mode is on - radio firmware can't be checked") if manual else None
        di = getattr(self, "dev_info", None) or {}
        cur, model = str(di.get("ver") or ""), str(di.get("model") or "")
        if not self.mc or not cur:
            return self.set_status("Connect the radio first to check its firmware") if manual else None
        try:
            rels = await asyncio.to_thread(self._http_json, self.FW_API)
        except Exception as ex:
            dlog(f"firmware: release lookup failed: {ex!r}")
            self.fw = {**(getattr(self, "fw", None) or {}), "err": "couldn't reach GitHub"}
            return self.set_status("Couldn't check radio firmware (no internet?)") if manual else None
        comp = [r for r in rels if str(r.get("tag_name", "")).startswith("companion-v")
                and not r.get("prerelease") and not r.get("draft")]
        if not comp:
            return self.set_status("No MeshCore companion release found") if manual else None
        best = max(comp, key=lambda r: self.fw_tuple(r["tag_name"]))
        latest = best["tag_name"].split("companion-", 1)[1]
        norm = lambda x: re.sub(r"[^a-z0-9]+", "", x.lower())                                  # noqa: E731
        key = norm(model)
        usb = [a for a in best.get("assets", []) if "_companion_radio_usb-" in a["name"].lower()]
        base = lambda a: norm(a["name"].lower().split("_companion_radio_usb-")[0])             # noqa: E731
        # the radio reports e.g. "Seeed Xiao S3 WIO", the file is Xiao_S3_WIO_...: the longest file name that fits wins
        fits = [b for b in {base(a) for a in usb} if key and len(b) >= 4 and (b == key or b in key)]
        pick = max(fits, key=len) if fits else None
        assets = [{"name": a["name"], "url": a["browser_download_url"], "size": a.get("size", 0)}
                  for a in usb if pick and base(a) == pick]
        new = self.fw_tuple(latest) > self.fw_tuple(cur)
        boards = []
        names = {a["name"].lower() for a in usb}
        for a in usb:                                   # every nRF52 board in the release, for the Flasher page
            n = a["name"].lower()
            if n.endswith(".zip") and n[:-4] + ".uf2" in names and "rp2040" not in n:
                boards.append({"label": a["name"].split("_companion_radio_usb-")[0].replace("_", " "), "name": a["name"],
                               "url": a["browser_download_url"], "size": a.get("size", 0), "sha256": ""})
        self.fw = {"cur": cur.split("-")[0], "latest": latest, "model": model, "new": new, "assets": assets, "boards": boards,
                   "url": best.get("html_url") or "https://github.com/meshcore-dev/MeshCore/releases",
                   "flasher": self.FW_FLASHER, "checked": time.time(), "err": ""}
        self.fw_state_save(checked=time.time())
        try:                                            # remembered so the Flasher still works with no internet
            os.makedirs(os.path.join(DATA_DIR, "firmware"), exist_ok=True)
            with open(os.path.join(DATA_DIR, "firmware", "index.json"), "w") as f:
                json.dump(self.fw, f)
        except OSError:
            pass
        dlog(f"firmware: radio {model!r} on {cur}, latest companion {latest} -> {'NEW' if new else 'up to date'}, "
             f"{len(assets)} matching file(s)")
        if new and self.fw_state_load().get("alerted") != f"{model}|{latest}":
            self.fw_alert = True
            self.set_status(f"New radio firmware {latest} is available for your {model or 'radio'}")
        elif manual:
            self.set_status(f"Radio firmware {cur.split('-')[0]}: " + (f"{latest} is available" if new else "up to date"))
        self.dirty = True

    def fw_flash_asset(self):
        """The .zip for this radio, if it is a board we can flash from here (nRF52: RAK4631, T1000-E, Xiao nRF52...).
        nRF52 releases ship a .uf2 and a .zip with the same name; ESP32 and RP2040 boards don't."""
        fw = getattr(self, "fw", None) or {}
        names = {a["name"].lower() for a in fw.get("assets", [])}
        return next((a for a in fw.get("assets", [])
                     if a["name"].lower().endswith(".zip") and a["name"].lower()[:-4] + ".uf2" in names
                     and "rp2040" not in a["name"].lower()), None)

    @staticmethod
    def _download(url, path, limit=8 * 1024 * 1024):
        import urllib.request
        req = urllib.request.Request(url, headers={"User-Agent": "MeshHop"})
        with urllib.request.urlopen(req, timeout=60) as r, open(path, "wb") as f:
            n = 0
            while True:
                b = r.read(65536)
                if not b:
                    break
                n += len(b)
                if n > limit:
                    raise ValueError("file too large")
                f.write(b)
        return n

    @staticmethod
    def fw_cache_path(job):
        return os.path.join(DATA_DIR, "firmware", re.sub(r"[^A-Za-z0-9._-]", "_", job["name"]))

    def fw_saved(self, job):
        """True if this firmware file is already saved on the Pi (right size, matching checksum if known)."""
        path = self.fw_cache_path(job)
        try:
            if not os.path.isfile(path) or (job.get("size") and os.path.getsize(path) != job["size"]):
                return False
            if job.get("sha256"):
                import hashlib
                with open(path, "rb") as f:
                    return hashlib.sha256(f.read()).hexdigest() == str(job["sha256"]).lower()
            return os.path.getsize(path) > 0
        except OSError:
            return False

    async def fw_save(self, job):
        """Download a firmware file and keep it on the Pi for offline flashing (no radio needed)."""
        if self.fw_saved(job):
            return self.set_status(f"{job['name']} is already saved on the Pi")
        if offline_mode():
            return self.set_status("Offline mode is on - turn it off to download firmware")
        self.set_status(f"Downloading {job['name']}...")
        path = self.fw_cache_path(job)
        part = path + ".part"
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            n = await asyncio.to_thread(self._download, job["url"], part)
            if job.get("size") and n != job["size"]:
                raise ValueError(f"download is {n} bytes, expected {job['size']}")
            if job.get("sha256"):
                import hashlib
                with open(part, "rb") as f:
                    if hashlib.sha256(f.read()).hexdigest() != str(job["sha256"]).lower():
                        raise ValueError("the download doesn't match its checksum")
            os.replace(part, path)
            dlog(f"firmware: saved {job['name']} for offline use ({n} bytes)")
            self.set_status(f"Saved {job['name']} on the Pi for offline use")
        except Exception as ex:
            dlog(f"firmware: save failed: {ex!r}")
            self.set_status(f"Couldn't save the firmware: {ex}")
        finally:
            try:
                os.remove(part)
            except OSError:
                pass
        self.dirty = True

    # Stock bootloader packages (SoftDevice + bootloader, the update format the nRF52 serial updater speaks). Each file is
    # pinned by size and checksum, so only these exact known-good files are ever written. Used for "update" and "restore".
    BL_BOARDS = [
        {"label": "RAK4631 (WisBlock Core)", "key": "rak4631", "version": "0.4.4",
         "name": "wiscore_rak4631_board_bootloader-0.4.4_s140_6.1.1.zip", "size": 190874,
         "url": "https://raw.githubusercontent.com/RAKWireless/WisBlock/master/bootloader/RAK4630/Latest/"
                "wiscore_rak4631_board_bootloader-0.4.4_s140_6.1.1.zip",
         "sha256": "df99fee1ceb4ec77c171ec5d2529c604cd0cce891f51c15de8a32825a8a3f8c7"},
        {"label": "RAK3401 1W (OTA-fix bootloader)", "key": "rak3401", "version": "0.9.2-OTAFIX2.3",
         "name": "wiscore_rak3401_bootloader-0.9.2-OTAFIX2.3-BP1.4_s140_6.1.1.zip", "size": 190873,
         "url": "https://github.com/oltaco/Adafruit_nRF52_Bootloader_OTAFIX/releases/download/0.9.2-OTAFIX2.3-BP1.4/"
                "wiscore_rak3401_bootloader-0.9.2-OTAFIX2.3-BP1.4_s140_6.1.1.zip",
         "sha256": "6afca4b70e1391faa426549a7708d0c05d9eb1d9e267d4e21ad3ec7ce607c2be"},
        {"label": "Seeed XIAO nRF52840", "key": "xiao", "version": "0.11.0",
         "name": "xiao_nrf52840_ble_bootloader-0.11.0_s140_7.3.0.zip", "size": 192586,
         "url": "https://github.com/adafruit/Adafruit_nRF52_Bootloader/releases/download/0.11.0/"
                "xiao_nrf52840_ble_bootloader-0.11.0_s140_7.3.0.zip",
         "sha256": "cf48c2815f8aa5ae64f3ed5f7a106c13e04a1b311d75bfe0f0f0eb29d56b653d"},
        {"label": "Seeed XIAO nRF52840 Sense", "key": "xiao",  "version": "0.11.0",
         "name": "xiao_nrf52840_ble_sense_bootloader-0.11.0_s140_7.3.0.zip", "size": 192586,
         "url": "https://github.com/adafruit/Adafruit_nRF52_Bootloader/releases/download/0.11.0/"
                "xiao_nrf52840_ble_sense_bootloader-0.11.0_s140_7.3.0.zip",
         "sha256": "813a7f80624d70d5bff18983c70380565acec0173457b80020411624fbca32f9"},
    ]

    def bl_job(self, b):
        return {"label": f"{b['label']} bootloader {b['version']}", "name": b["name"], "url": b["url"],
                "size": b["size"], "sha256": b["sha256"], "kind": "bootloader"}

    def bl_guess(self, label):
        """Which bootloader entry fits this radio's USB name (None if unsure)."""
        t = re.sub(r"[^a-z0-9]", "", str(label or "").lower())
        for i, b in enumerate(self.BL_BOARDS):
            if b["key"] in t and ("sense" in b["label"].lower()) == ("sense" in t):
                return i
        return None

    FW_CUSTOM_URL = ""          # the signed custom-firmware list on Google Drive (see publish-firmware.py)

    async def fw_on_connect(self):
        """A radio was just plugged in / reconnected: check its firmware quietly. Nothing shows unless there is an update."""
        try:
            await asyncio.sleep(8)               # let the radio's version load first
            if not (self.fw_on() and self.mc and not offline_mode()):
                dlog(f"firmware: on-connect check skipped (on={self.fw_on()} radio={bool(self.mc)} offline={offline_mode()})")
                return
            di = getattr(self, "dev_info", None) or {}
            key = (di.get("model"), di.get("ver"))
            if key == getattr(self, "_fw_seen", None) and time.time() - self.fw_state_load().get("checked", 0) < 1800:
                return
            self._fw_seen = key
            dlog(f"firmware: radio connected ({key[0]} {key[1]}), checking for an update")
            await self.fw_check()
        except Exception as ex:
            dlog(f"firmware: on-connect check failed: {ex!r}")

    def fw_ports(self):
        """Radios plugged into this Pi (USB serial devices), the one MeshHop is connected to first."""
        mine = getattr(self, "port_real", None) or (os.path.realpath(self.port) if getattr(self, "port", None) else None)
        out = []
        for p in sorted(glob.glob("/dev/serial/by-id/*")):
            lab = re.sub(r"-if\d+$", "", re.sub(r"^usb-", "", os.path.basename(p))).replace("_", " ")
            out.append({"port": p, "label": lab, "mine": bool(mine) and os.path.realpath(p) == mine})
        out.sort(key=lambda d: not d["mine"])
        return out

    def fw_boards(self, src):
        return list(((getattr(self, "fwc", None) if src else getattr(self, "fw", None)) or {}).get("boards") or [])

    @staticmethod
    def fw_guess(boards, *hints):
        """Which board in the list matches these radio names (longest name that fits wins), or None."""
        norm = lambda x: re.sub(r"[^a-z0-9]+", "", str(x or "").lower())                       # noqa: E731
        key = "".join(norm(h) for h in hints)
        best, bl = None, 0
        for i, b in enumerate(boards):
            k = norm(b["label"])
            if len(k) >= 4 and k in key and len(k) > bl:
                best, bl = i, len(k)
        return best

    async def fw_custom_check(self, manual=False):
        """Read the signed list of my own firmware builds (Google Drive). The signature is checked before anything is shown."""
        url = str(CFG.get("fw_custom_url", "")).strip()
        if not url:
            try:
                with open(os.path.join(os.path.dirname(UPDATER), "custom-fw-url")) as f:
                    url = f.read().strip()
            except OSError:
                url = ""
        if offline_mode():
            self.fwc = {"err": "Offline mode is on", "boards": []}
            return
        if not url:
            self.fwc = {"err": "No custom firmware list is set up yet", "boards": [], "checked": time.time()}
            return
        r = await self.run_updater("fwcustom", url)
        if r.get("ok"):
            self.fwc = {**{k: r.get(k) for k in ("name", "version", "date", "notes")},
                        "boards": [b for b in (r.get("boards") or []) if isinstance(b, dict) and b.get("url") and b.get("label")],
                        "err": "", "checked": time.time()}
        else:
            self.fwc = {"err": str(r.get("error", "couldn't read the custom firmware list")), "boards": [], "checked": time.time()}
        dlog(f"firmware: custom list: {self.fwc.get('name')} {self.fwc.get('version')} {len(self.fwc['boards'])} board(s) err={self.fwc.get('err')}")
        self.dirty = True

    async def fw_flash(self, port=None, job=None):
        """Download a firmware file, put the radio into its update mode and write it. Takes about a minute.
        With no arguments: the radio MeshHop is using, with the official release for it."""
        if getattr(self, "flashing", False):
            return
        fw = getattr(self, "fw", None) or {}
        if job is None:
            a = self.fw_flash_asset()
            if a:
                job = {"label": fw.get("latest", "the new firmware"), "name": a["name"], "url": a["url"],
                       "size": a.get("size", 0), "sha256": ""}
        if not job or not (port or self.mc):
            return self.set_status("Can't flash this radio from here - use the MeshCore flasher")
        fwdir = os.path.join(DATA_DIR, "firmware")                  # every firmware file used is kept here for offline use
        path = os.path.join(fwdir, re.sub(r"[^A-Za-z0-9._-]", "_", job["name"]))

        def saved_ok():
            """A saved copy that is the right size (and matches its checksum, if the list gives one)."""
            try:
                if not os.path.isfile(path) or (job.get("size") and os.path.getsize(path) != job["size"]):
                    return False
                if job.get("sha256"):
                    import hashlib
                    with open(path, "rb") as f:
                        return hashlib.sha256(f.read()).hexdigest() == str(job["sha256"]).lower()
                return os.path.getsize(path) > 0
            except OSError:
                return False
        have = saved_ok()
        if offline_mode() and not have:
            return self.set_status("Offline mode is on and this firmware isn't saved on the Pi - turn it off to download it")
        port = port or self.port or self.find_port()
        own = bool(self.port) and os.path.realpath(port) == (getattr(self, "port_real", None) or os.path.realpath(self.port))
        self.flashing, self.flash_done, self.flash_ok = True, False, False
        self.flash_msg = "Using the saved firmware" if have else "Downloading the new firmware"
        self.dirty = True
        dlog(f"firmware: flashing {job['name']} onto {port} (own radio: {own}, {'saved copy' if have else 'downloading'})")
        try:
            if not have:
                os.makedirs(fwdir, exist_ok=True)
                part = path + ".part"
                try:
                    n = await asyncio.to_thread(self._download, job["url"], part)
                    if job.get("size") and n != job["size"]:
                        raise ValueError(f"download is {n} bytes, expected {job['size']}")
                    if job.get("sha256"):
                        import hashlib
                        with open(part, "rb") as f:
                            if hashlib.sha256(f.read()).hexdigest() != str(job["sha256"]).lower():
                                raise ValueError("the download doesn't match its checksum, so nothing was written")
                    os.replace(part, path)                      # only a good file is kept
                    dlog(f"firmware: saved {job['name']} for offline use ({n} bytes)")
                finally:
                    try:
                        os.remove(part)
                    except OSError:
                        pass
            if own:
                self.flash_hold = True
                self.flash_msg = "Disconnecting from the radio"
                self.dirty = True
                try:
                    await asyncio.wait_for(self.mc.disconnect(), timeout=4)
                except Exception:
                    pass
            proc = await asyncio.create_subprocess_exec("sudo", "-n", UPDATER, "flash", port, path,
                                                        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
            last = {"ok": False, "error": "no answer from the flasher"}
            async for line in proc.stdout:
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                if "progress" in d:
                    self.flash_msg = d["progress"]
                    dlog("firmware: " + d["progress"])
                    self.dirty = True
                else:
                    last = d
            await proc.wait()
            self.flash_ok = bool(last.get("ok"))
            if job.get("kind") == "bootloader":
                self.flash_msg = (f"Done. {job['label']} is installed. If the radio doesn't start MeshCore, flash its firmware again."
                                  if self.flash_ok else "Bootloader update failed: " + str(last.get("error", "?")))
            else:
                self.flash_msg = (f"Done. The radio restarted on {job['label']}."
                                  if self.flash_ok else "Flashing failed: " + str(last.get("error", "?")))
        except Exception as ex:
            self.flash_ok, self.flash_msg = False, f"Flashing stopped: {ex}"
        dlog(f"firmware: flash {'ok' if self.flash_ok else 'FAILED'}: {self.flash_msg}")
        self.flash_hold = False
        self.flashing, self.flash_done = False, True
        self.dirty = True
        if self.flash_ok and own:
            for _ in range(60):                  # wait for the radio to reconnect, then re-read its version
                await asyncio.sleep(2)
                if self.connected:
                    break
            await asyncio.sleep(3)
            await self.fw_check(manual=True)

    def fw_ack(self):
        """He has seen the alert: don't raise it again for this version."""
        self.fw_alert = False
        fw = getattr(self, "fw", None) or {}
        if fw.get("latest"):
            self.fw_state_save(alerted=f"{fw.get('model')}|{fw['latest']}")

    def fw_line(self):
        fw = getattr(self, "fw", None)
        if not fw:
            return "not checked yet"
        if fw.get("err") and not fw.get("latest"):
            return fw["err"]
        return f"{fw['latest']} available (you have {fw['cur']})" if fw.get("new") else f"{fw['cur']}, up to date"

    async def fw_loop(self):
        await asyncio.sleep(150)               # let the radio connect first
        while True:
            try:
                if self.fw_on() and self.mc and not offline_mode() and \
                        time.time() - self.fw_state_load().get("checked", 0) >= self.FW_EVERY:
                    await self.fw_check()
                elif not getattr(self, "fw", None) and self.fw_on() and self.mc and not offline_mode():
                    await self.fw_check()      # after a restart: refresh what we show, no alert spam (alerted is remembered)
            except Exception as ex:
                dlog(f"firmware: loop error {ex!r}")
            await asyncio.sleep(600)

    async def update_loop(self):
        await asyncio.sleep(20)
        try:
            await self.away_cmd("status")      # so the phone app and notifications know the away-from-home address
        except Exception as e:
            log(f"away status failed: {e!r}")
        await asyncio.sleep(70)  # let the radio connect first
        while True:
            try:
                await self.check_update(quiet=True)
            except Exception as e:
                log(f"update check failed: {e!r}")
            await asyncio.sleep(3600 if self.update["state"] == "error" else 10 * 60)

    # ---------------- node settings
    # ---------------- nicknames (only on this Pi; keyed by the node's public key)
    NICK_PATH = os.path.join(DATA_DIR, "nicknames.json")

    def load_nicks(self):
        try:
            with open(self.NICK_PATH) as f:
                d = json.load(f)
            return {str(k)[:12]: str(v) for k, v in d.items() if v}
        except (OSError, ValueError):
            return {}

    def nick(self, pk):
        return self.nicks.get((pk or "")[:12])

    def cname(self, ct):
        """The name to show for a contact: its nickname, or the name it advertises."""
        pk = (ct or {}).get("public_key", "")
        n = self.nick(pk)
        if n:
            return n
        return clean((ct or {}).get("adv_name") or pk[:8] or "?")

    def sender_name(self, who):
        """Channel messages only carry the sender's advertised name: show its nickname if it has one."""
        if not who or not self.nicks:
            return who
        if time.time() - self._nick_names_t > 5:
            self._nick_names_t = time.time()
            self._nick_names = {clean(c.get("adv_name") or ""): self.nicks[c["public_key"][:12]]
                                for c in self.all_contacts()
                                if c.get("public_key", "")[:12] in self.nicks and c.get("adv_name")}
        return self._nick_names.get(who, who)

    def who_label(self, m, conv):
        if m["dir"] == "out":
            return "me"
        if conv.kind == "dm":
            return conv.name
        return self.sender_name(m["who"]) or conv.name

    # ---------------- favourites (only on this Pi; keyed by the node's public key)
    FAV_PATH = os.path.join(DATA_DIR, "favorites.json")

    def load_favs(self):
        for path in (self.FAV_PATH, self.FAV_PATH + ".bak"):       # the backup copy is used if the main file is damaged
            try:
                with open(path) as f:
                    fav = {str(k)[:12] for k in json.load(f) if k}
                if fav or path != self.FAV_PATH or not os.path.exists(self.FAV_PATH + ".bak"):
                    if path != self.FAV_PATH:
                        log(f"favorites file was unreadable - restored {len(fav)} from the backup copy")
                    return fav
            except (OSError, ValueError, TypeError):
                pass
        return set()

    def is_fav(self, pk):
        return (pk or "")[:12] in self.favs

    def toggle_fav(self, pk, name=""):
        """Star or unstar a contact. Returns a status message."""
        key = (pk or "")[:12]
        if len(key) < 12:
            return "No contact to favorite"
        on = key not in self.favs
        (self.favs.add if on else self.favs.discard)(key)
        tmp = self.FAV_PATH + ".tmp"
        try:
            with open(tmp, "w") as f:
                json.dump(sorted(self.favs), f)
                f.flush()
                os.fsync(f.fileno())
            if os.path.exists(self.FAV_PATH) and os.path.getsize(self.FAV_PATH) > 2:
                shutil.copy2(self.FAV_PATH, self.FAV_PATH + ".bak")
            os.replace(tmp, self.FAV_PATH)
        except OSError as e:
            return f"Could not save favorites: {e}"
        self.dirty = True
        return f"{name or 'Contact'} {'added to' if on else 'removed from'} favorites"

    # ---------------- message sounds: on/off for the whole Pi, plus muted chats (only on this Pi)
    MUTE_PATH = os.path.join(DATA_DIR, "muted.json")

    def sound_on(self):
        return CFG.get("sound", "yes").lower() in ("yes", "true", "1", "on")

    def set_sound(self, on):
        save_override({"sound": "yes" if on else "no"})
        return "Message sounds on" if on else "Message sounds off"

    def muted(self):
        if not hasattr(self, "_muted"):
            try:
                with open(self.MUTE_PATH) as f:
                    self._muted = {str(k) for k in json.load(f) if k}
            except (OSError, ValueError, TypeError):
                self._muted = set()
        return self._muted

    def is_muted(self, key):
        return key in self.muted()

    def toggle_mute(self, key, label=""):
        """Mute or unmute one chat's sound. Returns a status message."""
        mu = self.muted()
        on = key not in mu
        (mu.add if on else mu.discard)(key)
        tmp = self.MUTE_PATH + ".tmp"
        try:
            with open(tmp, "w") as f:
                json.dump(sorted(mu), f)
            os.replace(tmp, self.MUTE_PATH)
        except OSError as e:
            return f"Could not save: {e}"
        self.dirty = True
        return f"{label or 'Chat'} {'muted' if on else 'unmuted'}"

    # chats whose new messages don't add to the unread counts (only on this Pi)
    NOCOUNT_PATH = os.path.join(DATA_DIR, "nocount.json")

    def nocount(self):
        if not hasattr(self, "_nocount"):
            try:
                with open(self.NOCOUNT_PATH) as f:
                    self._nocount = {str(k) for k in json.load(f) if k}
            except (OSError, ValueError, TypeError):
                self._nocount = set()
        return self._nocount

    def is_nocount(self, key):
        return key in self.nocount()

    def toggle_nocount(self, key, label=""):
        """Turn one chat's unread count off or on. Returns a status message."""
        nc = self.nocount()
        off = key not in nc
        (nc.add if off else nc.discard)(key)
        tmp = self.NOCOUNT_PATH + ".tmp"
        try:
            with open(tmp, "w") as f:
                json.dump(sorted(nc), f)
            os.replace(tmp, self.NOCOUNT_PATH)
        except OSError as e:
            return f"Could not save: {e}"
        if off and key in self.convs:
            self.convs[key].unread = 0
        self.dirty = True
        return f"{label or 'Chat'}: unread count {'off' if off else 'on'}"

    # per-chat sound choice; "_dm" and "_ch" hold the defaults for all direct messages / all channels
    SOUND_PATH = os.path.join(DATA_DIR, "sounds.json")

    def chat_sounds(self):
        if not hasattr(self, "_sounds"):
            try:
                with open(self.SOUND_PATH) as f:
                    d = json.load(f)
                self._sounds = {str(k): v for k, v in d.items() if v in SOUND_NAMES}
            except (OSError, ValueError, TypeError, AttributeError):
                self._sounds = {}
        return self._sounds

    def default_sound(self, kind):
        kind = "dm" if kind == "dm" else "ch"
        return self.chat_sounds().get("_" + kind) or DEFAULT_SOUNDS[kind]

    def sound_for(self, key, kind):
        """The sound a new message in this chat makes."""
        return self.chat_sounds().get(key) or self.default_sound(kind)

    def set_chat_sound(self, key, sid, label=""):
        """Pick a sound for one chat (key) or the defaults ("_dm" / "_ch"). sid "" = back to the default."""
        d = self.chat_sounds()
        if sid and sid not in SOUND_NAMES:
            return "Unknown sound"
        if sid:
            d[key] = sid
        else:
            d.pop(key, None)
        tmp = self.SOUND_PATH + ".tmp"
        try:
            with open(tmp, "w") as f:
                json.dump(d, f, indent=1)
            os.replace(tmp, self.SOUND_PATH)
        except OSError as e:
            return f"Could not save: {e}"
        self.dirty = True
        who = {"_dm": "All direct messages", "_ch": "All channels"}.get(key, label or "This chat")
        if not sid:
            return f"{who}: back to the default sound"
        return f"{who}: {SOUND_NAMES[sid]}"

    def set_offline(self, on):
        """Turn offline mode on or off. Returns a status message."""
        save_override({"offline": "yes" if on else "no"})
        log(f"offline mode {'on' if on else 'off'}")
        if on:
            self.update.update(state="offline", msg="Offline mode - update checks are off")
            if (getattr(self, "away", None) or {}).get("state") == "Running":
                try:                                                  # remember it, so going back online restores it
                    open(os.path.join(DATA_DIR, "away-was-on"), "w").close()
                except OSError:
                    pass
                asyncio.create_task(self.away_cmd("down"))           # off the grid means off Tailscale too
            asyncio.create_task(self.wifi_cmd("off"))                # and the Wi-Fi radio goes off
        else:
            asyncio.create_task(self.wifi_cmd("on"))
            marker = os.path.join(DATA_DIR, "away-was-on")
            if os.path.exists(marker):                                # away-from-home access was on before offline mode
                try:
                    os.remove(marker)
                except OSError:
                    pass
                async def _away_back():
                    await asyncio.sleep(8)                            # let the network come back first
                    await self.away_cmd("up")
                asyncio.create_task(_away_back())
            self.update.update(state="", msg="")
            asyncio.create_task(self.check_update(quiet=True))
        self.dirty = True
        return ("Offline mode ON - Wi-Fi is switched off and MeshHop won't use the internet" if on else
                "Offline mode off - internet features are back")

    def set_nick(self, pk, nick):
        """Give a contact a nickname (empty removes it). Returns a status message."""
        key = (pk or "")[:12]
        if len(key) < 12:
            return "No contact to nickname"
        nick = " ".join(clean(nick or "").split())[:31]
        if nick:
            self.nicks[key] = nick
        else:
            self.nicks.pop(key, None)
        tmp = self.NICK_PATH + ".tmp"
        try:
            with open(tmp, "w") as f:
                json.dump(self.nicks, f, indent=1)
            os.replace(tmp, self.NICK_PATH)
        except OSError as e:
            return f"Could not save the nickname: {e}"
        self._nick_names_t = 0
        conv = self.convs.get("dm:" + key)
        ct = next((c for c in self.all_contacts() if c.get("public_key", "").startswith(key)), None) or \
            (conv.contact if conv else None) or {}
        real = clean(ct.get("adv_name") or key[:8])
        if conv is not None:
            conv.name = nick or real
            self.reorder()
        self.dirty = True
        return f"{real} is now shown as {nick}" if nick else f"Nickname removed - showing {real}"

    async def send_request(self, text):
        """Send a feature request (just the text and a few basics - no logs)."""
        text = " ".join(str(text or "").split())
        if len(text) < 3:
            return False, "Type your idea first"
        if offline_mode():
            return False, "Offline mode is on - turn it off on the System screen to send this"
        try:
            import bugreport
        except ImportError:
            return False, "Feature requests need a newer MeshHop"
        node = self.node_name if self.node_name and self.node_name != "-" else ""
        try:
            ok, msg = await asyncio.get_running_loop().run_in_executor(
                None, lambda: bugreport.send_request(text, node, bugreport.report_url(CFG)))
        except Exception as e:
            ok, msg = False, f"Could not send: {e}"
        log(f"feature request: {msg}")
        self.set_status(msg)
        return ok, msg

    # ---------------- problem reports
    RUN_MARK = os.path.join(DATA_DIR, "running")

    @staticmethod
    def boot_id():
        try:
            return open("/proc/sys/kernel/random/boot_id").read().strip()
        except OSError:
            return ""

    def ended_by_early_reboot(self):
        """True if the previous run was on an earlier boot and only lived a few seconds: a fresh SD card's first
        start is followed by the Pi's own first-boot restart (it resizes the card), which isn't a MeshHop crash."""
        try:
            parts = open(self.RUN_MARK).read().split()
            started, bid = float(parts[1]), (parts[2] if len(parts) > 2 else "")
            lived = os.stat(self.RUN_MARK).st_mtime - started          # the marker is touched once a minute
        except (OSError, IndexError, ValueError):
            return False
        return bool(bid) and bid != self.boot_id() and lived < 75

    def crash_watch(self):
        """If the last run didn't end cleanly (crash, freeze, power loss), send a report automatically.
        A marker file exists while MeshHop runs; a clean exit or a normal stop/reboot removes it."""
        dirty = os.path.exists(self.RUN_MARK)
        if dirty and self.ended_by_early_reboot():
            log("the last run was cut short by a reboot within seconds of starting (the Pi's first-boot setup?) - "
                "not a crash")
            dirty = False
        need = os.path.join(DATA_DIR, "reboot-needed")
        if os.path.exists(need):
            try:
                if "dwc_otg.fiq_fsm_enable=0" in open("/proc/cmdline").read():
                    os.remove(need)   # the Pi has restarted since the update - all done
                else:
                    self.update["msg"] = "Update installed - restart the Pi to finish (System > Reboot)"
                    self.set_status(self.update["msg"])
            except OSError:
                pass
        try:
            with open(self.RUN_MARK, "w") as f:
                f.write(f"{os.getpid()} {time.time():.0f} {self.boot_id()}\n")
        except OSError:
            pass

        def clean_exit(*_):
            try:
                self.save_nodedb(force=True)
                self.flush_packets(force=True)
            except Exception:
                pass
            try:
                os.remove(self.RUN_MARK)
            except OSError:
                pass
        import atexit
        import signal
        atexit.register(clean_exit)

        def on_term(signum, frame):  # a normal stop/restart/reboot: not a crash
            clean_exit()
            os._exit(0)            # same as before: stop at once
        try:
            signal.signal(signal.SIGTERM, on_term)
            signal.signal(signal.SIGHUP, on_term)  # the console hangs up first when the service stops
        except (ValueError, OSError):
            pass
        auto = (CFG.get("report_auto", "yes") or "yes").lower() not in ("no", "off", "false", "0")
        if dirty and auto:
            asyncio.create_task(self.auto_report())

    async def auto_report(self):
        if offline_mode():
            log("auto report skipped: offline mode")
            return
        stamp = os.path.join(DATA_DIR, "reports", "last-auto")
        try:
            recent = [float(t) for t in open(stamp).read().split()]
        except (OSError, ValueError):
            recent = []
        recent = [t for t in recent if time.time() - t < 6 * 3600]
        if len(recent) >= 3:
            log("auto report skipped: 3 already sent in the last 6 hours")
            return
        await asyncio.sleep(8)  # let the network come up
        for attempt in range(12):
            ok, msg = await self.send_report("", reason="crash")
            if ok:
                os.makedirs(os.path.dirname(stamp), exist_ok=True)
                with open(stamp, "w") as f:
                    f.write(" ".join(f"{t:.0f}" for t in recent + [time.time()]))
                return
            await asyncio.sleep(20)

    async def send_report(self, note="", reason="manual", shot=None):
        """Collect logs and send them (in a worker thread). Returns (ok, message)."""
        if self.report["state"] == "sending":
            return False, "A report is already being sent"
        if offline_mode():
            return False, "Offline mode is on - turn it off on the System screen to send a report"
        try:
            import bugreport
        except ImportError:
            return False, "Problem reports need MeshHop 1.4.2 or newer"
        self.report = {"state": "sending", "msg": "Collecting logs and sending..."}
        if reason == "manual":
            self.set_status("Sending problem report...")
        node = self.node_name if self.node_name and self.node_name != "-" else ""
        try:
            ok, msg, path = await asyncio.get_running_loop().run_in_executor(
                None, lambda: bugreport.send(DATA_DIR, note, reason, node, bugreport.report_url(CFG), CONF_PATH, shot))
        except Exception as e:
            ok, msg = False, f"Report failed: {e}"
        log(f"problem report ({reason}): {msg}")
        self.report = {"state": "sent" if ok else "error", "msg": msg, "t": time.time()}
        if reason == "manual":
            self.set_status(msg)
        self.dirty = True
        return ok, msg

    # ---------------- web access
    # ---------------- phone notifications: incoming messages pushed to the ntfy app on a private topic
    NOTIFY_SERVER = "https://ntfy.sh"

    def notify_settings(self):
        mode = (CFG.get("notify", "off") or "off").lower()
        return {"mode": mode if mode in ("off", "dm", "all") else "off",
                "topic": CFG.get("notify_topic", "") or "",
                "text": (CFG.get("notify_text", "yes") or "yes").lower() in ("yes", "on", "true", "1"),
                "server": self.NOTIFY_SERVER, "offline": offline_mode()}

    def notify_configure(self, mode=None, text=None, new_topic=False):
        vals = {}
        if mode in ("off", "dm", "all"):
            vals["notify"] = mode
        if text is not None:
            vals["notify_text"] = "yes" if text else "no"
        if new_topic or (mode in ("dm", "all") and not CFG.get("notify_topic")):
            import secrets
            vals["notify_topic"] = "meshterm-" + secrets.token_hex(8)     # hard to guess = private
        if vals:
            save_override(vals)
        return self.notify_settings()

    def notify_msg(self, conv, who, text, test=False):
        ns = self.notify_settings()
        if not test:
            if ns["mode"] == "off" or (ns["mode"] == "dm" and conv.kind != "dm") or self.is_muted(conv.key):
                return
            now = time.time()
            last = getattr(self, "_notify_last", {})
            if conv.kind != "dm" and now - last.get(conv.key, 0) < 20:     # busy channels: one ping per 20 s
                return
            last[conv.key] = now
            self._notify_last = last
        if not ns["topic"] or ns["offline"]:
            return
        title = f"{who}" if conv.kind == "dm" else f"{who} in {conv.label}"
        body = text if ns["text"] else ("New direct message" if conv.kind == "dm" else "New message")
        job = {"topic": ns["topic"], "title": f"{title} - {self.node_name or 'MeshHop'}"[:120],
               "message": body[:500] or "-", "tags": ["speech_balloon" if conv.kind == "dm" else "satellite"]}
        try:
            if (CFG.get("web_enabled", "no") or "no").lower() == "yes":
                import webui
                u = [self.away_url()] if self.away_url() else webui.urls(CFG.get("web_port", "8080") or "8080")
                if u and u[0]:
                    job["click"] = u[0] + "/#chats"
        except Exception:
            pass
        q = getattr(self, "_notify_q", None)
        if q is None:
            import queue
            import threading
            q = self._notify_q = queue.Queue(maxsize=50)

            def worker():
                import urllib.request
                while True:
                    j = q.get()
                    try:
                        req = urllib.request.Request(self.NOTIFY_SERVER, data=json.dumps(j).encode(),
                                                     headers={"Content-Type": "application/json"}, method="POST")
                        urllib.request.urlopen(req, timeout=10).read()
                    except Exception as ex:
                        log(f"notification not sent: {ex!r}")
            threading.Thread(target=worker, daemon=True, name="notify").start()
        try:
            q.put_nowait(job)
        except Exception:
            pass

    # ---------------- away from home: the web app over Tailscale (a free private network)
    async def away_cmd(self, sub="status"):
        if not os.path.exists(UPDATER):
            self.away = {"ok": False, "error": "updater missing"}
            return self.away
        if sub != "status":
            self.away_busy, self.away_msg = sub, ""
            self.dirty = True
        last = {"ok": False, "error": "no answer"}
        try:
            proc = await asyncio.create_subprocess_exec("sudo", "-n", UPDATER, "away", sub,
                                                        stdout=asyncio.subprocess.PIPE,
                                                        stderr=asyncio.subprocess.DEVNULL)
            async for line in proc.stdout:
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                if "progress" in d:
                    self.away_msg = d["progress"]
                    self.dirty = True
                else:
                    last = d
            await proc.wait()
        except Exception as e:
            last = {"ok": False, "error": str(e)}
        if last.get("ok") or "installed" in last:
            self.away = last
        else:
            self.away = dict(getattr(self, "away", None) or {}, error=last.get("error", "failed"))
            if sub != "status":
                log(f"away {sub}: {last.get('error')}")
        self.away_t = time.time()
        if sub != "status":
            self.away_busy, self.away_msg = None, ""
        self.dirty = True
        return self.away

    async def wifi_cmd(self, sub="status", payload=None):
        """Wi-Fi through the root updater. Answers {ok, ...}; progress text lands in self.wifi_msg."""
        if not os.path.exists(UPDATER):
            return {"ok": False, "error": "updater missing"}
        cmd = ([UPDATER] if sub == "status" else ["sudo", "-n", UPDATER]) + ["wifi", sub]
        last = {"ok": False, "error": "no answer"}
        try:
            proc = await asyncio.create_subprocess_exec(*cmd, stdin=asyncio.subprocess.PIPE,
                                                        stdout=asyncio.subprocess.PIPE,
                                                        stderr=asyncio.subprocess.DEVNULL)
            if payload is not None:
                proc.stdin.write((json.dumps(payload) + "\n").encode())
            proc.stdin.close()
            async for line in proc.stdout:
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                if "progress" in d:
                    self.wifi_msg = d["progress"]
                    self.dirty = True
                else:
                    last = d
            await proc.wait()
        except Exception as e:
            last = {"ok": False, "error": str(e)}
        if sub in ("status", "connect") and last.get("ok"):
            self.wifi = last
        self.dirty = True
        return last

    async def away_setup(self):
        if offline_mode():
            self.away = dict(getattr(self, "away", None) or {}, error="Offline mode is on - turn it off first")
            return self.away
        a = await self.away_cmd("install")
        if a.get("installed"):
            a = await self.away_cmd("up")
        return a

    def away_url(self):
        a = getattr(self, "away", None) or {}
        if a.get("state") != "Running":
            return ""
        return a.get("https", "") if a.get("public") else ""

    def web_status(self):
        """{'on', 'port', 'urls', 'error', 'has_pass'} - whether browser access is running and where."""
        st = self.web.status() if self.web else {"on": False, "port": 8080, "urls": [], "error": "not installed"}
        st["enabled"] = (CFG.get("web_enabled", "no") or "no").lower() in ("yes", "on", "true", "1")
        st["offline"] = offline_mode()
        st["has_pass"] = bool(CFG.get("web_pass", ""))
        return st

    def web_configure(self, enabled=None, password=None, port=None):
        """Change remote access settings. Returns (ok, message)."""
        import webui
        vals = {}
        if password is not None:
            if len(password) < 6:
                return False, "The remote access password must be at least 6 characters"
            vals["web_pass"] = webui.hash_password(password)
        if port is not None:
            try:
                port = int(port)
            except ValueError:
                return False, "The port must be a number"
            if not 1024 <= port <= 65535:
                return False, "The port must be 1024-65535"
            vals["web_port"] = port
        if enabled and offline_mode():
            return False, "Remote access can't be used in offline mode - turn offline mode off first (System screen)"
        if enabled is not None:
            if enabled and not (vals.get("web_pass") or CFG.get("web_pass", "")):
                return False, "Set a remote access password first (at least 6 characters)"
            vals["web_enabled"] = "yes" if enabled else "no"
        if vals:
            save_override(vals)
            if "web_pass" in vals and self.web:
                self.web.logout_all()
        on = (CFG.get("web_enabled", "no") or "no").lower() == "yes"
        p = CFG.get("web_port", "8080") or "8080"
        if not on:
            return True, "Remote access is off"
        import webui as w
        return True, "Remote access is on: " + "  or  ".join(w.urls(p)[:2])

    def settings_now(self):
        """Current node settings as plain values (for the settings form)."""
        info = (getattr(self.mc, "self_info", None) or {}) if self.mc else {}
        rc = getattr(self, "radio_cfg", {}) or {}
        return {
            "name": info.get("name") or self.node_name or "",
            "freq": info.get("radio_freq"), "bw": info.get("radio_bw"),
            "sf": info.get("radio_sf"), "cr": info.get("radio_cr"),
            "tx_power": info.get("tx_power"), "max_tx_power": info.get("max_tx_power"),
            "lat": info.get("adv_lat") or 0.0, "lon": info.get("adv_lon") or 0.0,
            "share_loc": bool(info.get("adv_loc_policy")),
            "manual_add": CFG.get("node_autoadd", "yes").strip().lower() == "no",
            "path_hash": rc.get("path_hash") or int(CFG.get("path_hash_bytes", "2") or 2),
            "multi_acks": bool(info.get("multi_acks")),
            "battery": CFG.get("battery", "auto").strip().lower() or "auto",
            "scope": CFG.get("flood_scope", "").strip(),
        }

    async def apply_settings(self, new):
        """Send changed settings to the radio. Returns (ok, message)."""
        mc = self.mc
        if not mc:
            return False, "Radio not connected"
        cur = self.settings_now()
        info = getattr(mc, "self_info", None) or {}
        done, failed = [], []

        async def run(label, coro):
            try:
                r = await asyncio.wait_for(coro, timeout=8)
                if r is not None and getattr(r, "type", None) == EventType.ERROR:
                    failed.append(label)
                    return False
                done.append(label)
                return True
            except Exception as e:
                log(f"setting {label} failed: {e!r}")
                failed.append(label)
                return False

        if new["name"] != cur["name"]:
            if await run("name", mc.commands.set_name(new["name"])):
                info["name"] = new["name"]
                self.node_name = clean(new["name"])
        radio = (new["freq"], new["bw"], new["sf"], new["cr"])
        old = (cur["freq"], cur["bw"], cur["sf"], cur["cr"])
        if any(o is None or abs(float(a) - float(o)) > 0.0005 for a, o in zip(radio, old)):
            if await run("radio", mc.commands.set_radio(*radio)):
                info.update(radio_freq=radio[0], radio_bw=radio[1], radio_sf=radio[2], radio_cr=radio[3])
                self.radio_cfg["freq"] = radio[0]
        if new["tx_power"] != cur["tx_power"]:
            if await run("TX power", mc.commands.set_tx_power(int(new["tx_power"]))):
                info["tx_power"] = int(new["tx_power"])
        if (round(new["lat"], 6), round(new["lon"], 6)) != (round(cur["lat"], 6), round(cur["lon"], 6)):
            if await run("location", mc.commands.set_coords(new["lat"], new["lon"])):
                info.update(adv_lat=new["lat"], adv_lon=new["lon"])
        if new["share_loc"] != cur["share_loc"]:
            await run("location sharing", mc.commands.set_advert_loc_policy(1 if new["share_loc"] else 0))
        if new["manual_add"] != cur["manual_add"]:
            save_override({"node_autoadd": "no" if new["manual_add"] else "yes"})
            done.append("contact adding")
        if new["multi_acks"] != cur["multi_acks"]:
            if await run("ACKs", mc.commands.set_multi_acks(1 if new["multi_acks"] else 0)):
                self.radio_cfg["multi_acks"] = 1 if new["multi_acks"] else 0
        if new.get("battery", cur["battery"]) != cur["battery"]:
            save_override({"battery": new["battery"]})
            done.append("battery")
        if new.get("scope", cur["scope"]) != cur["scope"]:
            sc = new["scope"]
            ok = await self.apply_scope(sc) if sc else await run("scope", self.mc.commands.set_flood_scope(None))
            if ok:
                save_override({"flood_scope": sc})
                done.append("scope")
            else:
                failed.append("scope (needs firmware 1.15+)")
        if new["path_hash"] != cur["path_hash"]:
            if await run("path hash", mc.commands.set_path_hash_mode(int(new["path_hash"]) - 1)):
                self.radio_cfg["path_hash"] = int(new["path_hash"])
        # remember the settings MeshHop re-applies on every connect, so they don't snap back
        usa = RADIO_PRESETS["usa"]
        same_usa = all(abs(float(a) - float(b)) < 0.0005 for a, b in zip(radio, usa))
        try:
            save_override({
                "radio_preset": "usa" if same_usa else ",".join(f"{v:g}" for v in radio),
                "path_hash_bytes": int(new["path_hash"]),
                "multi_acks": "yes" if new["multi_acks"] else "no",
            })
        except OSError as e:
            log(f"couldn't save settings override: {e!r}")
        await self.load_device_info()
        self.dirty = True
        if failed:
            msg = "Radio refused: " + ", ".join(failed) + (("  (saved: " + ", ".join(done) + ")") if done else "")
            self.set_status(msg)
            return False, msg
        msg = "Settings saved" if done else "Nothing changed"
        if "name" in done or "location" in done:
            msg += " - send an advert so others see the change"
        self.set_status(msg)
        return True, msg

    async def set_location(self, lat, lon):
        s = self.settings_now()
        s["lat"], s["lon"] = round(float(lat), 6), round(float(lon), 6)
        ok, msg = await self.apply_settings(s)
        if ok:
            shared = "shared in your adverts" if s["share_loc"] else "kept private (not in adverts)"
            self.set_status(f"Location set to {s['lat']:.5f}, {s['lon']:.5f} - {shared}. Change in Radio > Edit")

    # ---------------- contacts
    async def on_new_contact(self, ev):
        """A node we don't have as a contact advertised (radio is in manual-add mode)."""
        c = dict(ev.payload or {})
        pk = c.get("public_key")
        dlog("new-contact event: %s %s type %s hops %s known=%s node_autoadd=%s" % (
            str(pk)[:12], clean(str(c.get("adv_name") or "")), c.get("type"), c.get("out_path_len"),
            pk in self.nodedb, CFG.get("node_autoadd", "yes")))
        if pk and (pk in self.nodedb or (CFG.get("node_autoadd", "yes").strip().lower() != "no"
                                         and self.autoadd_allowed(c))):
            new = pk not in self.nodedb
            self.db_merge(c)                     # saved on the Pi; goes on the radio if it's needed there
            self._ac_t = 0
            if new and c.get("type", 1) == 1:
                self.conv("dm:" + pk[:12], self.cname(c), "dm", contact=c)
                self.reorder()
            self.dirty = True
            return
        if pk:
            c["_heard"] = time.time()
            self.pending[pk] = c
            if len(self.pending) > 200:
                oldest = sorted(self.pending.values(), key=lambda x: x.get("_heard", 0))[:50]
                for o in oldest:
                    self.pending.pop(o.get("public_key"), None)
            self.dirty = True

    async def on_path_update(self, ev):
        self.heard_from((ev.payload or {}).get("public_key", ""))

    async def on_advert(self, ev):
        pk = (ev.payload or {}).get("public_key", "")
        self.heard_from(pk)
        known = {c.get("public_key", "") for c in self.all_contacts()}
        if pk and pk not in known and not self.contacts_stale:
            dlog("advert from unknown node %s: the radio may have added it, refreshing contacts soon" % pk[:12])
            self.contacts_stale = time.time()  # auto-added by the radio - fetch it soon

    async def _contact_cmd(self, label, coro, ok_msg):
        if not self.mc:
            return self.set_status("Not connected to the radio")
        try:
            r = await asyncio.wait_for(coro, timeout=10)
        except Exception as e:
            return self.set_status(f"{label} failed: {e}")
        if r is None or r.type == EventType.ERROR:
            return self.set_status(f"{label}: the radio refused (contact list full?)")
        self.set_status(ok_msg)
        return True

    async def contact_add(self, c):
        self.db_merge(c)
        self._ac_t = 0
        self.want_on_radio[c.get("public_key", "")] = time.time() + 3600
        c = {k: v for k, v in c.items() if not k.startswith("_")}
        c.setdefault("flags", 0)
        c.setdefault("out_path_len", -1)
        c.setdefault("out_path", "")
        c.setdefault("out_path_hash_mode", 0)
        name = clean(c.get("adv_name") or c.get("public_key", "")[:8])
        self.pending.pop(c.get("public_key"), None)
        if await self._contact_cmd("Add contact", self.mc.commands.add_contact(c), f"Added {name} to contacts"):
            await self.load_contacts()
        else:
            self.set_status(f"Added {name} - saved on the Pi (the radio is full; it's loaded when needed)")

    async def contact_remove(self, c):
        pk = c.get("public_key", "")
        name = clean(c.get("adv_name") or pk[:8])
        if self.is_fav(pk):
            self.set_status(f"{name} is a favorite - remove the star first if you really want to delete it")
            dlog("contact_remove refused for favorite %s" % pk[:12])
            return
        self.nodedb.pop(pk, None)
        self._db_dirty, self._ac_t = True, 0
        self.want_on_radio.pop(pk, None)
        await asyncio.get_running_loop().run_in_executor(None, self.forget_traces, pk)
        on_radio = pk in (getattr(self.mc, "contacts", None) or {}) if self.mc else False
        if not on_radio:
            self.set_status(f"Removed {name}")
            self.dirty = True
            return
        if await self._contact_cmd("Remove", self.mc.commands.remove_contact(pk), f"Removed {name}"):
            try:
                self.mc.contacts.pop(pk, None)
            except Exception:
                pass
            conv = self.convs.get("dm:" + pk[:12])
            if conv is not None:
                conv.contact = None
            await self.load_contacts()

    def forget_traces(self, pk):
        """A deleted node leaves nothing behind: its chat and saved messages, nickname, mute and receipt options.
        Hearing it again later brings it back as a brand-new node."""
        key = "dm:" + pk[:12]
        n = 0
        try:
            if key in self.convs:
                del self.convs[key]
                n += 1
            self.reorder()
            if (pk or "")[:12] in self.nicks:
                self.set_nick(pk, "")
            if key in self.muted():
                self.toggle_mute(key)
            if key in self.nocount():
                self.toggle_nocount(key)
            opts = self.rcopts()
            if key in opts:
                opts.pop(key, None)
                with open(self.RCOPTS_PATH + ".tmp", "w") as f:
                    json.dump(opts, f)
                os.replace(self.RCOPTS_PATH + ".tmp", self.RCOPTS_PATH)
            if os.path.exists(HIST_PATH):                     # drop its lines from the saved history
                tmp = HIST_PATH + ".tmp"
                kept = dropped = 0
                with open(HIST_PATH) as f, open(tmp, "w") as o:
                    for ln in f:
                        if ('"k": "%s"' % key) in ln:
                            dropped += 1
                        else:
                            o.write(ln)
                            kept += 1
                os.replace(tmp, HIST_PATH)
                n += dropped
            dlog("forgot %s: chat, nickname, options and %d history lines removed" % (pk[:12], n))
        except Exception as ex:
            dlog("forget_traces %s: %r" % (pk[:12], ex))
        self.dirty = True

    async def contact_reset_path(self, c):
        await self.ensure_on_radio(c.get("public_key", "")[:12])
        name = clean(c.get("adv_name") or "?")
        await self._contact_cmd("Reset route", self.mc.commands.reset_path(c.get("public_key", "")),
                                f"{name}: route reset - the next message floods and finds a new path")

    async def contact_share(self, c):
        await self.ensure_on_radio(c.get("public_key", "")[:12])
        name = clean(c.get("adv_name") or "?")
        await self._contact_cmd("Share", self.mc.commands.share_contact(c.get("public_key", "")),
                                f"Shared {name} with nodes in direct range")

    async def get_my_card(self):
        if not self.mc:
            return None
        try:
            r = await asyncio.wait_for(self.mc.commands.export_contact(), timeout=8)
            if r is not None and r.type != EventType.ERROR:
                self.my_card = (r.payload or {}).get("uri")
        except Exception as e:
            log(f"export card failed: {e!r}")
        self.dirty = True
        return self.my_card

    async def import_card(self, text):
        ct = parse_contact_url(text)
        if ct is not None:
            if not self.mc:
                return self.set_status("Not connected to the radio")
            await self.contact_add(ct)
            return True
        card = parse_card(text)
        if card is None:
            return self.set_status("That isn't a MeshCore contact card (it starts with meshcore://)")
        if await self._contact_cmd("Import", self.mc.commands.import_contact(card), "Contact imported"):
            await self.load_contacts()
            return True

    async def refresh_stats(self):
        """Radio health counters (firmware 1.10+); silently skipped on older firmware."""
        if not self.mc:
            return
        for name in ("get_stats_core", "get_stats_radio", "get_stats_packets"):
            fn = getattr(self.mc.commands, name, None)
            if not fn:
                continue
            try:
                r = await asyncio.wait_for(fn(), timeout=5)
                if r is not None and r.type != EventType.ERROR:
                    self.stats.update(r.payload or {})
            except Exception:
                pass
        self.record_signal()
        self.dirty = True

    # ---------------- signal history (noise floor + packet strength), kept ~3 h and across restarts
    SIG_PATH = os.path.join(DATA_DIR, "signal-history.json")

    def record_signal(self):
        st = self.stats
        nf = st.get("noise_floor")
        if nf is None:
            return
        if not hasattr(self, "sig_hist"):
            self.load_signal()
        recv = st.get("recv", 0) or 0
        new_pkt = recv > getattr(self, "_sig_recv", recv)        # a packet arrived since the last sample
        self._sig_recv = recv
        if not hasattr(self, "rx_hist"):
            self.rx_hist = deque(maxlen=140)                     # (time, packets received so far): the rate gauge
        self.rx_hist.append((time.time(), recv))
        self.sig_hist.append((int(time.time()), nf, st.get("last_rssi") if new_pkt else None,
                              st.get("last_snr") if new_pkt else None))
        if time.time() - getattr(self, "_sig_saved", 0) > 60:
            self._sig_saved = time.time()
            try:
                tmp = self.SIG_PATH + ".tmp"
                with open(tmp, "w") as f:
                    json.dump(list(self.sig_hist), f)
                os.replace(tmp, self.SIG_PATH)
            except OSError:
                pass

    def load_signal(self):
        self.sig_hist = deque(maxlen=1100)                       # ~3 h at one sample every 10 s
        try:
            with open(self.SIG_PATH) as f:
                cut = time.time() - 3 * 3600
                self.sig_hist.extend(tuple(x) for x in json.load(f) if x[0] > cut)
        except (OSError, ValueError, TypeError, IndexError):
            pass

    def power_overall(self):
        """One verdict from every power source: (word, level), level 0 good / 1 watch / 2 bad.
        Looks at the Pi's supply (under-voltage flags, 5 V input on a Pi 5), USB over-current trips and,
        when the radio has a battery, its charge."""
        pi = self.pi or {}
        _, lv = self.pi_power(pi)
        why = "Pi supply" if lv else ""
        if pi.get("usb_trips", 0):
            lv, why = max(lv, 1), "USB dipped"
        try:
            has, _ = self.battery_state() if self.connected else (None, "")
            mv = (self.stats or {}).get("battery_mv")
            if has and mv:
                pc = 100 * (mv - 3300) / 900.0
                bl = 2 if pc < 10 else 1 if pc < 25 else 0
                if bl > lv or (bl and not why):
                    why = "battery low"
                lv = max(lv, bl)
        except Exception:
            pass
        return ("GOOD", "CHECK", "BAD")[lv], lv, why

    @staticmethod
    def pi_power(pi):
        """(text, level) for the Pi's own supply: the 5 V input voltage when the board can read it (Pi 5), plus the
        firmware's under-voltage flags. level 0 = fine, 1 = watch, 2 = bad."""
        th = (pi or {}).get("throttled") or 0
        v5 = (pi or {}).get("v5")
        if th & 0x1:
            st, lv = "UNDER-VOLTAGE", 2
        elif th & 0x6:
            st, lv = "slowed", 1
        elif th & 0x10000:
            st, lv = "OK (dipped earlier)", 1
        else:
            st, lv = "OK", 0
        if v5 is not None:
            lv = max(lv, 2 if v5 < 4.65 else 1 if v5 < 4.8 else 0)
            return "%.2f V  %s" % (v5, st), lv
        return st, lv

    def traffic_gauge(self, mins=15):
        """Home 'Traffic' tile: packets/min (average of the last 5 one-minute buckets), dial scale, on-the-air
        breakdown, and noise now / floor (median) / strongest packet over the last `mins`."""
        now = time.time()
        cut = now - mins * 60
        pm = [0] * mins
        cats = {"adv": 0, "msg": 0, "ack": 0, "oth": 0}
        for p in self.packets:
            t = p.get("ts", 0)
            if t < cut:
                continue
            pm[min(mins - 1, int((t - cut) / 60))] += 1
            k = p.get("type")
            cats["adv" if k == "ADVERT" else "msg" if k in ("TXT_MSG", "GRP_TXT") else "ack" if k == "ACK" else "oth"] += 1
        rate = int(round(sum(pm[-5:]) / 5.0))
        mx = max(max(pm), 1)
        scale = max(20, ((mx + 9) // 10) * 10)
        h = [x for x in self.signal_history() if now - x[0] <= mins * 60]
        nfs = sorted(x[1] for x in h if x[1] is not None)
        pk = [x[2] for x in h if x[2] is not None]
        return {"rate": rate, "scale": scale, "heat": rate / float(mx), "cats": cats, "pm": pm,
                "now": h[-1][1] if h else None,
                "floor": nfs[len(nfs) // 2] if nfs else None, "peak": max(pk) if pk else None, "mins": mins}

    def signal_history(self):
        if not hasattr(self, "sig_hist"):
            self.load_signal()
        return self.sig_hist

    async def refresh_telemetry(self):
        fn = getattr(self.mc.commands, "get_self_telemetry", None) if self.mc else None
        if not fn:
            return
        try:
            r = await asyncio.wait_for(fn(), timeout=5)
            for item in (r.payload or {}).get("lpp", []) if r is not None else []:
                if item.get("type") == "temperature":
                    self.radio_temp = item.get("value")
        except Exception:
            pass

    @staticmethod
    def usb_overcurrent():
        total = 0
        for f in glob.glob("/sys/bus/usb/devices/*/*-port*/over_current_count"):
            try:
                with open(f) as fh:
                    total += int(fh.read().strip() or 0)
            except (OSError, ValueError):
                pass
        return total

    def refresh_pi(self):
        """Cheap local stats for the Pi itself, refreshed every few seconds."""
        if time.time() - self.pi_t < 5:
            return
        self.pi_t = time.time()
        pi = {}
        try:
            with open("/sys/class/thermal/thermal_zone0/temp") as f:
                pi["temp"] = int(f.read()) / 1000
        except (OSError, ValueError):
            pass
        try:
            with open("/proc/uptime") as f:
                pi["uptime"] = float(f.read().split()[0])
        except (OSError, ValueError):
            pass
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.connect(("192.0.2.1", 9))   # no packet is sent; just picks the outgoing interface
            pi["ip"] = s.getsockname()[0]
            s.close()
        except OSError:
            pi["ip"] = None
        try:
            out = subprocess.run(["timedatectl", "show", "-p", "NTPSynchronized", "--value"],
                                 capture_output=True, text=True, timeout=2).stdout.strip()
            pi["ntp"] = out == "yes"
        except Exception:
            pi["ntp"] = None
        oc = self.usb_overcurrent()
        if self.oc_base is None:
            self.oc_base = oc
        pi["usb_trips"] = max(0, oc - self.oc_base)
        pi.update(self.pi_extra())
        self.pi = pi

    def top_procs(self, n=4):
        """The n busiest programs since the last call, as a share of the whole CPU (all cores = 100%), from /proc.
        Processes with the same name (chromium has many) are added together."""
        clk, ncpu, now = os.sysconf("SC_CLK_TCK"), os.cpu_count() or 1, time.monotonic()
        cur, names = {}, self.__dict__.setdefault("_pname", {})
        for pid in os.listdir("/proc"):
            if not pid.isdigit():
                continue
            try:
                with open(f"/proc/{pid}/stat") as f:
                    st = f.read()
                rp = st.rindex(")")
                fl = st[rp + 2:].split()
                comm = st[st.index("(") + 1:rp]
                if pid not in names:
                    nm = comm
                    if comm.startswith("python") or comm in ("node", "sh", "bash"):
                        with open(f"/proc/{pid}/cmdline", "rb") as f:
                            args = [a.decode("utf-8", "replace") for a in f.read().split(b"\0") if a]
                        joined = " ".join(args).lower()
                        if "meshhop" in joined or "meshterm" in joined or "meshdash" in joined:
                            nm = "meshhop"
                        else:
                            scripts = [os.path.basename(a) for a in args[1:] if not a.startswith("-")]
                            nm = (scripts[0].rsplit(".", 1)[0] if scripts else comm)
                    if nm.replace('.', '').isdigit():
                        nm = 'node'
                    names[pid] = nm
                cur[pid] = (int(fl[11]) + int(fl[12]), names[pid])
            except (OSError, ValueError, IndexError):
                continue
        for pid in list(names):
            if pid not in cur:
                names.pop(pid, None)
        last = getattr(self, "_proc_last", None)
        self._proc_last = (now, cur)
        if not last or now <= last[0]:
            return []
        agg = {}
        for pid, (t, nm) in cur.items():
            if pid in last[1]:
                agg[nm] = agg.get(nm, 0) + max(0, t - last[1][pid][0])
        dt = now - last[0]
        out = sorted(((100.0 * v / clk / dt / ncpu, nm) for nm, v in agg.items()), reverse=True)[:n]
        return [{"n": nm, "p": round(p, 1)} for p, nm in out if p >= 0.2]

    def pi_extra(self):
        """CPU load, memory, disk, Wi-Fi signal, power warnings and model - all read from /proc and /sys."""
        x = {}
        try:
            x["procs"] = self.top_procs()
        except Exception as e:
            dlog("top_procs failed: %r" % (e,))
        try:                                    # CPU use since the last check, from /proc/stat
            with open("/proc/stat") as f:
                lines = [ln.split() for ln in f.read().splitlines() if ln.startswith("cpu")]
            v = [int(n) for n in lines[0][1:]]
            idle, total = v[3] + v[4], sum(v)
            last = getattr(self, "_cpu_last", None)
            self._cpu_last = (idle, total)
            if last and total > last[1]:
                x["cpu"] = 100 * (1 - (idle - last[0]) / (total - last[1]))
            per = {}                            # each core on its own: cpu0, cpu1, ...
            for ln in lines[1:]:
                nv = [int(n) for n in ln[1:]]
                per[ln[0]] = (nv[3] + nv[4], sum(nv))
            lastc = getattr(self, "_cpus_last", None)
            self._cpus_last = per
            if lastc and set(lastc) == set(per):
                x["cpus"] = [round(100 * (1 - (per[k][0] - lastc[k][0]) / max(1, per[k][1] - lastc[k][1])), 1)
                             for k in sorted(per, key=lambda c: int(c[3:]))]
            x["cores"] = os.cpu_count() or 1
            with open("/proc/loadavg") as f:
                x["load"] = float(f.read().split()[0])
        except (OSError, ValueError, IndexError):
            pass
        try:
            mem = {}
            with open("/proc/meminfo") as f:
                for ln in f:
                    k, v = ln.split(":", 1)
                    mem[k] = int(v.split()[0])
            x["mem_total"] = mem["MemTotal"] / 1024
            x["mem_used"] = (mem["MemTotal"] - mem.get("MemAvailable", mem.get("MemFree", 0))) / 1024
            if mem.get("SwapTotal"):
                x["swap_used"] = (mem["SwapTotal"] - mem.get("SwapFree", 0)) / 1024
        except (OSError, ValueError, KeyError):
            pass
        try:
            st = os.statvfs("/")
            x["disk_total"] = st.f_blocks * st.f_frsize / 1e9
            x["disk_free"] = st.f_bavail * st.f_frsize / 1e9
        except OSError:
            pass
        try:                                    # Wi-Fi signal (dBm), if connected over Wi-Fi
            with open("/proc/net/wireless") as f:
                for ln in f.readlines()[2:]:
                    parts = ln.split()
                    x["wifi_dbm"] = int(float(parts[3].rstrip(".")))
                    x["wifi_if"] = parts[0].rstrip(":")
                    break
        except (OSError, ValueError, IndexError):
            pass
        try:                                    # under-voltage / throttling flags from the firmware
            r = subprocess.run(["vcgencmd", "get_throttled"], capture_output=True, text=True, timeout=2)
            x["throttled"] = int(r.stdout.strip().split("=")[1], 16)
        except Exception:
            pass
        if not hasattr(self, "_pmic") or self._pmic:        # Pi 5 only: the supply voltage on the 5 V input
            try:
                r = subprocess.run(["vcgencmd", "pmic_read_adc", "EXT5V_V"], capture_output=True, text=True, timeout=2)
                m = re.search(r"=\s*([0-9.]+)V", r.stdout)
                self._pmic = bool(m)
                if m:
                    x["v5"] = float(m.group(1))
            except Exception:
                self._pmic = False
        if not hasattr(self, "_pi_model"):
            try:
                with open("/proc/device-tree/model") as f:
                    self._pi_model = f.read().strip("\x00 \n").replace("Raspberry Pi", "Pi")
            except OSError:
                self._pi_model = ""
        x["model"] = self._pi_model
        return x

    def battery_state(self):
        """(has_battery, why). has_battery is None until the radio has reported a voltage.
        Radios with no battery (e.g. a RAK on USB only) report the charger's output instead -
        0 V, more than a Li-ion cell can hold, or a voltage that jumps around."""
        mode = CFG.get("battery", "auto").strip().lower()
        if mode in ("none", "no", "usb", "off"):
            return False, "set in Radio > Edit"
        if mode in ("yes", "fitted", "on"):
            return True, "set to battery fitted"
        h = list(self.batt_hist)
        if not h:
            return None, ""
        mv = h[-1]
        if mv < 2500:
            return False, "radio reads 0 V"
        if mv > 4350:
            return False, f"reads {mv / 1000:.2f} V, too high for a battery"
        if len(h) >= 6 and max(h) - min(h) > 350:
            return False, "voltage keeps jumping"
        return True, "auto-detected"

    async def refresh_battery(self):
        try:
            r = await asyncio.wait_for(self.mc.commands.get_bat(), timeout=6)
        except Exception:
            return False
        if r is None or r.type == EventType.ERROR:
            return False
        p = r.payload or {}
        if p.get("total_kb"):
            self.storage = (p.get("used_kb", 0), p["total_kb"])
        lvl = p.get("level")
        if isinstance(lvl, (int, float)) and lvl > 0:
            self.batt = f"{lvl/1000:.2f}V" if lvl > 100 else f"{lvl}%"
        if isinstance(lvl, (int, float)) and (lvl > 100 or lvl <= 0):
            self.batt_hist.append(max(0, int(lvl)))
        self.dirty = True
        return True

    # ---------------- events
    async def on_dm(self, ev):
        p = ev.payload or {}
        prefix = str(p.get("pubkey_prefix", ""))[:12]
        if p.get("txt_type") == 1:                 # a reply to a command we sent a repeater/room
            txt = clean(str(p.get("text", "")))
            waits = getattr(self, "_cli_waits", {}).get(prefix)
            while waits and waits[0].done():
                waits.pop(0)
            if waits:
                waits.pop(0).set_result(txt)
            else:
                self.tool_log(prefix, "← " + txt, "reply")
            return
        contact = self.mc.get_contact_by_key_prefix(prefix) if self.mc else None
        old = self.convs.get("dm:" + prefix)
        if old and old.contact and (not contact or len(old.contact) > len(contact)):
            contact = old.contact          # keep the fuller record
        name = clean(contact.get("adv_name")) if contact else prefix[:8] or "?"
        c = self.conv("dm:" + prefix, self.nick(prefix) or name, "dm", contact=contact)
        if self.is_repeat(c, name, p.get("text", ""), p):
            return
        if contact and contact.get("type") == 4:                 # a sensor node's alert: make sure it is noticed
            dlog("sensor alert from %s: %s" % (name, clean(str(p.get("text", "")))[:80]))
            self.set_status("Sensor alert from %s: %s" % (name, clean(str(p.get("text", "")))[:100]))
        m = self.add_msg(c, name, p.get("text", ""), "in", ts=time.time(), **self.sig(p))
        m["sts"] = p.get("sender_timestamp")
        self.attach_route(m, ("TXT_MSG",))
        if self.is_rc(p.get("text", "")):            # never auto-RC an RC'd (two auto Pis would ping-pong)
            if self.rc_opt(c.key, "confirm"):
                self.rc_received(c)                   # their "RC'd" confirms what we sent them
            else:
                self.replied(prefix)
        else:
            self.replied(prefix)
            self.auto_rc_maybe(c)
        self.ping_reply_maybe(c, prefix, p.get("text", ""))
        self.heard_from(prefix)

    def ping_reply_on(self):
        return str(CFG.get("ping_reply", "on")).strip().lower() == "on"

    def ping_reply_maybe(self, conv, prefix, text):
        """A direct message with the whole word "ping" gets "pong!" back (same as the DM-retry firmware's
        auto-reply). Never for channels, never to a message containing "pong", at most once per sender per
        30 s, and never in outpost mode (listening only)."""
        t = clean(str(text or "")).lower()
        if not self.ping_reply_on() or self.outpost() or not re.search(r"\bping\b", t) or "pong" in t:
            return
        last = self.__dict__.setdefault("_ping_last", {})
        now = time.time()
        if now - last.get(prefix, 0) < 30:
            return
        last[prefix] = now
        dlog("ping reply to %s" % conv.name)
        asyncio.create_task(self.send(conv, "pong!"))

    async def on_chan(self, ev):
        p = ev.payload or {}
        idx = int(p.get("channel_idx", 0))
        c = self.convs.get(f"ch:{idx}") or self.conv(f"ch:{idx}", f"chan{idx}", "ch", chan_idx=idx)
        text = str(p.get("text", ""))
        who = None
        if ": " in text:
            who, text = text.split(": ", 1)
        if self.is_repeat(c, who, text, p):
            return
        m = self.add_msg(c, who, text, "in", ts=time.time(), **self.sig(p))
        m["sts"] = p.get("sender_timestamp")
        self.attach_route(m, ("GRP_TXT",))

    def is_repeat(self, conv, who, text, p):
        """True if this message is a copy of one already shown. When the sender doesn't hear our
        delivery receipt it sends the same message again (up to 3-4 times); every copy carries the
        sender's original timestamp, so a match on sender + timestamp + text is the same message.
        Without a timestamp, the same text from the same sender within 2 minutes counts as a copy."""
        sts = p.get("sender_timestamp")
        text = clean(text)
        now = time.time()
        for m in reversed(list(conv.msgs)[-40:]):
            if m["dir"] != "in" or m["who"] != who or m["text"] != text:
                continue
            same = (m.get("sts") == sts) if (sts and m.get("sts")) else (now - m["ts"] < 120)
            if same:
                m["copies"] = m.get("copies", 1) + 1
                log(f"ignored repeat #{m['copies']} of a message from {who}")
                self.dirty = True
                return True
        return False

    @staticmethod
    def sig(p):
        snr = p.get("SNR", p.get("snr"))
        hops = p.get("path_len")
        return {"snr": snr if isinstance(snr, (int, float)) else None,
                "hops": hops if isinstance(hops, int) and 0 <= hops < 64 else None}

    async def send(self, conv, text):
        if conv.kind == "dm" and str(CFG.get("auto_fav", "yes")).lower() not in ("no", "off", "0", "false"):
            try:
                if not self.is_fav(conv.key[3:]):
                    self.toggle_fav(conv.key[3:], conv.name)
                    dlog(f"auto-favorite: added {conv.name}")
            except Exception as ex:
                dlog(f"auto-favorite failed: {ex}")
        parts = split_text(text)
        if len(parts) > 1:
            log(f"long message to {conv.name} sent as {len(parts)} parts")
        for i, p in enumerate(parts):           # in order: each part finishes (or gives up) before the next
            await self._send_one(conv, p)
            if i < len(parts) - 1 and conv.kind == "ch":
                await asyncio.sleep(1.5)

    async def _send_one(self, conv, text, auto=False):
        m = self.add_msg(conv, "me", text, "out", msg_id=os.urandom(5).hex())
        if auto:
            m["auto"] = True
        m["st"] = ".."
        self.dirty = True
        mc = self.mc
        if not mc or not self.connected:
            m["st"] = "FAIL"
            self.set_status("Not connected to the radio. Message not sent")
            return
        try:
            if conv.kind == "ch":
                r = await asyncio.wait_for(mc.commands.send_chan_msg(conv.chan_idx, text), timeout=10)
                m["st"] = "FAIL" if (r is None or r.type == EventType.ERROR) else "sent"
                self.save_status(conv, m)
            else:
                dst = await self.ensure_on_radio(conv.key[3:])
                if not dst:
                    m["st"] = "FAIL"
                    self.set_status(f"Couldn't load {conv.name} onto the radio - message not sent")
                    return
                conv.contact = dst
                rc = self.is_rc(text)
                await self.send_dm(conv, m, text, dst, tries=1 if auto or rc else 3)
                if rc and not auto:
                    self.set_status(f"Command sent to {conv.name}")
        except Exception as e:
            log("send failed:\n" + traceback.format_exc())
            m["st"] = "FAIL"
            self.set_status(f"Couldn't send ({e}). Try again")
        finally:
            self.dirty = True

    # ---------------- packet monitor + node tools
    PKT_NAMES = {"REQ": "request", "RESPONSE": "response", "TXT_MSG": "message", "TEXT_MSG": "message", "ACK": "ack", "ADVERT": "advert",
                 "GRP_TXT": "channel msg", "GRP_DATA": "channel data", "ANON_REQ": "login/anon", "PATH": "path",
                 "TRACE": "trace", "MULTIPART": "multipart", "CONTROL": "control", "RAW_CUSTOM": "custom"}

    @property
    def packets(self):
        if not hasattr(self, "_packets"):
            self._packets = deque(maxlen=PKT_KEEP)
            try:
                with open(PKT_PATH) as f:
                    lines = deque(f, maxlen=PKT_KEEP)
                for ln in lines:
                    try:
                        self._packets.append(json.loads(ln))
                    except ValueError:
                        pass
                if os.path.getsize(PKT_PATH) > 3 * 1024 * 1024:     # keep the file to the last PKT_KEEP
                    with open(PKT_PATH + ".tmp", "w") as f:
                        f.writelines(lines)
                    os.replace(PKT_PATH + ".tmp", PKT_PATH)
            except OSError:
                pass
        return self._packets

    @staticmethod
    def _hx(v):
        if isinstance(v, (bytes, bytearray)):
            return v.hex()
        return str(v) if v is not None else ""

    TX_CALLS = ("send_advert", "send_chan_msg", "send_msg", "send_msg_with_retry", "send_cmd", "send_login",
                "send_login_sync", "send_logout", "send_trace", "send_path_discovery", "send_path_discovery_sync",
                "send_statusreq", "send_telemetry_req", "send_binary_req", "send_anon_req", "send_node_discover_req",
                "send_raw_data", "send_raw_packet", "send_channel_data", "send_control_data")

    def wrap_tx(self, mc):
        """Note the moment anything is handed to the radio to transmit (for the TX light on the dashboard)."""
        def wrap(orig):
            async def call(*a, **k):
                if self.outpost() and not getattr(self, "_allow_tx", False):   # listen-only: nothing goes out
                    self.tx_blocked = getattr(self, "tx_blocked", 0) + 1
                    dlog("outpost: blocked %s (%d so far)" % (orig.__name__, self.tx_blocked))
                    return Event(EventType.ERROR, {"reason": "outpost mode"})
                self.tx_t = time.time()
                self.tx_n = getattr(self, "tx_n", 0) + 1
                try:
                    return await orig(*a, **k)
                finally:
                    self.tx_t = time.time()
            return call
        for name in self.TX_CALLS:
            f = getattr(mc.commands, name, None)
            if f is not None and not getattr(f, "_tx_wrapped", False):
                w = wrap(f)
                w._tx_wrapped = True
                try:
                    setattr(mc.commands, name, w)
                except Exception:
                    pass

    async def on_rx_log(self, ev):
        """Every packet the radio hears (not just ones for us): kept for the packet monitor and message routes."""
        self.rx_t = time.time()
        self.rx_n = getattr(self, "rx_n", 0) + 1
        p = ev.payload or {}
        path = str(p.get("path") or "")
        hs = int(p.get("path_hash_size") or 1) * 2
        hops = [path[i:i + hs] for i in range(0, len(path), hs)] if path and hs else []
        kind = str(p.get("payload_typename") or p.get("payload_type") or "?").replace("PayloadType.", "")
        if kind == "TEXT_MSG":
            kind = "TXT_MSG"                  # the library's name; everything here uses TXT_MSG
        rec = {"ts": time.time(), "type": kind, "route": str(p.get("route_typename") or "").replace("RouteType.", ""),
               "hops": hops, "snr": round(p["snr"], 1) if isinstance(p.get("snr"), (int, float)) else None,
               "rssi": p.get("rssi"), "len": p.get("payload_length"),
               "who": clean(str(p.get("adv_name") or "")) or None, "chan": p.get("chan_name"),
               "text": clean(str(p.get("message") or ""))[:80] or None,
               "key": str(p.get("adv_key") or "")[:12].lower() or None}
        # extra detail for the packet monitor (only what this packet has)
        ex = {"hsz": int(p.get("path_hash_size") or 1), "ver": p.get("payload_ver"),
              "ph": self._hx(p.get("pkt_hash")) or None, "sts": p.get("sender_timestamp"),
              "scope": p.get("scope") or None, "att": p.get("attempt"), "tt": p.get("txt_type")}
        if kind == "ADVERT":
            ex.update(akey=str(p.get("adv_key") or "").lower() or None, atype=p.get("adv_type"),
                      lat=p.get("adv_lat") or None, lon=p.get("adv_lon") or None, ats=p.get("adv_timestamp"))
        pl = self._hx(p.get("pkt_payload")).lower()
        if kind in ("TXT_MSG", "REQ", "RESPONSE", "PATH") and len(pl) >= 4:
            ex.update(dst=pl[0:2], src=pl[2:4])               # first bytes of the two nodes' keys
        elif kind == "ANON_REQ" and len(pl) >= 66:
            ex.update(dst=pl[0:2], akey=pl[2:66])
        rec.update({k: v for k, v in ex.items() if v is not None and v != ""})
        if rec.get("text") and p.get("message"):
            rec["text"] = clean(str(p["message"]))[:200]
        self.packets.append(rec)
        self.dirty_packets = True
        try:
            self._pkt_buf.append(json.dumps(rec, separators=(",", ":")) + "\n")
        except (TypeError, ValueError):
            return
        self.flush_packets()

    @property
    def _pkt_buf(self):
        if "_pktb" not in self.__dict__:
            self._pktb, self._pkt_t = [], time.time()
        return self._pktb

    def flush_packets(self, force=False):
        """Packet history is written in batches (at most every 30 s) so the drive isn't touched for every packet."""
        buf = self._pkt_buf
        if not buf or (not force and time.time() - self._pkt_t < 30):
            return
        lines, self._pktb = buf, []
        self._pkt_t = time.time()
        try:
            with open(PKT_PATH, "a") as f:
                f.writelines(lines)
        except OSError:
            pass

    def packet_page(self, since=None, before=None, limit=300, kind=None):
        """Packets for the monitor, newest first, with hop names: new ones since a time, or older ones before it."""
        pk = list(self.packets)
        if kind:
            pk = [x for x in pk if x["type"] == kind]
        if since is not None:
            pk = [x for x in pk if x["ts"] > since]
        if before is not None:
            pk = [x for x in pk if x["ts"] < before]
        more = len(pk) > limit
        pk = pk[-limit:][::-1]
        names = {}
        out = []
        for x in pk:
            d = dict(x)
            d["path"] = [names.setdefault(("r", h), self.hop_name(h, "relay")) for h in x.get("hops", [])]
            for k in ("dst", "src"):
                if x.get(k):
                    d[k + "_name"] = names.setdefault(("e", x[k]), self.hop_name(x[k], "end"))
            if x.get("akey") and not x.get("who"):
                ct = next((c for c in self.all_contacts()
                           if c.get("public_key", "").lower().startswith(x["akey"][:12])), None)
                if ct:
                    d["who"] = self.cname(ct)
            out.append(d)
        return out, more

    def hop_name(self, h, kind=None):
        """A route hop or sender/recipient (the first byte(s) of a node's key) as a name.
        kind="relay": the hash is a repeater on the path - repeaters win a tie.
        kind="end": the hash is a sender/recipient - this Pi itself comes first, repeaters lose a tie.
        Only a single match is named; a hash several nodes share shows as hex with a ? so two Pis never
        confidently name different nodes for the same hash."""
        h = (h or "").lower()
        if not h:
            return "?"
        if kind == "end":
            me = self.my_pubkey()
            if me and me.startswith(h):
                return "you"
        hits = [c for c in self.all_contacts() if c.get("public_key", "").lower().startswith(h)]
        if len(hits) > 1 and kind in ("relay", "end"):
            rep = [c for c in hits if c.get("type") == 2]
            narrowed = rep if kind == "relay" else [c for c in hits if c.get("type") != 2]
            if len(narrowed) == 1:
                hits = narrowed
        if len(hits) == 1:
            return self.cname(hits[0])
        return h.upper() + ("?" if hits else "")

    def attach_route(self, m, kinds):
        """Give a received message its route (which repeaters it came through) from the packet just heard."""
        now = time.time()
        for pk in reversed(list(self.packets)[-12:]):
            if now - pk["ts"] > 4:
                break
            if pk["type"] in kinds and (m.get("hops") is None or len(pk["hops"]) == m["hops"]):
                m["route"] = [self.hop_name(h, "relay") for h in pk["hops"]]
                m["rssi"] = pk.get("rssi")
                return

    def packet_stats(self, secs=600):
        now = time.time()
        recent = [p for p in self.packets if not secs or now - p["ts"] <= secs]
        by = {}
        for p in recent:
            by[p["type"]] = by.get(p["type"], 0) + 1
        snrs = [p["snr"] for p in recent if isinstance(p.get("snr"), (int, float))]
        return {"count": len(recent), "per_min": round(len(recent) / max(1, secs / 60), 1), "by_type": by,
                "snr_avg": round(sum(snrs) / len(snrs), 1) if snrs else None,
                "flood": sum(1 for p in recent if "FLOOD" in p["route"]),
                "direct": sum(1 for p in recent if "DIRECT" in p["route"])}

    def tool_log(self, prefix, text, kind="info"):
        prefix = (prefix or "")[:12]
        if not hasattr(self, "_tools"):
            self._tools = {}
        self._tools.setdefault(prefix, deque(maxlen=60)).append({"ts": time.time(), "text": text, "kind": kind})
        self.dirty = True
        if kind in ("ok", "err", "cmd"):           # results go in the log too, so problem reports show them
            ct = next((c for c in self.all_contacts() if c.get("public_key", "").startswith(prefix)), None)
            log(f"tools {self.cname(ct) if ct else prefix}: {text}")

    def tool_lines(self, prefix):
        return list(getattr(self, "_tools", {}).get((prefix or "")[:12], []))

    def logins(self):
        try:
            with open(LOGINS_PATH) as f:
                return json.load(f)
        except (OSError, ValueError):
            return {}

    async def _tool_dst(self, pk):
        if not self.mc or not self.connected:
            self.tool_log(pk, "Not connected to the radio", "err")
            return None
        dst = await self.ensure_on_radio(pk[:12])
        if not dst:
            self.tool_log(pk, "Couldn't load this node onto the radio", "err")
        return dst

    async def node_tool(self, pk, tool, arg=None, remember=False):
        """Ping / status / telemetry / neighbours / login / command for one node; results go to its tools log."""
        pk = pk or ""
        busy = getattr(self, "_tool_busy", set())
        self._tool_busy = busy
        if pk in busy:
            return self.tool_log(pk, "Still waiting for the last request...", "err")
        dst = await self._tool_dst(pk)
        if not dst:
            return
        busy.add(pk)
        mc = self.mc
        t0 = time.monotonic()
        try:
            if tool == "ping":
                self.tool_log(pk, "Ping: asking for a route reply...")
                ev = await mc.commands.send_path_discovery_sync(dst, min_timeout=12)
                if not ev:
                    return self.tool_log(pk, "Ping: no reply (out of range, or the route is down). Only repeaters and "
                                             "room servers answer a ping - a companion node (phone or terminal) never does", "err")
                p = ev.payload or {}
                hs = 2 * int(p.get("out_path_hash_len") or 1)
                out = str(p.get("out_path") or "")
                back = str(p.get("in_path") or "")
                fmt = lambda s: " › ".join(self.hop_name(s[i:i + hs]) for i in range(0, len(s), hs)) or "direct"
                self.tool_log(pk, f"Ping: reply in {time.monotonic() - t0:.1f}s  ·  out: {fmt(out)}  ·  back: {fmt(back)}",
                              "ok")
            elif tool == "trace":
                # a trace packet runs out along the route to the node and back; each repeater adds the SNR it heard
                hs = max(1, min(2, int(dst.get("out_path_hash_mode", 0) or 0) + 1))
                op = str(dst.get("out_path") or "")
                n = max(0, int(dst.get("out_path_len", 0) or 0))
                ophs = max(1, int(dst.get("out_path_hash_mode", 0) or 0) + 1) * 2    # mode is -1 on some radios
                hops = [op[i:i + ophs][:hs * 2] for i in range(0, min(len(op), n * ophs), ophs)]
                hops.append(pk[:hs * 2])
                full = hops + hops[-2::-1]
                tag = int.from_bytes(os.urandom(4), "little") or 1
                got = asyncio.get_running_loop().create_future()

                def cb(ev):
                    if (ev.payload or {}).get("tag") == tag and not got.done():
                        got.set_result(ev.payload)
                sub = mc.subscribe(EventType.TRACE_DATA, cb)
                try:
                    self.tool_log(pk, f"Trace: out and back through {len(full)} hop{'s' if len(full) != 1 else ''}...")
                    r = await asyncio.wait_for(mc.commands.send_trace(0, tag, None, ",".join(full)), timeout=8)
                    if r is None or r.type == EventType.ERROR:
                        return self.tool_log(pk, "Trace: the radio refused it", "err")
                    res = await asyncio.wait_for(got, timeout=max(12, len(full) * 4))
                except asyncio.TimeoutError:
                    return self.tool_log(pk, "Trace: no reply (a hop is down, or the route changed - try Ping)", "err")
                finally:
                    self._unsub(sub)
                path = res.get("path") or []
                self.last_trace = {"pk": pk, "ts": time.time(), "hops": hops, "snr": [nd.get("snr") for nd in path]}
                dlog("trace: %s hops=%s snr=%s" % (pk[:8], hops, self.last_trace["snr"]))
                self.tool_log(pk, f"Trace: back in {time.monotonic() - t0:.1f}s", "ok")
                names = full + ["you"]
                for i, nd in enumerate(path):
                    who = "you" if i >= len(full) else self.hop_name(names[i])
                    snr = nd.get("snr")
                    q = "" if snr is None else "  good" if snr >= 5 else "  ok" if snr >= -5 else "  weak"
                    self.tool_log(pk, f"   {i + 1}. {who}  ·  heard at SNR {snr} dB{q}")
            elif tool == "status":
                self.tool_log(pk, "Status: requesting...")
                st = await mc.commands.req_status_sync(dst, min_timeout=12)
                if not st:
                    return self.tool_log(pk, "Status: no reply (log in first if it needs a password)", "err")
                self.rdash_of(pk).update(status=dict(st), status_ts=time.time())
                up = int(st.get("uptime") or 0)
                bits = [f"up {up // 86400}d {up % 86400 // 3600}h {up % 3600 // 60}m",
                        f"battery {st.get('bat', 0) / 1000:.2f} V" if st.get("bat") else None,
                        f"noise {st.get('noise_floor')} dBm", f"last RSSI {st.get('last_rssi')} dBm",
                        f"SNR {st.get('last_snr')} dB", f"rx {st.get('nb_recv')}  tx {st.get('nb_sent')}",
                        f"airtime {st.get('airtime', 0) // 60} min", f"queue {st.get('tx_queue_len')}",
                        f"dups {st.get('flood_dups', 0)}/{st.get('direct_dups', 0)}"]
                self.tool_log(pk, "Status: " + "  ·  ".join(b for b in bits if b), "ok")
            elif tool == "telemetry":
                self.tool_log(pk, "Telemetry: requesting...")
                lpp = await mc.commands.req_telemetry_sync(dst, min_timeout=12)
                if lpp is None:
                    me = ((getattr(mc, "self_info", None) or {}).get("public_key") or "")[:8].lower()
                    return self.tool_log(pk, "Telemetry: no reply - on that node, turn on telemetry sharing for the contact "
                                             f"of this radio{' (key ' + me + '...)' if me else ''}, and check it's in range", "err")
                vals = []
                try:
                    gps = next((it.get("value") for it in lpp or [] if it.get("type") == "gps" and isinstance(it.get("value"), dict)), None)
                    bat = next((it.get("value") for it in lpp or [] if "volt" in str(it.get("type"))), None)
                    if gps:
                        self.track_note(pk, gps.get("latitude"), gps.get("longitude"), "telemetry",
                                        {"v": round(bat, 2)} if isinstance(bat, (int, float)) else {"x": 1})
                except Exception as e:
                    dlog("telemetry track failed: %r" % (e,))
                for it in lpp or []:
                    v = it.get("value")
                    if isinstance(v, dict):
                        v = ", ".join(f"{k} {round(x, 5) if isinstance(x, float) else x}" for k, x in v.items())
                    elif isinstance(v, float):
                        v = round(v, 2)
                    vals.append(f"{str(it.get('type', '?')).replace('_', ' ')} {v}")
                self.tool_log(pk, "Telemetry: " + ("  ·  ".join(vals) if vals else "nothing shared"), "ok")
            elif tool == "neighbours":
                self.tool_log(pk, "Neighbours: requesting...")
                res = await mc.commands.req_neighbours_sync(dst, min_timeout=15)
                nb = (res or {}).get("neighbours") if isinstance(res, dict) else getattr(res, "payload", {}).get(
                    "neighbours") if res else None
                if nb is None:
                    return self.tool_log(pk, "Neighbours: no reply (log in first)", "err")
                nb = sorted(nb, key=lambda n: -(n.get("snr") or -99))
                self.rdash_of(pk).update(neighbours=nb, nb_ts=time.time())
                self.tool_log(pk, f"Neighbours: {len(nb)} heard directly", "ok")
                for n in nb[:20]:
                    ago = int(n.get("secs_ago") or 0)
                    self.tool_log(pk, f"   {self.hop_name(n.get('pubkey', '')[:8])}  ·  SNR {n.get('snr')} dB  ·  "
                                      f"{ago // 3600}h {ago % 3600 // 60}m ago")
            elif tool == "login":
                pwd = arg if arg is not None else self.logins().get(pk, "")
                self.tool_log(pk, "Login: sending...")
                ev = await mc.commands.send_login_sync(dst, pwd, min_timeout=12)
                if not ev:
                    return self.tool_log(pk, "Login: no answer or wrong password", "err")
                p = ev.payload or {}
                self.tool_log(pk, f"Login: OK{' (admin)' if p.get('is_admin') else ' (guest)'} - Status, "
                                  f"Neighbours and commands work now", "ok")
                self.rdash_of(pk).update(login=time.time(), admin=bool(p.get("is_admin")))
                if remember and arg is not None:
                    d = self.logins()
                    d[pk] = arg
                    tmp = LOGINS_PATH + ".tmp"
                    with open(tmp, "w") as f:
                        json.dump(d, f)
                    os.chmod(tmp, 0o600)
                    os.replace(tmp, LOGINS_PATH)
            elif tool == "cmd":
                cmd = (arg or "").strip()
                if not cmd:
                    return
                self.tool_log(pk, "→ " + cmd, "cmd")
                r = await asyncio.wait_for(mc.commands.send_cmd(dst, cmd), timeout=10)
                if r is None or r.type == EventType.ERROR:
                    self.tool_log(pk, "Command not sent", "err")
        except Exception as e:
            self.tool_log(pk, f"{tool}: failed ({e})", "err")
        finally:
            busy.discard(pk)
            self.dirty = True

    # ---------------- repeater / room management (dashboard, settings, commands)
    # settings groups: (key, label, kind, extra) - kind: onoff, num (min, max, step, unit), choice (options), text
    RSET = [
        ("behavior", "Behavior", "Repeating, hop limit and loop protection", [
            ("repeat", "Repeat packets", "onoff", None),
            ("flood.max", "Max flood hops", "num", (0, 64, 1, "hops")),
            ("loop.detect", "Loop detection", "choice", ["off", "minimal", "moderate", "strict"]),
        ]),
        ("timing", "Timing & Airtime", "Retransmit delays, duty cycle and advert intervals", [
            ("txdelay", "Flood TX delay", "num", (0, 2, 0.1, "×")),
            ("direct.txdelay", "Direct TX delay", "num", (0, 2, 0.1, "×")),
            ("rxdelay", "RX delay (weak signals wait)", "num", (0, 20, 1, "")),
            ("dutycycle", "Duty cycle limit", "num", (1, 100, 1, "%")),
            ("advert.interval", "Zero-hop advert every", "num", (0, 240, 2, "min")),
            ("flood.advert.interval", "Flood advert every", "num", (3, 168, 1, "h")),
        ]),
        ("receiver", "Receiver", "Gain, interference and channel sensing", [
            ("radio.rxgain", "Boosted RX gain", "onoff", None),
            ("int.thresh", "Interference threshold", "num", (0, 30, 1, "")),
            ("agc.reset.interval", "AGC reset every", "num", (0, 1020, 4, "s")),
            ("cad", "Listen before transmit (CAD)", "onoff", None),
            ("multi.acks", "Double ACKs", "choice", ["0", "1"]),
        ]),
        ("flooding", "Flooding & Routing", "Hop limits by packet kind and path hash size", [
            ("flood.max.unscoped", "Max hops, no region", "num", (0, 64, 1, "hops")),
            ("flood.max.advert", "Max hops for adverts", "num", (0, 64, 1, "hops")),
            ("path.hash.mode", "Path hash size", "choice", ["0", "1", "2"]),
        ]),
        ("access", "Access, Location & Owner", "Guest access, location sharing and owner info", [
            ("guest.password", "Guest password", "text", 15),
            ("allow.read.only", "Read-only logins (rooms)", "onoff", None),
            ("advert.loc", "Location in adverts", "choice", ["none", "share", "prefs"]),
            ("owner.info", "Owner info", "text", 60),
        ]),
        ("bridge", "Bridge", "Only on firmware built with a bridge", [
            ("bridge.enabled", "Bridge enabled", "onoff", None),
            ("bridge.delay", "Bridge delay", "num", (0, 10000, 100, "ms")),
            ("bridge.source", "Bridge source", "choice", ["logRx", "logTx"]),
        ]),
    ]
    RCMDS = [  # (id, label, command, needs confirm, reply expected)
        ("advert", "Send advert", "advert", False, True),
        ("zerohop", "Zero-hop advert", "advert.zerohop", False, True),
        ("clock", "Sync clock", "clock sync", False, True),
        ("gpsloc", "Use GPS position", "gps setloc", False, True),
        ("logstart", "Start packet log", "log start", False, True),
        ("logstop", "Stop packet log", "log stop", False, True),
        ("clear", "Clear stats", "clear stats", True, True),
        ("logerase", "Erase packet log", "log erase", True, True),
        ("reboot", "Reboot", "reboot", True, False),
        ("poweroff", "Power off", "poweroff", True, False),
    ]

    def rdash_of(self, pk):
        if not hasattr(self, "_rdash"):
            self._rdash = {}
        return self._rdash.setdefault((pk or "")[:12], {"settings": {}, "groups": {}})

    async def cli(self, pk, cmd, timeout=10.0, quiet=False):
        """Send one CLI command to a repeater/room and return its reply text (None = no reply)."""
        if not self.mc or not self.connected:
            return None
        key = (pk or "")[:12]
        locks = self.__dict__.setdefault("_cli_locks", {})
        lock = locks.setdefault(key, asyncio.Lock())
        async with lock:                          # one command at a time per node, so replies line up
            dst = await self.ensure_on_radio(key)
            if not dst:
                return None
            fut = asyncio.get_running_loop().create_future()
            self.__dict__.setdefault("_cli_waits", {}).setdefault(key, []).append(fut)
            if not quiet:
                self.tool_log(key, "→ " + cmd, "cmd")
            try:
                r = await asyncio.wait_for(self.mc.commands.send_cmd(dst, cmd), timeout=8)
                if r is None or r.type == EventType.ERROR:
                    fut.cancel()
                    return None
                txt = await asyncio.wait_for(asyncio.shield(fut), timeout=timeout)
            except (asyncio.TimeoutError, Exception):
                fut.cancel()
                if not quiet:
                    self.tool_log(key, f"{cmd}: no reply", "err")
                return None
            txt = local_clock_text(txt)
            if not quiet:
                self.tool_log(key, "← " + txt, "reply")
            return txt

    @staticmethod
    def cli_value(txt):
        t = (txt or "").strip()
        if t.startswith(">"):
            t = t[1:].strip()
        return t

    async def rdash_open(self, pk, pwd=None, remember=False, force=False):
        """Opening the dashboard: log in (typed or saved password) if needed, then read the node."""
        d = self.rdash_of(pk)
        if force or (not d.get("login") and pk in self.logins()):
            before = d.get("login")
            await self.node_tool(pk, "login", (pwd or None) if force else None, remember)
            if d.get("login") == before:
                return
        if d.get("login") and time.time() - (d.get("ts") or 0) > 60:
            await self.rdash_refresh(pk)

    async def rdash_refresh(self, pk):
        """Fill the repeater dashboard: status, firmware, clock, radio and TX power."""
        d = self.rdash_of(pk)
        if d.get("busy"):
            return
        d["busy"] = True
        self.dirty = True
        try:
            await self.node_tool(pk, "status")
            for k, cmd in (("ver", "ver"), ("clock", "clock"), ("radio", "get radio"), ("tx", "get tx"),
                           ("repeat", "get repeat"), ("flood.max", "get flood.max")):
                v = await self.cli(pk, cmd, quiet=True)
                if v is None:
                    if k == "ver":
                        d["err"] = "No reply - log in first (admin password for settings)"
                        break
                    continue
                v = self.cli_value(v)
                if k in ("ver", "clock", "radio"):
                    d[k] = v
                else:
                    d["settings"][k] = v
            else:
                d.pop("err", None)
            d["ts"] = time.time()
        finally:
            d["busy"] = False
            self.dirty = True

    async def rdash_group(self, pk, gid):
        """Read one settings group from the repeater (only when it's opened)."""
        d = self.rdash_of(pk)
        grp = next((g for g in self.RSET if g[0] == gid), None)
        if not grp:
            return
        d["groups"][gid] = "reading"
        self.dirty = True
        got = 0
        for key, *_ in grp[3]:
            v = await self.cli(pk, "get " + key, quiet=True)
            if v is not None:
                v = self.cli_value(v)
                if not v.lower().startswith(("error", "unknown", "??")):
                    d["settings"][key] = v
                    got += 1
                else:
                    d["settings"][key] = None
            self.dirty = True
        d["groups"][gid] = "read" if got else "failed"
        self.dirty = True

    async def rdash_set(self, pk, key, value):
        d = self.rdash_of(pk)
        value = str(value).strip()
        if key == "tx":
            cmd = f"set tx {value}"
        else:
            cmd = f"set {key} {value}"
        r = await self.cli(pk, cmd)
        ok = r is not None and not self.cli_value(r).lower().startswith(("error", "unknown"))
        if ok:
            d["settings"][key] = value
        self.set_status(f"{key} set to {value}" if ok else f"Couldn't set {key}" + (f": {self.cli_value(r)}" if r else
                                                                                     " (no reply)"))
        self.dirty = True
        return ok

    def notice(self, text, kind="info", secs=8):
        """A pop-up result on the Pi screen: kind is wait (amber), ok (green), err (red) or info."""
        self.note = (text, kind, time.time() + secs)
        self.dirty = True

    async def rdash_cmd(self, pk, cid):
        c = next((c for c in self.RCMDS if c[0] == cid), None)
        if not c:
            return
        _, label, cmd, _, reply = c
        ct = next((x for x in self.all_contacts() if x.get("public_key", "").startswith((pk or "")[:12])), None)
        who = self.cname(ct) if ct else (pk or "")[:8]
        if reply:
            self.notice(f"{label} sent to {who} - waiting for it to answer...", "wait", 20)
            r = await self.cli(pk, cmd)
            if r is None:
                dlog("rcmd %s -> %s: no reply" % (cid, who))
                self.set_status(f"{label}: no reply")
                self.notice(f"{label}: no answer from {who}. It may not have arrived - try again.", "err", 10)
            else:
                v = self.cli_value(r) or "OK"
                bad = v.lower().startswith(("error", "unknown", "??"))
                dlog("rcmd %s -> %s: %s" % (cid, who, v))
                self.set_status(f"{label}: {v}")
                self.notice(f"{label} {'failed' if bad else 'done'} - {who} says: {v}", "err" if bad else "ok", 8)
        else:
            dst = await self._tool_dst(pk)
            if dst:
                self.tool_log(pk, "→ " + cmd, "cmd")
                await self.mc.commands.send_cmd(dst, cmd)
                self.set_status(f"{label}: sent (the node doesn't answer this one)")
                self.notice(f"{label} sent to {who} (it doesn't send an answer for this one)", "ok", 8)
            else:
                self.notice(f"{label}: couldn't reach {who}", "err", 8)
        self.dirty = True

    def you_hear(self, pk):
        """SNR of the last packet this node sent us directly (its advert, or a packet it relayed last)."""
        k = (pk or "")[:12].lower()
        for p in reversed(list(self.packets)):
            if (p.get("key") and p["key"] == k and not p["hops"]) or (p["hops"] and k.startswith(p["hops"][-1])):
                return p.get("snr"), p["ts"]
        return None, None

    def rdash_view(self, pk):
        """Everything the dashboard shows, ready to display (shared by the Pi screen and the web app)."""
        d = self.rdash_of(pk)
        st = d.get("status") or {}
        s = d.get("settings", {})
        snr, _ = self.you_hear(pk)
        up = int(st.get("uptime") or 0)
        bat = st.get("bat")
        air = int(st.get("airtime") or 0)
        rx_air = int(st.get("rx_airtime") or 0)
        nb = d.get("neighbours")
        radio = d.get("radio") or ""
        rp = radio.split(",") if radio.count(",") >= 3 else []
        return {
            "login": d.get("login"), "admin": d.get("admin"), "busy": d.get("busy"), "err": d.get("err"),
            "ts": d.get("ts"), "status_ts": d.get("status_ts"),
            "ver": (d.get("ver") or "").split(" (")[0] or None, "ver_full": d.get("ver"), "clock": d.get("clock"),
            "bat_v": round(bat / 1000, 2) if bat else (0.0 if st else None),
            "uptime": f"{up // 86400}d {up % 86400 // 3600}h {up % 3600 // 60}m" if st else None,
            "freq": rp[0].strip() if rp else None, "bw": rp[1].strip() if rp else None,
            "sf": rp[2].strip() if rp else None, "cr": rp[3].strip() if rp else None, "tx": s.get("tx"),
            "repeat": s.get("repeat"), "flood_max": s.get("flood.max"),
            "you_hear": snr, "they_hear": st.get("last_snr"), "rssi": st.get("last_rssi"),
            "noise": st.get("noise_floor"),
            "rx": st.get("nb_recv"), "txd": st.get("nb_sent"),
            "airtime_min": air // 60 if st else None,
            "chan_use": round(100 * (air + rx_air) / up, 1) if st and up else None,
            "neighbours": len(nb) if nb is not None else None,
            "best_nb": max((n.get("snr") or -99 for n in nb), default=None) if nb else None,
            "dups": (st.get("flood_dups") or 0) + (st.get("direct_dups") or 0) if st else None,
            "dups_direct": st.get("direct_dups"), "dups_flood": st.get("flood_dups"),
            "full_evts": st.get("full_evts"), "queue": st.get("tx_queue_len"),
            "groups": [{"id": g, "label": l, "sub": sub, "state": d["groups"].get(g, ""),
                        "items": [{"key": k, "label": lab, "kind": kind, "extra": ex, "value": s.get(k)}
                                  for k, lab, kind, ex in items]} for g, l, sub, items in self.RSET],
            "cmds": [{"id": c[0], "label": c[1], "confirm": c[3]} for c in self.RCMDS],
        }

    # ---------------- direct-message delivery
    # Every DM: up to 3 tries with the same timestamp (the far end shows it once), the route is cleared and
    # the last try floods. Each try's route and the ACK are logged to deliveries.jsonl. After the tries we
    # keep listening for a late ACK for a few minutes, and a message that's still unconfirmed waits in a
    # queue and is sent again (fresh flood) whenever we next hear that node - for up to a day.

    # ---------------- RF blaster mode ("full send")
    # The same ideas as the modified companion firmware, done from here so any stock radio benefits:
    # every try floods (saved routes go stale and lose the ack), up to 4 sends per message, a short jittered wait
    # between tries so the ack beats the other app's give-up timer, one extra send when the node is heard again,
    # and a longer listen for a late ack. Costs more airtime than polite mode, so it is off by default.
    BLAST_WAIT = 14.0               # seconds to wait for an ack after a non-final try (plus up to 4 s of jitter)
    BLAST_HEARD_GAP = 120           # a waiting message is re-sent at most this often when its node is heard
    BLAST_RESENDS = 1               # ...and only this many times
    BLAST_LATE_ACK = 900

    # ---------------- radio statistics + radio switches (shown on Outpost and in Settings)
    RP_NAMES = {"telemetry_mode_base": ("set_telemetry_mode_base", ("off", "contacts", "everyone")),
                "telemetry_mode_loc": ("set_telemetry_mode_loc", ("off", "contacts", "everyone")),
                "telemetry_mode_env": ("set_telemetry_mode_env", ("off", "contacts", "everyone")),
                "multi_acks": ("set_multi_acks", ("off", "on")),
                "adv_loc_policy": ("set_advert_loc_policy", ("off", "on"))}

    def rparam(self, key):
        names = self.RP_NAMES[key][1]
        v = int(((getattr(self.mc, "self_info", None) or {}).get(key)) or 0) if self.mc else 0
        return names[min(v, len(names) - 1)]

    async def rparam_next(self, key):
        if not self.mc:
            return self.set_status("Not connected to the radio")
        fn, names = self.RP_NAMES[key]
        info = getattr(self.mc, "self_info", None)
        cur = int((info or {}).get(key) or 0)
        new = (cur + 1) % len(names)
        try:
            r = await asyncio.wait_for(getattr(self.mc.commands, fn)(new), timeout=6)
        except Exception as e:
            log(f"radio setting {key} failed: {e!r}")
            return self.set_status(f"Couldn't change that on the radio ({e})")
        if r is None or r.type == EventType.ERROR:
            log(f"radio refused {key}={new}: {getattr(r, 'payload', None)}")
            return self.set_status("The radio refused that setting")
        if isinstance(info, dict):
            info[key] = new
        dlog("radio setting %s: %s -> %s" % (key, names[cur], names[new]))
        self.set_status(f"{key.replace('_', ' ')}: {names[new]}")
        self.dirty = True

    async def refresh_rstats(self):
        """Radio noise floor, airtime, queue and packet counters. Only asked for while the Outpost tab is open."""
        if not self.mc or getattr(self, "_rs_busy", False):
            return
        self._rs_busy = True
        self.rstats_t = time.time()
        out = {}
        try:
            for name, fn in (("core", "get_stats_core"), ("radio", "get_stats_radio"), ("packets", "get_stats_packets")):
                f = getattr(self.mc.commands, fn, None)
                if f:
                    r = await asyncio.wait_for(f(), timeout=5)
                    if r is not None and r.type != EventType.ERROR:
                        out[name] = dict(r.payload or {})
            if out:
                self.rstats = out
                self.rstats_ok = time.time()
                dlog("radio stats: %s" % {k: {a: b for a, b in v.items() if a in ("noise_floor", "queue_len", "errors", "tx_air_secs", "rx_air_secs")} for k, v in out.items() if k != "packets"})
                self.dirty = True
        except Exception as e:
            dlog(f"radio stats failed: {e!r}")
        finally:
            self._rs_busy = False

    # ---------------- settings backup / restore
    def backup_dir(self):
        d = os.path.join(DATA_DIR, "backups")
        os.makedirs(d, exist_ok=True)
        return d

    def backup_settings(self):
        """Copy the saved settings (never the passwords) to a dated file; keep the newest 10."""
        try:
            cp = configparser.ConfigParser()
            cp.read(OVERRIDE_PATH)
            if cp.has_section("meshterm"):
                for k in list(cp["meshterm"]):
                    if any(sk in k for sk in _SECRET_KEYS):
                        cp.remove_option("meshterm", k)
            d = self.backup_dir()
            name = time.strftime("settings-%Y%m%d-%H%M%S.conf")
            n = 1
            while os.path.exists(os.path.join(d, name)):            # two backups in one second: never overwrite
                n += 1
                name = time.strftime("settings-%Y%m%d-%H%M%S") + f"-{n}.conf"
            with open(os.path.join(d, name), "w") as f:
                cp.write(f)
            old = sorted(glob.glob(os.path.join(d, "settings-*.conf")))[:-10]
            for f in old:
                os.remove(f)
            log(f"backup: settings saved as {name}")
            return f"Settings saved as {name}"
        except OSError as e:
            log(f"backup failed: {e}")
            return f"Couldn't save the backup ({e})"

    def restore_settings(self, name):
        d = self.backup_dir()
        files = sorted(glob.glob(os.path.join(d, "settings-*.conf")))
        if not name:
            return ("Backups: " + ", ".join(os.path.basename(f)[9:-5] for f in files[-5:]) + "  - /restore NAME") if files \
                else "No backups yet. Use /backup first."
        hit = [f for f in files if name in os.path.basename(f)]
        if not hit:
            return "No backup matches that name. /restore lists them."
        try:
            self.backup_settings()                                   # keep what you have now, just in case
            cp = configparser.ConfigParser()
            cp.read(hit[-1])
            vals = dict(cp["meshterm"]) if cp.has_section("meshterm") else {}
            save_override(vals)
            CFG.update(vals)
            log(f"restore: {len(vals)} settings from {os.path.basename(hit[-1])}")
            return f"Restored {len(vals)} settings. Some apply after a restart."
        except (OSError, configparser.Error) as e:
            return f"Couldn't restore ({e})"

    # ---------------- node list backup / restore (every heard node and its key, favorites, nicknames)
    def backup_nodes(self, auto=False):
        """Save the node list, favorites and nicknames to a dated file. Keeps the newest 14."""
        try:
            self.save_nodedb(force=True)
            d = self.backup_dir()
            name = time.strftime("nodes-%Y%m%d-%H%M%S") + ("-auto" if auto else "") + ".json"
            data = {"version": VERSION, "saved": time.time(), "nodes": self.nodedb,
                    "favs": sorted(self.favs), "nicks": dict(self.nicks)}
            tmp = os.path.join(d, name + ".tmp")
            with open(tmp, "w") as f:
                json.dump(data, f, separators=(",", ":"))
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, os.path.join(d, name))
            files = sorted(glob.glob(os.path.join(d, "nodes-*.json")))
            for f in files[:-14]:
                os.remove(f)
            dlog(f"node backup {name}: {len(self.nodedb)} nodes, {len(self.favs)} favorites")
            if not auto:
                log(f"backup: node list saved as {name} ({len(self.nodedb)} nodes)")
            return f"Backed up {len(self.nodedb)} nodes, {len(self.favs)} favorites"
        except (OSError, TypeError, ValueError) as e:
            log(f"node backup failed: {e!r}")
            return f"Couldn't back up the node list ({e})"

    def list_node_backups(self):
        """[(file name, saved time, node count, favorites)] newest first."""
        out = []
        for f in sorted(glob.glob(os.path.join(self.backup_dir(), "nodes-*.json")), reverse=True):
            try:
                with open(f) as fh:
                    d = json.load(fh)
                out.append((os.path.basename(f), d.get("saved") or os.path.getmtime(f),
                            len(d.get("nodes") or {}), len(d.get("favs") or [])))
            except (OSError, ValueError):
                continue
        return out

    def restore_nodes(self, name=""):
        """Bring a node backup back. It only ADDS: nothing already on the Pi is deleted or overwritten
        unless the backup has newer details for the same node."""
        files = self.list_node_backups()
        if not files:
            return "No node backups yet - back up first"
        hit = next((f for f in files if not name or name in f[0]), None)
        if not hit:
            return "No node backup matches that name"
        try:
            self.backup_nodes(auto=True)                                  # keep what is here now, just in case
            with open(os.path.join(self.backup_dir(), hit[0])) as f:
                d = json.load(f)
            added = updated = 0
            for pk, rec in (d.get("nodes") or {}).items():
                if not isinstance(rec, dict) or len(pk) != 64:
                    continue
                cur = self.nodedb.get(pk)
                if cur is None:
                    self.nodedb[pk] = rec
                    added += 1
                elif (rec.get("seen") or 0) > (cur.get("seen") or 0):
                    cur.update({k: v for k, v in rec.items() if v not in (None, "")})
                    updated += 1
            favs_new = {str(k)[:12] for k in d.get("favs") or [] if k} - self.favs
            self.favs |= favs_new
            if favs_new:
                tmp = self.FAV_PATH + ".tmp"
                with open(tmp, "w") as f:
                    json.dump(sorted(self.favs), f)
                os.replace(tmp, self.FAV_PATH)
            nicks_new = 0
            for k, v in (d.get("nicks") or {}).items():
                if v and str(k)[:12] not in self.nicks:
                    self.nicks[str(k)[:12]] = str(v)
                    nicks_new += 1
            if nicks_new:
                with open(self.NICK_PATH, "w") as f:
                    json.dump(self.nicks, f, indent=1)
            self._db_dirty, self._ac_t = True, 0
            self.save_nodedb(force=True)
            self.contacts_stale = time.time()
            self._db_peak = len(self.nodedb)
            if self.mc and self.connected:
                asyncio.ensure_future(self.sync_radio())
            self.dirty = True
            log(f"restore: node list from {hit[0]}: {added} added, {updated} updated, {len(favs_new)} favorites")
            extra = (f", {len(favs_new)} fav" if favs_new else "") + (f", {nicks_new} nicks" if nicks_new else "")
            return f"Restored: {added} nodes added, {updated} updated{extra}"
        except (OSError, ValueError, TypeError) as e:
            log(f"node restore failed: {e!r}")
            return f"Couldn't restore the node list ({e})"

    # ---------------- use the route a message arrived on
    async def use_route(self):
        cv = self.current
        if not self.mc or not cv or cv.kind != "dm":
            return self.set_status("Open a direct chat first")
        ct = self.fresh_contact(cv)
        pre = (ct.get("public_key") or "")[:2].lower()
        pk = next((p for p in reversed(self.packets) if p.get("type") in ("TXT_MSG", "PATH", "RESPONSE")
                   and p.get("src") == pre and p.get("hops")), None)
        if not pk:
            return self.set_status("No relayed message from them heard yet - nothing to copy")
        hops = list(reversed(pk["hops"]))                           # they sent it out, so we go back the other way
        mode = max(0, int(pk.get("hsz") or 1) - 1)
        try:
            r = await asyncio.wait_for(self.mc.commands.change_contact_path(ct, "".join(hops), path_hash_mode=mode), timeout=8)
        except Exception as e:
            log(f"useroute failed: {e!r}")
            return self.set_status(f"Couldn't set the route ({e})")
        if r is None or r.type == EventType.ERROR:
            return self.set_status("The radio refused that route")
        log(f"useroute: {cv.name} via {'>'.join(hops)} (mode {mode})")
        self.set_status("Route set: " + " > ".join(self.hop_name(h) for h in hops) + "  (Reset route undoes it)")
        self.dirty = True

    # ---------------- ask a repeater for its regions
    async def list_regions(self):
        cv = self.current
        if not self.mc or not cv or cv.kind != "dm":
            return self.set_status("Open a repeater's chat first")
        ct = self.fresh_contact(cv)
        if ct.get("type") != 2:
            return self.set_status("That isn't a repeater")
        self.set_status("Asking the repeater for its regions...")
        try:
            txt = await self.mc.commands.req_regions_sync(ct, min_timeout=12)
        except Exception as e:
            log(f"regions failed: {e!r}")
            return self.set_status(f"Couldn't ask ({e})")
        log(f"regions from {cv.name}: {txt!r}")
        self.set_status("Regions: " + (clean(txt)[:160] if txt else "no answer (it may need a login first)"))

    # ---------------- which heard nodes are added to contacts by themselves
    AA_TYPES = {1: "companion", 2: "repeater", 3: "room", 4: "sensor"}

    def autoadd_on(self, t):
        return str(CFG.get("autoadd_" + t, "yes")).strip().lower() != "no"

    def autoadd_hops(self):
        try:
            return max(0, int(CFG.get("autoadd_max_hops", 0)))
        except (TypeError, ValueError):
            return 0

    def autoadd_allowed(self, c):
        t = self.AA_TYPES.get(c.get("type", 1), "companion")
        ok = self.autoadd_on(t)
        n = c.get("out_path_len")
        lim = self.autoadd_hops()
        if ok and lim and isinstance(n, int) and 0 <= n < 200 and n > lim:
            ok = False
        if not ok:
            dlog("autoadd: held back %s %s (type %s, hops %s)" % (t, str(c.get("public_key", ""))[:8], t, n))
        return ok

    def autoadd_toggle(self, t):
        new = "no" if self.autoadd_on(t) else "yes"
        save_override({"autoadd_" + t: new})
        dlog("autoadd: %s -> %s" % (t, new))
        self.set_status(f"Auto-add {t}s: {'on' if new == 'yes' else 'off (they wait in the heard list)'}")
        self.dirty = True

    def autoadd_hops_next(self):
        order = [0, 2, 4, 8]
        cur = self.autoadd_hops()
        new = order[(order.index(cur) + 1) % 4] if cur in order else 0
        save_override({"autoadd_max_hops": new})
        dlog("autoadd: max hops %s" % new)
        self.set_status("Auto-add any distance" if not new else f"Auto-add only nodes within {new} hops")
        self.dirty = True

    # ---------------- message search
    def search_msgs(self, q, limit=300):
        """Every chat, newest first. Words must all appear; user:x matches the sender, channel:x the chat name."""
        words, user, chan = [], None, None
        for w in q.split():
            lw = w.lower()
            if lw.startswith("user:") and len(lw) > 5:
                user = lw[5:]
            elif lw.startswith("channel:") and len(lw) > 8:
                chan = lw[8:].lstrip("#")
            else:
                words.append(lw)
        out = []
        for cv in self.convs.values():
            if chan and chan not in cv.name.lower().lstrip("#"):
                continue
            for m in cv.msgs:
                t = (m.get("text") or "").lower()
                if user and user not in (m.get("who") or "").lower():
                    continue
                if all(w in t for w in words):
                    out.append((m["ts"], cv.label, m.get("who") or "", m.get("text") or "", m.get("dir")))
        out.sort(key=lambda r: -r[0])
        dlog("find: %r -> %d matches" % (q, len(out)))
        return out[:limit]

    # ---------------- scheduled adverts
    AUTO_ADV = {"off": 0, "6h": 6 * 3600, "12h": 12 * 3600, "24h": 24 * 3600}

    def auto_advert_label(self):
        v = str(CFG.get("auto_advert", "off")).lower()
        return v if v in self.AUTO_ADV else "off"

    def set_auto_advert(self, v):
        save_override({"auto_advert": v})
        self._auto_adv_t = time.time()
        dlog("auto advert: %s" % v)
        return "Scheduled adverts off." if v == "off" else f"A flood advert will go out every {v.replace('h', ' hours')}."

    async def auto_advert_tick(self):
        every = self.AUTO_ADV.get(self.auto_advert_label(), 0)
        if not every or not self.mc or self.outpost():
            return
        now = time.time()
        if not getattr(self, "_auto_adv_t", 0):
            self._auto_adv_t = now                      # first tick after start: count from here, don't advert on boot
            return
        if now - self._auto_adv_t >= every:
            self._auto_adv_t = now
            log("auto advert: scheduled flood advert")
            await self.advert()

    # ---------------- coverage ping (Outpost)
    async def coverage_ping(self):
        """Ask every repeater in earshot to answer, and log who did, how loud, and where we were."""
        if not self.mc:
            return self.set_status("Not connected to the radio")
        if self.outpost():
            return self.set_status("Coverage ping needs the radio to transmit. Turn Outpost mode off first")
        if getattr(self, "_cov_busy", False):
            return
        self._cov_busy = True
        got = {}

        def cb(ev):
            p = ev.payload or {}
            if p.get("pubkey"):
                got[p["pubkey"]] = {"snr": p.get("SNR_in"), "back": p.get("SNR"), "rssi": p.get("RSSI"),
                                    "t": p.get("node_type")}
        sub = self.mc.subscribe(EventType.DISCOVER_RESPONSE, cb)
        self._allow_tx = True
        try:
            self.set_status("Coverage ping sent - listening for repeaters...")
            r = await self.mc.commands.send_node_discover_req(0x0C, prefix_only=True)
            if r is not None and r.type == EventType.ERROR:
                return self.set_status("The radio refused the coverage ping")
            await asyncio.sleep(8)
        except Exception as e:
            log(f"coverage ping failed: {e}")
            return self.set_status(f"Coverage ping failed ({e})")
        finally:
            self._allow_tx = False
            self._unsub(sub)
            self._cov_busy = False
        rec = {"ts": time.time(), "loc": list(self.self_loc) if self.self_loc else None,
               "heard": [{"key": k[:12], "name": self.hop_name(k[:12]), **v} for k, v in got.items()]}
        self.coverage = (getattr(self, "coverage", None) or [])[-19:] + [rec]
        try:
            with open(COV_PATH, "a") as f:
                f.write(json.dumps(rec, separators=(",", ":")) + "\n")
        except OSError as e:
            log(f"coverage log write failed: {e}")
        dlog("coverage: %d repeaters answered at %s" % (len(got), rec["loc"]))
        self.dirty = True
        self.set_status(f"Coverage ping: {len(got)} repeater{'s' if len(got) != 1 else ''} answered")

    def outpost_data(self):
        """Who has been heard, how strongly, and which relays are carrying traffic (cached ~2 s)."""
        pk = self.packets
        key = (len(pk), pk[-1]["ts"] if pk else 0, int(time.time() // 4))
        c = self.__dict__.get("_op")
        if c and c["key"] == key:
            return c
        now = time.time()
        nodes, relays, per_min = {}, {}, 0
        for p in pk:
            if now - p["ts"] < 60:
                per_min += 1
            k = p.get("akey") or p.get("key")
            if p.get("type") == "ADVERT" and k:
                n = nodes.setdefault(k[:12], {"k12": k[:12], "name": None, "type": None, "n": 0})
                n["name"] = p.get("who") or n["name"]
                n["type"] = p.get("atype") or n["type"]
                n.update(ts=p["ts"], snr=p.get("snr"), rssi=p.get("rssi"), hops=len(p.get("hops") or []))
                n["n"] += 1
            if now - p["ts"] < 3600:
                for h in (p.get("hops") or []):
                    r = relays.setdefault(h, {"n": 0, "ts": 0})
                    r["n"] += 1
                    r["ts"] = max(r["ts"], p["ts"])
        # a relay hash is the first byte(s) of a node's key: name it when we know a node with that prefix
        names = {}
        for ct in self.all_contacts():
            pkx = str(ct.get("public_key", "")).lower()
            if pkx:
                names.setdefault(pkx[:2], ct.get("adv_name") or "")
        rows = sorted(nodes.values(), key=lambda n: -n["ts"])
        snrs = [n["snr"] for n in rows if isinstance(n.get("snr"), (int, float)) and now - n["ts"] < 86400]
        c = {"key": key, "rows": rows, "per_min": per_min, "total": len(pk),
             "h1": sum(1 for n in rows if now - n["ts"] < 3600), "h24": sum(1 for n in rows if now - n["ts"] < 86400),
             "best": max(snrs) if snrs else None, "worst": min(snrs) if snrs else None,
             "relays": sorted(((h, r["n"], r["ts"], names.get(h[:2]) or "") for h, r in relays.items()),
                              key=lambda t: -t[1])[:6],
             "feed": list(pk)[-60:][::-1]}
        self._op = c
        return c


    def pkt_involves(self, p, f):
        """Does this heard packet come from or go to the node (or relay) in filter f? f = key, name, via."""
        key = (f.get("key") or "").lower()
        if not key:
            return True
        hops = [h.lower() for h in (p.get("hops") or [])]
        if f.get("mode") == "relay":
            return any(h.startswith(key) or key.startswith(h) for h in hops)
        ak = (p.get("akey") or p.get("key") or "").lower()
        if ak and (ak.startswith(key) or key.startswith(ak)):
            return True
        for k in ("src", "dst"):
            h = (p.get(k) or "").lower()
            if h and key.startswith(h):                       # packets carry only the first byte of a node's key
                return True
        name = f.get("name") or ""
        if name:
            if p.get("who") == name:
                return True
            t = p.get("text") or ""
            if p.get("type") == "GRP_TXT" and ": " in t and t.split(": ", 1)[0][:20] == name[:20]:
                return True
        if f.get("via"):
            return any(h and key.startswith(h) for h in hops)
        return False

    def op_feed_filtered(self, f, limit=2000):
        """Newest first: every heard packet to, from (and with f['via'], relayed by) one node or relay."""
        out = []
        for p in reversed(self.packets):
            if self.pkt_involves(p, f):
                out.append(p)
                if len(out) >= limit:
                    break
        return out

    def op_feed_line(self, p):
        """One packet as: time  kind  from -> to  via relays  SNR."""
        kind = p.get("type")
        nm = lambda h, k="end": self.hop_name(h, k) if h else "?"                               # noqa: E731
        txt = p.get("text") or ""
        if kind == "ADVERT":
            src, dst = p.get("who") or nm((p.get("akey") or p.get("key") or "")[:12], None), "everyone"
        elif kind == "GRP_TXT":
            src = txt.split(": ", 1)[0][:20] if ": " in txt else "?"
            dst = ("#" + str(p["chan"]).lstrip("#")) if p.get("chan") else "a channel"
        elif kind in ("TXT_MSG", "TEXT_MSG", "REQ", "RESPONSE", "PATH", "ANON_REQ"):
            src, dst = nm(p.get("src")), nm(p.get("dst"))
            if kind in ("TXT_MSG", "TEXT_MSG") and not p.get("src") and not p.get("dst"):
                src, dst = "private message", ""            # older log entries kept no sender or recipient
        elif kind == "ACK":
            src, dst = "", ""
        else:
            src, dst = p.get("who") or "", ""
        via = ""
        hops = p.get("hops") or []
        if hops:
            via = "  via " + ">".join(nm(h, "relay") for h in hops[:3]) + ("+" if len(hops) > 3 else "")
        sn = f"  {p['snr']:+.0f}dB" if isinstance(p.get("snr"), (int, float)) else ""
        who = f"{src} \u2192 {dst}" if (src or dst) else ""
        return f"{time.strftime('%H:%M:%S', time.localtime(p['ts']))}  {self.PKT_NAMES.get(kind, kind)}  {who}{via}{sn}"


    def rstats_line(self):
        rs = getattr(self, "rstats", None) or {}
        rd, cd, pd = rs.get("radio", {}), rs.get("core", {}), rs.get("packets", {})
        bits = []
        if "noise_floor" in rd:
            bits.append(f"noise {rd['noise_floor']} dBm")
        if "tx_air_secs" in rd:
            up = max(1, cd.get("uptime_secs") or 1)
            bits.append(f"TX air {100 * rd['tx_air_secs'] / up:.1f}%  RX air {100 * rd.get('rx_air_secs', 0) / up:.1f}%")
        if "queue_len" in cd:
            bits.append(f"queue {cd['queue_len']}  errors {cd.get('errors', 0)}")
        if pd:
            bits.append(f"heard {pd.get('recv', 0)}  sent {pd.get('sent', 0)}  flood {pd.get('flood_rx', 0)}/{pd.get('flood_tx', 0)}")
        return "   ·   ".join(bits)

    # ---------------- Outpost mode: listen only
    def outpost(self):
        return str(CFG.get("outpost", "off")).strip().lower() == "on"

    def set_outpost(self, on):
        save_override({"outpost": "on" if on else "off"})
        dlog("outpost: %s" % ("ON - transmitting blocked, listening only" if on else "off - normal operation"))
        if on:
            return "OUTPOST MODE: listening only. Nothing will be transmitted."
        return "Outpost mode off. Transmitting is back."

    def blaster(self):
        return str(CFG.get("rf_blaster", "off")).strip().lower() == "on"

    def set_blaster(self, on):
        save_override({"rf_blaster": "on" if on else "off"})
        dlog("blaster: %s" % ("ON (flood every try, 4 sends, 14 s waits, 1 heard re-send)" if on else "off (polite mesh manners)"))
        if on:
            return "RF BLASTER ARMED: every message floods, retries fire fast. Airtime: spent."
        return "RF blaster safed. Back to polite mesh manners."

    def _unsub(self, sub):
        try:
            sub.unsubscribe() if hasattr(sub, "unsubscribe") else self.mc.unsubscribe(sub)
        except Exception:
            pass

    def _ack_watch(self, codes, on_ack):
        """Call on_ack(code, attempt) when an ACK for any of these codes arrives. Returns the subscription."""
        async def cb(ev):
            code = (getattr(ev, "attributes", None) or {}).get("code") or (ev.payload or {}).get("code")
            code = code.hex() if isinstance(code, (bytes, bytearray)) else str(code)
            if code in codes:
                on_ack(code, codes[code])
        return self.mc.subscribe(EventType.ACK, cb)

    async def _send_try(self, dst, text, sts, attempt, codes, flood=False, idx=0):
        """One send attempt. Returns (ok, route, hops, wait_s). attempt goes into the packet (0-3) so each
        copy differs on the air; idx is which try this is, reported back when its ACK arrives."""
        mc = self.mc
        if flood:
            try:
                await asyncio.wait_for(mc.commands.reset_path(dst.get("public_key", "")), timeout=8)
                dst["out_path_len"] = -1
                dst["out_path"] = ""
            except Exception as e:
                log(f"route reset failed: {e!r}")
        r = await asyncio.wait_for(mc.commands.send_msg(dst, text, sts, attempt=attempt % 4), timeout=10)
        if r is None or r.type == EventType.ERROR:
            return False, "?", None, 0
        pl = r.payload or {}
        exp = pl.get("expected_ack")
        exp = exp.hex() if isinstance(exp, (bytes, bytearray)) else str(exp)
        codes[exp] = idx
        route = "flood" if pl.get("type") == 1 else "direct"
        hops = dst.get("out_path_len") if route == "direct" else None
        tmo = (pl.get("suggested_timeout") or 10000) / 1000 * 1.2
        return True, route, hops if isinstance(hops, int) and hops >= 0 else None, max(8.0, min(tmo, 45.0))

    async def send_dm(self, conv, m, text, dst, sts=None, tries=3, resend=False):
        """Send a DM with retries, log how it went, then listen late / queue it if it isn't confirmed."""
        sts = sts or int(m["ts"])
        t0 = time.monotonic()
        blast = self.blaster()
        if blast and not resend:
            tries = max(tries, 4)
        if blast:
            dlog("blaster: sending to %s - %d tries, all flood" % (conv.name, tries))
        codes, got = {}, asyncio.get_running_loop().create_future()

        def on_ack(code, attempt):
            if not got.done():
                got.set_result((attempt, time.monotonic() - t0))
        sub = self._ack_watch(codes, on_ack)
        log_tries = []
        m["st"] = "sent"
        self.dirty = True
        try:
            for a in range(tries):
                flood = blast or resend or a == tries - 1  # last try (and every resend) clears the route; blaster: all
                m["att"] = m.get("att", 0) + 1
                ok, route, hops, wait = await self._send_try(dst, text, sts, m["att"] - 1, codes, flood, idx=a)
                log_tries.append({"route": route, "hops": hops, "at": round(time.monotonic() - t0, 1)})
                if not ok:
                    continue
                if blast and a < tries - 1:
                    wait = min(wait, self.BLAST_WAIT + random.uniform(0, 4))
                try:
                    await asyncio.wait_for(asyncio.shield(got), timeout=wait)
                except asyncio.TimeoutError:
                    pass
                if got.done():
                    break
        except Exception as e:
            log(f"DM to {conv.name}: send error {e!r}")
        if got.done():
            self._unsub(sub)
            attempt, rtt = got.result()
            self._delivered(conv, m, log_tries, attempt, rtt, resend=resend)
            return
        # not confirmed: keep listening for a late ACK in the background, and queue it to send again
        self._unconfirmed(conv, m, log_tries, resend)
        asyncio.ensure_future(self._late_ack(conv, m, got, sub, t0))

    async def _late_ack(self, conv, m, got, sub, t0):
        try:
            attempt, rtt = await asyncio.wait_for(asyncio.shield(got), timeout=self.BLAST_LATE_ACK if self.blaster() else LATE_ACK_SECS)
        except asyncio.TimeoutError:
            return
        finally:
            try:
                self._unsub(sub)
            except Exception:
                pass
        if m.get("st") != "ok":
            log(f"delivery: late ACK from {conv.name} after {rtt:.0f}s - it did arrive")
            self._delivered(conv, m, [], attempt, rtt, late=True)

    def _deliv_log(self, rec):
        try:
            with open(DELIV_PATH, "a") as f:
                f.write(json.dumps(rec) + "\n")
            if os.path.getsize(DELIV_PATH) > 1_000_000:
                with open(DELIV_PATH) as f:
                    keep = deque(f, maxlen=3000)
                with open(DELIV_PATH, "w") as f:
                    f.writelines(keep)
        except OSError as e:
            log(f"delivery log write failed: {e}")
        self._dstats = None

    def _delivered(self, conv, m, tries, attempt, rtt, late=False, resend=False):
        m["st"] = "ok"
        self.dirty = True
        self.save_status(conv, m)
        self.waiting.pop(m.get("id"), None) and self.save_waiting()
        how = "after waiting" if resend else ("late" if late else f"try {attempt + 1}")
        route = tries[-1]["route"] if tries else ""
        log(f"delivery: {conv.name} OK {how}{' ' + route if route else ''} {rtt:.1f}s")
        self._deliv_log({"ts": time.time(), "id": m.get("id"), "k": conv.key, "n": conv.name, "ok": True,
                         "attempt": attempt + 1,
                         "rtt": round(rtt, 1), "late": late, "waited": resend, "tries": tries,
                         "blaster": self.blaster()})

    def _unconfirmed(self, conv, m, tries, resend):
        if m.pop("rc_seen", None):                 # an "RC'd" came in while this was still being sent
            return self._mark_rc(conv, m)
        if m.get("auto") or self.is_rc(m.get("text")):   # an RC'd receipt: one try only, never queued
            m["st"] = "?"
            self.save_status(conv, m)
            if m.get("auto") and not m.get("auto_retried") and not resend:
                m["auto_retried"] = True               # an auto RC'd gets exactly one more try
                log(f"auto RC'd to {conv.name}: no receipt, will try once more")
                asyncio.ensure_future(self._auto_rc_retry(conv, m))
            else:
                log(f"auto RC'd to {conv.name}: no receipt (not resent)")
            return
        w = self.waiting.get(m.get("id"))
        if w and w.get("replied"):                  # they replied while this resend was in flight
            self.waiting.pop(w["id"], None)
            self.save_waiting()
            return self._mark_replied(conv, m)
        if w is None and m.get("id"):
            w = self.waiting[m["id"]] = {"id": m["id"], "k": conv.key, "text": m["text"], "sts": int(m["ts"]),
                                         "since": time.time(), "resends": 0, "last": time.time()}
        if w:
            w["last"] = time.time()
            if resend:
                w["resends"] += 1
            if w["resends"] >= (self.BLAST_RESENDS if self.blaster() else WAIT_MAX_RESENDS) \
                    or time.time() - w["since"] > WAIT_MAX_SECS:
                self.waiting.pop(w["id"], None)
                m["st"] = "?"
                log(f"delivery: gave up on a message to {conv.name} after {w['resends']} resends")
            else:
                m["st"] = "wait"
            self.save_waiting()
        else:
            m["st"] = "?"
        self.save_status(conv, m)
        self.dirty = True
        log(f"delivery: {conv.name} not confirmed ({len(tries)} tries{', resend' if resend else ''})"
            f"{' - waiting to resend when heard' if m['st'] == 'wait' else ''}")
        self._deliv_log({"ts": time.time(), "id": m.get("id"), "k": conv.key, "n": conv.name, "ok": False,
                         "waited": resend,
                         "tries": tries})

    @property
    def waiting(self):
        if not hasattr(self, "_waiting"):
            try:
                with open(WAITING_PATH) as f:
                    self._waiting = {w["id"]: w for w in json.load(f)}
            except (OSError, ValueError, TypeError, KeyError):
                self._waiting = {}
            for w in self._waiting.values():              # show them as waiting again after a restart
                mm = getattr(self, "_by_id", {}).get(w["id"])
                if mm is not None:
                    mm["st"] = "wait"
        return self._waiting

    def save_waiting(self):
        try:
            tmp = WAITING_PATH + ".tmp"
            with open(tmp, "w") as f:
                json.dump(list(self.waiting.values()), f)
            os.replace(tmp, WAITING_PATH)
        except OSError as e:
            log(f"couldn't save waiting messages: {e}")
        return True

    # ---------------- auto "RC'd" (one direct-message chat at a time)
    RC_WORDS = ("rc'd", "rcd", "rc’d", "rc'd.", "received")

    def is_rc(self, text):
        return clean(str(text or "")).strip().lower() in self.RC_WORDS

    RC_HELP = {
        ("rc_confirm", True): "When someone sends you RC'd, your unconfirmed messages to them turn ✓✓ RC'd.",
        ("rc_confirm", False): "An RC'd counts as an ordinary reply: your messages show \"they replied - "
                               "probably received\". Nothing is marked RC'd.",
        ("rc_show", False): "RC'd messages are hidden. The messages they answer get a small RC'd mark instead. "
                            "People on the MeshCore phone apps still see them as text.",
        ("rc_show", True): "RC'd messages show as normal bubbles. They count as unread and make a sound.",
        ("rc_beep", True): "A short beep (Blip) when their RC'd arrives, so you hear that your message got there. "
                           "No bubble, pop-up or unread count. Not played if the chat is muted.",
        ("rc_beep", False): "Their RC'd arrives silently. Your message still turns ✓✓ RC'd.",
    }
    RC_AUTO = ("Auto RC'd answers every message here with RC'd once the air is quiet (up to 30 s). "
               "Only one chat can have it on.")
    RC_WARN = ("⚠ Airtime: every RC'd is a full message sent over every hop of the route, so each one uses "
               "airtime on every repeater along the way. Auto RC'd sends one for each burst of messages you "
               "receive. Use it only in chats where receipts keep getting lost, not as a habit on a busy mesh.")

    # per-chat RC'd options (only on this Pi): {"dm:abc...": {"confirm": bool, "show": bool}}
    RCOPTS_PATH = os.path.join(DATA_DIR, "rcopts.json")
    RC_DEFAULTS = {"confirm": True, "show": False, "beep": True}
    RC_SOUND = "blip"                  # short beep when a hidden RC'd arrives

    def rcopts(self):
        if not hasattr(self, "_rcopts"):
            try:
                with open(self.RCOPTS_PATH) as f:
                    self._rcopts = {str(k): dict(v) for k, v in json.load(f).items() if isinstance(v, dict)}
            except (OSError, ValueError, TypeError, AttributeError):
                self._rcopts = {}
        return self._rcopts

    def rc_opt(self, key, which):
        v = self.rcopts().get(key, {}).get(which)
        return self.RC_DEFAULTS[which] if v is None else bool(v)

    def set_rc_opt(self, key, which, on, label=""):
        """Per chat: "confirm" (their RC'd marks our messages received) or "show" (RC'd bubbles visible)."""
        opts = self.rcopts()
        o = opts.setdefault(key, {})
        o[which] = bool(on)
        if o == self.RC_DEFAULTS or all(o.get(k, d) == d for k, d in self.RC_DEFAULTS.items()):
            opts.pop(key, None)
        tmp = self.RCOPTS_PATH + ".tmp"
        try:
            with open(tmp, "w") as f:
                json.dump(opts, f)
            os.replace(tmp, self.RCOPTS_PATH)
        except OSError as e:
            return f"Could not save: {e}"
        self.dirty = True
        what = (("RC'd marks messages received" if on else "RC'd counts as a normal reply") if which == "confirm"
                else ("RC'd bubbles shown" if on else "RC'd bubbles hidden") if which == "show"
                else ("RC'd sound on" if on else "RC'd sound off"))
        return f"{label or 'Chat'}: {what}"

    def shown(self, conv):
        """The messages to show in a chat. RC'd receipts in a direct chat are hidden: one they send marks our
        messages "✓✓ RC'd"; one we send is shown as a mark on the messages of theirs it answered."""
        if conv.kind != "dm" or self.rc_opt(conv.key, "show"):
            for m in conv.msgs:
                m.pop("rcd", None)
            return list(conv.msgs)
        out, pend = [], []
        for m in list(conv.msgs):
            if self.is_rc(m.get("text")):
                if m.get("dir") == "out":
                    for x in pend:
                        x["rcd"] = m.get("st") or ".."
                    pend = []
                continue
            if m.get("dir") == "in":
                m.pop("rcd", None)
                pend.append(m)
            else:
                pend = []
            out.append(m)
        return out

    def last_shown(self, conv):
        for m in reversed(conv.msgs):
            if conv.kind != "dm" or self.rc_opt(conv.key, "show") or not self.is_rc(m.get("text")):
                return m
        return None

    @property
    def auto_rc(self):
        return CFG.get("auto_rc", "").strip()

    def set_auto_rc(self, key, on):
        """Turn auto-RC'd on for one chat (turning it off everywhere else) or off."""
        cur = self.auto_rc
        new = key if on else ("" if cur == key else cur)
        save_override({"auto_rc": new})
        conv = self.convs.get(key)
        self.dirty = True
        name = conv.name if conv else "that chat"
        if on:
            old = self.convs.get(cur) if cur and cur != key else None
            return f"Auto RC'd on for {name}" + (f" (and off for {old.name})" if old else "")
        return f"Auto RC'd off for {name}"

    def auto_rc_maybe(self, conv):
        """A message arrived in the auto-RC'd chat: answer RC'd once the channel is quiet (max 30 s)."""
        if conv.kind != "dm" or conv.key != self.auto_rc or not self.connected:
            return
        if getattr(self, "_rc_task", None) and not self._rc_task.done():
            return                                    # one RC'd covers a burst of messages
        self._rc_task = asyncio.ensure_future(self._auto_rc(conv))

    async def _auto_rc(self, conv):
        t0 = time.monotonic()
        await asyncio.sleep(5 + 3 * (os.urandom(1)[0] / 255))    # let the rest of a burst (and its ACK) go out
        quiet = 0
        while time.monotonic() - t0 < 30:
            last = self.packets[-1]["ts"] if self.packets else 0
            quiet = time.time() - last
            if quiet >= 4:                            # nothing heard for 4 s: the air is clear
                break
            await asyncio.sleep(0.5)
        if conv.key != self.auto_rc:                  # turned off while waiting
            return
        log(f"auto RC'd to {conv.name} after {time.monotonic() - t0:.0f}s"
            f"{' (air clear)' if quiet >= 4 else ' (air still busy - sent anyway)'}")
        await self._send_one(conv, "RC'd", auto=True)

    async def _auto_rc_retry(self, conv, m):
        """One more try for an auto RC'd whose receipt never came: wait a while, then send it again
        (fresh flood) unless it got settled meanwhile or auto RC'd was turned off."""
        await asyncio.sleep(25 + 15 * (os.urandom(1)[0] / 255))
        if m.get("st") != "?" or conv.key != self.auto_rc or not self.connected:
            return                                    # confirmed, replied to, or no longer wanted
        dst = await self.ensure_on_radio(conv.key[3:])
        if not dst:
            return
        conv.contact = dst
        log(f"auto RC'd to {conv.name}: second try")
        await self.send_dm(conv, m, m["text"], dst, sts=int(m["ts"]), tries=1, resend=True)

    def rc_received(self, conv):
        """They sent RC'd: everything we sent them before it got there."""
        n = 0
        for m in list(conv.msgs)[:-1]:
            if m.get("dir") != "out" or m.get("text") == "RC'd" or m.get("st") in ("ok", "re", "FAIL", ""):
                continue
            if m.get("st") in ("sent", ".."):        # still being sent: settle it when the tries end
                m["rc_seen"] = True
                continue
            self.waiting.pop(m.get("id"), None)
            self._mark_rc(conv, m)
            n += 1
        if n:
            self.save_waiting()

    def _mark_rc(self, conv, m):
        m["st"] = "ok"
        m["rc"] = True
        if self.waiting.pop(m.get("id"), None):    # confirmed: never resend it
            self.save_waiting()
        self.save_status(conv, m)
        self.dirty = True
        log(f"delivery: {conv.name} sent RC'd - '{m['text'][:30]}' confirmed")
        self._deliv_log({"ts": time.time(), "id": m.get("id"), "k": conv.key, "n": conv.name, "ok": True,
                         "rc": True, "tries": []})

    def replied(self, prefix):
        """They sent us a message: anything still waiting for them that we sent before it most likely got
        there (the receipt was lost on the way back). Stop resending it and say so."""
        conv = self.convs.get("dm:" + (prefix or "")[:12])
        if not conv:
            return
        now = time.time()
        for w in list(self.waiting.values()):
            if w["k"] != conv.key or now - w["since"] < 0:
                continue
            m = self._by_id.get(w["id"])
            if w.get("busy"):                        # a resend is in flight: settle it when that finishes
                w["replied"] = True
                continue
            self.waiting.pop(w["id"], None)
            if m is not None:
                self._mark_replied(conv, m)
        self.save_waiting()

    def _mark_replied(self, conv, m):
        m["st"] = "re"
        self.save_status(conv, m)
        self.dirty = True
        log(f"delivery: {conv.name} replied - '{m['text'][:30]}' probably arrived (no receipt came back)")
        self._deliv_log({"ts": time.time(), "id": m.get("id"), "k": conv.key, "n": conv.name, "ok": False,
                         "replied": True, "tries": []})

    def heard_from(self, prefix):
        """We just heard this node (message, advert or new path): send anything waiting for it."""
        prefix = (prefix or "")[:12]
        if not prefix or not self.waiting or not self.connected:
            return
        due = [w for w in self.waiting.values() if w["k"] == "dm:" + prefix and time.time() - w["last"] > (self.BLAST_HEARD_GAP if self.blaster() else 45)
               and not w.get("busy")]
        if due:
            asyncio.ensure_future(self._resend_waiting(prefix, due))

    async def _resend_waiting(self, prefix, items):
        conv = self.convs.get("dm:" + prefix)
        if not conv:
            return
        dst = await self.ensure_on_radio(prefix)
        if not dst:
            return
        log(f"delivery: heard {conv.name} - resending {len(items)} waiting message(s)")
        for w in sorted(items, key=lambda w: w["sts"]):
            m = self._by_id.get(w["id"])
            if m is None or m.get("st") in ("ok", "re"):   # already confirmed / replied to: don't send again
                self.waiting.pop(w["id"], None)
                self.save_waiting()
                continue
            w["busy"] = True
            try:
                await self.send_dm(conv, m, w["text"], dst, sts=w["sts"], tries=1, resend=True)
            finally:
                w.pop("busy", None)

    async def resend(self, conv, m):
        """Tap-to-resend: clear the route and send the same message again (the far end shows it once).
        On a channel only a message that never left the radio (failed) can be sent again."""
        if m.get("dir") != "out":
            return
        if conv.kind == "ch":
            if m.get("st") != "FAIL":
                return
            if not self.mc or not self.connected:
                return self.set_status("Not connected to the radio")
            self.set_status(f"Resending to {conv.label}...")
            m["st"] = ".."
            self.dirty = True
            try:
                r = await asyncio.wait_for(self.mc.commands.send_chan_msg(conv.chan_idx, m["text"]), timeout=10)
                m["st"] = "FAIL" if (r is None or r.type == EventType.ERROR) else "sent"
            except Exception as e:
                log(f"channel resend failed: {e!r}")
                m["st"] = "FAIL"
                self.set_status(f"Couldn't send ({e}). Try again")
            self.save_status(conv, m)
            self.dirty = True
            return
        if conv.kind != "dm":
            return
        if not self.mc or not self.connected:
            return self.set_status("Not connected to the radio")
        dst = await self.ensure_on_radio(conv.key[3:])
        if not dst:
            return self.set_status(f"Couldn't load {conv.name} onto the radio")
        self.set_status(f"Resending to {conv.name} with a fresh route...")
        m["st"] = ".."
        self.dirty = True
        await self.send_dm(conv, m, m["text"], dst, sts=int(m["ts"]), tries=2, resend=True)

    def delivery_stats(self, key=None):
        """Per-contact delivery numbers from deliveries.jsonl (key=None: all contacts together)."""
        if getattr(self, "_dstats", None) is None:
            per = {}                      # message id -> its final outcome
            try:
                with open(DELIV_PATH) as f:
                    for n, ln in enumerate(deque(f, maxlen=3000)):
                        try:
                            r = json.loads(ln)
                        except ValueError:
                            continue
                        mid = r.get("id") or f"_{n}"
                        o = per.setdefault(mid, {"k": r.get("k"), "res": "fail", "rtt": None, "flood": False})
                        if any(t.get("route") == "flood" for t in r.get("tries", [])):
                            o["flood"] = True
                        if r.get("rc") and o["res"] in ("fail", "replied"):
                            o["res"] = "rc"
                            continue
                        if r.get("replied") and o["res"] == "fail":
                            o["res"] = "replied"
                        if r.get("ok") and o["res"] in ("fail", "replied"):
                            o["res"] = ("late" if r.get("late") else "waited" if r.get("waited") else
                                        "first" if r.get("attempt") == 1 else "retry")
                            if not r.get("late"):
                                o["rtt"] = r.get("rtt")
            except OSError:
                pass
            st = {}
            for o in per.values():
                for k in (o["k"], "*"):
                    d = st.setdefault(k, {"msgs": 0, "first": 0, "retry": 0, "late": 0, "waited": 0,
                                          "replied": 0, "rc": 0, "fail": 0, "flood": 0, "rtt": []})
                    d["msgs"] += 1
                    d[o["res"]] += 1
                    d["flood"] += o["flood"]
                    if o["rtt"] is not None:
                        d["rtt"].append(o["rtt"])
            self._dstats = st
        d = dict(self._dstats.get(key or "*") or {})
        if not d:
            return None
        r = sorted(d.pop("rtt"))
        d["rtt_med"] = r[len(r) // 2] if r else None
        d["waiting"] = sum(1 for w in self.waiting.values() if key is None or w["k"] == key)
        d["fail"] = max(0, d["fail"] - d["waiting"])      # still waiting isn't a failure yet
        ok = d["first"] + d["retry"] + d["late"] + d["waited"] + d["rc"]
        d["ok_pct"] = round(100 * ok / d["msgs"]) if d["msgs"] else None
        return d

    def delivery_line(self, key=None):
        d = self.delivery_stats(key)
        if not d or not d["msgs"]:
            return "No direct messages sent yet"
        bits = [f"{d['msgs']} sent", f"{d['ok_pct']}% delivered", f"{d['first']} first try"]
        if d["retry"]:
            bits.append(f"{d['retry']} after retries")
        if d["late"]:
            bits.append(f"{d['late']} late ACK")
        if d["waited"]:
            bits.append(f"{d['waited']} after waiting")
        if d.get("rc"):
            bits.append(f"{d['rc']} confirmed by RC'd")
        if d.get("replied"):
            bits.append(f"{d['replied']} replied to (no receipt)")
        if d["waiting"]:
            bits.append(f"{d['waiting']} waiting")
        if d["fail"]:
            bits.append(f"{d['fail']} unconfirmed")
        if d["rtt_med"] is not None:
            bits.append(f"typical {d['rtt_med']:.0f}s")
        return "  ·  ".join(bits)

    # ---------------- drawing (laid out for a full-size desktop monitor)
    NAME_COLORS = (7, 8, 9, 10, 11)

    def put(self, y, x, s, attr=0):
        h, w = self.scr.getmaxyx()
        if y < 0 or y >= h or x >= w or x < 0:
            return
        s = s[: max(0, w - x - (1 if y == h - 1 else 0))]
        try:
            self.scr.addstr(y, x, s, attr)
        except curses.error:
            pass

    def hline(self, y, x, n, attr=0):
        try:
            self.scr.hline(y, x, curses.ACS_HLINE | attr, n)
        except curses.error:
            pass

    def vline(self, y, x, n, attr=0):
        try:
            self.scr.vline(y, x, curses.ACS_VLINE | attr, n)
        except curses.error:
            pass

    def name_attr(self, name):
        if not name or not curses.has_colors():
            return curses.A_BOLD
        return curses.color_pair(self.NAME_COLORS[sum(map(ord, name)) % len(self.NAME_COLORS)]) | curses.A_BOLD

    def draw(self):
        scr = self.scr
        scr.erase()
        h, w = scr.getmaxyx()
        if h < 12 or w < 60:
            self.put(0, 0, "Window too small for MeshHop (need 60x12)")
            scr.refresh()
            return
        BAR = curses.color_pair(1) | curses.A_BOLD
        LINE = curses.color_pair(5)

        # ---- title bar
        self.put(0, 0, " " * w, BAR)
        link = "RADIO LINKED" if self.connected else "NO RADIO"
        left = f"  MeshHop   {self.node_name}   [{link}]"
        right = time.strftime("%a %b %d  ") + hm() + "  "
        self.put(0, 0, left[: max(0, w - len(right) - 1)], BAR)
        self.put(0, w - len(right), right, BAR)

        # ---- pane geometry
        top = 1
        bot = h - 4                      # body rows [top, bot)
        lw = max(24, min(34, w // 6))    # conversation list
        rw = max(34, min(42, w // 4)) if w >= 140 else 0   # info panel
        mx = lw + 1
        mw = w - lw - 1 - (rw + 1 if rw else 0)
        self.vline(top, lw, bot - top, LINE)
        if rw:
            self.vline(top, w - rw - 1, bot - top, LINE)

        self.draw_list(top, bot, lw)
        self.draw_chat(top, bot, mx, mw)
        if rw:
            self.draw_info(top, bot, w - rw, rw)

        # ---- status line
        self.hline(bot, 0, w, LINE)
        if time.time() - self.last_status_t < 8:
            self.put(bot, 2, f" {self.status} ", curses.color_pair(3) | curses.A_BOLD)
        c = self.current
        if c:
            tgt = f" To: {c.label} "
            self.put(bot, max(2, w - len(tgt) - 2), tgt, curses.color_pair(4) | curses.A_BOLD)

        # ---- input box
        prompt = " Message > "
        cnt = f" {len(self.buf)}/{MAX_LEN} "
        iw = w - len(prompt) - len(cnt) - 1
        start = max(0, self.cur - iw + 1)
        self.put(bot + 1, 0, prompt, curses.A_BOLD)
        self.put(bot + 1, len(prompt), self.buf[start:start + iw])
        self.put(bot + 1, w - len(cnt) - 1, cnt,
                 curses.color_pair(6) if len(self.buf) >= MAX_LEN else LINE)
        self.hline(bot + 2, 0, w, LINE)

        # ---- function key bar (always visible)
        keys = [("Enter", "Send"), ("Tab", "Next"), ("S-Tab", "Prev"), ("PgUp/Dn", "Scroll"),
                ("Esc", "Clear"), ("F1", "Help"), ("F2", "Advert"), ("F5", "Reload"), ("F10", "Power")]
        if w < 120:
            keys = [k for k in keys if k[0] not in ("S-Tab", "Esc", "PgUp/Dn")]
        x = 1
        for k, lab in keys:
            if x + len(k) + len(lab) + 3 >= w:
                break
            self.put(h - 1, x, k, curses.A_BOLD)
            self.put(h - 1, x + len(k), " " + lab + " ", BAR)
            x += len(k) + len(lab) + 4

        if self.modal:
            self.draw_modal(h, w)
        else:
            try:
                curses.curs_set(1)
                scr.move(bot + 1, len(prompt) + self.cur - start)
            except curses.error:
                pass
        scr.refresh()

    def draw_list(self, top, bot, lw):
        rows = []
        chans = [c for c in self.order if c.kind == "ch"]
        dms = [c for c in self.order if c.kind == "dm"]
        rows.append(("hdr", f" CHANNELS ({len(chans)})"))
        rows += [("c", c) for c in chans]
        rows.append(("gap", ""))
        rows.append(("hdr", f" DIRECT ({len(dms)})"))
        rows += [("c", c) for c in dms]
        avail = bot - top
        # keep the selected row visible
        sel_row = next((i for i, r in enumerate(rows) if r[0] == "c" and r[1] is self.current), 0)
        first = max(0, sel_row - avail + 2)
        for i, (kind, item) in enumerate(rows[first: first + avail]):
            y = top + i
            if kind == "hdr":
                self.put(y, 0, item, curses.color_pair(3) | curses.A_BOLD)
            elif kind == "c":
                c = item
                un = f"({c.unread})" if c.unread else ""
                name = c.label[: lw - len(un) - 4]
                txt = f"  {name:<{lw - len(un) - 4}}{un} "
                if c is self.current:
                    attr = curses.A_REVERSE | curses.A_BOLD
                elif c.unread:
                    attr = curses.color_pair(2) | curses.A_BOLD
                else:
                    attr = curses.color_pair(4) if c.kind == "ch" else 0
                self.put(y, 0, txt[:lw], attr)

    def draw_chat(self, top, bot, mx, mw):
        c = self.current
        if not c:
            self.put(top + 1, mx + 2, "Waiting for the radio...")
            return
        hdr = f" {c.label} "
        sub = "channel" if c.kind == "ch" else "direct message"
        self.put(top, mx + 1, hdr, curses.A_BOLD | curses.A_UNDERLINE)
        self.put(top, mx + 2 + len(hdr), f"- {sub}, {len(c.msgs)} messages", curses.color_pair(5))
        lines = self.render_msgs(c, mw - 2)
        rows = bot - top - 2
        self.scroll = max(0, min(self.scroll, max(0, len(lines) - rows)))
        end = len(lines) - self.scroll
        view = lines[max(0, end - rows): end]
        y0 = top + 2 + (rows - len(view))
        for i, segs in enumerate(view):
            x = mx + 1
            for txt, attr in segs:
                self.put(y0 + i, x, txt, attr)
                x += len(txt)
        if self.scroll:
            tag = f" scrolled back {self.scroll} lines - PgDn to return "
            self.put(top + 1, mx + max(1, mw - len(tag) - 1), tag, curses.color_pair(3) | curses.A_REVERSE)
        if not c.msgs:
            self.put(top + 3, mx + 2, "No messages yet. Type below and press Enter.", curses.color_pair(5))

    def render_msgs(self, c, width):
        """Return lines; each line is a list of (text, attr) segments."""
        nw = 16 if width >= 70 else 10        # sender column
        tw = 7                                # " 9:45p "
        body_w = max(10, width - tw - nw - 2)
        out, last_day = [], None
        DIM = curses.color_pair(5)
        for m in c.msgs:
            lt = time.localtime(m["ts"])
            day = time.strftime("%a %b %d %Y", lt)
            if day != last_day:
                last_day = day
                lab = f" {day} "
                pad = max(0, (width - len(lab)) // 2)
                out.append([("-" * pad + lab + "-" * max(0, width - pad - len(lab)), DIM)])
            if m["dir"] == "out":
                who, wattr, battr = "me", curses.color_pair(2) | curses.A_BOLD, curses.color_pair(2)
            else:
                who = self.who_label(m, c) or ""
                wattr, battr = self.name_attr(who), 0
            st = ""
            if m["dir"] == "out" and m["st"] and m["st"] != "sent":
                st = f" [{m['st']}]"
            if m["st"] == "FAIL":
                battr = curses.color_pair(6) | curses.A_BOLD
            sig = ""
            if m["dir"] == "in":
                bits = []
                if m.get("snr") is not None:
                    bits.append(f"{m['snr']:+.1f}dB")
                if m.get("hops") is not None:
                    bits.append("direct" if m["hops"] == 0 else f"{m['hops']}hop")
                sig = "  " + " ".join(bits) if bits else ""
            wrapped = textwrap.wrap(m["text"] + st, max(10, body_w - len(sig))) or [""]
            for i, ln in enumerate(wrapped):
                if i == 0:
                    line = [(f"{hm(time.mktime(lt), short=True):>6} ", DIM),
                            (f"{who[:nw]:>{nw}}", wattr), ("  ", 0), (ln, battr)]
                    if sig and len(wrapped) == 1:
                        line.append((sig, DIM))
                    out.append(line)
                else:
                    seg = [(" " * (tw + nw + 2), 0), (ln, battr)]
                    if sig and i == len(wrapped) - 1:
                        seg.append((sig, DIM))
                    out.append(seg)
        return out

    def draw_info(self, top, bot, x, rw):
        y = top
        H = curses.color_pair(3) | curses.A_BOLD
        GOOD, BAD, WARN = curses.color_pair(2), curses.color_pair(6) | curses.A_BOLD, curses.color_pair(3)
        vw = rw - 12

        def head(t):
            nonlocal y
            if y + 1 < bot:
                self.put(y, x + 1, (t + " ").ljust(rw - 2, "-"), H)
                y += 1

        def row(label, val, attr=0):
            nonlocal y
            if y < bot and val not in (None, ""):
                self.put(y, x + 1, f"{label:<10}", curses.color_pair(5))
                self.put(y, x + 11, str(val)[:vw], attr)
                y += 1

        st, di, rc = self.stats, self.dev_info, getattr(self, "radio_cfg", {}) or {}
        info = (getattr(self.mc, "self_info", None) or {}) if self.mc else {}

        head("THIS NODE")
        row("Name", self.node_name, curses.A_BOLD)
        row("Radio", "linked" if self.connected else "not found", GOOD if self.connected else BAD)
        if di.get("model"):
            row("Board", di["model"])
        if rc.get("freq"):
            row("Freq", f"{rc['freq']:.3f} MHz")
        if "path_hash" in rc or "multi_acks" in rc:
            row("Path/ACK", f"{rc.get('path_hash', '?')}-byte / "
                            f"{'double' if rc.get('multi_acks') else 'single'}")
        if info.get("tx_power") is not None:
            row("TX power", f"{info['tx_power']} dBm (max {info.get('max_tx_power', '?')})")
        row("Contacts", sum(1 for c in self.convs.values() if c.kind == "dm"))
        unread = sum(c.unread for c in self.convs.values())
        row("Unread", unread, GOOD | curses.A_BOLD if unread else 0)

        c = self.current
        if c:
            head("SELECTED")
            row("Name", c.name, curses.A_BOLD)
            if c.kind == "ch":
                row("Type", "channel")
                row("Slot", c.chan_idx)
            else:
                ct = self.fresh_contact(c)
                row("Type", {1: "companion", 2: "repeater", 3: "room server", 4: "sensor"}.get(ct.get("type"), "contact"))
                row("Key", (ct.get("public_key") or c.key[3:])[:16])
                row("Route", self.route_text(ct))
                la = ct.get("last_advert")
                if isinstance(la, (int, float)) and la > 1_600_000_000:
                    row("Heard", self.ago(la))
                row("Distance", self.distance_text(ct))
            last_in = next((m for m in reversed(c.msgs) if m["dir"] == "in" and m.get("snr") is not None), None)
            if last_in:
                row("Last SNR", f"{last_in['snr']:+.1f} dB", self.snr_attr(last_in["snr"]))
            row("Messages", len(c.msgs))
            if c.msgs:
                row("Last", self.ago(c.msgs[-1]["ts"]))

        if st:
            head("RADIO HEALTH")
            nf = st.get("noise_floor")
            if nf is not None:
                row("Noise", f"{nf} dBm", BAD if nf > -95 else (WARN if nf > -105 else GOOD))
            if st.get("last_rssi") is not None:
                row("Last pkt", f"{st['last_rssi']} dBm / {st.get('last_snr', 0):+.1f} SNR",
                    self.snr_attr(st.get("last_snr")))
            up = st.get("uptime_secs") or 0
            if st.get("tx_air_secs") is not None:
                duty = f" ({100 * st['tx_air_secs'] / up:.1f}%)" if up else ""
                row("Airtime", f"tx {self.dur(st['tx_air_secs'])}{duty}  rx {self.dur(st.get('rx_air_secs', 0))}")
            if st.get("recv") is not None:
                row("Packets", f"rx {st['recv']}  tx {st.get('sent', 0)}  err {st.get('recv_errors', 0)}")
                row("Flood/Dir", f"rx {st.get('flood_rx', 0)}/{st.get('direct_rx', 0)}  "
                                 f"tx {st.get('flood_tx', 0)}/{st.get('direct_tx', 0)}")
            if st.get("queue_len"):
                row("TX queue", st["queue_len"], WARN)

        pi = self.pi
        if pi:
            head("THIS PI")
            if pi.get("temp") is not None:
                t = pi["temp"]
                row("CPU temp", f"{t:.0f} C", BAD if t > 75 else (WARN if t > 65 else 0))
            if pi.get("uptime") is not None:
                row("Uptime", self.dur(pi["uptime"]))
            row("IP", pi.get("ip") or "offline", 0 if pi.get("ip") else WARN)
            if pi.get("ntp") is not None:
                row("Clock", "synced" if pi["ntp"] else "not synced", 0 if pi["ntp"] else WARN)
            trips = pi.get("usb_trips", 0)
            row("USB power", "OK" if not trips else f"{trips} over-current trips!", GOOD if not trips else BAD)

        if di or st:
            head("DEVICE")
            row("Model", di.get("model"))
            if di.get("ver"):
                row("Firmware", f"{di['ver'].split('-')[0]} ({di.get('fw_build', '?')})")
            if st.get("uptime_secs") is not None:
                row("Uptime", self.dur(st["uptime_secs"]))
            tb = ", ".join(x for x in (f"{self.radio_temp:.0f} C" if self.radio_temp is not None else "",
                                        (self.batt if self.battery_state()[0] is not False else "USB, no battery")
                                        or "") if x)
            row("Temp/Batt", tb, BAD if (self.radio_temp or 0) > 70 else 0)
            if self.storage:
                u, t = self.storage
                row("Storage", f"{u} / {t} KB")
            if di.get("max_contacts"):
                n_contacts = sum(1 for c in self.convs.values() if c.kind == "dm")
                row("Slots", f"{n_contacts}/{di['max_contacts']} ct, {len(self.chan_slots)}/{di.get('max_channels', '?')} ch")
            if st.get("errors"):
                row("FW errors", st["errors"], WARN)

    def route_text(self, ct):
        n = ct.get("out_path_len")
        if not isinstance(n, int) or n < 0:
            return "flood"
        if n == 0:
            return "direct"
        size = (ct.get("out_path_hash_mode") or 0) + 1
        raw = ct.get("out_path") or ""
        hops = [raw[i:i + size * 2] for i in range(0, min(len(raw), n * size * 2), size * 2)]
        names = []
        for h in hops:
            match = next((c.get("adv_name") for c in self.all_contacts()
                          if (c.get("public_key") or "").startswith(h)), None)
            names.append(clean(match)[:8] if match else h)
        return f"{n} hop: " + ">".join(names) if names else f"{n} hop(s)"

    def fresh_contact(self, conv):
        """Latest copy of a contact (paths and adverts change), falling back to what we stored."""
        prefix = conv.key[3:]
        for ct in self.all_contacts():
            if (ct.get("public_key") or "").startswith(prefix):
                return ct
        return conv.contact or {}

    def radio_contacts(self):
        mc = self.mc
        return getattr(mc, "contacts", None) or {} if mc else {}

    def all_contacts(self):
        """Every node: the radio's contacts (freshest) plus the ones only kept on the Pi."""
        if time.time() - self._ac_t < 1.0:
            return self._ac_cache
        on = self.radio_contacts()
        out = {pk: dict(rec, _on_radio=False) for pk, rec in self.nodedb.items()}
        for pk, c in on.items():
            out[pk] = dict(c, _on_radio=True)
        self._ac_cache, self._ac_t = list(out.values()), time.time()
        return self._ac_cache

    # ---------------- node list on the Pi + radio contact cache
    NODES_PATH = os.path.join(DATA_DIR, "nodes.json")
    KEEP_FIELDS = ("public_key", "type", "flags", "out_path_len", "out_path", "out_path_hash_mode", "adv_name",
                   "last_advert", "adv_lat", "adv_lon", "lastmod")

    def load_nodedb(self):
        """The node list lives in nodes.json; a copy (nodes.json.bak) is kept so a bad write or power cut can't wipe it."""
        for path in (self.NODES_PATH, self.NODES_PATH + ".bak"):
            try:
                with open(path) as f:
                    d = json.load(f)
                db = {k: v for k, v in d.items() if isinstance(v, dict) and len(k) == 64}
                if db or not os.path.exists(self.NODES_PATH + ".bak"):
                    if path != self.NODES_PATH:
                        log(f"node list was unreadable - restored {len(db)} nodes from the backup copy")
                    self._db_peak = len(db)
                    return db
            except (OSError, ValueError):
                dlog("node list %s unreadable" % path)
        self._db_peak = 0
        return {}

    def save_nodedb(self, force=False):
        if not self._db_dirty or (not force and time.time() - self._db_saved < 300):   # every 5 min (drives blink on every write)
            return
        peak = getattr(self, "_db_peak", 0)
        if peak > 50 and len(self.nodedb) < peak * 0.5:       # something emptied the list: never write that over the good copy
            log(f"node list has only {len(self.nodedb)} of {peak} nodes - not saving it over the good copy")
            return
        tmp = self.NODES_PATH + ".tmp"
        try:
            with open(tmp, "w") as f:
                json.dump(self.nodedb, f, separators=(",", ":"))
                f.flush()
                os.fsync(f.fileno())                          # on disk before the swap, so a power cut can't leave it empty
            if os.path.exists(self.NODES_PATH) and os.path.getsize(self.NODES_PATH) > 2:
                try:
                    shutil.copy2(self.NODES_PATH, self.NODES_PATH + ".bak")   # last good copy
                except OSError:
                    pass
            os.replace(tmp, self.NODES_PATH)
            self._db_dirty, self._db_saved = False, time.time()
            self._db_peak = max(peak, len(self.nodedb))
        except OSError as e:
            log(f"saving node list failed: {e}")

    def db_merge(self, c):
        pk = (c or {}).get("public_key")
        if not pk or len(pk) != 64:
            return
        rec = self.nodedb.setdefault(pk, {})
        for k in self.KEEP_FIELDS:
            if k in c and c[k] is not None:
                if k == "adv_name" and not str(c[k]).strip() and rec.get("adv_name"):
                    continue                               # a blank name never replaces a known one
                if k == "type" and rec.get("type") and self.is_fav(pk) and c[k] != rec["type"]:
                    continue                               # a favorite keeps its kind
                rec[k] = c[k]
        rec["seen"] = max(rec.get("seen", 0), c.get("last_advert") or 0)
        self._db_dirty = True
        self.track_note(pk, rec.get("adv_lat"), rec.get("adv_lon"), "advert")

    # ---------------- node tracking: positions heard in adverts / telemetry (passive, nothing is transmitted)
    TRACK_PATH = os.path.join(DATA_DIR, "tracks.jsonl")

    def track_note(self, pk, lat, lon, src="advert", extra=None):
        try:
            lat, lon = float(lat or 0), float(lon or 0)
            if (abs(lat) < 0.0001 and abs(lon) < 0.0001) or abs(lat) > 90 or abs(lon) > 180:
                return
            if str(CFG.get("track_record", "off")).strip().lower() != "on":
                return
            last = getattr(self, "_trk_last", None)
            if last is None:
                last = self._trk_last = {}
            old = last.get(pk)
            if old and not extra:
                dla, dlo = math.radians(lat - old[0]), math.radians(lon - old[1])
                h = math.sin(dla / 2) ** 2 + math.cos(math.radians(old[0])) * math.cos(math.radians(lat)) * math.sin(dlo / 2) ** 2
                if 12742000 * math.asin(math.sqrt(h)) < 15:
                    return                              # moved less than 15 m
            last[pk] = (lat, lon)
            rec = {"k": pk[:12], "t": int(time.time()), "la": round(lat, 5), "lo": round(lon, 5), "s": src}
            if extra:
                rec.update(extra)
            with open(self.TRACK_PATH, "a") as f:
                f.write(json.dumps(rec, separators=(",", ":")) + "\n")
            cn = getattr(self, "_trk_n", None)
            if cn is None:
                cn = self._trk_n = {}
            n = cn[pk[:12]] = cn.get(pk[:12], 0) + 1
            if n > 330:
                self.track_trim()
            self.track_ver = getattr(self, "track_ver", 0) + 1
            self.dirty = True
            dlog("track %s %.5f,%.5f (%s)" % (pk[:8], lat, lon, src))
        except Exception as e:
            dlog("track failed: %r" % (e,))

    def track_trim(self):
        """Keep only each node's last 300 points."""
        try:
            rows = []
            with open(self.TRACK_PATH) as f:
                for ln in f:
                    try:
                        rows.append(json.loads(ln))
                    except ValueError:
                        pass
            keep, cnt = [], {}
            for r in reversed(rows):
                cnt[r["k"]] = cnt.get(r["k"], 0) + 1
                if cnt[r["k"]] <= 300:
                    keep.append(r)
            keep.reverse()
            with open(self.TRACK_PATH + ".tmp", "w") as f:
                for r in keep:
                    f.write(json.dumps(r, separators=(",", ":")) + "\n")
            os.replace(self.TRACK_PATH + ".tmp", self.TRACK_PATH)
            self._trk_n = {k: min(v, 300) for k, v in cnt.items()}
        except Exception as e:
            dlog("track trim failed: %r" % (e,))

    def track_clear(self):
        try:
            os.remove(self.TRACK_PATH)
        except OSError:
            pass
        self._trk_last, self._trk_n, self._trk_cache = {}, {}, None
        dlog("tracks cleared")
        return "Trails cleared"

    def track_all(self):
        """{12-char key: [(lat, lon), ...]} for nodes that have moved (2+ points, last 60 each); cached by file time."""
        try:
            m = os.path.getmtime(self.TRACK_PATH)
        except OSError:
            return {}
        c = getattr(self, "_trk_cache", None)
        if c and c[0] == m:
            return c[1]
        d = {}
        try:
            with open(self.TRACK_PATH) as f:
                for ln in f:
                    try:
                        r = json.loads(ln)
                        d.setdefault(r["k"], []).append((r["la"], r["lo"]))
                    except (ValueError, KeyError):
                        pass
        except OSError:
            return {}
        d = {k: v[-60:] for k, v in d.items() if len(v) >= 2}
        self._trk_cache = (m, d)
        return d

    def track(self, pk, limit=100):
        """Recorded positions for one node, newest last."""
        out = []
        try:
            with open(self.TRACK_PATH) as f:
                for ln in f:
                    if ('"k":"%s"' % pk[:12]) in ln:
                        try:
                            out.append(json.loads(ln))
                        except ValueError:
                            pass
        except OSError:
            pass
        return out[-limit:]

    def radio_capacity(self):
        return int((self.dev_info or {}).get("max_contacts") or CFG.get("radio_contacts", "300") or 300)

    def radio_rank(self, rec):
        """Lower = more important to keep on the radio."""
        pk = rec.get("public_key", "")
        t = rec.get("type", 1)
        conv = self.convs.get("dm:" + pk[:12])
        if self.want_on_radio.get(pk, 0) > time.time():
            tier = 0
        elif self.is_fav(pk):
            tier = 1
        elif conv is not None and conv.msgs:
            tier = 2                       # someone you've messaged with
        elif t in (1, 3):
            tier = 3                       # companions and rooms: they may message you
        elif t == 4:
            tier = 4
        else:
            tier = 5                       # repeaters: only needed for logins and traces
        return (tier, -(rec.get("last_advert") or 0))

    async def ensure_on_radio(self, prefix):
        """Make sure a contact is loaded on the radio (to message or log in). Returns the radio's copy."""
        mc = self.mc
        if not mc:
            return None
        c = mc.get_contact_by_key_prefix(prefix)
        if c:
            self.want_on_radio[c.get("public_key", "")] = time.time() + 3600
            return c
        rec = next((r for pk, r in self.nodedb.items() if pk.startswith(prefix)), None)
        if not rec:
            return None
        pk = rec["public_key"]
        self.want_on_radio[pk] = time.time() + 3600
        on = self.radio_contacts()
        if len(on) >= self.radio_capacity() - 1:          # make room: drop the least needed contact
            victim = max((v for v in on.values() if not self.is_fav(v.get("public_key", ""))),
                         key=self.radio_rank, default=None)
            if victim:
                await self.radio_remove(victim)
        ok = await self.radio_add(rec)
        if not ok:                                         # the radio said no (table really full?): free one slot and retry once
            on = self.radio_contacts()
            victim = max((v for v in on.values() if not self.is_fav(v.get("public_key", "")) and v.get("public_key") != pk),
                         key=self.radio_rank, default=None)
            dlog(f"radio add refused for {clean(rec.get('adv_name') or pk[:8])} ({len(on)} on radio, cap {self.radio_capacity()}); "
                 f"freeing {clean(victim.get('adv_name') or '?') if victim else 'nothing'} and retrying")
            if victim and await self.radio_remove(victim):
                ok = await self.radio_add(rec)
        if ok:
            log(f"loaded {clean(rec.get('adv_name') or pk[:8])} onto the radio")
            return mc.get_contact_by_key_prefix(prefix)
        return None

    async def radio_add(self, rec):
        c = {k: rec[k] for k in self.KEEP_FIELDS if k in rec and k != "lastmod"}
        for k, v in (("flags", 0), ("out_path_len", -1), ("out_path", ""), ("out_path_hash_mode", 0),
                     ("adv_lat", 0.0), ("adv_lon", 0.0), ("last_advert", 0), ("adv_name", ""), ("type", 1)):
            c.setdefault(k, v)
        try:
            r = await asyncio.wait_for(self.mc.commands.add_contact(c), timeout=8)
        except Exception as e:
            log(f"radio add failed: {e!r}")
            return False
        if r is None or r.type == EventType.ERROR:
            dlog(f"radio add error for {clean(c.get('adv_name') or c.get('public_key', '')[:8])}: {getattr(r, 'payload', r)!r}")
            return False
        try:
            self.mc.contacts[c["public_key"]] = c
        except Exception:
            pass
        self._ac_t = 0
        return True

    async def radio_remove(self, c):
        pk = c.get("public_key", "")
        if self.is_fav(pk):                               # favorites always stay on the radio
            return False
        self.db_merge(c)                                  # never lose a node: it stays on the Pi
        try:
            r = await asyncio.wait_for(self.mc.commands.remove_contact(pk), timeout=8)
        except Exception as e:
            log(f"radio remove failed: {e!r}")
            return False
        if r is None or r.type == EventType.ERROR:
            return False
        try:
            self.mc.contacts.pop(pk, None)
        except Exception:
            pass
        self._ac_t = 0
        return True

    async def sync_radio(self):
        """Keep the most useful contacts on the radio and leave free slots; everything else lives on the Pi."""
        if self._syncing or not self.mc or not self.connected or CFG.get("node_store", "pi") != "pi" \
                or not getattr(self, "contacts_ok", False):    # never "fix" a contact list that hasn't loaded yet
            return
        self._syncing = True
        try:
            on = dict(self.radio_contacts())
            for c in on.values():
                self.db_merge(c)
            target = max(20, self.radio_capacity() - int(CFG.get("radio_free_slots", "20") or 20))
            ranked = sorted(self.nodedb.values(), key=self.radio_rank)
            want = [r["public_key"] for r in ranked[:target]]
            want_set = set(want)
            room = max(0, target - len(on))
            adds = []
            for pk in want:                                  # repeaters only fill free space: no churn
                if pk in on:
                    continue
                if self.radio_rank(self.nodedb[pk])[0] >= 5:
                    if room <= 0:
                        continue
                    room -= 1
                adds.append(pk)
                if len(adds) >= 25:
                    break
            excess = len(on) + len(adds) - target            # how many must leave the radio to make room
            drop = sorted((c for pk, c in on.items() if pk not in want_set), key=self.radio_rank, reverse=True)
            drop = drop[:max(0, excess)][:40]
            moved = 0
            for c in drop:
                if await self.radio_remove(c):
                    moved += 1
                await asyncio.sleep(0.05)
            free = target - len(self.radio_contacts())
            for pk in adds[:max(0, free)]:
                if await self.radio_add(self.nodedb[pk]):
                    moved += 1
                await asyncio.sleep(0.05)
            if moved:
                log(f"radio contacts synced: {moved} change(s), {len(self.radio_contacts())} on the radio, "
                    f"{len(self.nodedb)} on the Pi")
            self.want_on_radio = {k: v for k, v in self.want_on_radio.items() if v > time.time()}
            self.save_nodedb()
        except Exception:
            log("radio contact sync failed:\n" + traceback.format_exc())
        finally:
            self._syncing = False
            self.dirty = True

    def distance_text(self, ct):
        lat, lon = ct.get("adv_lat") or 0, ct.get("adv_lon") or 0
        if not (lat or lon):
            return None
        if not self.self_loc:
            return "set my_location"
        la1, lo1 = map(math.radians, self.self_loc)
        la2, lo2 = math.radians(lat), math.radians(lon)
        d = 2 * 6371 * math.asin(math.sqrt(math.sin((la2 - la1) / 2) ** 2 +
                                           math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2))
        brg = (math.degrees(math.atan2(math.sin(lo2 - lo1) * math.cos(la2),
                                       math.cos(la1) * math.sin(la2) -
                                       math.sin(la1) * math.cos(la2) * math.cos(lo2 - lo1))) + 360) % 360
        point = ["N", "NE", "E", "SE", "S", "SW", "W", "NW"][int((brg + 22.5) // 45) % 8]
        return f"{d * 0.621371:.1f} mi {point}"

    @staticmethod
    def snr_attr(snr):
        if snr is None:
            return 0
        return curses.color_pair(2) if snr >= 5 else (curses.color_pair(3) if snr >= -5 else curses.color_pair(6))

    @staticmethod
    def dur(secs):
        secs = int(secs or 0)
        d, r = divmod(secs, 86400)
        h, r = divmod(r, 3600)
        m, s = divmod(r, 60)
        if d:
            return f"{d}d {h}h"
        if h:
            return f"{h}h {m}m"
        if m:
            return f"{m}m {s}s"
        return f"{s}s"

    @staticmethod
    def ago(ts):
        d = max(0, time.time() - ts)
        if d < 60:
            return "just now"
        if d < 3600:
            return f"{int(d // 60)} min ago"
        if d < 86400:
            return f"{int(d // 3600)} h ago"
        return f"{int(d // 86400)} days ago"

    def draw_modal(self, h, w):
        if self.modal == "power":
            lines = ["  POWER  ", "", " S  Shut down", " R  Reboot", " X  Exit to login shell", "", " Esc  Cancel "]
        else:
            lines = [" MeshHop HELP ", "",
                     " Enter      send message",
                     " Tab/Down   next conversation",
                     " S-Tab/Up   previous conversation",
                     " PgUp/PgDn  scroll history",
                     " Esc        clear input",
                     " F2         send flood advert",
                     " F5         reload contacts",
                     " F10        power menu",
                     "",
                     " /join #name       join a hashtag channel",
                     " /join name KEY    join a private channel",
                     " /leave            leave the open channel",
                     " /channels         show channel slots",
                     " /name New Name    rename this node",
                     " /add meshcore://  add a contact from a card",
                     " /autoadd on|off   add every node heard?",
                     " /location lat,lon set this node's location",
                     " /update [install|usb|undo]  software updates",
                     " /remote on|off|password  remote access",
                     " /report [what happened]  send logs to the developer",
                     " /request idea      send a feature request",
                     " /nick Name         nickname for this contact",
                     " /radio retire|restore  swap radios, keep identity",
                     " /ui dashboard     switch to the graphical dashboard",
                     "", " Delivery: [..] sending  [ok] acked",
                     "           [?] no ack  [FAIL] failed",
                     "", " any key to close "]
        bw = min(w - 2, max(len(s) for s in lines) + 4)
        bh = len(lines) + 2
        y0, x0 = max(0, (h - bh) // 2), max(0, (w - bw) // 2)
        try:
            curses.curs_set(0)
        except curses.error:
            pass
        A = curses.color_pair(1)
        for i in range(bh):
            self.put(y0 + i, x0, " " * bw, A)
        for i, s in enumerate(lines):
            self.put(y0 + 1 + i, x0 + 2, s[: bw - 4], A | (curses.A_BOLD if i == 0 else 0))

    # ---------------- input
    def switch(self, d):
        if not self.order:
            return
        self.sel = (self.sel + d) % len(self.order)
        self.current.unread = 0
        self.scroll = 0
        self.dirty = True

    async def handle_key(self, k):
        self.dirty = True
        if k == curses.KEY_RESIZE:
            return
        # Ignore auto-repeat of action keys. If the USB keyboard resets while a key is
        # down (e.g. a USB brown-out during transmit), Linux keeps repeating that key
        # until another key arrives - without this, one F2 press became hundreds of adverts.
        if k in self.ACTION_KEYS:
            now = time.monotonic()
            repeat = k == self._last_key and now - self._last_key_t < 0.6
            self._last_key, self._last_key_t = k, now
            if repeat:
                return
        else:
            self._last_key = None
        if self.modal == "power":
            ch = k.lower() if isinstance(k, str) else None
            self.modal = None
            if ch == "s":
                self.power("poweroff")
            elif ch == "r":
                self.power("reboot")
            elif ch == "x":
                self.power("shell")
            return
        if self.modal == "help":
            self.modal = None
            return
        if k in ("\n", "\r", curses.KEY_ENTER):
            text = self.buf.strip()
            if text.startswith("/") and not text.startswith("//"):
                self.buf, self.cur = "", 0
                asyncio.create_task(self.command(text))
            elif text and self.current:
                if text.startswith("//"):
                    text = text[1:]          # "//" sends a message that starts with "/"
                self.buf, self.cur, self.scroll = "", 0, 0
                asyncio.create_task(self.send(self.current, text))
        elif k in (curses.KEY_BACKSPACE, "\x7f", "\b", "\x08"):
            if self.cur > 0:
                self.buf = self.buf[: self.cur - 1] + self.buf[self.cur:]
                self.cur -= 1
        elif k == curses.KEY_DC:
            self.buf = self.buf[: self.cur] + self.buf[self.cur + 1:]
        elif k == curses.KEY_LEFT:
            self.cur = max(0, self.cur - 1)
        elif k == curses.KEY_RIGHT:
            self.cur = min(len(self.buf), self.cur + 1)
        elif k in (curses.KEY_HOME, "\x01"):
            self.cur = 0
        elif k in (curses.KEY_END, "\x05"):
            self.cur = len(self.buf)
        elif k in ("\t", curses.KEY_DOWN):
            self.switch(1)
        elif k in (curses.KEY_BTAB, curses.KEY_UP):
            self.switch(-1)
        elif k == curses.KEY_PPAGE:
            self.scroll += max(1, self.scr.getmaxyx()[0] - 8)
        elif k == curses.KEY_NPAGE:
            self.scroll = max(0, self.scroll - max(1, self.scr.getmaxyx()[0] - 8))
        elif k == "\x1b":
            self.buf, self.cur = "", 0
        elif k == "\x15":  # Ctrl-U
            self.buf, self.cur = "", 0
        elif k == "\x0c":  # Ctrl-L
            self.scr.clear()
        elif k == curses.KEY_F1:
            self.modal = "help"
        elif k == curses.KEY_F2:
            asyncio.create_task(self.advert())
        elif k == curses.KEY_F5:
            asyncio.create_task(self.reload())
        elif k == curses.KEY_F10:
            if CFG.get("allow_power", "yes").lower() in ("yes", "true", "1"):
                self.modal = "power"
        elif isinstance(k, str) and k.isprintable():
            if len(self.buf) < MAX_LEN:
                self.buf = self.buf[: self.cur] + k + self.buf[self.cur:]
                self.cur += 1
            else:
                self.beep()

    async def advert(self, flood=True):
        """Send this radio's advert: flooded across the mesh, or zero-hop (only radios that hear it directly)."""
        kind = "Flood" if flood else "Zero-hop"
        if not self.mc:
            return self.set_status("Not connected to the radio")
        wait = ADVERT_COOLDOWN - (time.monotonic() - self.last_advert)
        if wait > 0:
            return self.set_status(f"Advert already sent - next one allowed in {int(wait)+1}s")
        self.last_advert = time.monotonic()
        try:
            dlog(f"advert: sending {kind.lower()} advert")
            r = await self.mc.commands.send_advert(flood=flood)
            if r is None:
                log("advert: the radio didn't answer")
                self.set_status("Advert not confirmed - the radio didn't answer. Try again in a minute")
            elif r.type == EventType.ERROR:
                log(f"advert: the radio refused it: {r.payload}")
                self.set_status(f"The radio refused the advert ({r.payload}) - see the log")
            else:
                self.set_status(f"{kind} advert sent")
        except Exception as e:
            log(f"advert failed: {e}")
            self.set_status(f"Couldn't send the advert ({e}). Try again")

    async def reload(self):
        if not self.mc:
            return self.set_status("Not connected to the radio")
        self.set_status("Reloading contacts...")
        await self.load_channels()
        await self.load_contacts()
        n = sum(1 for c in self.convs.values() if c.kind == "dm")
        self.set_status(f"{n} contacts loaded")

    SCREEN_LABELS = {"auto": "Auto", "1080": "1080p", "720": "720p", "custom": "Custom"}

    def screen_mode(self):
        """auto / 1080 / 720, from the Pi's boot command line (what Settings > Screen chose)."""
        for p in ("/boot/firmware/cmdline.txt", "/boot/cmdline.txt"):
            try:
                toks = open(p).read().split()
            except OSError:
                continue
            for t in toks:
                if t.startswith("video=HDMI-A-1:"):
                    return "720" if ":1280x720" in t else "1080" if ":1920x1080" in t else "custom"
            return "auto"
        return "auto"

    async def set_screen(self, mode):
        """Change the screen resolution, then restart the Pi so it takes effect."""
        if mode == self.screen_mode():
            return self.set_status(f"Screen is already {self.SCREEN_LABELS[mode]}")
        self.set_status("Changing the screen resolution...")
        last = {"ok": False, "error": "no answer"}
        try:
            proc = await asyncio.create_subprocess_exec("sudo", "-n", UPDATER, "screen", mode,
                                                        stdout=asyncio.subprocess.PIPE,
                                                        stderr=asyncio.subprocess.DEVNULL)
            out, _ = await asyncio.wait_for(proc.communicate(), 30)
            for line in out.decode(errors="replace").splitlines():
                try:
                    last = json.loads(line)
                except ValueError:
                    pass
        except Exception as e:
            last = {"ok": False, "error": str(e)}
        if not last.get("ok"):
            return self.set_status(f"Couldn't change the screen: {last.get('error', 'unknown error')}")
        log(f"screen resolution set to {mode} - rebooting")
        self.set_status(f"Screen set to {self.SCREEN_LABELS[mode]} - restarting the Pi...")
        await asyncio.sleep(2)
        self.power("reboot")

    def power(self, what):
        cmds = {
            "poweroff": ["sudo", "-n", "/usr/bin/systemctl", "poweroff"],
            "reboot": ["sudo", "-n", "/usr/bin/systemctl", "reboot"],
            "shell": ["sudo", "-n", "/usr/bin/systemctl", "start", "getty@tty1.service"],
        }
        self.set_status({"poweroff": "Shutting down...", "reboot": "Rebooting...",
                         "shell": "Exiting to login shell..."}[what])
        self.draw()
        try:
            subprocess.Popen(cmds[what], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception as e:
            self.set_status(f"Power command failed: {e}")

    # ---------------- main loop
    async def main(self):
        curses.raw()  # Ctrl-C / Ctrl-Z don't kill the terminal
        curses.noecho()
        self.scr.keypad(True)
        self.scr.nodelay(True)
        try:
            curses.set_escdelay(25)
        except Exception:
            pass
        if curses.has_colors():
            curses.start_color()
            try:
                curses.use_default_colors()
                bg = -1
            except curses.error:
                bg = curses.COLOR_BLACK
            curses.init_pair(1, curses.COLOR_BLACK, curses.COLOR_CYAN)   # bars
            curses.init_pair(2, curses.COLOR_GREEN, bg)                  # my msgs
            curses.init_pair(3, curses.COLOR_YELLOW, bg)                 # status
            curses.init_pair(4, curses.COLOR_CYAN, bg)                   # channels
            curses.init_pair(5, curses.COLOR_BLUE, bg)                   # lines
            curses.init_pair(6, curses.COLOR_RED, bg)                    # failed
            for i, col in enumerate((curses.COLOR_MAGENTA, curses.COLOR_CYAN, curses.COLOR_YELLOW,
                                     curses.COLOR_GREEN, curses.COLOR_WHITE)):
                curses.init_pair(7 + i, col, bg)                         # sender names
        asyncio.create_task(self.radio_loop())
        last_clock = ""
        while not getattr(self, "quit_requested", False):
            got = False
            while True:
                try:
                    k = self.scr.get_wch()
                except curses.error:
                    break
                got = True
                await self.handle_key(k)
            if self.current and self.current.unread and not self.modal:
                self.current.unread = 0
                self.dirty = True
            self.refresh_pi()
            clk = hm()
            if clk != last_clock or (self.last_status_t and time.time() - self.last_status_t > 8.2):
                last_clock = clk
                self.dirty = True
                if time.time() - self.last_status_t > 8.2:
                    self.last_status_t = 0
            if self.dirty:
                self.dirty = False
                self.draw()
            await asyncio.sleep(0.01 if got else 0.04)


EXIT = [0]


def run(scr):
    app = App(scr)
    asyncio.run(app.main())
    EXIT[0] = getattr(app, "quit_code", 0)


if __name__ == "__main__":
    os.environ.setdefault("ESCDELAY", "25")
    try:
        curses.wrapper(run)
        sys.exit(EXIT[0])
    except KeyboardInterrupt:
        pass
    except Exception:
        log("fatal:\n" + traceback.format_exc())
        raise

#!/usr/bin/env python3
"""
MeshTerm - a single-purpose, full-screen MeshCore messaging terminal.

Hardware: Raspberry Pi 3B + Heltec V4 flashed with MeshCore "Companion Radio (USB)"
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
  /help             help
"""

import asyncio
import configparser
import curses
import glob
import json
import math
import os
import socket
import subprocess
import sys
import textwrap
import time
import traceback
from collections import deque

try:
    from meshcore import MeshCore, EventType
except ImportError:  # pragma: no cover
    print("The 'meshcore' Python package is missing. Run install.sh again.")
    sys.exit(1)

# ----------------------------------------------------------------- config ---

CONF_PATH = os.environ.get("MESHTERM_CONF", "/etc/meshterm.conf")
DEFAULTS = {
    "port": "auto",            # auto, or e.g. /dev/ttyACM0
    "baud": "115200",
    "data_dir": "/var/lib/meshterm",
    "sync_time": "auto",       # auto = set radio clock only if Pi clock is NTP-synced; yes; no
    "show_rooms": "no",        # list room servers as DM targets
    "max_len": "140",          # max characters per message
    "allow_power": "yes",      # F10 power menu
    "path_hash_bytes": "2",    # 1, 2 or 3 (MeshCore path hash size); "leave" = don't touch
    "multi_acks": "yes",       # yes = send double ACKs; no; "leave" = don't touch
    "my_location": "",         # "lat,lon" for distance/bearing if the radio has no location set
    "radio_preset": "usa",     # usa, or custom "freq,bw,sf,cr" (e.g. 910.525,62.5,7,5), or "leave"
}

RADIO_PRESETS = {               # MeshCore regional presets: (MHz, kHz, SF, CR)
    "usa": (910.525, 62.5, 7, 5),   # USA/Canada (Recommended)
}


def load_config():
    cp = configparser.ConfigParser()
    cp.read_dict({"meshterm": DEFAULTS})
    cp.read(CONF_PATH)
    return cp["meshterm"]


CFG = load_config()
DATA_DIR = os.environ.get("MESHTERM_DATA", CFG.get("data_dir"))
os.makedirs(DATA_DIR, exist_ok=True)
HIST_PATH = os.path.join(DATA_DIR, "history.jsonl")
LOG_PATH = os.path.join(DATA_DIR, "meshterm.log")
MAX_LEN = CFG.getint("max_len")
ADVERT_COOLDOWN = 60  # seconds between flood adverts (keeps the mesh from being spammed)


def log(msg):
    try:
        with open(LOG_PATH, "a") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + msg + "\n")
    except OSError:
        pass


# ------------------------------------------------------------------ model ---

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


def clean(text):
    return "".join(c if (c.isprintable() or c == " ") else " " for c in str(text))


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
        self.status = "Starting..."
        self.convs = {}
        self.order = []
        self.sel = 0
        self.buf = ""
        self.cur = 0
        self.scroll = 0
        self.modal = None
        self.dirty = True
        self.last_status_t = 0
        self.chan_slots = {}
        self.max_chan = 0
        self._last_key, self._last_key_t = None, 0.0
        self.last_advert = -1e9
        self.dev_info, self.stats, self.radio_temp, self.storage = {}, {}, None, None
        self.self_loc = None
        self.pi, self.pi_t = {}, 0.0
        self.oc_base = self.usb_overcurrent()
        self.load_history()

    # ---------------- conversations
    def conv(self, key, name, kind, **kw):
        c = self.convs.get(key)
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

    def add_msg(self, conv, who, text, direction, ts=None, persist=True, snr=None, hops=None):
        m = {"ts": ts or time.time(), "who": who, "text": clean(text), "dir": direction, "st": "",
             "snr": snr, "hops": hops}
        conv.msgs.append(m)
        if conv is not self.current and direction == "in":
            conv.unread += 1
        if conv is self.current and self.scroll:
            self.scroll += 1  # keep view stable while scrolled back
        if persist:
            self.save(conv, m)
        if direction == "in" and conv.kind == "dm":
            self.reorder()
        self.dirty = True
        if direction == "in":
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
        if m.get("snr") is not None:
            rec["s"] = m["snr"]
        if m.get("hops") is not None:
            rec["h"] = m["hops"]
        try:
            with open(HIST_PATH, "a") as f:
                f.write(json.dumps(rec) + "\n")
        except OSError as e:
            log(f"history write failed: {e}")

    def load_history(self):
        if not os.path.exists(HIST_PATH):
            return
        try:
            with open(HIST_PATH) as f:
                lines = deque(f, maxlen=3000)
            for ln in lines:
                try:
                    r = json.loads(ln)
                except ValueError:
                    continue
                k = r["k"]
                kind = k.split(":", 1)[0]
                kw = {"chan_idx": int(k.split(":", 1)[1])} if kind == "ch" else {}
                c = self.convs.get(k) or self.conv(k, r.get("n", k), kind, **kw)
                c.msgs.append({"ts": r["ts"], "who": r.get("w"), "text": r["t"], "dir": r["d"], "st": "",
                               "snr": r.get("s"), "hops": r.get("h")})
            self.reorder()
            # trim file if it is getting big
            if os.path.getsize(HIST_PATH) > 2_000_000:
                with open(HIST_PATH, "w") as f:
                    f.writelines(lines)
        except Exception as e:
            log(f"history load failed: {e}")

    # ---------------- radio
    def find_port(self):
        p = CFG.get("port")
        if p and p != "auto":
            return p if os.path.exists(p) else None
        if os.path.exists("/dev/meshradio"):
            return "/dev/meshradio"
        byid = sorted(glob.glob("/dev/serial/by-id/*"))
        for pref in ("Espressif", "Heltec", "CP210", "USB_JTAG", "CH340", "CH9102"):
            for d in byid:
                if pref.lower() in d.lower():
                    return d
        cands = byid + sorted(glob.glob("/dev/ttyACM*")) + sorted(glob.glob("/dev/ttyUSB*"))
        return cands[0] if cands else None

    def set_status(self, s):
        self.status = s
        self.last_status_t = time.time()
        self.dirty = True
        log(s)

    async def radio_loop(self):
        while True:
            port = self.find_port()
            if not port:
                self.connected = False
                self.set_status("No radio found - plug in the Heltec V4 (companion USB firmware)")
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
            lost = asyncio.Event()

            async def on_disc(ev):
                lost.set()
            subs = []
            try:
                subs = [
                    mc.subscribe(EventType.CONTACT_MSG_RECV, self.on_dm),
                    mc.subscribe(EventType.CHANNEL_MSG_RECV, self.on_chan),
                    mc.subscribe(EventType.DISCONNECTED, on_disc),
                ]
                await self.after_connect()
                await mc.start_auto_message_fetching()
                self.connected = True
                self.set_status("Connected")
                await self.watchdog(lost)
            except Exception as e:
                log("radio session error:\n" + traceback.format_exc())
                self.set_status(f"Radio error: {e}")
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

    async def watchdog(self, lost):
        """Return when the radio is gone (unplugged, crashed or silent)."""
        misses = 0
        n = 0
        while not lost.is_set():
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
            if n % 60 == 0:  # every ~5 min
                await self.load_contacts()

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

    # ---------------- slash commands
    async def command(self, text):
        parts = text.split()
        cmd, args = parts[0].lower(), parts[1:]
        if cmd in ("/help", "/?"):
            self.modal = "help"
        elif cmd == "/join":
            await self.cmd_join(args)
        elif cmd in ("/leave", "/part"):
            await self.cmd_leave(args)
        elif cmd == "/ui":
            want = (args[0].lower() if args else "")
            if want not in ("dashboard", "classic"):
                return self.set_status("Usage: /ui dashboard   or   /ui classic")
            try:
                with open(os.path.join(DATA_DIR, "ui"), "w") as f:
                    f.write(want + "\n")
            except OSError as e:
                return self.set_status(f"Couldn't switch interface: {e}")
            self.set_status(f"Switching to the {want} interface...")
            self.quit_requested = True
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
            return self.set_status(f"Join failed: {e}")
        if r is None or r.type == EventType.ERROR:
            return self.set_status("Radio refused the channel")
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
            return self.set_status(f"Leave failed: {e}")
        if r is None or r.type == EventType.ERROR:
            return self.set_status("Radio refused the change")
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
            r = await asyncio.wait_for(self.mc.commands.get_contacts(), timeout=20)
        except Exception as e:
            log(f"get_contacts failed: {e!r}")
            return
        if r is None or r.type == EventType.ERROR:
            return
        rooms = CFG.get("show_rooms", "no").lower() in ("yes", "true", "1")
        for pk, c in (r.payload or {}).items():
            ctype = c.get("type", 1)
            if ctype == 1 or (rooms and ctype == 3):
                pk = c.get("public_key", pk)
                name = clean(c.get("adv_name") or pk[:8])
                self.conv("dm:" + pk[:12], name, "dm", contact=c)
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
        self.dirty = True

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
        self.pi = pi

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
        self.dirty = True
        return True

    # ---------------- events
    async def on_dm(self, ev):
        p = ev.payload or {}
        prefix = str(p.get("pubkey_prefix", ""))[:12]
        contact = self.mc.get_contact_by_key_prefix(prefix) if self.mc else None
        old = self.convs.get("dm:" + prefix)
        if old and old.contact and (not contact or len(old.contact) > len(contact)):
            contact = old.contact          # keep the fuller record
        name = clean(contact.get("adv_name")) if contact else prefix[:8] or "?"
        c = self.conv("dm:" + prefix, name, "dm", contact=contact)
        self.add_msg(c, name, p.get("text", ""), "in", ts=time.time(), **self.sig(p))

    async def on_chan(self, ev):
        p = ev.payload or {}
        idx = int(p.get("channel_idx", 0))
        c = self.convs.get(f"ch:{idx}") or self.conv(f"ch:{idx}", f"chan{idx}", "ch", chan_idx=idx)
        text = str(p.get("text", ""))
        who = None
        if ": " in text:
            who, text = text.split(": ", 1)
        self.add_msg(c, who, text, "in", ts=time.time(), **self.sig(p))

    @staticmethod
    def sig(p):
        snr = p.get("SNR", p.get("snr"))
        hops = p.get("path_len")
        return {"snr": snr if isinstance(snr, (int, float)) else None,
                "hops": hops if isinstance(hops, int) and 0 <= hops < 64 else None}

    async def send(self, conv, text):
        m = self.add_msg(conv, "me", text, "out")
        m["st"] = ".."
        self.dirty = True
        mc = self.mc
        if not mc or not self.connected:
            m["st"] = "FAIL"
            self.set_status("Not connected - message not sent")
            return
        try:
            if conv.kind == "ch":
                r = await asyncio.wait_for(mc.commands.send_chan_msg(conv.chan_idx, text), timeout=10)
                m["st"] = "FAIL" if (r is None or r.type == EventType.ERROR) else "sent"
            else:
                dst = conv.contact
                if not dst:
                    dst = mc.get_contact_by_key_prefix(conv.key[3:])
                if not dst:
                    m["st"] = "FAIL"
                    self.set_status(f"{conv.name} is not in the radio's contacts")
                    return
                conv.contact = dst
                r = await asyncio.wait_for(mc.commands.send_msg(dst, text), timeout=10)
                if r is None or r.type == EventType.ERROR:
                    m["st"] = "FAIL"
                    return
                m["st"] = "sent"
                self.dirty = True
                exp = (r.payload or {}).get("expected_ack")
                if exp is None:
                    return
                exp = exp.hex() if isinstance(exp, (bytes, bytearray)) else str(exp)
                tmo = (r.payload or {}).get("suggested_timeout") or 10000
                tmo = max(8.0, min(float(tmo) / 1000 * 1.5, 45.0))
                ack = await mc.wait_for_event(EventType.ACK, attribute_filters={"code": exp}, timeout=tmo)
                m["st"] = "ok" if ack else "?"
        except Exception as e:
            log("send failed:\n" + traceback.format_exc())
            m["st"] = "FAIL"
            self.set_status(f"Send failed: {e}")
        finally:
            self.dirty = True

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
            self.put(0, 0, "Window too small for MeshTerm (need 60x12)")
            scr.refresh()
            return
        BAR = curses.color_pair(1) | curses.A_BOLD
        LINE = curses.color_pair(5)

        # ---- title bar
        self.put(0, 0, " " * w, BAR)
        link = "RADIO LINKED" if self.connected else "NO RADIO"
        left = f"  MeshTerm   {self.node_name}   [{link}]"
        right = time.strftime("%a %b %d  %H:%M  ")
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
        tw = 6                                # "HH:MM "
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
                who = m["who"] or ""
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
                    line = [(time.strftime("%H:%M ", lt), DIM),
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
                                        self.batt or "") if x)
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

    def all_contacts(self):
        mc = self.mc
        return list(getattr(mc, "contacts", {}).values()) if mc and getattr(mc, "contacts", None) else []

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
            lines = [" MESHTERM HELP ", "",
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

    async def advert(self):
        if not self.mc:
            return self.set_status("Not connected")
        wait = ADVERT_COOLDOWN - (time.monotonic() - self.last_advert)
        if wait > 0:
            return self.set_status(f"Advert already sent - next one allowed in {int(wait)+1}s")
        self.last_advert = time.monotonic()
        try:
            await self.mc.commands.send_advert(flood=True)
            self.set_status("Flood advert sent")
        except Exception as e:
            self.set_status(f"Advert failed: {e}")

    async def reload(self):
        if not self.mc:
            return self.set_status("Not connected")
        self.set_status("Reloading contacts...")
        await self.load_channels()
        await self.load_contacts()
        n = sum(1 for c in self.convs.values() if c.kind == "dm")
        self.set_status(f"{n} contacts loaded")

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
            clk = time.strftime("%H:%M")
            if clk != last_clock or (self.last_status_t and time.time() - self.last_status_t > 8.2):
                last_clock = clk
                self.dirty = True
                if time.time() - self.last_status_t > 8.2:
                    self.last_status_t = 0
            if self.dirty:
                self.dirty = False
                self.draw()
            await asyncio.sleep(0.01 if got else 0.04)


def run(scr):
    asyncio.run(App(scr).main())


if __name__ == "__main__":
    os.environ.setdefault("ESCDELAY", "25")
    try:
        curses.wrapper(run)
    except KeyboardInterrupt:
        pass
    except Exception:
        log("fatal:\n" + traceback.format_exc())
        raise
